"""Command-owned semantic admission; capability IO belongs to the caller."""

from dataclasses import dataclass, field, replace
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
from typing import Protocol

import rfc8785

from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.operations import EffectAttemptStatus
from control_plane_kit_core.operations.lifecycle import ActivityEventKind
from control_plane_kit_core.planning import ManagementBootstrapStage, ObserveManagementBootstrap
from control_plane_kit_operations.effect_attempt_start import ExistingAttempt, NewlyStarted
from control_plane_kit_operations.effect_permissions import (
    CurrentWorkspaceEffectPolicy, EffectCommandContext, _require_execution_binding,
)
from control_plane_kit_operations.execution_invocations import (
    ExecutionInvocationControlError, ExecutionInvocationConflict, ExecutionInvocationDenied, ExecutionInvocationEvidenceLimit,
    ExecutionInvocationExisting, ExecutionInvocationPlanned, ExecutionInvocationRecord, ExecutionInvocationDecision,
    SIGNED_CHECK_SCOPES,
    ExecutionInvocationKind as Kind, ExecutionInvocationDisposition as Disposition,
    ExecutionInvocationOutcome as Outcome, secret_invocation_target_fingerprint,
    signed_health_invocation_target_fingerprint,
)
from control_plane_kit_operations.health_effect_attempt_start import (
    StartHealthEffectAttempt, HealthEffectAttemptStartResult, _valid_health_command,
)
from control_plane_kit_operations.health_effect_preparations import ReceiverHealthEffectPreparationRecord
from control_plane_kit_operations.health_receiver_trust import HealthReceiverDecoders
from control_plane_kit_operations.http_sample_execution import (
    PreparedHttpSampleCheck, load_http_sample_route,
)
from control_plane_kit_operations.runtime_adapter_registration import require_http_sample_execution_support
from control_plane_kit_operations.runtime_adapter_registration import require_managed_verification_execution_support
from control_plane_kit_operations.managed_verification_execution import select_postgres_readiness_route, require_postgres_readiness_evidence
from control_plane_kit_operations.postgres_readiness import load_original_postgres_readiness
from control_plane_kit_operations.postgres_readiness_uses import (
    prepare_postgres_readiness_uses_in_unit_of_work, read_postgres_readiness_uses,
)
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
from control_plane_kit_operations.graph_authoring import product_reference_in_node
from control_plane_kit_operations.http_sample_secret_uses import (
    prepare_http_sample_uses_in_unit_of_work, reauthorize_http_sample_use_in_unit_of_work,
    read_http_sample_uses,
)
from control_plane_kit_operations.health_signing_authority import (
    HealthSigningAuthorityReloadService, ReloadHealthSigningAuthority,
    _lock_health_prefix, _observed_epoch,
)
from control_plane_kit_operations.managed_effect_plan import require_managed_effect_plan
from control_plane_kit_operations.managed_runtime_assignments import ManagedRuntimeSelection
from control_plane_kit_operations.ordinary_verification_invocations import (
    ordinary_verification_candidate, ordinary_verification_invocation_profile,
    ordinary_verification_authorization_command, require_ordinary_verification_authorization,
)
from control_plane_kit_operations.prepared_runtime_invocations import (
    prepared_replacement_handoff_candidate, prepared_runtime_invocation_profile,
)
from control_plane_kit_operations.effect_attempt_reconciliation import (
    ReconcileEffectAttempt, _valid_reconcile_command, _require_current_claim, _require_historical_lineage,
)
from control_plane_kit_operations.effect_attempts import EffectAttemptRecord
from control_plane_kit_operations.effect_attempt_intent_evidence import EffectAttemptIntentRecord
from control_plane_kit_operations.effect_attempt_start import HealthReobservationStart, StartEffectAttempt, _valid_start_command
from control_plane_kit_operations.runtime_secret_uses import OperationalSecretUse, secret_authorization_command
from control_plane_kit_operations.secret_providers import (
    AuthorizedSecretUse, AuthorizedSecretVersionUse, authorize_secret_use_in_unit_of_work, authorize_runtime_secret_command,
    authorize_secret_version_use_in_unit_of_work, validate_authorized_secret_use,
)
from control_plane_kit_core.runtime_effect_observation import runtime_effect_request_for_intent
from control_plane_kit_operations.effect_run_prefix import _lock_effect_run_prefix
from control_plane_kit_operations.effect_attempt_start_interpreter import (
    _require_request_run, _require_current_authority, _require_fresh_effect_receiver_permission,
)
from control_plane_kit_operations.records import (
    ActivityRunStatus, OperationSessionStatus, _canonical_timestamp_instant, _signed_projection_validation,
)


_KINDS = (Kind.ENDPOINT_OBSERVATION, Kind.SECRET_RESOLUTION, Kind.SIGNED_HEALTH_TRANSPORT)


class BoundExecutionInvocations(Protocol):
    control_error: type[Exception]

    def admit(self, kind: str, *, authorization_id: str | None = None) -> object: ...
    def record_outcome(self, permit: object, outcome: str) -> None: ...


def _require(condition):
    if not condition:
        raise ExecutionInvocationConflict()


def _require_postgres_window(binding, timestamp):
    instant = _canonical_timestamp_instant(timestamp, "original SQL window")
    delta = instant - datetime(1970, 1, 1, tzinfo=timezone.utc)
    current = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
    _require(binding.started_at_epoch_ms <= current < binding.deadline_epoch_ms)


@contextmanager
def _capture_invocation_limit():
    # Only a refusal in this transaction can explain this admission or acknowledgement.
    # The UoW exits outside this scope, so a rollback error supersedes it.
    from control_plane_kit_operations._configuration_preparation import _ACCOUNTING
    accounting = _ACCOUNTING.get()
    if accounting is None or not accounting.active:
        yield
        return
    previous = accounting.refused_limit
    accounting.refused_limit = None
    try:
        yield
    except (ValueError, ExecutionInvocationConflict):
        if accounting.refused_limit is None:
            raise
        limit = accounting.refused_limit
    else:
        return
    finally:
        accounting.refused_limit = previous
    raise ExecutionInvocationEvidenceLimit(limit)


@dataclass(frozen=True, slots=True, repr=False)
class _Permit:
    owner: object
    record: ExecutionInvocationRecord
    check: object = None


@dataclass(frozen=True, slots=True, repr=False)
class _BoundHealthInvocations:
    service: object
    context: EffectCommandContext
    start: StartHealthEffectAttempt
    started: HealthEffectAttemptStartResult
    selection: ManagedRuntimeSelection
    owner: object = field(default_factory=object)
    control_error = ExecutionInvocationControlError

    def admit(self, kind, *, authorization_id=None):
        return self.service._admit(self, kind, authorization_id)

    def record_outcome(self, permit, outcome):
        self.service._record_outcome(self, permit, outcome)


@dataclass(frozen=True, slots=True, repr=False)
class _RuntimeInvocationContext:
    service: object
    context: EffectCommandContext
    start: StartEffectAttempt
    started: NewlyStarted
    marker: ExecutionInvocationRecord
    runtime: object
    profile: object
    owner: object = field(default_factory=object)
    control_error = ExecutionInvocationControlError


@dataclass(frozen=True, slots=True, repr=False)
class _BoundRuntimeInvocations(_RuntimeInvocationContext):
    def admit(self, kind, *, authorization_id=None):
        return self.service._admit_runtime(self, kind, authorization_id)

    def record_outcome(self, permit, outcome):
        self.service._record_outcome(self, permit, outcome)


@dataclass(frozen=True, slots=True, repr=False)
class _BoundHandoffInvocations(_BoundRuntimeInvocations):
    """A successor uses its own command for reads and the sole original final slot."""

    handoff_id: str = field(kw_only=True)
    material_requested_at: str = field(kw_only=True)
    resolution_grants: tuple = field(default=(), kw_only=True)


@dataclass(frozen=True, slots=True, repr=False)
class _BoundOrdinaryAcquisitionHandoff(_RuntimeInvocationContext):
    """The admitted acquisition alone; signing, transport and fold belong to continuation."""

    handoff_id: str = field(kw_only=True)

    def admit(self, kind):
        _require(kind == Kind.ORDINARY_VERIFICATION_ACQUISITION.value)
        return self.service._admit_runtime(self, kind, None)


def _invocation_read(uow, bound):
    if type(bound) is _BoundRuntimeInvocations:
        from .postgres.configuration_evidence import _invocation_input_read
        return _invocation_input_read(uow.stores.connection)
    if type(bound) in (_BoundHandoffInvocations, _BoundOrdinaryAcquisitionHandoff, *_SIGNED_RECOVERY_PORTS):
        from .postgres.configuration_evidence import _joined_read
        return _joined_read(uow.stores.connection)
    return nullcontext()


@dataclass(frozen=True, slots=True, repr=False)
class _BoundOrdinaryVerificationInvocations(_BoundRuntimeInvocations):
    # Per-call public grant metadata only; never resolved values or a UoW.
    check_grants: tuple = ()

    @property
    def http_sample_support(self):
        return self.service._http_sample_support if self.profile.http_sample else None

    def acquire_http_sample_route(self):
        return self.service._acquire_http_sample_route(self)

    @property
    def managed_verification_support(self):
        return self.service._managed_verification_support if self.profile.managed_verification else None

    def acquire_managed_verification_route(self):
        return self.service._acquire_postgres_readiness_route(self)

    def record_outcome(self, permit, outcome):
        _require(type(permit) is _Permit and (
            permit.record.kind is Kind.ORDINARY_VERIFICATION_ACQUISITION
            or (permit.record.kind is Kind.SECRET_RESOLUTION
                and all(permit.record.authorization_id != grant.authorization_id for _, grant in self.check_grants))))
        self.service._record_outcome(self, permit, outcome)

    def for_check(self, check_id):
        try:
            check = self.profile.check(check_id)
            grants = tuple(grant for identity, grant in self.check_grants if identity == check_id)
            _require(len(grants) == (0 if check.credential_use is None else 1))
            return _BoundOrdinaryVerificationCheck(self, check, grants[0] if grants else None)
        except Exception:
            raise ExecutionInvocationConflict() from None


@dataclass(frozen=True, slots=True, repr=False)
class _BoundOrdinaryVerificationHandoff(_BoundOrdinaryVerificationInvocations):
    """B owns its reached check and its two signing roles; A retains the original acquisition."""

    handoff_id: str = field(kw_only=True)
    recording_only: bool = field(default=False, kw_only=True)


@dataclass(frozen=True, slots=True, repr=False)
class _BoundHealthReobservation(_BoundOrdinaryVerificationInvocations):
    """Owns its fresh acquisition and every child check under a separate approval."""


_SIGNED_RECOVERY_PORTS = (_BoundOrdinaryVerificationHandoff, _BoundHealthReobservation)
_ORDINARY_PORTS = (_BoundOrdinaryVerificationInvocations, *_SIGNED_RECOVERY_PORTS)


@dataclass(frozen=True, slots=True, repr=False)
class _BoundOrdinaryVerificationCheck:
    parent: _BoundOrdinaryVerificationInvocations
    check: object
    credential_grant: object
    control_error = ExecutionInvocationControlError

    def prepare_http_sample(self):
        return self.parent.service._prepare_http_sample(self.parent, self.check)

    def prepare_postgres_readiness(self):
        return self.parent.service._prepare_postgres_readiness(self.parent, self.check)

    def admit(self, kind, *, authorization_id=None):
        return self.parent.service._admit_runtime(self.parent, kind, authorization_id, check=self.check)

    def record_verification_verdict(self, permit, verdict):
        self.record_outcome(permit, "returned", verification_verdict=verdict)

    def record_outcome(self, permit, outcome, *, verification_verdict=None):
        _require(type(permit) is _Permit and (
            (permit.record.kind is Kind.ORDINARY_VERIFICATION_CHECK
                and permit.record.target_fingerprint == self.check.target_fingerprint)
            or (permit.record.kind is Kind.SECRET_RESOLUTION and (self.check.http_sample or self.check.postgres_readiness
                or (self.credential_grant is not None
                    and permit.record.authorization_id == self.credential_grant.authorization_id)))))
        self.parent.service._record_outcome(self.parent, permit, outcome, check=self.check,
            verification_verdict=verification_verdict)


@dataclass(frozen=True, slots=True, repr=False)
class _BoundReconciliationInvocations:
    service: object
    context: EffectCommandContext
    command: ReconcileEffectAttempt
    attempt: EffectAttemptRecord
    intent_record: EffectAttemptIntentRecord
    marker: object
    runtime: object
    profile: object
    target: str
    owner: object = field(default_factory=object)
    control_error = ExecutionInvocationControlError

    def admit(self, kind, *, authorization_id=None):
        return self.service._admit_reconciliation(self, kind, authorization_id)

    def record_outcome(self, permit, outcome):
        self.service._record_outcome(self, permit, outcome)


class ExecutionInvocationService:
    def __init__(self, unit_of_work_factory, *, permission_policy, clock,
            health_receiver_decoders=HealthReceiverDecoders(()),
            http_sample_support=None, http_sample_registration=None,
            managed_verification_support=None, managed_verification_registration=None):
        _require(callable(unit_of_work_factory) and callable(clock)
            and type(permission_policy) is CurrentWorkspaceEffectPolicy
            and type(health_receiver_decoders) is HealthReceiverDecoders)
        permission_policy.__post_init__()
        self._unit_of_work_factory = unit_of_work_factory
        self._permission_policy, self._clock = permission_policy, clock
        self._http_sample_support, self._http_sample_registration = http_sample_support, http_sample_registration
        self._managed_verification_support = managed_verification_support
        self._managed_verification_registration = managed_verification_registration
        if managed_verification_support is not None:
            require_managed_verification_execution_support(managed_verification_support, managed_verification_registration)
            _require(http_sample_support is None or http_sample_support is managed_verification_support.http_samples)
            self._http_sample_support = managed_verification_support.http_samples
        self._health = HealthSigningAuthorityReloadService(unit_of_work_factory,
            health_receiver_decoders=health_receiver_decoders)

    @property
    def permission_policy(self) -> CurrentWorkspaceEffectPolicy:
        return self._permission_policy

    @property
    def http_sample_support(self):
        return self._http_sample_support

    @property
    def http_sample_registration(self):
        return self._http_sample_registration

    @property
    def managed_verification_support(self):
        return self._managed_verification_support

    @property
    def managed_verification_registration(self):
        return self._managed_verification_registration

    def bind_health(self, *, command_context, start, started, managed_target):
        failed = False
        try:
            successor = type(start.start) is HealthReobservationStart
            if successor:
                from .coordinator import health_reobservation_command_key
                _require(command_context.receipt.idempotency_key == health_reobservation_command_key(start.start.authorization_id))
            _require(type(command_context) is EffectCommandContext and _valid_health_command(start, successor=successor)
                and type(started) is HealthEffectAttemptStartResult and type(started.start) is NewlyStarted
                and type(started.preparation) is ReceiverHealthEffectPreparationRecord
                and type(managed_target) is ManagedRuntimeSelection)
            command_context.__post_init__()
            started.__post_init__()
            managed_target.__post_init__()
            attempt = started.start.attempt
            _require(command_context.original == start.context
                and command_context.receipt.run_id == start.start.transition.identity.run_id.value
                and attempt.state.identity == start.start.transition.identity
                and attempt.state.request_fingerprint == start.start.transition.request_fingerprint
                and attempt.state.fence.worker_id == start.start.fence.worker_id
                and attempt.state.fence.generation == start.start.fence.generation
                and managed_target.installation_id == self._permission_policy.installation_id
                and managed_target.workspace_id == start.context.workspace_id
                and managed_target.runtime_id == start.start.intent.operation.target.runtime_id
                and managed_target.authority_ref == start.start.intent.authority_ref)
        except Exception:
            failed = True
        if failed:
            raise ExecutionInvocationConflict()
        return _BoundHealthInvocations(self, command_context, start, started, managed_target)

    def inspect_health_dispatch(self, bound: BoundExecutionInvocations) -> ExecutionInvocationRecord:
        """Read original final state; neither a permit nor a retained result."""
        control, marker = None, None
        try:
            _require(type(bound) is _BoundHealthInvocations and bound.service is self)
            with self._unit_of_work_factory() as uow:
                reference = bound.context.receipt
                uow.stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, _, _ = self._history(uow.stores, bound, Kind.SIGNED_HEALTH_TRANSPORT, None)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        return marker

    def _binding(self, stores, bound, *, fresh):
        start = (bound.command if type(bound) is _BoundReconciliationInvocations else
            bound.start if isinstance(bound, _RuntimeInvocationContext) else bound.start.start)
        request = stores.execution.get_request(start.request_id)
        run = stores.execution.get_run(bound.context.receipt.run_id)
        return _require_execution_binding(stores, bound.context, request, run,
            start.authority, start.fence, require_incomplete=fresh)

    def _history(self, stores, bound, kind, authorization_id):
        """Only immutable owner reads here; command advisory is already held."""
        self._binding(stores, bound, fresh=False)
        attempt = bound.started.start.attempt
        identity = attempt.state.identity
        evidence = stores.effect_attempt_intents.get(identity)
        preparation = stores.health_effect_preparations.get(identity)
        _require(evidence.intent == bound.start.start.intent
            and evidence.original_start_event == attempt.original_start_event
            and preparation == bound.started.preparation)
        marker = stores.execution.command_invocation_for_slot(bound.context.receipt,
            activity_id=identity.activity_id, kind=Kind.SIGNED_HEALTH_TRANSPORT)
        expected = ExecutionInvocationRecord(bound.context.receipt, preparation.workspace_id,
            identity.activity_id, Kind.SIGNED_HEALTH_TRANSPORT,
            signed_health_invocation_target_fingerprint(preparation), attempt.original_start_event.occurred_at,
            attempt=identity.attempt, original_event_id=preparation.original_event_id,
            request_fingerprint=preparation.request_fingerprint)
        _require(marker is not None and marker.invocation_id == expected.invocation_id
            and marker.created_at == expected.created_at)
        if kind is Kind.SECRET_RESOLUTION:
            _require(authorization_id in (preparation.transit_authorization_id, preparation.workload_authorization_id))
            authorization = stores.secret_use_authorizations.get(preparation.workspace_id, authorization_id)
            target = secret_invocation_target_fingerprint(authorization)
        else:
            _require(authorization_id is None)
            target = (expected.target_fingerprint if kind is Kind.SIGNED_HEALTH_TRANSPORT else
                hashlib.sha256(rfc8785.dumps(dict(domain="cpk.health-endpoint-target.v1",
                    final_target_fingerprint=expected.target_fingerprint))).hexdigest())
        current = (marker if kind is Kind.SIGNED_HEALTH_TRANSPORT else
            stores.execution.command_invocation_for_slot(bound.context.receipt,
                activity_id=identity.activity_id, kind=kind, authorization_id=authorization_id))
        if current is not None:
            _require(current.target_fingerprint == target and current.attempt == identity.attempt
                and current.original_event_id == preparation.original_event_id
                and current.request_fingerprint == preparation.request_fingerprint)
        return marker, current, target

    def _admit(self, bound, kind, authorization_id):
        control, admitted = None, None
        try:
            _require(type(kind) is str)
            kind = Kind(kind)
            _require(kind in _KINDS)
            if kind is Kind.ENDPOINT_OBSERVATION:
                operation = bound.start.start.intent.operation
                _require(type(operation) is ObserveManagementBootstrap
                    and operation.stage is ManagementBootstrapStage.GATEWAY_LOCAL_READY)
            with self._unit_of_work_factory() as uow, _signed_projection_validation():
                stores = uow.stores
                reference = bound.context.receipt
                stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, current, target = self._history(stores, bound, kind, authorization_id)
                if current is not None and current.disposition is not Disposition.PLANNED:
                    control = (ExecutionInvocationDenied(current.invocation_id)
                        if current.disposition is Disposition.DENIED else ExecutionInvocationExisting(current.invocation_id))
                elif marker.disposition is not Disposition.PLANNED:
                    control = (ExecutionInvocationDenied(marker.invocation_id)
                        if marker.disposition is Disposition.DENIED else ExecutionInvocationExisting(marker.invocation_id))
                else:
                    start = bound.start.start
                    command = ReloadHealthSigningAuthority(start.request_id, bound.started.preparation.identity,
                        bound.context.original, start.authority, start.fence)
                    locator = stores.execution.get_request(command.request_id)
                    prefix = _lock_health_prefix(uow, locator, command.identity, command_reference=reference)
                    original = self._binding(stores, bound, fresh=True)
                    prepared = self._health._prepare_in_unit_of_work(uow, command, run_prefix=prefix)
                    _require(prefix.attempt == bound.started.start.attempt
                        and prepared.preparation == bound.started.preparation
                        and prepared.evidence.intent == start.intent)
                    pinned = require_managed_effect_plan(stores, prepared.evidence.intent, prefix.runs.request)
                    _require(bound.selection.authority_ref == pinned.authority_ref
                        and bound.selection.runtime_id == start.intent.operation.target.runtime_id)
                    decision = self._permission_policy.evaluate_in_unit_of_work(uow, original,
                        required_scopes=SIGNED_CHECK_SCOPES, managed_target=bound.selection)
                    if decision.allowed:
                        _, observation = self._health._reload_prepared_in_unit_of_work(uow, prepared)
                    else:
                        observation = stores.execution.observe_request_lease_for_update(command.request_id)
                        _observed_epoch(observation, prefix.runs.request)
                    selected = decision.managed_selection
                    evidence = ExecutionInvocationDecision(decision.permission_revision,
                        None if selected is None else selected.assignment_id,
                        None if selected is None else selected.revision, decision.denial_code)
                    if kind is Kind.SIGNED_HEALTH_TRANSPORT:
                        record = marker.decided(evidence, observation.observed_at)
                        _require(stores.execution.replace_command_invocation(marker, record))
                    else:
                        record = ExecutionInvocationRecord(reference, marker.workspace_id, marker.activity_id,
                            kind, target, observation.observed_at, attempt=marker.attempt,
                            original_event_id=marker.original_event_id, request_fingerprint=marker.request_fingerprint,
                            authorization_id=authorization_id,
                            disposition=Disposition.ADMITTED if decision.allowed else Disposition.DENIED,
                            decision_at=observation.observed_at, decision=evidence,
                            outcome=Outcome.PENDING if decision.allowed else None)
                        _require(stores.execution.add_command_invocation(record) == record)
                    uow.commit()
                    if decision.allowed:
                        admitted = record
                    else:
                        control = ExecutionInvocationDenied(record.invocation_id)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            # No capability has been called, and no failed/ambiguous commit
            # may return a permit. Do not relabel owner/storage failure as A/B denial.
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        _require(admitted is not None)
        return _Permit(bound.owner, admitted)

    def _record_outcome(self, bound, permit, outcome, *, check=None, verification_verdict=None):
        control = None
        try:
            _require(type(permit) is _Permit and permit.owner is bound.owner
                and type(outcome) is str)
            outcome = Outcome(outcome)
            _require(outcome is not Outcome.PENDING)
            reference = bound.context.receipt
            if ((type(bound) is _BoundHandoffInvocations and permit.record.kind is Kind.PREPARED_RUNTIME_DISPATCH)
                    or (type(bound) is _BoundOrdinaryVerificationHandoff
                        and permit.record.kind is Kind.ORDINARY_VERIFICATION_ACQUISITION)):
                reference = bound.marker.command
            _require(permit.record.command == reference)
            with self._unit_of_work_factory() as uow, _capture_invocation_limit(), _invocation_read(uow, bound):
                stores = uow.stores
                if type(bound) is _BoundOrdinaryVerificationHandoff:
                    self._lock_ordinary_command(stores, bound)
                else:
                    stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                stores.execution.command_receipt_for_idempotency(reference.run_id,
                    reference.idempotency_key, for_update=True)
                self._binding(stores, bound, fresh=False)
                if type(bound) in _SIGNED_RECOVERY_PORTS:
                    # Admission tied the check to this permit. Its locked durable row below
                    # verifies the command, original attempt, authorization and target again.
                    _require(permit.check == check and not getattr(bound, 'recording_only', False))
                elif type(bound) in _ORDINARY_PORTS:
                    _, _, _, authorizations, _ = self._ordinary_history(stores, bound)
                    if permit.record.kind is Kind.SECRET_RESOLUTION:
                        _require(any(role[0] == check and value is not None
                            and value.authorization_id == permit.record.authorization_id
                            for role, value in authorizations))
                    elif check is None:
                        _require(permit.record.kind is Kind.ORDINARY_VERIFICATION_ACQUISITION)
                    else:
                        _require(bound.profile.check(check.check_id) == check
                            and permit.record.kind is Kind.ORDINARY_VERIFICATION_CHECK
                            and permit.record.target_fingerprint == check.target_fingerprint)
                elif type(bound) in (_BoundRuntimeInvocations, _BoundHandoffInvocations):
                    self._runtime_history(stores, bound, Kind.PREPARED_RUNTIME_DISPATCH, None)
                elif type(bound) is _BoundReconciliationInvocations:
                    self._reconciliation_history(stores, bound, Kind.RECONCILIATION_OBSERVATION, None)
                current = stores.execution.command_invocation(reference, permit.record.invocation_id, for_update=True)
                _require(current is not None)
                if current.outcome is Outcome.PENDING:
                    _require(current == permit.record)
                    completed_at = (stores.execution.signed_transport_time()
                        if current.kind is Kind.SIGNED_HEALTH_TRANSPORT else self._clock())
                    completed = current.completed(outcome, completed_at, verification_verdict=verification_verdict)
                    _require(stores.execution.replace_command_invocation(current, completed))
                else:
                    _require(current == permit.record.completed(outcome, current.completed_at,
                        verification_verdict=verification_verdict))
                uow.commit()
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control


    def _runtime_material(self, stores, context, start, started, *, handoff_id=None, handoff_kind=Kind.PREPARED_RUNTIME_DISPATCH):
        reobservation = type(start) is HealthReobservationStart
        _require(type(context) is EffectCommandContext and not (reobservation and handoff_id is not None)
            and _valid_start_command(start, reobservation=reobservation) and type(started) is (NewlyStarted if handoff_id is None else ExistingAttempt))
        context.__post_init__()
        started.__post_init__()
        attempt = started.attempt
        identity = attempt.state.identity
        _require(context.receipt.run_id == identity.run_id.value
            and identity == start.transition.identity
            and attempt.state.request_fingerprint == start.transition.request_fingerprint)
        if reobservation:
            from .coordinator import health_reobservation_command_key
            _require(attempt.original_start_event.kind is ActivityEventKind.STEP_OBSERVATION_RESTARTED
                and attempt.state.prior_attempt == start.transition.prior_attempt and ordinary_verification_candidate(start.intent)
                and context.receipt.idempotency_key == health_reobservation_command_key(start.authorization_id))
        if handoff_id is None:
            _require(attempt.state.fence.worker_id == start.fence.worker_id
                and attempt.state.fence.generation == start.fence.generation)
        request = stores.execution.get_request(start.request_id)
        run = stores.execution.get_run(context.receipt.run_id)
        _require_execution_binding(stores, context, request, run, start.authority, start.fence,
            require_incomplete=False)
        evidence = stores.effect_attempt_intents.get(identity)
        _require(evidence.intent == start.intent and evidence.original_start_event == attempt.original_start_event)
        if handoff_id is None:
            marker = stores.execution.command_invocation_for_slot(context.receipt,
                activity_id=identity.activity_id, kind=(Kind.ORDINARY_VERIFICATION_ACQUISITION
                    if ordinary_verification_candidate(start.intent) else Kind.PREPARED_RUNTIME_DISPATCH))
        else:
            from .prepared_replacement_handoff_approval import load_handoff
            from .prepared_runtime_invocations import require_handoff_worker
            marker = stores.execution.original_final_invocation(identity,
                original_event_id=attempt.original_start_event.event_id,
                request_fingerprint=attempt.state.request_fingerprint, kind=handoff_kind)
            _require(marker is not None and marker.command != context.receipt
                and ((handoff_kind is Kind.PREPARED_RUNTIME_DISPATCH and prepared_replacement_handoff_candidate(start.intent))
                     or (handoff_kind is Kind.ORDINARY_VERIFICATION_ACQUISITION and ordinary_verification_candidate(start.intent))))
            link = load_handoff(stores, marker.invocation_id)
            require_handoff_worker(link, handoff_id=handoff_id, marker=marker,
                request_id=start.request_id, plan_id=run.plan_id, original_fence=attempt.state.fence,
                next_fence=start.fence, subject=context.original.principal.identity,
                command_key=context.receipt.idempotency_key)
        _require(marker is not None and marker.attempt == identity.attempt
            and marker.original_event_id == attempt.original_start_event.event_id
            and marker.request_fingerprint == attempt.state.request_fingerprint
            and marker.created_at == attempt.original_start_event.occurred_at)
        runtime = stores.runtime_authorities.get_registration(marker.workspace_id,
            start.intent.authority_ref, marker.runtime_registration_id)
        profile_builder = (ordinary_verification_invocation_profile if ordinary_verification_candidate(start.intent)
            else prepared_runtime_invocation_profile)
        profile = profile_builder(start.intent,
            original_event_id=marker.original_event_id, runtime_authority=runtime,
            **({"plan": stores.activity_history.get_plan(start.intent.source.plan_id)}
                if ordinary_verification_candidate(start.intent) else {}))
        _require(profile.target_fingerprint == marker.target_fingerprint)
        if handoff_id is not None and handoff_kind is Kind.PREPARED_RUNTIME_DISPATCH:
            from .prepared_runtime_invocations import require_handoff_version_pins
            require_handoff_version_pins(profile)
        return marker, runtime, profile

    def bind_runtime(self, *, command_context, start, started) -> BoundExecutionInvocations:
        bound, failed = None, False
        try:
            _require(type(command_context) is EffectCommandContext)
            command_context.__post_init__()
            with self._unit_of_work_factory() as uow:
                reference = command_context.receipt
                uow.stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, runtime, profile = self._runtime_material(uow.stores, command_context, start, started)
                if getattr(profile, "managed_verification", False):
                    require_managed_verification_execution_support(self._managed_verification_support,
                        self._managed_verification_registration)
                elif getattr(profile, "http_sample", False):
                    require_http_sample_execution_support(self._http_sample_support, self._http_sample_registration)
                bound_type = (_BoundOrdinaryVerificationInvocations if ordinary_verification_candidate(start.intent)
                    else _BoundRuntimeInvocations)
                if type(start) is HealthReobservationStart:
                    _require(profile.http_sample and all(check.http_sample for check in profile.checks))
                    bound_type = _BoundHealthReobservation
                bound = bound_type(self, command_context, start, started, marker, runtime, profile)
        except Exception:
            failed = True
        if failed:
            raise ExecutionInvocationConflict()
        return bound

    def bind_ordinary_handoff(self, *, command_context, start, attempt, dispatch_id, handoff_id,
                              for_execution=False, recording_only=False):
        from .postgres.configuration_evidence import _joined_read
        try:
            with self._unit_of_work_factory() as uow, _capture_invocation_limit(), _joined_read(uow.stores.connection):
                stores = uow.stores
                started = ExistingAttempt(attempt)
                marker, runtime, profile = self._runtime_material(stores, command_context, start, started,
                    handoff_id=handoff_id, handoff_kind=Kind.ORDINARY_VERIFICATION_ACQUISITION)
                _require(type(recording_only) is bool and (not recording_only or for_execution is True)
                    and marker.invocation_id == dispatch_id
                    and (self._returned(marker) if recording_only else marker.disposition is Disposition.PLANNED))
                # Share the order with both the predecessor's normal admission and the approval transaction.
                for reference in (marker.command, command_context.receipt):
                    stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                _require(stores.execution.command_invocation(marker.command, dispatch_id) == marker)
                _require(type(for_execution) is bool)
                port_type = _BoundOrdinaryVerificationHandoff if for_execution else _BoundOrdinaryAcquisitionHandoff
                bound = port_type(self, command_context, start, started, marker, runtime, profile,
                    handoff_id=handoff_id, **({"recording_only": recording_only} if for_execution else {}))
                if recording_only:
                    # This port cannot admit a provider call. All mutable authority is checked in the fold.
                    return bound
                request, _, decision = self._current_runtime_guard(uow, bound, SIGNED_CHECK_SCOPES)
                if not decision.allowed:
                    raise ExecutionInvocationDenied(marker.invocation_id)
                self._verify_ordinary_handoff(stores, bound, marker)
                observed = stores.execution.observe_request_lease_for_update(start.request_id)
                _require(observed.request == request and not observed.expired)
                return bound
        except ExecutionInvocationControlError:
            raise
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ExecutionInvocationConflict() from None

    def _verify_ordinary_handoff(self, stores, bound, marker, *, recorded_event_id=None):
        from .prepared_replacement_handoff import verify_ordinary_handoff_target
        from .prepared_replacement_handoff_approval import load_handoff
        link = load_handoff(stores, marker.invocation_id)
        _require(link is not None and link["handoff_id"] == bound.handoff_id)
        verify_ordinary_handoff_target(stores, link=link, marker=marker, intent=bound.start.intent,
            runtime=bound.runtime, profile=bound.profile, support=self._http_sample_support,
            successor_command=bound.context.receipt if type(bound) is _BoundOrdinaryVerificationHandoff else None,
            recorded_event_id=recorded_event_id)

    def bind_handoff(self, *, command_context, start, attempt, dispatch_id, handoff_id):
        from .postgres.configuration_evidence import _joined_read
        from .prepared_replacement_handoff import verify_handoff_target
        started = ExistingAttempt(attempt)
        try:
            with self._unit_of_work_factory() as uow, _joined_read(uow.stores.connection):
                stores = uow.stores
                marker, runtime, profile = self._runtime_material(stores, command_context, start, started,
                    handoff_id=handoff_id)
                _require(marker.invocation_id == dispatch_id and marker.disposition is Disposition.PLANNED)
                stores.execution.lock_command_idempotency(marker.command.run_id, marker.command.idempotency_key)
                pending = _BoundHandoffInvocations(self, command_context, start, started, marker, runtime, profile,
                    handoff_id=handoff_id, material_requested_at=marker.created_at)
                scopes = ((PolicyScope.EXECUTION_OPERATE, PolicyScope.SECRET_PROVIDER_USE) if profile.required_uses
                    else (PolicyScope.EXECUTION_OPERATE,))
                request, _, decision = self._current_runtime_guard(uow, pending, scopes)
                if not decision.allowed:
                    raise ExecutionInvocationDenied(marker.invocation_id)
                verify_handoff_target(stores, marker.workspace_id, marker.command.run_id)
                observed = stores.execution.observe_request_lease_for_update(start.request_id)
                _require(observed.request == request and not observed.expired)
                from .secret_providers import secret_version_resolution_grant_for
                effect = runtime_effect_request_for_intent(start.intent,
                    effect_id=marker.original_event_id, secret_resolution_grants=())
                grants = []
                material = self._successor_material(stores, pending)
                for selection in profile.required_uses:
                    command = secret_authorization_command(effect, selection, actor_subject=command_context.original.actor_id,
                        requested_at=observed.observed_at, actor_scopes=decision.effective_scopes, session_id=request.identity.session_id)
                    authorized, provider = authorize_secret_version_use_in_unit_of_work(uow, command)
                    self._require_successor_grant(material, authorized)
                    grants.append(secret_version_resolution_grant_for(authorized, provider=provider))
                final = stores.execution.observe_request_lease_for_update(start.request_id)
                _require(final.request == request and not final.expired)
                uow.commit()
                return replace(pending, material_requested_at=observed.observed_at, resolution_grants=tuple(grants))
        except ExecutionInvocationControlError:
            raise
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ExecutionInvocationConflict() from None

    def require_handoff_fold(self, uow, bound, command, attempt):
        from control_plane_kit_core.operations.execution import EffectResultKind
        stores = uow.stores
        from .effect_outcome_evidence import ExecutionEffectOutcome
        _require(type(bound) in (_BoundHandoffInvocations, *_SIGNED_RECOVERY_PORTS) and bound.service is self
            and type(command.outcome) is ExecutionEffectOutcome and command.fence == bound.start.fence
            and command.authority == bound.start.authority and command.request_id == bound.start.request_id
            and attempt == bound.started.attempt and attempt.state.status is EffectAttemptStatus.STARTED
            and attempt.state.recovery_decision is None and command.transition.identity == attempt.state.identity)
        if type(bound) in _SIGNED_RECOVERY_PORTS:
            request, _, decision = self._current_runtime_guard(uow, bound, SIGNED_CHECK_SCOPES)
            if not decision.allowed:
                raise ExecutionInvocationDenied(bound.marker.invocation_id)
            marker = self._ordinary_result(stores, bound, command.outcome.result)
            if type(bound) is _BoundOrdinaryVerificationHandoff:
                self._verify_ordinary_handoff(stores, bound, marker)
            if type(bound) is _BoundHealthReobservation:
                self._require_recording_signers(uow, bound, decision.effective_scopes,
                    checks=tuple(bound.profile.check(observation.identity.check_id)
                                 for observation in command.outcome.result.observations))
            elif bound.recording_only:
                self._require_recording_signers(uow, bound, decision.effective_scopes)
            observation = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            _require(observation.request == request and not observation.expired)
            return marker
        marker, _, _, _ = self._runtime_history(stores, bound, Kind.PREPARED_RUNTIME_DISPATCH, None)
        _require(marker.disposition is Disposition.ADMITTED and marker.outcome is not None
            and marker.outcome is not Outcome.PENDING)
        if marker.outcome is Outcome.UNKNOWN:
            _require(command.outcome.result.kind is EffectResultKind.UNCERTAIN)
        if marker.outcome is Outcome.FAILED:
            _require(command.outcome.result.kind in (EffectResultKind.FAILED, EffectResultKind.UNCERTAIN))
        return marker

    def _require_recording_signers(self, uow, bound, scopes, *, checks=None):
        from .http_sample_secret_uses import require_retained_http_sample_pair
        context, _ = self._http_sample_context(uow.stores, bound)
        for check in (bound.profile.checks if checks is None else checks):
            require_retained_http_sample_pair(uow, context=dict(context, check_id=check.check_id), actor_scopes=scopes)

    def require_recorded_handoff_outcome(self, uow, bound):
        """Verify a committed fold before acknowledging the same incomplete worker command."""
        from control_plane_kit_operations.effect_outcome_evidence import ExecutionEffectOutcome
        _require(type(bound) is _BoundOrdinaryVerificationHandoff and bound.recording_only)
        stores = uow.stores
        request, _, decision = self._current_runtime_guard(uow, bound, SIGNED_CHECK_SCOPES, recorded_outcome=True)
        if not decision.allowed:
            raise ExecutionInvocationDenied(bound.marker.invocation_id)
        attempt = bound.started.attempt
        event = attempt.latest_transition_event
        stored = stores.effect_outcomes.get(attempt.state.identity, event.event_id)
        _require(attempt.state.status is EffectAttemptStatus.SUCCEEDED and attempt.state.recovery_decision is None
            and stored.workspace_id == bound.marker.workspace_id and stored.attempt == attempt
            and type(stored.outcome) is ExecutionEffectOutcome
            and stored.outcome.request_fingerprint == bound.marker.request_fingerprint
            and stored.outcome.result == self.recorded_ordinary_result(stores, bound.marker, bound.start.intent))
        marker = self._ordinary_result(stores, bound, stored.outcome.result)
        self._verify_ordinary_handoff(stores, bound, marker, recorded_event_id=event.event_id)
        self._require_recording_signers(uow, bound, decision.effective_scopes)
        lease = stores.execution.observe_request_lease_for_update(request.identity.request_id)
        _require(lease.request == request and not lease.expired)
        return request

    def _successor_material(self, stores, bound):
        from .prepared_replacement_handoff import verify_handoff_material_bindings
        from .prepared_replacement_handoff_approval import load_handoff
        link = load_handoff(stores, bound.marker.invocation_id)
        return frozenset(verify_handoff_material_bindings(stores, bound.marker, bound.profile, link, lock=True))

    @staticmethod
    def _require_successor_grant(material, grant):
        _require(type(grant) is AuthorizedSecretVersionUse
            and (grant.selection, grant.reference_registration_id, grant.provider_registration_id) in material)

    def _require_successor_resolutions(self, uow, bound, original, request, scopes):
        """Each material has a returned invocation owned by B at the pinned version."""
        material = self._successor_material(uow.stores, bound)
        effect = runtime_effect_request_for_intent(bound.start.intent,
            effect_id=bound.marker.original_event_id, secret_resolution_grants=())
        for use in bound.profile.required_uses:
            command = secret_authorization_command(effect, use, actor_subject=original.actor_id,
                requested_at=bound.material_requested_at, actor_scopes=scopes, session_id=request.identity.session_id)
            grant = uow.stores.secret_use_authorizations.for_correlation(bound.marker.workspace_id, command.correlation_id)
            self._require_successor_grant(material, grant)
            validate_authorized_secret_use(grant)
            _require(grant.actor_subject == original.actor_id and grant.selection == use
                and grant.session_id == request.identity.session_id and grant.effect_id == effect.effect_id
                and grant.request_fingerprint == command.request_fingerprint
                and grant.selection_fingerprint == command.selection_fingerprint)
            invocation = uow.stores.execution.command_invocation_for_slot(bound.context.receipt,
                activity_id=bound.marker.activity_id, kind=Kind.SECRET_RESOLUTION, authorization_id=grant.authorization_id)
            _require(invocation is not None and invocation.outcome is Outcome.RETURNED
                and invocation.original_event_id == bound.marker.original_event_id
                and invocation.target_fingerprint == secret_invocation_target_fingerprint(grant))

    def _require_configuration_resolutions(self, uow, bound, original, request, scopes):
        """Verify every prepared lookup against its current grant before incumbent removal."""
        effect = runtime_effect_request_for_intent(bound.start.intent,
            effect_id=bound.marker.original_event_id, secret_resolution_grants=())
        for use in bound.profile.required_uses:
            command = secret_authorization_command(effect, use, actor_subject=original.actor_id,
                requested_at=bound.started.attempt.original_start_event.occurred_at,
                actor_scopes=scopes, session_id=request.identity.session_id)
            grant = uow.stores.secret_use_authorizations.for_correlation(effect.source.workspace_id, command.correlation_id)
            _require(grant is not None)
            validate_authorized_secret_use(grant)
            authorize = (authorize_secret_version_use_in_unit_of_work if type(grant) is AuthorizedSecretVersionUse
                else authorize_secret_use_in_unit_of_work)
            retained, _ = authorize(uow, command)
            _require(retained == grant)
            invocation = uow.stores.execution.command_invocation_for_slot(bound.context.receipt,
                activity_id=bound.marker.activity_id, kind=Kind.SECRET_RESOLUTION, authorization_id=grant.authorization_id)
            _require(invocation is not None and invocation.disposition is Disposition.ADMITTED
                and invocation.outcome is Outcome.RETURNED and invocation.attempt == bound.marker.attempt
                and invocation.original_event_id == bound.marker.original_event_id
                and invocation.request_fingerprint == bound.marker.request_fingerprint
                and invocation.target_fingerprint == secret_invocation_target_fingerprint(grant))

    def _runtime_history(self, stores, bound, kind, authorization_id):
        _require(type(bound) in (_BoundRuntimeInvocations, _BoundHandoffInvocations) and bound.service is self)
        marker, runtime, profile = self._runtime_material(stores, bound.context, bound.start, bound.started,
            handoff_id=bound.handoff_id if type(bound) is _BoundHandoffInvocations else None)
        _require(marker.invocation_id == bound.marker.invocation_id and profile == bound.profile
            and replace(runtime, status=bound.runtime.status) == bound.runtime)
        authorized = None
        if kind is Kind.SECRET_RESOLUTION:
            authorized = stores.secret_use_authorizations.get(marker.workspace_id, authorization_id)
            validate_authorized_secret_use(authorized)
            use = (authorized.selection if type(authorized) is AuthorizedSecretVersionUse
                else OperationalSecretUse(authorized.reference, authorized.intent))
            request = stores.execution.get_request(bound.start.request_id)
            _require(use in profile.required_uses and authorized.session_id == request.identity.session_id)
            runtime_request = runtime_effect_request_for_intent(bound.start.intent,
                effect_id=marker.original_event_id, secret_resolution_grants=())
            expected = secret_authorization_command(runtime_request, use,
                actor_subject=bound.context.original.actor_id, requested_at=authorized.requested_at,
                actor_scopes=bound.context.original.granted_scopes, session_id=request.identity.session_id)
            role_fields = (("selection", "request_fingerprint", "selection_fingerprint")
                if type(authorized) is AuthorizedSecretVersionUse else ("reference", "intent", "probe_id"))
            for name in ("workspace_id", "actor_subject", "operation_id", "session_id", "run_id",
                    "activity_id", "effect_id", "correlation_id", *role_fields):
                _require(getattr(authorized, name) == getattr(expected, name))
            current = stores.execution.command_invocation_for_slot(bound.context.receipt,
                activity_id=marker.activity_id, kind=kind, authorization_id=authorization_id)
            target = secret_invocation_target_fingerprint(authorized)
        else:
            _require(kind is Kind.PREPARED_RUNTIME_DISPATCH and authorization_id is None)
            current, target = marker, marker.target_fingerprint
        if current is not None:
            _require(current.target_fingerprint == target and current.attempt == marker.attempt
                and current.original_event_id == marker.original_event_id
                and current.request_fingerprint == marker.request_fingerprint)
        return marker, current, target, authorized

    def inspect_runtime_dispatch(self, bound: BoundExecutionInvocations) -> ExecutionInvocationRecord:
        marker, failed = None, False
        try:
            _require(type(bound) in (_BoundRuntimeInvocations, _BoundHandoffInvocations) and bound.service is self)
            with self._unit_of_work_factory() as uow, _invocation_read(uow, bound):
                reference = bound.context.receipt
                uow.stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, _, _, _ = self._runtime_history(uow.stores, bound, Kind.PREPARED_RUNTIME_DISPATCH, None)
        except Exception:
            failed = True
        if failed:
            raise ExecutionInvocationConflict()
        return marker

    def _current_runtime_guard(
        self, uow, bound, required_scopes, *, recorded_outcome=False, recheck_verifier_authority=False
    ):
        """The original command/run prefix precedes current authority and role locks."""
        stores, reference, marker = uow.stores, bound.context.receipt, bound.marker
        guard = stores.graphs.lock_receiver_lifecycle(marker.workspace_id)
        request = stores.execution.get_request_for_update(bound.start.request_id)
        prefix = _lock_effect_run_prefix(uow, request, reference.run_id, latest_required=True)
        stores.execution.command_receipt_for_idempotency(reference.run_id,
            reference.idempotency_key, for_update=True)
        attempt = stores.effect_attempts.get_for_update(bound.started.attempt.state.identity)
        _require(attempt == bound.started.attempt and prefix.latest_run == prefix.requested_run
            and (prefix.requested_run.status is ActivityRunStatus.RUNNING
                or (recorded_outcome and prefix.requested_run.status is ActivityRunStatus.SUCCEEDED)))
        _require_request_run(bound.start, request, prefix.requested_run)
        _require_current_authority(bound.start, request)
        session = stores.activity_history.get_session_for_update(request.identity.session_id)
        _require(session.status is OperationSessionStatus.OPEN)
        original = self._binding(stores, bound, fresh=True)
        decision = self._permission_policy.evaluate_in_unit_of_work(uow, original, required_scopes=required_scopes)
        _require_fresh_effect_receiver_permission(
            stores, request, guard, bound.start.intent, compensation=False,
            recheck_verifier_authority=recheck_verifier_authority,
        )
        if decision.allowed:
            runtime = stores.runtime_authorities.get_registration_for_update(marker.workspace_id,
                bound.start.intent.authority_ref, marker.runtime_registration_id)
            _require(runtime.status.value == "active"
                and replace(runtime, status=bound.runtime.status) == bound.runtime)
        if decision.allowed and type(bound) is _BoundHealthReobservation:
            from .health_reobservation import load_health_reobservation, validate_health_reobservation
            receipt = load_health_reobservation(stores, bound.start.authorization_id)
            _require(receipt is not None and receipt["workspace_id"] == marker.workspace_id
                and receipt["run_id"] == reference.run_id and receipt["activity_id"] == marker.activity_id
                and receipt["attempt"] + 1 == marker.attempt and receipt["next_generation"] == bound.start.fence.generation
                and receipt["next_worker_identity"] == original.principal.identity.descriptor())
            validate_health_reobservation(stores, receipt, lock=True, admitted=True)
        return request, original, decision

    @staticmethod
    def _lock_ordinary_command(stores, bound):
        if type(bound) is _BoundOrdinaryVerificationHandoff:
            original = bound.marker.command
            stores.execution.lock_command_idempotency(original.run_id, original.idempotency_key)
        reference = bound.context.receipt
        stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)

    def _http_sample_context(self, stores, bound, check=None):
        _require(type(bound) in _ORDINARY_PORTS and bound.service is self
            and bound.profile.http_sample)
        if check is not None:
            _require(bound.profile.check(check.check_id) == check and check.http_sample)
        plan = stores.activity_history.get_plan(bound.start.intent.source.plan_id)
        route = load_http_sample_route(stores, workspace_id=bound.marker.workspace_id,
            plan=plan, node_id=bound.start.intent.operation.target.node_id, support=self._http_sample_support)
        request = stores.execution.get_request(bound.start.request_id)
        context = dict(compatibility=route.compatibility, plan=plan,
            check_id=None if check is None else check.check_id,
            attempt=bound.started.attempt.state.identity, operation_id=request.identity.request_id,
            session_id=request.identity.session_id, actor_subject=bound.context.original.actor_id,
            effect_id=bound.marker.original_event_id, request_fingerprint=bound.marker.request_fingerprint)
        return context, route

    def _require_ordinary_support(self, bound):
        if bound.profile.managed_verification:
            require_managed_verification_execution_support(self._managed_verification_support,
                self._managed_verification_registration)
        else:
            require_http_sample_execution_support(self._http_sample_support, self._http_sample_registration)

    def _postgres_readiness_context(self, stores, bound, check):
        _require(type(bound) in _ORDINARY_PORTS and bound.service is self
            and bound.profile.managed_verification and bound.profile.check(check.check_id) == check
            and check.postgres_readiness)
        support = self._managed_verification_support
        self._require_ordinary_support(bound)
        plan = stores.activity_history.get_plan(bound.start.intent.source.plan_id)
        material, = bound.start.intent.products
        observer = support.observer_for(material.reference)
        binding = load_original_postgres_readiness(stores, identity=bound.started.attempt.state.identity,
            observer=observer, check_id=check.check_id)
        current = stores.realized_graphs.get(plan.base_realized_projection_id)
        desired = stores.realized_graphs.get(plan.desired_realized_projection_id)
        graph = DEFAULT_GRAPH_CODEC.decode(desired.graph_descriptor)
        node = graph.node(material.node_id)
        gateway = graph.node(graph.runtimes[node.runtime_id].management.gateway_node_id)
        products = tuple(stores.registered_products.get(bound.marker.workspace_id, reference)
            for reference in dict.fromkeys(product_reference_in_node(value) for value in (node, gateway)))
        route = select_postgres_readiness_route(workspace_id=bound.marker.workspace_id, plan=plan,
            current=current, desired=desired, products=products, node_id=node.node_id, support=support)
        request = stores.execution.get_request(bound.start.request_id)
        original = stores.effect_attempt_intents.get(bound.started.attempt.state.identity)
        return dict(binding=binding, route=route, original=original, execution_request=request,
            actor_subject=bound.context.original.actor_id, session_id=request.identity.session_id,
            requested_at=original.original_start_event.occurred_at), route

    def _acquire_postgres_readiness_route(self, bound):
        """Only the already-admitted original acquisition selects this route."""
        try:
            self._require_ordinary_support(bound)
            with self._unit_of_work_factory() as uow:
                reference = bound.context.receipt
                uow.stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, _, _, _, _ = self._ordinary_history(uow.stores, bound)
                _require(marker.disposition is Disposition.ADMITTED and marker.outcome is Outcome.PENDING)
                checks = tuple(check for check in bound.profile.checks if check.postgres_readiness)
                _require(len(checks) == 1)
                _, route = self._postgres_readiness_context(uow.stores, bound, checks[0])
            return route
        except Exception:
            raise ExecutionInvocationConflict() from None

    def _prepare_postgres_readiness(self, bound, check):
        """Commit exact roles only at a fresh, reached, currently allowed check."""
        prepared, control = None, None
        try:
            self._require_ordinary_support(bound)
            with self._unit_of_work_factory() as uow:
                stores, reference = uow.stores, bound.context.receipt
                stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, checks, resolutions, authorizations, _ = self._ordinary_history(stores, bound)
                _require(bound.profile.check(check.check_id) == check and check.postgres_readiness
                    and self._returned(marker) and check.target_fingerprint not in checks
                    and not any(value is not None and value.authorization_id in resolutions
                        for role, value in authorizations if role[0] == check))
                for previous in bound.profile.checks:
                    if previous == check:
                        break
                    _require(self._returned(checks.get(previous.target_fingerprint)))
                request, _, decision = self._current_runtime_guard(uow, bound, SIGNED_CHECK_SCOPES)
                if not decision.allowed:
                    raise ExecutionInvocationDenied()
                context, _ = self._postgres_readiness_context(stores, bound, check)
                prepared = prepare_postgres_readiness_uses_in_unit_of_work(uow, context=context,
                    actor_scopes=decision.effective_scopes)
                observation = stores.execution.observe_request_lease_for_update(request.identity.request_id)
                _require(observation.request == request and not observation.expired)
                _require_postgres_window(context["binding"], observation.observed_at)
                uow.commit()
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        _require(prepared is not None)
        return prepared

    def _acquire_http_sample_route(self, bound):
        """Only the admitted acquisition reads this pinned route; it grants no signing use."""
        try:
            self._require_ordinary_support(bound)
            with self._unit_of_work_factory() as uow:
                self._lock_ordinary_command(uow.stores, bound)
                marker, _, _, _, _ = self._ordinary_history(uow.stores, bound)
                _require(marker.disposition is Disposition.ADMITTED and marker.outcome is Outcome.PENDING)
                _, route = self._http_sample_context(uow.stores, bound)
            return route
        except Exception:
            raise ExecutionInvocationConflict() from None

    def _prepare_http_sample(self, bound, check):
        """Create or reload both roles only at a fresh, reached original check."""
        prepared, control = None, None
        try:
            _require(type(bound) is not _BoundOrdinaryVerificationHandoff or not bound.recording_only)
            self._require_ordinary_support(bound)
            with self._unit_of_work_factory() as uow, _invocation_read(uow, bound):
                stores = uow.stores
                self._lock_ordinary_command(stores, bound)
                marker, checks, resolutions, authorizations, _ = self._ordinary_history(stores, bound)
                _require(bound.profile.check(check.check_id) == check and check.http_sample
                    and self._returned(marker) and check.target_fingerprint not in checks
                    and not any(value is not None and value.authorization_id in resolutions
                        for role, value in authorizations if role[0] == check))
                for previous in bound.profile.checks:
                    if previous == check:
                        break
                    _require(self._returned(checks.get(previous.target_fingerprint)))
                request, _, decision = self._current_runtime_guard(uow, bound, SIGNED_CHECK_SCOPES)
                if not decision.allowed:
                    raise ExecutionInvocationDenied()
                requested_at = marker.created_at
                if type(bound) is _BoundOrdinaryVerificationHandoff:
                    self._verify_ordinary_handoff(stores, bound, marker)
                    before = stores.execution.observe_request_lease_for_update(request.identity.request_id)
                    _require(before.request == request and not before.expired)
                    requested_at = before.observed_at
                context, route = self._http_sample_context(stores, bound, check)
                pair = prepare_http_sample_uses_in_unit_of_work(uow, context=context,
                    actor_scopes=decision.effective_scopes, requested_at=requested_at)
                observation = stores.execution.observe_request_lease_for_update(request.identity.request_id)
                _require(observation.request == request and not observation.expired)
                uow.commit()
                prepared = PreparedHttpSampleCheck(pair, route.ingress, route.transit_provider_socket_name)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        _require(prepared is not None)
        return prepared

    def _admit_runtime(self, bound, kind, authorization_id, *, check=None):
        admitted, control = None, None
        try:
            ordinary = type(bound) in _ORDINARY_PORTS
            _require(type(bound) is not _BoundOrdinaryVerificationHandoff or not bound.recording_only)
            acquisition_handoff = type(bound) is _BoundOrdinaryAcquisitionHandoff
            _require(type(kind) is str and (ordinary or acquisition_handoff
                or type(bound) in (_BoundRuntimeInvocations, _BoundHandoffInvocations)) and bound.service is self)
            kind = Kind(kind)
            _require(kind in ((Kind.SECRET_RESOLUTION, Kind.ORDINARY_VERIFICATION_ACQUISITION,
                Kind.ORDINARY_VERIFICATION_CHECK) if ordinary or acquisition_handoff else (Kind.SECRET_RESOLUTION, Kind.PREPARED_RUNTIME_DISPATCH)))
            if acquisition_handoff:
                _require(kind is Kind.ORDINARY_VERIFICATION_ACQUISITION and authorization_id is None and check is None)
            _require(ordinary or check is None)
            with self._unit_of_work_factory() as uow, _capture_invocation_limit(), _invocation_read(uow, bound):
                stores, reference = uow.stores, bound.context.receipt
                original = bound.marker.command
                stores.execution.lock_command_idempotency(original.run_id, original.idempotency_key)
                if reference != original:
                    stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                if acquisition_handoff:
                    marker, runtime, profile = self._runtime_material(stores, bound.context, bound.start, bound.started,
                        handoff_id=bound.handoff_id, handoff_kind=Kind.ORDINARY_VERIFICATION_ACQUISITION)
                    _require(marker.invocation_id == bound.marker.invocation_id and profile == bound.profile
                        and replace(runtime, status=bound.runtime.status) == bound.runtime)
                    current, target, authorized = marker, marker.target_fingerprint, None
                elif ordinary:
                    marker, current, target, authorized = self._ordinary_admission_history(
                        stores, bound, kind, authorization_id, check)
                else:
                    marker, current, target, authorized = self._runtime_history(stores, bound, kind, authorization_id)
                if current is not None and current.disposition is not Disposition.PLANNED:
                    control = (ExecutionInvocationDenied(current.invocation_id)
                        if current.disposition is Disposition.DENIED else ExecutionInvocationExisting(current.invocation_id))
                elif not ordinary and marker.disposition is not Disposition.PLANNED:
                    control = (ExecutionInvocationDenied(marker.invocation_id)
                        if marker.disposition is Disposition.DENIED else ExecutionInvocationExisting(marker.invocation_id))
                else:
                    scopes = (PolicyScope.EXECUTION_OPERATE,)
                    if kind is Kind.SECRET_RESOLUTION:
                        scopes += (PolicyScope.SECRET_PROVIDER_USE,)
                    if acquisition_handoff or (ordinary and (bound.profile.http_sample or bound.profile.managed_verification)):
                        self._require_ordinary_support(bound)
                        scopes = SIGNED_CHECK_SCOPES
                    configuration_dispatch = (type(bound) is _BoundRuntimeInvocations
                        and kind is Kind.PREPARED_RUNTIME_DISPATCH and bound.start.intent.configuration_predecessor is not None)
                    if configuration_dispatch or type(bound) is _BoundHandoffInvocations:
                        # Final dispatch checks the current authority for every material it depends on.
                        if bound.profile.required_uses:
                            scopes = (PolicyScope.EXECUTION_OPERATE, PolicyScope.SECRET_PROVIDER_USE)
                    request, original, decision = self._current_runtime_guard(
                        uow, bound, scopes, recheck_verifier_authority=configuration_dispatch,
                    )
                    if type(bound) is _BoundHandoffInvocations:
                        from .prepared_replacement_handoff import verify_handoff_target
                        verify_handoff_target(stores, marker.workspace_id, marker.command.run_id)
                    if acquisition_handoff or type(bound) is _BoundOrdinaryVerificationHandoff:
                        if not decision.allowed:
                            raise ExecutionInvocationDenied(marker.invocation_id)
                        self._verify_ordinary_handoff(stores, bound, marker)
                    if decision.allowed:
                        if configuration_dispatch:
                            self._require_configuration_resolutions(uow, bound, original, request, decision.effective_scopes)
                        if type(bound) is _BoundHandoffInvocations and kind is Kind.PREPARED_RUNTIME_DISPATCH:
                            self._require_successor_resolutions(uow, bound, original, request, decision.effective_scopes)
                        if ordinary and check is not None and check.postgres_readiness:
                            context, _ = self._postgres_readiness_context(stores, bound, check)
                            prepared = prepare_postgres_readiness_uses_in_unit_of_work(uow, context=context,
                                actor_scopes=decision.effective_scopes, allow_create=False)
                            if authorized is not None:
                                _require(authorization_id in (prepared.password_grant.authorization_id,
                                    prepared.transit.resolution_grant.authorization_id, prepared.workload.resolution_grant.authorization_id))
                        elif ordinary and check is not None and check.http_sample:
                            context, _ = self._http_sample_context(stores, bound, check)
                            pair, _ = read_http_sample_uses(stores, context=context)
                            _require(pair is not None)
                            identities = ((authorization_id,) if kind is Kind.SECRET_RESOLUTION else
                                (pair.transit_grant.authorization_id, pair.workload_grant.authorization_id))
                            for identity in identities:
                                retained = reauthorize_http_sample_use_in_unit_of_work(uow, context=context,
                                    actor_scopes=decision.effective_scopes, authorization_id=identity)
                                _require(retained.authorization_id == identity)
                        elif authorized is not None:
                            runtime_request = runtime_effect_request_for_intent(bound.start.intent,
                                effect_id=marker.original_event_id, secret_resolution_grants=())
                            versioned = type(authorized) is AuthorizedSecretVersionUse
                            use = (authorized.selection if versioned
                                else OperationalSecretUse(authorized.reference, authorized.intent))
                            command = secret_authorization_command(runtime_request, use,
                                actor_subject=original.actor_id, requested_at=authorized.requested_at,
                                actor_scopes=decision.effective_scopes, session_id=request.identity.session_id,
                                probe_id=authorized.probe_id if ordinary else None)
                            authorize = (authorize_secret_version_use_in_unit_of_work if versioned
                                else authorize_secret_use_in_unit_of_work)
                            retained, _ = authorize(uow, command)
                            _require(retained == authorized)
                            if type(bound) is _BoundHandoffInvocations:
                                self._require_successor_grant(self._successor_material(stores, bound), retained)
                    observation = stores.execution.observe_request_lease_for_update(request.identity.request_id)
                    _require(observation.request == request and not observation.expired)
                    if decision.allowed and ordinary and check is not None and check.postgres_readiness:
                        _require_postgres_window(context["binding"], observation.observed_at)
                    evidence = ExecutionInvocationDecision(decision.permission_revision, denial_code=decision.denial_code)
                    if kind in (Kind.PREPARED_RUNTIME_DISPATCH, Kind.ORDINARY_VERIFICATION_ACQUISITION):
                        record = marker.decided(evidence, observation.observed_at)
                        _require(stores.execution.replace_command_invocation(marker, record))
                    else:
                        record = ExecutionInvocationRecord(reference, marker.workspace_id, marker.activity_id,
                            kind, target, observation.observed_at, attempt=marker.attempt,
                            original_event_id=marker.original_event_id, request_fingerprint=marker.request_fingerprint,
                            authorization_id=authorization_id, disposition=Disposition.ADMITTED if decision.allowed else Disposition.DENIED,
                            decision_at=observation.observed_at, decision=evidence,
                            outcome=Outcome.PENDING if decision.allowed else None)
                        _require(stores.execution.add_command_invocation(record) == record)
                    uow.commit()
                    if decision.allowed:
                        admitted = record
                    else:
                        control = ExecutionInvocationDenied(record.invocation_id)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        _require(admitted is not None)
        return _Permit(bound.owner, admitted, check)


    def authorize_ordinary_verification(self, bound, request, authorizer):
        """Authorize declared metadata eagerly; secret bytes remain per reached check."""
        _require(type(bound) in _ORDINARY_PORTS and bound.service is self)
        expected = runtime_effect_request_for_intent(bound.start.intent,
            effect_id=bound.marker.original_event_id, secret_resolution_grants=())
        _require(request == expected)
        with self._unit_of_work_factory() as uow:
            operation = uow.stores.execution.get_request(bound.start.request_id)
        connection_grants, check_grants = [], []
        for role in bound.profile.secret_roles:
            _require(authorizer is not None)
            command = ordinary_verification_authorization_command(request, role,
                actor_subject=bound.context.original.actor_id, session_id=operation.identity.session_id,
                requested_at=bound.marker.created_at, actor_scopes=bound.context.original.granted_scopes)
            grant = authorize_runtime_secret_command(authorizer, command)
            if role[0] is None:
                connection_grants.append(grant)
            else:
                check_grants.append((role[0].check_id, grant))
        return (replace(request, secret_resolution_grants=tuple(connection_grants)),
            replace(bound, check_grants=tuple(check_grants)))

    def _ordinary_history(self, stores, bound):
        """Validate the complete closed family, including an unfinished frontier."""
        _require(type(bound) in _ORDINARY_PORTS and bound.service is self)
        marker, runtime, profile = self._runtime_material(stores, bound.context, bound.start, bound.started,
            handoff_id=bound.handoff_id if type(bound) is _BoundOrdinaryVerificationHandoff else None,
            handoff_kind=Kind.ORDINARY_VERIFICATION_ACQUISITION)
        _require(marker.invocation_id == bound.marker.invocation_id and profile == bound.profile
            and replace(runtime, status=bound.runtime.status) == bound.runtime)
        request = stores.execution.get_request(bound.start.request_id)
        runtime_request = runtime_effect_request_for_intent(bound.start.intent,
            effect_id=marker.original_event_id, secret_resolution_grants=())
        authorizations = []
        for role in profile.secret_roles:
            command = ordinary_verification_authorization_command(runtime_request, role,
                actor_subject=bound.context.original.actor_id, session_id=request.identity.session_id,
                requested_at=marker.created_at, actor_scopes=bound.context.original.granted_scopes)
            authorized = stores.secret_use_authorizations.for_correlation(marker.workspace_id, command.correlation_id)
            if authorized is not None:
                require_ordinary_verification_authorization(authorized, command)
            authorizations.append((role, authorized))
        if profile.http_sample:
            context, _ = self._http_sample_context(stores, bound)
            receipt = (stores.execution.command_receipt_for_idempotency(marker.command.run_id,
                bound.context.receipt.idempotency_key) if type(bound) is _BoundOrdinaryVerificationHandoff else None)
            for check in profile.checks:
                _, uses = read_http_sample_uses(stores, context=dict(context, check_id=check.check_id))
                if type(bound) is _BoundOrdinaryVerificationHandoff and uses:
                    _require(len(uses) == 2 and uses[0].requested_at == uses[1].requested_at
                        and all(use.actor_subject == receipt.worker_id for use in uses)
                        and _canonical_timestamp_instant(uses[0].requested_at, "successor grant time")
                        >= _canonical_timestamp_instant(receipt.admitted_at, "successor admission"))
                for use in uses:
                    authorizations.append(((check, OperationalSecretUse(use.reference, use.intent)), use))
        if profile.managed_verification:
            for check in profile.checks:
                if not check.postgres_readiness:
                    continue
                context, _ = self._postgres_readiness_context(stores, bound, check)
                _, uses = read_postgres_readiness_uses(stores, context=context)
                for use in uses:
                    secret = (use.selection if type(use) is AuthorizedSecretVersionUse
                        else OperationalSecretUse(use.reference, use.intent))
                    authorizations.append(((check, secret), use))
        records = stores.execution.ordinary_verification_invocations(marker, profile)
        _require(sum(row.invocation_id == marker.invocation_id for row in records) == 1)
        checks, resolutions = {}, {}
        for row in records:
            _require(row.attempt == marker.attempt and row.original_event_id == marker.original_event_id
                and row.request_fingerprint == marker.request_fingerprint)
            if row.kind is Kind.ORDINARY_VERIFICATION_ACQUISITION:
                _require(row == marker)
            elif row.kind is Kind.ORDINARY_VERIFICATION_CHECK:
                _require(row.target_fingerprint in tuple(check.target_fingerprint for check in profile.checks)
                    and row.target_fingerprint not in checks)
                checks[row.target_fingerprint] = row
            else:
                matches = tuple(authorized for _, authorized in authorizations
                    if authorized is not None and authorized.authorization_id == row.authorization_id)
                _require(len(matches) == 1 and row.target_fingerprint == secret_invocation_target_fingerprint(matches[0])
                    and row.authorization_id not in resolutions)
                resolutions[row.authorization_id] = row

        def resolution(role):
            authorized = next(value for candidate, value in authorizations if candidate == role)
            return None if authorized is None else resolutions.get(authorized.authorization_id)

        tls = tuple(resolution(role) for role in profile.secret_roles if role[0] is None)
        if marker.disposition is not Disposition.PLANNED:
            _require(all(self._returned(row) for row in tls))
        prefix_returned = True
        for check in profile.checks:
            row = checks.get(check.target_fingerprint)
            credentials = tuple(resolution(role) for role, _ in authorizations if role[0] == check)
            if (row is not None or any(value is not None for value in credentials)
                    or ((check.http_sample or check.postgres_readiness) and any(value is not None
                        for role, value in authorizations if role[0] == check))):
                _require(prefix_returned and self._returned(marker))
            credential_prefix = True
            for credential in credentials:
                if credential is not None:
                    _require(credential_prefix)
                credential_prefix = credential_prefix and self._returned(credential)
            if row is not None:
                _require(all(self._returned(credential) for credential in credentials))
                if check.http_sample:
                    _require(len(credentials) == 2)
                if check.postgres_readiness:
                    _require(len(credentials) == 3)
            prefix_returned = prefix_returned and self._returned(row)
        return marker, checks, resolutions, tuple(authorizations), records

    @staticmethod
    def _returned(record):
        return (record is not None and record.disposition is Disposition.ADMITTED
            and record.outcome is Outcome.RETURNED)

    def _ordinary_admission_history(self, stores, bound, kind, authorization_id, check):
        marker, checks, resolutions, authorizations, _ = self._ordinary_history(stores, bound)
        authorized = None
        if check is not None:
            _require(bound.profile.check(check.check_id) == check
                and kind in (Kind.SECRET_RESOLUTION, Kind.ORDINARY_VERIFICATION_CHECK))
        else:
            _require(kind in (Kind.SECRET_RESOLUTION, Kind.ORDINARY_VERIFICATION_ACQUISITION))
        if kind is Kind.SECRET_RESOLUTION:
            matches = tuple(value for role, value in authorizations if role[0] == check
                and value is not None and value.authorization_id == authorization_id)
            _require(len(matches) == 1)
            authorized, = matches
            current, target = resolutions.get(authorization_id), secret_invocation_target_fingerprint(authorized)
        elif kind is Kind.ORDINARY_VERIFICATION_CHECK:
            _require(authorization_id is None and check is not None)
            current, target = checks.get(check.target_fingerprint), check.target_fingerprint
        else:
            _require(authorization_id is None and check is None)
            current, target = marker, marker.target_fingerprint
        if current is not None and current.disposition is not Disposition.PLANNED:
            return marker, current, target, authorized
        if check is None:
            _require(marker.disposition is Disposition.PLANNED)
            if kind is Kind.ORDINARY_VERIFICATION_ACQUISITION:
                for role, value in authorizations:
                    if role[0] is None:
                        _require(value is not None and self._returned(resolutions.get(value.authorization_id)))
        else:
            _require(self._returned(marker))
            for previous in bound.profile.checks:
                if previous == check:
                    break
                _require(self._returned(checks.get(previous.target_fingerprint)))
            if kind is Kind.SECRET_RESOLUTION:
                _require(check.target_fingerprint not in checks)
                if check.http_sample or check.postgres_readiness:
                    for role, value in authorizations:
                        if role[0] == check:
                            if value.authorization_id == authorization_id:
                                break
                            _require(self._returned(resolutions.get(value.authorization_id)))
            elif check.credential_use is not None or check.http_sample or check.postgres_readiness:
                values = tuple(value for role, value in authorizations if role[0] == check)
                _require(len(values) == (3 if check.postgres_readiness else 2 if check.http_sample else 1)
                    and all(value is not None and self._returned(resolutions.get(value.authorization_id)) for value in values))
        return marker, current, target, authorized

    def inspect_ordinary_verification(self, bound, result=None):
        """Coverage is necessary for success; only the typed result owns health truth."""
        control, marker = None, None
        try:
            with self._unit_of_work_factory() as uow:
                self._lock_ordinary_command(uow.stores, bound)
                marker = self._ordinary_result(uow.stores, bound, result)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        return marker

    def recorded_ordinary_result(self, stores, marker, intent):
        """Only a complete set of verified successful HTTP samples can settle a replay."""
        from control_plane_kit_core.runtime_effects import RuntimeEffectResult
        from control_plane_kit_core.verification import VerificationOutcome

        authority = stores.runtime_authorities.get_registration(marker.workspace_id,
            intent.authority_ref, marker.runtime_registration_id)
        profile = ordinary_verification_invocation_profile(intent, original_event_id=marker.original_event_id,
            runtime_authority=authority, plan=stores.activity_history.get_plan(intent.source.plan_id))
        if not profile.http_sample or not profile.checks or not all(check.http_sample for check in profile.checks):
            return None
        records = stores.execution.ordinary_verification_invocations(marker, profile)
        if not all(self._returned(row) for row in records):
            return None
        verdicts = {row.target_fingerprint: row.verification_verdict for row in records
            if row.kind is Kind.ORDINARY_VERIFICATION_CHECK}
        ordered = tuple(verdicts.get(check.target_fingerprint) for check in profile.checks)
        if any(verdict is None or verdict.outcome is not VerificationOutcome.PASSED for verdict in ordered):
            return None
        # Preserve the normal successful WaitForHealthy result, including its public evidence.
        return RuntimeEffectResult.succeeded(marker.original_event_id,
            evidence={"action": "verified-healthy", "node_id": intent.operation.target.node_id},
            observations=ordered)

    def _ordinary_result(self, stores, bound, result):
        from control_plane_kit_core.operations.execution import EffectResultKind
        marker, checks, resolutions, authorizations, records = self._ordinary_history(stores, bound)
        _require(not any(row.outcome is Outcome.PENDING for row in records))
        if any(row.outcome is Outcome.UNKNOWN for row in records):
            _require(result is not None and result.kind is EffectResultKind.UNCERTAIN)
        denied = next((row for row in records if row.disposition is Disposition.DENIED), None)
        if denied is not None:
            raise ExecutionInvocationDenied(denied.invocation_id)
        if marker.disposition is Disposition.PLANNED:
            raise ExecutionInvocationPlanned(marker.invocation_id)
        if bound.profile.http_sample and result is not None:
            from control_plane_kit_core.verification import VerificationCompleted
            if type(bound) is _BoundHealthReobservation:
                reached = tuple(checks[check.target_fingerprint] for check in bound.profile.checks
                                if check.target_fingerprint in checks)
                verdicts = tuple(row.verification_verdict for row in reached if self._returned(row))
                _require(all(type(verdict) is VerificationCompleted for verdict in verdicts)
                    and verdicts == result.observations)
            for observation in result.observations:
                if type(observation) is VerificationCompleted:
                    check = bound.profile.check(observation.identity.check_id)
                    row = checks.get(check.target_fingerprint)
                    _require(row is not None and (row.verification_verdict == observation
                        or (type(bound) is not _BoundHealthReobservation and not getattr(bound, "recording_only", False)
                            and row.verification_verdict is None)))
        if result is not None and result.kind is EffectResultKind.SUCCEEDED:
            _require(self._returned(marker)
                and all(self._returned(checks.get(check.target_fingerprint)) for check in bound.profile.checks)
                and all(value is not None and self._returned(resolutions.get(value.authorization_id))
                    for _, value in authorizations))
            if type(bound) in _SIGNED_RECOVERY_PORTS:
                from control_plane_kit_core.verification import (VerificationCapability, VerificationCompleted,
                    VerificationIdentity, VerificationOutcome)
                _require(result.effect_id == marker.original_event_id
                    and len(result.observations) == len(bound.profile.checks)
                    and all(type(observation) is VerificationCompleted
                        and observation.identity == VerificationIdentity(bound.start.intent.operation.target.node_id,
                            bound.start.intent.source.desired_graph_id, check.check_id)
                        and observation.capability is VerificationCapability.HTTP
                        and observation.outcome is VerificationOutcome.PASSED
                        for observation, check in zip(result.observations, bound.profile.checks)))
            sql = tuple(check for check in bound.profile.checks if check.postgres_readiness)
            if sql:
                _require(result.effect_id == marker.original_event_id)
                evidence = result.evidence.get("postgres_readiness_checks")
                _require(type(evidence) in (list, tuple) and len(evidence) == len(sql) <= 16)
                _require(all(type(item) is dict and set(item) == {
                    "profile", "check_id", "result", "observed_at_epoch_ms"} for item in evidence))
                _require(len({item["check_id"] for item in evidence}) == len(sql))
                for check in sql:
                    matches = tuple(item for item in evidence if item["check_id"] == check.check_id)
                    _require(len(matches) == 1 and matches[0]["profile"] == "cpk.original-postgres-readiness.v1")
                    item, = matches
                    context, _ = self._postgres_readiness_context(stores, bound, check)
                    invocation = checks[check.target_fingerprint]
                    require_postgres_readiness_evidence(context["binding"], item,
                        admitted_at=invocation.decision_at, completed_at=invocation.completed_at)
        return marker

    def _reconciliation_material(self, stores, context, command, attempt, intent_record, runtime_authority):
        _require(type(context) is EffectCommandContext and _valid_reconcile_command(command)
            and type(attempt) is EffectAttemptRecord and type(intent_record) is EffectAttemptIntentRecord)
        context.__post_init__()
        attempt.__post_init__()
        intent_record.__post_init__()
        identity = command.identity
        _require(attempt.state.identity == identity and intent_record.identity == identity
            and intent_record.original_start_event == attempt.original_start_event
            and intent_record.request_fingerprint == attempt.state.request_fingerprint
            and context.receipt.run_id == identity.run_id.value)
        _require_historical_lineage(command, attempt)
        request = stores.execution.get_request(command.request_id)
        run = stores.execution.get_run(context.receipt.run_id)
        _require_execution_binding(stores, context, request, run, command.authority, command.fence,
            require_incomplete=False)
        _require(intent_record == stores.effect_attempt_intents.get(identity)
            and intent_record.request_id == command.request_id
            and intent_record.workspace_id == request.identity.workspace_id
            and intent_record.intent.source.plan_id == run.plan_id)
        from .postgres.runtime_observation_source import original_observation_source
        marker, runtime, profile, target = original_observation_source(stores.connection, intent_record)
        _require(marker.command != context.receipt)
        _require(type(runtime_authority) is type(runtime)
            and replace(runtime, status=runtime_authority.status) == runtime_authority)

        return marker, runtime, profile, target

    def bind_reconciliation(self, *, command_context, command, attempt, intent_record,
            runtime_authority) -> BoundExecutionInvocations:
        bound, control = None, None
        try:
            _require(type(command_context) is EffectCommandContext)
            command_context.__post_init__()
            with self._unit_of_work_factory() as uow:
                reference = command_context.receipt
                uow.stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, runtime, profile, target = self._reconciliation_material(uow.stores,
                    command_context, command, attempt, intent_record, runtime_authority)
                _require(attempt.state.status is EffectAttemptStatus.STARTED
                    and uow.stores.effect_attempts.get(command.identity) == attempt)
                bound = _BoundReconciliationInvocations(self, command_context, command,
                    attempt, intent_record, marker, runtime, profile, target)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        return bound

    def _reconciliation_history(self, stores, bound, kind, authorization_id):
        _require(type(bound) is _BoundReconciliationInvocations and bound.service is self)
        marker, runtime, profile, target = self._reconciliation_material(stores, bound.context,
            bound.command, bound.attempt, bound.intent_record, bound.runtime)
        same_source = (marker.invocation_id == bound.marker.invocation_id
            if type(marker) is ExecutionInvocationRecord and type(bound.marker) is ExecutionInvocationRecord
            else marker == bound.marker)
        _require(same_source and profile == bound.profile
            and target == bound.target and replace(runtime, status=bound.runtime.status) == bound.runtime)
        authorized = None
        if kind is Kind.SECRET_RESOLUTION:
            authorized = stores.secret_use_authorizations.get(marker.workspace_id, authorization_id)
            validate_authorized_secret_use(authorized)
            _require(type(authorized) is AuthorizedSecretUse)
            use = OperationalSecretUse(authorized.reference, authorized.intent)
            request = stores.execution.get_request(bound.command.request_id)
            _require(use in profile.required_uses and authorized.session_id == request.identity.session_id)
            runtime_request = runtime_effect_request_for_intent(bound.intent_record.intent,
                effect_id=marker.original_event_id, secret_resolution_grants=())
            expected = secret_authorization_command(runtime_request, use,
                actor_subject=bound.context.original.actor_id, requested_at=authorized.requested_at,
                actor_scopes=bound.context.original.granted_scopes, session_id=request.identity.session_id)
            for name in ("workspace_id", "actor_subject", "operation_id", "session_id", "run_id",
                    "activity_id", "effect_id", "reference", "intent", "correlation_id", "probe_id"):
                _require(getattr(authorized, name) == getattr(expected, name))
            target = secret_invocation_target_fingerprint(authorized)
        else:
            _require(kind is Kind.RECONCILIATION_OBSERVATION and authorization_id is None)
        current = stores.execution.command_invocation_for_slot(bound.context.receipt,
            activity_id=marker.activity_id, kind=kind, authorization_id=authorization_id)
        if current is not None:
            _require(current.target_fingerprint == target and current.attempt == marker.attempt
                and current.original_event_id == marker.original_event_id
                and current.request_fingerprint == marker.request_fingerprint)
        return marker, current, target, authorized

    def inspect_reconciliation_observation(self, bound: BoundExecutionInvocations) -> ExecutionInvocationRecord | None:
        current, control = None, None
        try:
            _require(type(bound) is _BoundReconciliationInvocations and bound.service is self)
            with self._unit_of_work_factory() as uow:
                reference = bound.context.receipt
                uow.stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                _, current, _, _ = self._reconciliation_history(uow.stores, bound,
                    Kind.RECONCILIATION_OBSERVATION, None)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        return current

    def _admit_reconciliation(self, bound, kind, authorization_id):
        admitted, control = None, None
        try:
            _require(type(kind) is str and type(bound) is _BoundReconciliationInvocations and bound.service is self)
            kind = Kind(kind)
            _require(kind in (Kind.SECRET_RESOLUTION, Kind.RECONCILIATION_OBSERVATION))
            with self._unit_of_work_factory() as uow:
                stores, reference = uow.stores, bound.context.receipt
                stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                marker, current, target, authorized = self._reconciliation_history(stores, bound, kind, authorization_id)
                final = (current if kind is Kind.RECONCILIATION_OBSERVATION else
                    self._reconciliation_history(stores, bound, Kind.RECONCILIATION_OBSERVATION, None)[1])
                existing = current if current is not None else final
                if existing is not None:
                    control = (ExecutionInvocationDenied(existing.invocation_id)
                        if existing.disposition is Disposition.DENIED else ExecutionInvocationExisting(existing.invocation_id))
                else:
                    guard = stores.graphs.lock_receiver_lifecycle(marker.workspace_id)
                    request = stores.execution.get_request_for_update(bound.command.request_id)
                    prefix = _lock_effect_run_prefix(uow, request, reference.run_id, latest_required=True)
                    stores.execution.command_receipt_for_idempotency(reference.run_id,
                        reference.idempotency_key, for_update=True)
                    attempt = stores.effect_attempts.get_for_update(bound.command.identity)
                    _require(attempt == bound.attempt and attempt.state.status is EffectAttemptStatus.STARTED
                        and prefix.latest_run == prefix.requested_run
                        and prefix.requested_run.status is ActivityRunStatus.RUNNING)
                    _require_current_claim(bound.command, request, prefix.requested_run, attempt)
                    _require_historical_lineage(bound.command, attempt)
                    session = stores.activity_history.get_session_for_update(request.identity.session_id)
                    _require(session.status is OperationSessionStatus.OPEN)
                    original = self._binding(stores, bound, fresh=True)
                    scopes = (PolicyScope.EXECUTION_OPERATE,)
                    if kind is Kind.SECRET_RESOLUTION:
                        scopes += (PolicyScope.SECRET_PROVIDER_USE,)
                    decision = self._permission_policy.evaluate_in_unit_of_work(uow, original, required_scopes=scopes)
                    _require_fresh_effect_receiver_permission(stores, request, guard,
                        bound.intent_record.intent, compensation=False)
                    if decision.allowed:
                        runtime = stores.runtime_authorities.get_registration_for_update(marker.workspace_id,
                            bound.intent_record.intent.authority_ref, marker.runtime_registration_id)
                        _require(runtime.status.value == "active"
                            and replace(runtime, status=bound.runtime.status) == bound.runtime)
                        if authorized is not None:
                            runtime_request = runtime_effect_request_for_intent(bound.intent_record.intent,
                                effect_id=marker.original_event_id, secret_resolution_grants=())
                            use = OperationalSecretUse(authorized.reference, authorized.intent)
                            authorization = secret_authorization_command(runtime_request, use,
                                actor_subject=original.actor_id, requested_at=authorized.requested_at,
                                actor_scopes=decision.effective_scopes, session_id=request.identity.session_id)
                            retained, _ = authorize_secret_use_in_unit_of_work(uow, authorization)
                            _require(retained == authorized)
                    observation = stores.execution.observe_request_lease_for_update(request.identity.request_id)
                    _require(observation.request == request and not observation.expired)
                    evidence = ExecutionInvocationDecision(decision.permission_revision, denial_code=decision.denial_code)
                    record = ExecutionInvocationRecord(reference, marker.workspace_id, marker.activity_id,
                        kind, target, observation.observed_at, attempt=marker.attempt,
                        original_event_id=marker.original_event_id, request_fingerprint=marker.request_fingerprint,
                        authorization_id=authorization_id, disposition=Disposition.ADMITTED if decision.allowed else Disposition.DENIED,
                        decision_at=observation.observed_at, decision=evidence,
                        outcome=Outcome.PENDING if decision.allowed else None)
                    _require(stores.execution.add_command_invocation(record) == record)
                    uow.commit()
                    if decision.allowed:
                        admitted = record
                    else:
                        control = ExecutionInvocationDenied(record.invocation_id)
        except ExecutionInvocationControlError as error:
            control = error
        except Exception:
            control = ExecutionInvocationConflict()
        if control is not None:
            raise control
        _require(admitted is not None)
        return _Permit(bound.owner, admitted)


__all__ = ["ExecutionInvocationService", "BoundExecutionInvocations"]
