"""Durable execution coordinator service without runtime-specific effects."""

from __future__ import annotations

from .execution_read_measurement import measured_execution, current_evidence_reads, select_evidence_activity, incomplete_evidence_fetch

from dataclasses import dataclass, field, replace
import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol

from control_plane_kit_core.identity import TrustedCommandContext
from control_plane_kit_core.operations import (
    EffectAttemptFence,
    EffectAttemptIdentity,
    EffectAttemptStatus,
    EffectAttemptTransition,
    EffectAttemptTransitionKind,
    RunId,
    fold_effect_attempt,
)
from control_plane_kit_core.operations.execution import EffectResultKind
from control_plane_kit_core.operations.lifecycle import (
    ActivityEventKind,
    ActivityRunStatus,
    ExecutionRequestStatus,
    FailureCategory,
)
from control_plane_kit_core.planning import (
    ActivityId,
    ActivityPlan,
    AddSocketConnection,
    AllocatePublicIngress,
    ObserveManagementBootstrap,
    ObserveNodeHealth,
    PlannedActivity,
    ReconcileNode,
    RemovePublicIngress,
    RemoveSocketConnection,
    SwitchSocketConnection, WaitForHealthy,
)
from control_plane_kit_core.configuration_installation import (
    configuration_installation_receipt_for_result,
)
from control_plane_kit_core.configuration_invocation import (
    configuration_invocation_correlation_for_request,
)
from control_plane_kit_core.secret_installation import secret_installation_receipt_for_result
from control_plane_kit_core.planning.saga import (
    ExecutionSchedule,
    SagaJournalProjection,
    SagaStepId,
    SagaStepStatus,
    derive_schedule,
    is_health_reobservation_operation,
    project_activity_journal,
)
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.runtime_effect_observation import (
    RuntimeEffectIntent,
    runtime_effect_intent_fingerprint,
    runtime_effect_request_for_intent,
)
from control_plane_kit_core.runtime_effects import (
    RuntimeEffectKind,
    RuntimeEffectFailure,
    RuntimeEffectRequest,
    RuntimeEffectResult,
    configuration_cleanup_outcomes,
    configuration_cleanup_result,
)
from control_plane_kit_core.configuration_instances import (
    ConfigurationCleanupOutcome, ConfigurationCleanupOutcomeSet,
    ConfigurationCleanupReason, ConfigurationCleanupStatus,
)
from control_plane_kit_core.planning import CleanupConfigurationInstances
from control_plane_kit_core.types import RuntimeKind
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
from control_plane_kit_core.topology.validation import validate_graph
from control_plane_kit_core.planning.management_compiler import resolve_management_observation
from control_plane_kit_operations.connector_installation import (
    CurrentConnectorInstallation, CurrentConnectorInstallationRead, RunConnectorInstallation,
)
from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
from control_plane_kit_operations.activity_journal import activity_journal_events
from control_plane_kit_operations.effect_attempt_fold import (
    EffectAttemptFoldConflict,
    EffectAttemptFoldDenied,
    EffectAttemptFoldNotFound,
    EffectAttemptFoldResult,
    ExistingFold,
    FoldEffectAttempt,
    FoldNativeConnectionObservation,
    GuardedHealthEffectFold,
    NewlyFolded,
)
from control_plane_kit_operations.effect_attempt_fold_interpreter import (
    EffectAttemptFoldService,
    _require_native_plan,
    _require_managed_plan,
)
from control_plane_kit_operations.effect_attempt_reconciliation import (
    EffectAttemptReconciliationConflict,
    EffectAttemptReconciliationDenied,
    EffectAttemptReconciliationNotFound,
    ReconcileEffectAttempt,
)
from control_plane_kit_operations.effect_attempt_start import (
    EffectAttemptStartConflict,
    EffectAttemptStartDenied,
    EffectAttemptStartNotFound,
    EffectAttemptStartResult,
    ExistingAttempt,
    HealthReobservationStart,
    NewlyStarted,
    StartEffectAttempt,
)
from control_plane_kit_operations.effect_attempt_start_interpreter import (
    EffectAttemptStartService,
)
from control_plane_kit_operations.effect_permissions import (
    CurrentWorkspaceEffectPolicy, EffectCommandContext, EffectPermissionDenied,
    ExecutionCommandReference, _require_execution_binding,
)
from control_plane_kit_operations.managed_effect_plan import require_managed_effect_plan
from control_plane_kit_operations.managed_runtime_assignments import ManagedRuntimeSelection
from control_plane_kit_operations.effect_attempts import (
    EffectAttemptRecord, EffectAttemptEventEvidence, effect_attempt_state_fingerprint,
)
from control_plane_kit_operations.effect_attempt_intent_evidence import EffectAttemptIntentRecord
from control_plane_kit_operations.effect_outcome_evidence import (
    _require_replaced_installation,
    ExecutionEffectOutcome,
    NativeConnectionObservation,
    NativeConnectionEffectOutcome,
    NativeConnectionRefused,
    NativeConnectionReadFailure,
    effect_outcome_failure,
    effect_outcome_transition,
)
from control_plane_kit_core.receiver_health_read_results import ReceiverHealthReadResult
from control_plane_kit_operations.health_effect_attempt_start import StartHealthEffectAttempt
from control_plane_kit_operations.execution_invocation_service import (
    BoundExecutionInvocations, ExecutionInvocationService, _BoundHandoffInvocations,
    _ORDINARY_PORTS,
)
from control_plane_kit_operations.execution_invocations import (
    ExecutionInvocationControlError, ExecutionInvocationDenied, ExecutionInvocationPlanned,
    ExecutionInvocationConflict, ExecutionInvocationDisposition, ExecutionInvocationOutcome,
    ExecutionInvocationKind, ExecutionInvocationRecord, ExecutionInvocationEvidenceLimit, SIGNED_CHECK_SCOPES,
)
from control_plane_kit_operations.ordinary_verification_invocations import (
    ordinary_verification_candidate, ordinary_verification_invocation_profile,
)
from control_plane_kit_operations.prepared_runtime_invocations import (
    runtime_preparation_candidate, prepared_replacement_handoff_candidate, prepared_runtime_invocation_profile,
    prepared_runtime_observation_supported, prepared_runtime_dispatch_supported,
)
from control_plane_kit_operations.runtime_secret_uses import required_prepared_runtime_secret_uses
from control_plane_kit_operations.health_signing_authority import (
    HealthSigningAuthorityPair, HealthSigningAuthorityReloadService, _reload_for_start,
    _health_succeeded, _timely_health_return,
)
from control_plane_kit_operations.runtime_management_targets import is_native_connection_operation
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.lifecycle import (
    CompleteActivityRun,
    ExecutionWorkerAuthority,
    FailActivityRun,
    RunLifecycleCommandService,
    RunLifecycleConflict,
)
from control_plane_kit_operations.ingress_authorities import (
    CloudflareOwnedIngressResource,
    GeneratedIngressSecretReference,
    RegisteredIngressAuthority,
)
from control_plane_kit_operations.products import (
    RegisteredImagePullAuthority,
    RegisteredProduct,
)
from control_plane_kit_operations.runtime_authorities import (
    RegisteredRuntimeAuthority,
    RegisteredRuntimeAuthorityDelivery,
    RemoteDockerTlsAuthority, LocalDockerSocketAuthority,
)
from control_plane_kit_operations.runtime_management_admission import (
    runtime_management_execution_is_unsupported,
)
from control_plane_kit_operations.secret_providers import (
    SecretProviderRegistrationError,
    SecretUseResolutionAuthorizer,
    authorize_runtime_secret_command,
)
from control_plane_kit_operations.runtime_adapter_registration import (
    RuntimeAdapterRegistration, adapter_is_qualified, registered_adapter, adapter_accepts_invocations,
)
from control_plane_kit_operations.records import (
    ActivityEventRecord,
    ActivityPlanRecord,
    ActivityRunRecord,
    BoundedEvidence,
    CoordinatorStatus,
    ExecutionCommandDiagnostic,
    _COMMAND_DIAGNOSTIC_CAUSES,
    ExecutionCommandReceiptRecord,
    ExecutionCommandReceiptStatus,
    ExecutionCommandResultRecord,
    ExecutionRequestRecord,
    FailureEvidence,
    ManagedExecutionCommandIntent,
    ObservationRecord,
    OperationsRecordError,
    RealizedGraphProjectionRecord,
    execution_command_intent_fingerprint,
)
from control_plane_kit_operations.workflows import IdempotencyKey, InvalidOperationCommand


class ExecutionCoordinatorError(RuntimeError):
    """Base error for operations-owned coordinator execution."""


class ExecutionCoordinatorNotFound(ExecutionCoordinatorError):
    """Raised when durable coordinator truth is missing."""


class ExecutionCoordinatorConflict(ExecutionCoordinatorError):
    """Raised when durable state rejects coordinator progress."""


def health_reobservation_command_key(authorization_id: str) -> str:
    import re
    if type(authorization_id) is not str or not re.fullmatch(r"health-reobservation:[a-f0-9]{64}", authorization_id):
        raise ExecutionCoordinatorConflict("invalid health reobservation identity")
    return "reobservation-" + authorization_id.removeprefix("health-reobservation:")


class ExecutionCommandPreparationFailure(ExecutionCoordinatorConflict):
    """Closed preparation cause and evidence acknowledgement, never a raw cause."""

    def __init__(self, category, *, diagnostic_status="unacknowledged", preparation_exit_acknowledged=False, phase="context-preparation"):
        if (phase, category) not in _COMMAND_DIAGNOSTIC_CAUSES or diagnostic_status not in (
                "recorded", "unacknowledged"):
            raise ValueError("invalid preparation failure")
        self.phase = phase
        self.category = category
        self.diagnostic_status = diagnostic_status
        self.preparation_exit_acknowledged = preparation_exit_acknowledged
        super().__init__("execution command " + phase.replace("-", " ") + " failed: " + category +
            "; diagnostic " + diagnostic_status)


class ExecutionCoordinatorDenied(ExecutionCoordinatorError):
    """Raised when worker authority is insufficient."""


@dataclass(frozen=True)
class ExecuteActivityRun:
    """Advance one claimed, running activity run by at most max_effects steps."""

    run_id: str
    authority: ExecutionWorkerAuthority
    fence: ExecutionLeaseFence
    idempotency_key: IdempotencyKey
    max_effects: int = 1

    def __post_init__(self) -> None:
        _require_run_id(self.run_id)
        if not isinstance(self.authority, ExecutionWorkerAuthority):
            raise InvalidOperationCommand("authority must be ExecutionWorkerAuthority")
        if not isinstance(self.fence, ExecutionLeaseFence):
            raise InvalidOperationCommand("fence must be ExecutionLeaseFence")
        if self.authority.worker_id != self.fence.worker_id:
            raise InvalidOperationCommand("authority and fence must agree")
        if not isinstance(self.idempotency_key, IdempotencyKey):
            raise InvalidOperationCommand("idempotency_key must be IdempotencyKey")
        if type(self.max_effects) is not int or self.max_effects < 1:
            raise InvalidOperationCommand("max_effects must be a positive integer")


@dataclass(frozen=True)
class ExecuteManagedActivityRun:
    """Awaited execution carries the authenticated caller separately from its fence."""

    execution: ExecuteActivityRun
    context: TrustedCommandContext

    def __post_init__(self) -> None:
        if type(self.execution) is not ExecuteActivityRun or type(self.context) is not TrustedCommandContext:
            raise InvalidOperationCommand("managed execution command is invalid")
        self.execution.__post_init__()


@dataclass(frozen=True)
class ReobserveConnectorConnection:
    """Explicitly admit exactly one successor of a completed native wait."""

    execution: ExecuteActivityRun
    context: TrustedCommandContext
    predecessor: EffectAttemptIdentity

    def __post_init__(self) -> None:
        ExecuteManagedActivityRun(self.execution, self.context)
        intent = ManagedExecutionCommandIntent.from_context(self.context, predecessor=self.predecessor)
        if (intent.predecessor is None or self.execution.max_effects != 1
                or intent.predecessor.run_id.value != self.execution.run_id):
            raise InvalidOperationCommand("connector reobservation command is invalid")


_SIGNED_INVOCATION_PROFILE = "cpk.semantic-invocations.v1"


@dataclass(frozen=True, slots=True)
class ManagedHealthAdapterRegistration:
    """Trusted composition declaration; concrete conformance has its own gate."""
    adapter: object = field(repr=False)
    invocation_profile: str | None = None

    def __post_init__(self):
        if self.adapter is None or (self.invocation_profile is not None and (
                type(self.invocation_profile) is not str
                or self.invocation_profile != _SIGNED_INVOCATION_PROFILE)):
            raise ValueError("managed health adapter registration is malformed")


class ManagedHealthEffectPort(Protocol):
    """Plan qualification followed by a read under existing committed admission.

    Ordinary select may discover current bindings. During signed recovery
    Operations already owns the locked selections. qualify_selected must
    check the whole plan without database or provider access.

    managed_target identifies the exact admitted installed capability; it is
    correlation data, not a reusable permit. Dynamic adapters map this value
    without selecting a different current assignment. Static calls omit it.
    """

    def select(self, *, plan, current, desired, registered_products, runtime_authorities): ...

    def qualify_selected(self, *, plan, current, desired, registered_products, runtime_authorities,
            selections: tuple[ManagedRuntimeSelection, ...]) -> tuple[ActivityId, ...] | None: ...

    async def observe_signed(self, realization, request, authority: HealthSigningAuthorityPair,
            *, invocations: BoundExecutionInvocations | None = None,
            managed_target: ManagedRuntimeSelection | None = None) -> ReceiverHealthReadResult: ...

    async def observe_connection(self, realization, request, authority: RegisteredRuntimeAuthority,
            *, managed_target: ManagedRuntimeSelection | None = None) -> NativeConnectionObservation | NativeConnectionRefused: ...


@dataclass(frozen=True)
class _HealthExecution:
    context: Any
    activity: PlannedActivity


@dataclass(frozen=True)
class ActivityRealizationContext:
    """Pinned durable material handed to an execution adapter after intent."""

    activity: PlannedActivity
    request: ExecutionRequestRecord
    run: ActivityRunRecord
    plan_record: ActivityPlanRecord
    base_graph: RealizedGraphProjectionRecord
    desired_graph: RealizedGraphProjectionRecord
    registered_products: tuple[RegisteredProduct, ...]
    authority: ExecutionWorkerAuthority
    fence: ExecutionLeaseFence
    intent_event: ActivityEventRecord
    image_pull_authorities: tuple[RegisteredImagePullAuthority, ...] = ()
    runtime_authorities: tuple[RegisteredRuntimeAuthority, ...] = ()
    runtime_authority_deliveries: tuple[RegisteredRuntimeAuthorityDelivery, ...] = ()
    ingress_authorities: tuple[RegisteredIngressAuthority, ...] = ()
    ingress_resources: tuple[CloudflareOwnedIngressResource, ...] = ()
    generated_ingress_secrets: tuple[GeneratedIngressSecretReference, ...] = ()
    connector_installation: CurrentConnectorInstallation | None = field(default=None, repr=False)
    run_connector_installation: RunConnectorInstallation | None = field(default=None, repr=False)

    @property
    def plan(self) -> ActivityPlan:
        return self.plan_record.plan

    def __post_init__(self) -> None:
        if not isinstance(self.activity, PlannedActivity):
            raise InvalidOperationCommand("realization activity must be PlannedActivity")
        if not isinstance(self.request, ExecutionRequestRecord):
            raise InvalidOperationCommand("realization request must be ExecutionRequestRecord")
        if not isinstance(self.run, ActivityRunRecord):
            raise InvalidOperationCommand("realization run must be ActivityRunRecord")
        if not isinstance(self.plan_record, ActivityPlanRecord):
            raise InvalidOperationCommand("realization plan must be ActivityPlanRecord")
        if not isinstance(self.base_graph, RealizedGraphProjectionRecord):
            raise InvalidOperationCommand(
                "realization base graph must be RealizedGraphProjectionRecord"
            )
        if not isinstance(self.desired_graph, RealizedGraphProjectionRecord):
            raise InvalidOperationCommand(
                "realization desired graph must be RealizedGraphProjectionRecord"
            )
        products = tuple(self.registered_products)
        if not all(isinstance(value, RegisteredProduct) for value in products):
            raise InvalidOperationCommand("realization products must be RegisteredProduct values")
        object.__setattr__(self, "registered_products", products)
        pull_authorities = tuple(self.image_pull_authorities)
        if not all(
            isinstance(value, RegisteredImagePullAuthority)
            for value in pull_authorities
        ):
            raise InvalidOperationCommand(
                "realization image pull authorities must be RegisteredImagePullAuthority values"
            )
        object.__setattr__(self, "image_pull_authorities", pull_authorities)
        runtime_authorities = tuple(self.runtime_authorities)
        if not all(
            isinstance(value, RegisteredRuntimeAuthority)
            for value in runtime_authorities
        ):
            raise InvalidOperationCommand(
                "realization runtime authorities must be RegisteredRuntimeAuthority values"
            )
        object.__setattr__(self, "runtime_authorities", runtime_authorities)
        runtime_authority_deliveries = tuple(self.runtime_authority_deliveries)
        if not all(
            isinstance(value, RegisteredRuntimeAuthorityDelivery)
            for value in runtime_authority_deliveries
        ):
            raise InvalidOperationCommand(
                "realization runtime authority deliveries must be RegisteredRuntimeAuthorityDelivery values"
            )
        object.__setattr__(
            self,
            "runtime_authority_deliveries",
            runtime_authority_deliveries,
        )
        ingress_authorities = tuple(self.ingress_authorities)
        if not all(
            isinstance(value, RegisteredIngressAuthority)
            for value in ingress_authorities
        ):
            raise InvalidOperationCommand(
                "realization ingress authorities must be RegisteredIngressAuthority values"
            )
        object.__setattr__(self, "ingress_authorities", ingress_authorities)
        ingress_resources = tuple(self.ingress_resources)
        if not all(
            isinstance(value, CloudflareOwnedIngressResource)
            for value in ingress_resources
        ):
            raise InvalidOperationCommand(
                "realization ingress resources must be CloudflareOwnedIngressResource values"
            )
        object.__setattr__(self, "ingress_resources", ingress_resources)
        generated_ingress_secrets = tuple(self.generated_ingress_secrets)
        if not all(
            isinstance(value, GeneratedIngressSecretReference)
            for value in generated_ingress_secrets
        ):
            raise InvalidOperationCommand(
                "realization generated ingress secrets must be GeneratedIngressSecretReference values"
            )
        object.__setattr__(
            self,
            "generated_ingress_secrets",
            generated_ingress_secrets,
        )
        if not isinstance(self.authority, ExecutionWorkerAuthority):
            raise InvalidOperationCommand("realization authority must be ExecutionWorkerAuthority")
        if not isinstance(self.fence, ExecutionLeaseFence):
            raise InvalidOperationCommand("realization fence must be ExecutionLeaseFence")
        if self.authority.worker_id != self.fence.worker_id:
            raise InvalidOperationCommand("realization authority and fence must agree")
        if not isinstance(self.intent_event, ActivityEventRecord):
            raise InvalidOperationCommand("realization intent must be ActivityEventRecord")
        workspace_id = self.request.identity.workspace_id
        if self.run.admission.request_id != self.request.identity.request_id:
            raise InvalidOperationCommand("realization run must belong to request")
        if self.request.claim is None or self.request.claim.fence != self.fence:
            raise InvalidOperationCommand("realization fence must match request claim")
        if self.run.plan_id != self.plan_record.plan_id:
            raise InvalidOperationCommand("realization run must use the pinned plan")
        if self.request.identity.plan_id != self.plan_record.plan_id:
            raise InvalidOperationCommand("realization request must use the pinned plan")
        if self.plan_record.base_graph_id != self.base_graph.source_authored_graph_id:
            raise InvalidOperationCommand("realization base graph source must match plan")
        if (
            self.plan_record.desired_graph_id
            != self.desired_graph.source_authored_graph_id
        ):
            raise InvalidOperationCommand("realization desired graph source must match plan")
        if (
            self.plan_record.base_realized_projection_id is not None
            and self.plan_record.base_realized_projection_id
            != self.base_graph.projection_id
        ):
            raise InvalidOperationCommand("realization base projection must match plan")
        if (
            self.plan_record.desired_realized_projection_id is not None
            and self.plan_record.desired_realized_projection_id
            != self.desired_graph.projection_id
        ):
            raise InvalidOperationCommand("realization desired projection must match plan")
        if self.base_graph.workspace_id != workspace_id:
            raise InvalidOperationCommand("realization base graph must match workspace")
        if self.desired_graph.workspace_id != workspace_id:
            raise InvalidOperationCommand("realization desired graph must match workspace")
        for product in products:
            if product.workspace_id != workspace_id:
                raise InvalidOperationCommand("realization product must match workspace")
        for pull_authority in pull_authorities:
            if pull_authority.workspace_id != workspace_id:
                raise InvalidOperationCommand(
                    "realization image pull authority must match workspace"
                )
        for runtime_authority in runtime_authorities:
            if runtime_authority.workspace_id != workspace_id:
                raise InvalidOperationCommand(
                    "realization runtime authority must match workspace"
                )
        for runtime_authority_delivery in runtime_authority_deliveries:
            if runtime_authority_delivery.workspace_id != workspace_id:
                raise InvalidOperationCommand(
                    "realization runtime authority delivery must match workspace"
                )
        for ingress_authority in ingress_authorities:
            if ingress_authority.workspace_id != workspace_id:
                raise InvalidOperationCommand(
                    "realization ingress authority must match workspace"
                )
        for ingress_resource in ingress_resources:
            if ingress_resource.workspace_id != workspace_id:
                raise InvalidOperationCommand(
                    "realization ingress resource must match workspace"
                )
        for generated_ingress_secret in generated_ingress_secrets:
            if generated_ingress_secret.workspace_id != workspace_id:
                raise InvalidOperationCommand(
                    "realization generated ingress secret must match workspace"
                )
        if self.intent_event.run_id != self.run.run_id:
            raise InvalidOperationCommand("realization intent must match run")
        match self.intent_event.kind:
            case candidate if candidate is ActivityEventKind.STEP_STARTED:
                pass
            case candidate if candidate is ActivityEventKind.STEP_COMPENSATION_STARTED:
                pass
            case candidate if (
                candidate is ActivityEventKind.STEP_OBSERVATION_RESTARTED
                and (is_native_connection_operation(self.activity.operation) or is_health_reobservation_operation(self.activity.operation))
            ):
                pass
            case _:
                raise InvalidOperationCommand(
                    "realization intent must start an effect, compensation, "
                    "or native connection reobservation"
                )
        if self.intent_event.activity_id != self.activity.activity_id.value:
            raise InvalidOperationCommand("realization intent must match activity")
        if self.run_connector_installation is not None:
            proof = self.run_connector_installation
            if not is_native_connection_operation(self.activity.operation):
                raise InvalidOperationCommand("active connector installation requires the native connector observation")
            resolved = _native_connector_observation(self)
            runtime = resolved.selected_graph.graph.runtimes[resolved.connector_node.runtime_id]
            if (type(proof) is not RunConnectorInstallation or self.connector_installation is not None
                    or proof.authority_ref != runtime.authority_ref
                    or not any(a.registration_id == proof.runtime_registration_id and a.authority_ref == proof.authority_ref
                        and a.workspace_id == self.request.identity.workspace_id for a in self.runtime_authorities)
                    or self.plan_record.derivation_profile is not PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1
                    or (proof.source.workspace_id, proof.source.request_id, proof.source.run_id.value,
                        proof.source.plan_id, proof.source.base_graph_id, proof.source.desired_graph_id,
                        proof.wrapper.node_id, proof.wrapper.runtime_id, proof.ingress_id) !=
                    (self.request.identity.workspace_id, self.request.identity.request_id, self.run.run_id,
                        self.plan_record.plan_id, self.plan_record.base_graph_id, self.plan_record.desired_graph_id,
                        resolved.connector_node.node_id, resolved.connector_node.runtime_id, resolved.ingress.ingress_id)):
                raise InvalidOperationCommand("active connector installation differs from pinned observation")
        if self.connector_installation is not None:
            valid = False
            try:
                installation = self.connector_installation
                if (type(installation) is not CurrentConnectorInstallation
                        or self.plan_record.derivation_profile not in (
                            *PlanDerivationProfile.managed_updates(),
                            PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1,
                            PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
                            PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1)
                        or not is_native_connection_operation(self.activity.operation)):
                    raise ValueError
                CurrentConnectorInstallation.__post_init__(installation)
                resolved = _native_connector_observation(self)
                valid = (installation.workspace_id == workspace_id
                    and installation.current_graph_id == self.plan_record.base_graph_id
                    and installation.current_realized_projection_id == self.plan_record.base_realized_projection_id
                    and installation.runtime_id == resolved.operation.target.runtime_id
                    and installation.node_id == resolved.connector_node.node_id)
            except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
                pass
            if not valid:
                raise InvalidOperationCommand("realization connector installation does not match native observation")


def _native_connector_observation(realization):
    """Resolve the existing Core relation against the pinned accepted operation."""
    return resolve_management_observation(realization.activity.operation,
        validate_graph(DEFAULT_GRAPH_CODEC.decode(realization.base_graph.graph_descriptor)),
        validate_graph(DEFAULT_GRAPH_CODEC.decode(realization.desired_graph.graph_descriptor)),
        expected_operation=realization.plan.activity(realization.activity.activity_id).operation)


@dataclass(frozen=True)
class ActivityExecutionOutcome:
    """Proof-adapter outcome expressed with the core effect result vocabulary."""

    kind: EffectResultKind
    evidence: BoundedEvidence = field(default_factory=BoundedEvidence)
    failure: FailureEvidence | None = None
    observations: tuple[ObservationRecord, ...] = ()

    @classmethod
    def succeeded(
        cls,
        evidence: BoundedEvidence | None = None,
        observations: tuple[ObservationRecord, ...] = (),
    ) -> "ActivityExecutionOutcome":
        return cls(
            EffectResultKind.SUCCEEDED,
            evidence or BoundedEvidence(),
            observations=observations,
        )

    @classmethod
    def failed(cls, failure: FailureEvidence) -> "ActivityExecutionOutcome":
        return cls(EffectResultKind.FAILED, BoundedEvidence(), failure)

    @classmethod
    def unsupported(cls, failure: FailureEvidence) -> "ActivityExecutionOutcome":
        return cls(EffectResultKind.UNSUPPORTED, BoundedEvidence(), failure)

    @classmethod
    def uncertain(cls, failure: FailureEvidence) -> "ActivityExecutionOutcome":
        return cls(EffectResultKind.UNCERTAIN, BoundedEvidence(), failure)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, EffectResultKind):
            raise InvalidOperationCommand("outcome kind must be EffectResultKind")
        if not isinstance(self.evidence, BoundedEvidence):
            raise InvalidOperationCommand("outcome evidence must be BoundedEvidence")
        if self.failure is not None and not isinstance(self.failure, FailureEvidence):
            raise InvalidOperationCommand("outcome failure must be FailureEvidence")
        observations = tuple(self.observations)
        if not all(isinstance(value, ObservationRecord) for value in observations):
            raise InvalidOperationCommand("outcome observations must be ObservationRecord values")
        object.__setattr__(self, "observations", observations)
        if self.kind in {
            EffectResultKind.FAILED,
            EffectResultKind.UNSUPPORTED,
            EffectResultKind.UNCERTAIN,
        } and self.failure is None:
            raise InvalidOperationCommand("non-success outcomes require failure evidence")
        if self.kind is EffectResultKind.SUCCEEDED and self.failure is not None:
            raise InvalidOperationCommand("successful outcomes must not carry failure")
        if self.kind not in {
            EffectResultKind.SUCCEEDED,
            EffectResultKind.FAILED,
            EffectResultKind.UNSUPPORTED,
            EffectResultKind.UNCERTAIN,
        }:
            raise InvalidOperationCommand("adapter outcome is not executable")


class ActivityExecutionAdapter(Protocol):
    """Effect-proof adapter called only after durable intent commits."""

    def execute(
        self,
        context: ActivityRealizationContext,
    ) -> ActivityExecutionOutcome: ...

    def execute_runtime(
        self,
        context: ActivityRealizationContext,
        request: RuntimeEffectRequest,
        *, invocations: BoundExecutionInvocations | None = None,
    ) -> RuntimeEffectResult: ...


@dataclass(frozen=True)
class ActivityExecutionDispatcher:
    """Dispatch a planned activity to its closed operations-owned effect family."""

    runtime: ActivityExecutionAdapter
    ingress: ActivityExecutionAdapter | None = None

    def execute_ingress(self, context, *, command_context):
        """Dynamic ingress never falls through to an unqualified legacy adapter."""
        if self.ingress is None or not hasattr(self.ingress, "execute_ingress"):
            return ActivityExecutionOutcome.unsupported(FailureEvidence(
                FailureCategory.OPERATOR_REVIEW, "ingress.admission-owner-missing",
                "dynamic ingress requires its invocation admission owner"))
        return self.ingress.execute_ingress(context, command_context=command_context)

    def __post_init__(self) -> None:
        if not hasattr(self.runtime, "execute"):
            raise InvalidOperationCommand("runtime activity adapter must expose execute")
        if self.ingress is not None and not hasattr(self.ingress, "execute"):
            raise InvalidOperationCommand("ingress activity adapter must expose execute")

    def execute(
        self,
        context: ActivityRealizationContext,
    ) -> ActivityExecutionOutcome:
        if isinstance(context, ActivityRealizationContext):
            if isinstance(
                context.activity.operation,
                (AllocatePublicIngress, RemovePublicIngress),
            ):
                if self.ingress is None:
                    return ActivityExecutionOutcome.unsupported(
                        FailureEvidence(
                            FailureCategory.OPERATOR_REVIEW,
                            "ingress.interpreter-missing",
                            "no ingress activity adapter is configured",
                            BoundedEvidence.from_mapping(
                                {
                                    "activity_id": context.activity.activity_id.value,
                                    "operation": type(
                                        context.activity.operation
                                    ).__name__,
                                }
                            ),
                        )
                    )
                return self.ingress.execute(context)
            match context.activity.operation:
                case (
                    AddSocketConnection()
                    | SwitchSocketConnection()
                    | RemoveSocketConnection()
                ):
                    return self.runtime.execute(context)
                case _:
                    pass
        raise InvalidOperationCommand(
            "runtime activities require the runtime dispatch arm"
        )

    def execute_runtime(
        self,
        context: ActivityRealizationContext,
        request: RuntimeEffectRequest,
        *, invocations: BoundExecutionInvocations | None = None,
    ) -> RuntimeEffectResult:
        if invocations is not None:
            return self.runtime.execute_runtime(context, request, invocations=invocations)
        return self.runtime.execute_runtime(context, request)


class RuntimeEffectInterpreter(Protocol):
    """Injected runtime interpreter over the pure core effect boundary."""

    def execute(
        self,
        request: RuntimeEffectRequest,
        *, invocations: BoundExecutionInvocations | None = None,
    ) -> RuntimeEffectResult: ...


class RuntimeAuthorityAwareInterpreter(Protocol):
    """Runtime interpreter that can consume admitted authority material."""

    def execute_with_authority(
        self,
        request: RuntimeEffectRequest,
        authority: RegisteredRuntimeAuthority,
        *, invocations: BoundExecutionInvocations | None = None,
    ) -> RuntimeEffectResult: ...


@dataclass(frozen=True)
class RuntimeInterpreterDispatcher:
    """Operations-owned adapter that dispatches pinned work by runtime kind."""

    interpreters: Mapping[RuntimeKind, RuntimeEffectInterpreter | RuntimeAdapterRegistration]
    secret_use_authorizer: SecretUseResolutionAuthorizer | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.interpreters, Mapping):
            raise InvalidOperationCommand("runtime interpreters must be a mapping")
        normalized: dict[RuntimeKind, RuntimeEffectInterpreter | RuntimeAdapterRegistration] = {}
        for key, interpreter in self.interpreters.items():
            if not isinstance(key, RuntimeKind):
                raise InvalidOperationCommand("runtime interpreter keys must be RuntimeKind")
            if not hasattr(registered_adapter(interpreter), "execute"):
                raise InvalidOperationCommand("runtime interpreter must expose execute")
            normalized[key] = interpreter
        object.__setattr__(self, "interpreters", normalized)
        if (
            self.secret_use_authorizer is not None
            and not hasattr(self.secret_use_authorizer, "authorize_resolution")
        ):
            raise InvalidOperationCommand(
                "secret use authorizer must expose authorize_resolution"
            )

    def execute(
        self,
        context: ActivityRealizationContext,
    ) -> ActivityExecutionOutcome:
        if (
            isinstance(context, ActivityRealizationContext)
            and _is_socket_connection_operation(context.activity)
        ):
            return _socket_connection_outcome(context)
        raise InvalidOperationCommand(
            "runtime activities require the runtime dispatch arm"
        )

    def execute_runtime(
        self,
        context: ActivityRealizationContext,
        request: RuntimeEffectRequest,
        *, invocations: BoundExecutionInvocations | None = None,
    ) -> RuntimeEffectResult:
        invalid_message = None
        if (
            type(context) is not ActivityRealizationContext
            or type(request) is not RuntimeEffectRequest
        ):
            invalid_message = "runtime dispatch requires exact context and request"
        else:
            source = request.source
            if (
                request.effect_id != context.intent_event.event_id
                or source.workspace_id != context.request.identity.workspace_id
                or source.request_id != context.request.identity.request_id
                or source.run_id.value != context.run.run_id
                or source.plan_id != context.plan_record.plan_id
                or source.base_graph_id != context.plan_record.base_graph_id
                or source.desired_graph_id != context.plan_record.desired_graph_id
                or source.intent_event_id != context.intent_event.event_id
                or request.activity_id != context.activity.activity_id
                or request.operation != context.activity.operation
            ):
                invalid_message = (
                    "runtime dispatch context and request are incongruent"
                )
        if invalid_message is not None:
            raise InvalidOperationCommand(invalid_message)
        runtime_kind = request.runtime_kind
        interpreter = self.interpreters.get(runtime_kind)
        if interpreter is None:
            return _unsupported_runtime_result(
                request,
                "runtime.interpreter-missing",
                f"no runtime interpreter is configured for {runtime_kind.value!r}",
                runtime_kind=runtime_kind,
            )
        authority = _runtime_authority_for_request(context, request)
        if authority is _MISSING_RUNTIME_AUTHORITY:
            return _unsupported_runtime_result(
                request,
                "runtime.authority-missing",
                "runtime authority reference has no active registration",
                runtime_kind=runtime_kind,
            )
        arm = "execute" if authority is None else "execute_with_authority"
        if invocations is not None and not adapter_accepts_invocations(interpreter, arm):
            raise ExecutionInvocationConflict()
        if not adapter_is_qualified(interpreter, request, arm):
            return _unsupported_runtime_result(request, "runtime.secret-version-unsupported",
                "runtime adapter is not qualified for exact consumer versions", runtime_kind=runtime_kind)
        ordinary = type(invocations) in _ORDINARY_PORTS
        if ordinary and not interpreter.ordinary_verification_invocations:
            raise ExecutionInvocationConflict()
        interpreter = registered_adapter(interpreter)
        if not callable(getattr(interpreter, arm, None)):
            return _unsupported_runtime_result(request, "runtime.authority-interpreter-unsupported",
                "runtime adapter does not implement the required arm", runtime_kind=runtime_kind)
        try:
            if ordinary:
                request, invocations = invocations.service.authorize_ordinary_verification(
                    invocations, request, self.secret_use_authorizer)
            elif type(invocations) is _BoundHandoffInvocations:
                original = runtime_effect_request_for_intent(invocations.start.intent,
                    effect_id=invocations.marker.original_event_id, secret_resolution_grants=())
                if request != original:
                    raise ExecutionInvocationConflict()
                request = replace(request, secret_resolution_grants=invocations.resolution_grants)
            else:
                request = self._authorize_secret_resolutions(
                    context, request, authority=authority,
                    session_id=context.request.identity.session_id if invocations is not None else None,
                    prepared=invocations is not None,
                )
        except ExecutionInvocationControlError:
            raise
        except SecretProviderRegistrationError:
            return _unsupported_runtime_result(
                request,
                "secret.use-not-authorized",
                "runtime secret use was not authorized",
                runtime_kind=runtime_kind,
            )
        except InvalidOperationCommand:
            return _unsupported_runtime_result(
                request,
                "secret.resolution-authorizer-invalid",
                "runtime secret authorization could not be established",
                runtime_kind=runtime_kind,
            )
        result = None
        uncertainty_reason = None
        try:
            if authority is None:
                result = (interpreter.execute(request) if invocations is None else
                    interpreter.execute(request, invocations=invocations))
            else:
                execute_with_authority = getattr(
                    interpreter,
                    "execute_with_authority",
                    None,
                )
                if execute_with_authority is None:
                    return _unsupported_runtime_result(
                        request,
                        "runtime.authority-interpreter-unsupported",
                        "runtime interpreter cannot consume registered runtime authority",
                        runtime_kind=runtime_kind,
                    )
                result = (execute_with_authority(request, authority) if invocations is None else
                    execute_with_authority(request, authority, invocations=invocations))
        except ExecutionInvocationControlError:
            raise
        except Exception:  # noqa: BLE001 - provider faults become direct uncertainty.
            uncertainty_reason = "exception"
        else:
            if type(result) is not RuntimeEffectResult:
                uncertainty_reason = "invalid-result-type"
            elif result.effect_id != request.effect_id:
                uncertainty_reason = "effect-id-mismatch"
        if uncertainty_reason is not None:
            return _uncertain_runtime_result(
                request, boundary="interpreter", reason=uncertainty_reason,
            )
        return _admit_runtime_result(
            request,
            _admit_managed_installation_result(context, request, result),
        )

    def _authorize_secret_resolutions(
        self,
        context: ActivityRealizationContext,
        request: RuntimeEffectRequest,
        *,
        authority: RegisteredRuntimeAuthority | None,
        session_id=None,
        prepared=False,
    ) -> RuntimeEffectRequest:
        required_uses = (required_prepared_runtime_secret_uses(request, authority) if prepared
            else required_secret_uses_for_runtime_effect(request, authority))
        if not required_uses:
            return request
        if self.secret_use_authorizer is None:
            raise InvalidOperationCommand(
                "runtime secret resolution requires an operations authorizer"
            )
        grants = []
        for use in required_uses:
            options = {} if session_id is None else dict(session_id=session_id)
            command = secret_authorization_command(request, use,
                actor_subject=context.authority.worker_id, requested_at=context.intent_event.occurred_at,
                actor_scopes=context.authority.scopes, **options)
            grants.append(authorize_runtime_secret_command(self.secret_use_authorizer, command))
        return replace(
            request,
            secret_resolution_grants=tuple(grants),
        )


def _is_socket_connection_operation(activity: PlannedActivity) -> bool:
    return isinstance(
        activity.operation,
        (AddSocketConnection, SwitchSocketConnection, RemoveSocketConnection),
    )


def _socket_connection_outcome(
    context: ActivityRealizationContext,
) -> ActivityExecutionOutcome:
    operation = context.activity.operation
    target = getattr(operation, "target", None)
    edge_id = getattr(target, "edge_id", None)
    return ActivityExecutionOutcome.succeeded(
        BoundedEvidence.from_mapping(
            {
                "action": "socket-connection-recorded",
                "operation": type(operation).__name__,
                "edge_id": edge_id,
            }
        )
    )



_MISSING_RUNTIME_AUTHORITY = object()


def _runtime_authority_for_request(
    context: ActivityRealizationContext,
    request: RuntimeEffectRequest,
) -> RegisteredRuntimeAuthority | None | object:
    authority_ref = request.authority_ref
    if authority_ref is None:
        return None
    for authority in context.runtime_authorities:
        if (
            authority.authority_ref == authority_ref
            and authority.runtime_kind is request.runtime_kind
        ):
            return authority
    return _MISSING_RUNTIME_AUTHORITY

@dataclass(frozen=True)
class ExecutionCoordinatorResult:
    """Visible result of one coordinator command."""

    run: ActivityRunRecord
    status: CoordinatorStatus
    effects_attempted: int = 0
    activity_id: str | None = None

    def descriptor(self) -> dict[str, object]:
        return {
            "run_id": self.run.run_id,
            "run_status": self.run.status.value,
            "coordinator_status": self.status.value,
            "effects_attempted": self.effects_attempted,
            "activity_id": self.activity_id,
        }


def _execution_command_fingerprint(command: ExecuteActivityRun, managed_intent=None) -> str:
    return execution_command_intent_fingerprint(
        run_id=command.run_id,
        worker_id=command.authority.worker_id,
        authority_scopes=command.authority.scopes,
        claim_generation=command.fence.generation,
        max_effects=command.max_effects,
        managed_intent=managed_intent,
    )


def _command_result_record(
    result: ExecutionCoordinatorResult,
) -> ExecutionCommandResultRecord:
    return ExecutionCommandResultRecord(
        run=result.run,
        status=result.status,
        effects_attempted=result.effects_attempted,
        activity_id=result.activity_id,
    )


def _coordinator_result(
    result: ExecutionCommandResultRecord,
) -> ExecutionCoordinatorResult:
    return ExecutionCoordinatorResult(
        run=result.run,
        status=result.status,
        effects_attempted=result.effects_attempted,
        activity_id=result.activity_id,
    )


class ExecutionCoordinator:
    """Operations-owned durable coordinator over core plan and saga languages."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], Any],
        *,
        lifecycle: RunLifecycleCommandService,
        adapter: ActivityExecutionAdapter,
        start_service: EffectAttemptStartService,
        fold_service: EffectAttemptFoldService,
        reconciliation_service: EffectAttemptReconciliationService,
        clock: Callable[[], str],
        id_factory: Callable[[], str],
        managed_health: ManagedHealthEffectPort | ManagedHealthAdapterRegistration | None = None,
        health_signing_authority: HealthSigningAuthorityReloadService | None = None,
        permission_policy: CurrentWorkspaceEffectPolicy | None = None,
        invocation_service: ExecutionInvocationService | None = None,
    ) -> None:
        if permission_policy is not None and (
                type(permission_policy) is not CurrentWorkspaceEffectPolicy
                or type(start_service) is not EffectAttemptStartService
                or start_service.permission_policy != permission_policy):
            raise ExecutionCoordinatorDenied("coordinator permission composition is invalid")
        if invocation_service is not None and (
                type(invocation_service) is not ExecutionInvocationService
                or permission_policy is None
                or invocation_service.permission_policy != permission_policy):
            raise ExecutionCoordinatorDenied("coordinator invocation composition is invalid")
        if type(adapter) is ActivityExecutionDispatcher and adapter.ingress is not None:
            ingress_invocations = getattr(adapter.ingress, "invocation_service", None)
            if ingress_invocations is not None and (
                    permission_policy is None or ingress_invocations.permission_policy != permission_policy):
                raise ExecutionCoordinatorDenied("coordinator ingress permission composition is invalid")
        registration = None
        if isinstance(managed_health, ManagedHealthAdapterRegistration):
            if type(managed_health) is not ManagedHealthAdapterRegistration:
                raise ExecutionCoordinatorDenied("managed health registration must be exact")
            managed_health.__post_init__()
            registration = managed_health
            managed_health = registration.adapter
        self._permission_policy = permission_policy
        self._invocation_service = invocation_service
        self._managed_health_registration = registration
        self._unit_of_work_factory = unit_of_work_factory
        self._lifecycle = lifecycle
        self._adapter = adapter
        self._start_service = start_service
        self._fold_service = fold_service
        self._reconciliation_service = reconciliation_service
        self._clock = clock
        self._id_factory = id_factory
        self._managed_health = managed_health
        self._health_signing_authority = health_signing_authority

    @measured_execution
    def execute(self, command: ExecuteActivityRun) -> ExecutionCoordinatorResult:
        _require_operate_scope(command.authority)
        from control_plane_kit_operations._configuration_preparation import _configuration_accounting
        with _configuration_accounting(command.run_id, active=False):
            self._configure_run(command.run_id)
            failure = None
            try:
                return self._execute_command(command)
            except ExecutionCommandPreparationFailure as error:
                failure = error
            status = self._record_preparation_failure(command, None, failure)
        raise ExecutionCommandPreparationFailure(failure.category, diagnostic_status=status, phase=failure.phase)

    def _configure_run(self, run_id):
        try:
            with self._unit_of_work_factory() as uow:
                uow.stores.configuration_preparation._configure_run(run_id)
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
        else:
            return
        raise ExecutionCoordinatorConflict("configuration routing is unavailable")

    def _execute_command(self, command: ExecuteActivityRun) -> ExecutionCoordinatorResult:
        _require_operate_scope(command.authority)
        if self._permission_policy is not None:
            replay = self._admit_command(command, admit=False)
            if replay is not None:
                return replay
            raise ExecutionCoordinatorDenied("fresh execution requires trusted command context")
        replay = self._admit_command(command)
        if replay is not None:
            return replay
        result = self._execute_admitted(command)
        self._complete_command(command, result)
        return result

    @measured_execution
    async def execute_managed(self, command: ExecuteManagedActivityRun) -> ExecutionCoordinatorResult:
        if type(command) is not ExecuteManagedActivityRun:
            raise InvalidOperationCommand("managed execution command is invalid")
        from control_plane_kit_operations._configuration_preparation import _configuration_accounting
        with _configuration_accounting(command.execution.run_id, active=False) as accounting:
            self._configure_run(command.execution.run_id)
            failure = None
            try:
                return await self._execute_managed_command(command, accounting)
            except ExecutionCommandPreparationFailure as error:
                failure = error
            except ExecutionInvocationEvidenceLimit as error:
                failure = ExecutionCommandPreparationFailure("evidence-" + error.limit,
                    phase="execution-invocation", preparation_exit_acknowledged=True)
            status = self._record_preparation_failure(command.execution, self._managed_provenance(command), failure)
        raise ExecutionCommandPreparationFailure(failure.category, diagnostic_status=status, phase=failure.phase)

    async def reobserve_health(self, command: ExecuteManagedActivityRun, *, authorization_id: str):
        """Execute exactly the new observation named by the operator's authorization."""
        return await self._reobserve_health(command, authorization_id=authorization_id, allow_chain=False)

    @measured_execution
    async def _reobserve_health(self, command: ExecuteManagedActivityRun, *, authorization_id: str, allow_chain=True):
        from ._configuration_preparation import _configuration_accounting
        if (type(command) is not ExecuteManagedActivityRun
                or type(self._permission_policy) is not CurrentWorkspaceEffectPolicy
                or self._invocation_service is None or command.execution.max_effects != 1
                or command.execution.idempotency_key.value != health_reobservation_command_key(authorization_id)):
            raise ExecutionCoordinatorDenied("one authorized health observation is required")
        execution = command.execution
        provenance = self._managed_provenance(command)
        with _configuration_accounting(execution.run_id, active=True) as accounting:
            admitted = self._admit_health_reobservation(command, authorization_id, provenance, allow_chain=allow_chain)
            if type(admitted) is ExecutionCoordinatorResult:
                return admitted
            context, start, attempt, realization, signed = admitted
            if signed is not None:
                work, target, health = signed
                accounting.active = False
                try:
                    folded = await self._execute_health(command, work, admitted_attempt=attempt, managed_target=target,
                        command_context=context, successor=(StartHealthEffectAttempt(start, command.context), health))
                finally:
                    accounting.active = True
                if type(folded) is ExecutionCoordinatorResult:
                    return folded
                observed = self._classify_health_reobservation(command, realization)
                self._complete_command(execution, observed, provenance)
                return observed
            bound = self._invocation_service.bind_runtime(command_context=context, start=start,
                started=NewlyStarted(attempt))
            effect = runtime_effect_request_for_intent(start.intent, effect_id=attempt.original_start_event.event_id)
            result = self._adapter.execute_runtime(realization, effect, invocations=bound)
            result = _admit_runtime_result(effect, _admit_managed_installation_result(realization, effect, result))
            outcome = ExecutionEffectOutcome(attempt.state.identity, attempt.state.request_fingerprint, result)
            fold = FoldEffectAttempt(start.request_id, effect_outcome_transition(outcome), execution.authority,
                execution.fence, failure=effect_outcome_failure(outcome), outcome=outcome)
            self._fold_service.execute_handoff(fold, bound)
            observed = self._classify_health_reobservation(command, realization)
            self._complete_command(execution, observed, provenance)
            return observed

    def _classify_health_reobservation(self, command, realization):
        """Classify the folded journal; preparing another effect is a separate command."""
        from .execution_invocation_service import _capture_invocation_limit
        from .postgres.configuration_evidence import _joined_read

        execution = command.execution
        with self._unit_of_work_factory() as uow, _capture_invocation_limit(), _joined_read(uow.stores.connection):
            stores = uow.stores
            stores.graphs.lock_receiver_lifecycle(command.context.workspace_id)
            request, run = _locked_request_and_run(stores, execution)
            decision = self._permission_policy.evaluate_in_unit_of_work(
                uow, command.context, required_scopes=SIGNED_CHECK_SCOPES)
            if not decision.allowed:
                raise ExecutionCoordinatorDenied("current worker authorization is required")
            (plan, _, _), events, _ = stores.configuration_preparation._snapshot(request, run)
            if request.identity != realization.request.identity or plan != realization.plan_record:
                raise ExecutionCoordinatorConflict("health observation plan changed after fold")
            lease = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            if lease.expired or lease.request != request:
                raise ExecutionCoordinatorDenied("health observation lease expired")
            projection = project_activity_journal(plan.plan, activity_journal_events(events))
            schedule = derive_schedule(plan.plan, projection.state)
        return self._classify_journal(run, projection, schedule, execution.authority, execution.fence, 1)

    def _admit_health_reobservation(self, command, authorization_id, provenance, *, allow_chain=False):
        from .health_reobservation import _route_digest, load_health_reobservation, validate_health_reobservation
        from .postgres.configuration_evidence import _joined_read
        from .runtime_effects import _runtime_effect_intent_for_material
        execution = command.execution
        key = execution.idempotency_key.value
        fingerprint = _execution_command_fingerprint(execution, provenance)
        with self._unit_of_work_factory() as uow, _joined_read(uow.stores.connection):
            stores = uow.stores
            stores.execution.lock_command_idempotency(execution.run_id, key)
            receipt = load_health_reobservation(stores, authorization_id)
            if (receipt is None or receipt["run_id"] != execution.run_id
                    or (not allow_chain and receipt["attempt"] != 1)
                    or receipt["workspace_id"] != command.context.workspace_id
                    or receipt["next_worker_identity"] != command.context.principal.identity.descriptor()
                    or receipt["next_generation"] != execution.fence.generation):
                raise ExecutionCoordinatorDenied("health observation approval is unavailable for this worker")
            receiver_guard = stores.graphs.lock_receiver_lifecycle(receipt["workspace_id"])
            request, run = _locked_request_and_run(stores, execution)
            decision = self._permission_policy.evaluate_in_unit_of_work(uow, command.context, required_scopes=SIGNED_CHECK_SCOPES)
            if not decision.allowed:
                raise ExecutionCoordinatorDenied("current worker authorization is required")
            previous = stores.execution.command_receipt_for_idempotency(execution.run_id, key, for_update=True)
            if previous is not None:
                if previous.intent_fingerprint != fingerprint:
                    raise ExecutionCoordinatorConflict("health observation command conflicts with previous intent")
                # A duplicate can read a completed receipt. An incomplete command
                # may already have submitted the check: it never sends again.
                if previous.status is ExecutionCommandReceiptStatus.COMPLETED:
                    return _coordinator_result(previous.result)
                return ExecutionCoordinatorResult(run, CoordinatorStatus.UNCERTAIN, activity_id=receipt["activity_id"])
            try:
                marker, intent, profile = validate_health_reobservation(stores, receipt, lock=True)
            except (KeyError, ValueError):
                raise ExecutionCoordinatorConflict("health reobservation source changed") from None
            (plan, base, desired), events, read = stores.configuration_preparation._snapshot(request, run)
            activity = plan.plan.activity(intent.activity_id)
            material = stores.configuration_preparation._material(stores, request, run, activity, read)
            if _runtime_effect_intent_for_material(material, activity) != intent:
                raise ExecutionCoordinatorConflict("approved observation material changed")
            from .effect_attempt_start_interpreter import _require_fresh_effect_receiver_permission
            _require_fresh_effect_receiver_permission(stores, request, receiver_guard, intent, compensation=False)
            prior = EffectAttemptIdentity(RunId(run.run_id), marker.activity_id, marker.attempt)
            identity = EffectAttemptIdentity(prior.run_id, prior.activity_id, prior.attempt + 1)
            transition = EffectAttemptTransition(EffectAttemptTransitionKind.STARTED, identity,
                request_fingerprint=marker.request_fingerprint, prior_attempt=prior)
            state = fold_effect_attempt(None, transition, fence=EffectAttemptFence(execution.fence.worker_id,
                execution.fence.generation))
            clock = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            if clock.expired or clock.request != request:
                raise ExecutionCoordinatorDenied("health observation lease expired")
            event = ActivityEventRecord(self._id_factory(), run.run_id, stores.execution.next_event_ordinal(run.run_id),
                ActivityEventKind.STEP_OBSERVATION_RESTARTED, clock.observed_at, activity_id=prior.activity_id,
                evidence=BoundedEvidence.from_mapping({"effect_attempt": EffectAttemptEventEvidence(
                    identity.attempt, effect_attempt_state_fingerprint(state)).descriptor()}))
            projection = project_activity_journal(plan.plan, activity_journal_events((*events, event)))
            if projection.uncertain or tuple(item.event_id for item in projection.in_flight) != (event.event_id,):
                raise ExecutionCoordinatorConflict("journal does not identify one fresh observation")
            attempt = EffectAttemptRecord(state, event, event)
            saved_intent = EffectAttemptIntentRecord(identity, event, intent)
            command_receipt = ExecutionCommandReceiptRecord(run.run_id, key, fingerprint, execution.authority.worker_id,
                execution.authority.scopes, execution.fence.generation, 1, clock.observed_at, run, managed_intent=provenance)
            context = EffectCommandContext(command.context, ExecutionCommandReference(run.run_id, key, fingerprint))
            start = HealthReobservationStart(request.identity.request_id, transition, intent,
                execution.authority, execution.fence, authorization_id)
            realization = ActivityRealizationContext(activity, request, run, plan, base, desired,
                registered_products=material.registered_products, authority=execution.authority, fence=execution.fence,
                intent_event=event, image_pull_authorities=material.image_pull_authorities,
                runtime_authorities=material.runtime_authorities, runtime_authority_deliveries=material.runtime_authority_deliveries,
                ingress_authorities=material.ingress_authorities, ingress_resources=material.ingress_resources,
                generated_ingress_secrets=material.generated_ingress_secrets)
            if (stores.execution.add_event(event) != event
                    or stores.effect_attempt_intents.insert(saved_intent) != saved_intent
                    or stores.effect_attempts.insert_absent(attempt) != attempt
                    or stores.execution.add_command_receipt(command_receipt) != command_receipt):
                raise ExecutionCoordinatorConflict("health observation admission acknowledgement changed")
            signed = None
            if marker.kind is ExecutionInvocationKind.SIGNED_HEALTH_TRANSPORT:
                from .execution_invocations import signed_health_invocation_target_fingerprint
                view = _CoordinatorContext(request, run, plan, base, desired, material.registered_products,
                    material.image_pull_authorities, material.runtime_authorities, material.runtime_authority_deliveries,
                    material.ingress_authorities, material.ingress_resources, material.generated_ingress_secrets,
                    (*events, event), projection, derive_schedule(plan.plan, projection.state), execution.authority, execution.fence)
                if (self._managed_health_registration is None
                        or self._managed_health_registration.invocation_profile != _SIGNED_INVOCATION_PROFILE):
                    raise ExecutionCoordinatorDenied("signed health dispatch is unavailable")
                target = self._signed_successor_target(stores, view, command.context, intent)
                if (target.registration_id != receipt["runtime_registration_id"]
                        or _route_digest(target.runtime_id, target, profile) != receipt["route_fingerprint"]
                        or not self._permission_policy.evaluate_in_unit_of_work(uow, command.context,
                            required_scopes=SIGNED_CHECK_SCOPES, managed_target=target).allowed):
                    raise ExecutionCoordinatorDenied("approved management selection changed")
                health = self._start_service._prepare_signed_successor(uow, StartHealthEffectAttempt(start, command.context),
                    request, plan, NewlyStarted(attempt), clock)
                planned = ExecutionInvocationRecord(context.receipt, marker.workspace_id, prior.activity_id,
                    ExecutionInvocationKind.SIGNED_HEALTH_TRANSPORT,
                    signed_health_invocation_target_fingerprint(health.preparation), event.occurred_at,
                    attempt=identity.attempt, original_event_id=event.event_id, request_fingerprint=marker.request_fingerprint)
                signed = _HealthExecution(view, activity), target, health
            else:
                runtime = stores.runtime_authorities.get_registration(marker.workspace_id, intent.authority_ref,
                    marker.runtime_registration_id)
                profile = ordinary_verification_invocation_profile(intent, original_event_id=event.event_id,
                    runtime_authority=runtime, plan=plan)
                planned = ExecutionInvocationRecord(context.receipt, marker.workspace_id, prior.activity_id,
                    ExecutionInvocationKind.ORDINARY_VERIFICATION_ACQUISITION, profile.target_fingerprint,
                    event.occurred_at, attempt=identity.attempt, original_event_id=event.event_id,
                    request_fingerprint=marker.request_fingerprint, runtime_registration_id=runtime.registration_id)
            if stores.execution.add_command_invocation(planned) != planned:
                raise ExecutionCoordinatorConflict("health observation dispatch marker changed")
            uow.commit()
        return context, start, attempt, realization, signed

    @measured_execution
    async def execute_handoff(self, command: ExecuteManagedActivityRun, *,
                              original_dispatch_id: str, handoff_id: str) -> ExecutionCoordinatorResult:
        """Execute the one operation named by the approved handoff on its original attempt."""
        from ._configuration_preparation import _configuration_accounting
        from .postgres.configuration_evidence import _joined_read
        from .prepared_replacement_handoff_approval import load_handoff
        from .prepared_runtime_invocations import handoff_dispatch_command_key, require_handoff_worker

        provenance = self._managed_provenance(command)
        execution = command.execution
        if (type(command) is not ExecuteManagedActivityRun or type(self._permission_policy) is not CurrentWorkspaceEffectPolicy
                or execution.max_effects != 1 or execution.idempotency_key.value != handoff_dispatch_command_key(handoff_id)):
            raise ExecutionCoordinatorDenied("linked handoff requires one authorized worker command")
        with _configuration_accounting(execution.run_id, active=True):
            with self._unit_of_work_factory() as uow, _joined_read(uow.stores.connection):
                stores = uow.stores
                link = load_handoff(stores, original_dispatch_id)
                if link is None or link["handoff_id"] != handoff_id or link["run_id"] != execution.run_id:
                    raise ExecutionCoordinatorDenied("linked handoff approval is unavailable")
                request, run = _locked_request_and_run(stores, execution)
                identity = EffectAttemptIdentity(RunId(run.run_id), link["activity_id"], link["attempt"])
                attempt = stores.effect_attempts.get(identity)
                original = stores.effect_attempt_intents.get(identity)
                ordinary = ordinary_verification_candidate(original.intent)
                kind = (ExecutionInvocationKind.ORDINARY_VERIFICATION_ACQUISITION if ordinary
                        else ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH)
                marker = stores.execution.original_final_invocation(identity,
                    original_event_id=attempt.original_start_event.event_id,
                    request_fingerprint=attempt.state.request_fingerprint,
                    kind=kind)
                if marker is None or marker.invocation_id != original_dispatch_id:
                    raise ExecutionCoordinatorConflict("original dispatch is unavailable")
                require_handoff_worker(link, handoff_id=handoff_id, marker=marker, request_id=request.identity.request_id,
                    plan_id=run.plan_id, original_fence=attempt.state.fence, next_fence=execution.fence,
                    subject=command.context.principal.identity, command_key=execution.idempotency_key.value)
                if ordinary:
                    scopes = SIGNED_CHECK_SCOPES
                else:
                    authority = stores.runtime_authorities.get_registration(marker.workspace_id,
                        original.intent.authority_ref, marker.runtime_registration_id)
                    profile = prepared_runtime_invocation_profile(original.intent,
                        original_event_id=marker.original_event_id, runtime_authority=authority)
                    scopes = ((PolicyScope.EXECUTION_OPERATE, PolicyScope.SECRET_PROVIDER_USE)
                        if profile.required_uses else (PolicyScope.EXECUTION_OPERATE,))
                decision = self._permission_policy.evaluate_in_unit_of_work(uow, command.context, required_scopes=scopes)
                if not decision.allowed:
                    raise ExecutionCoordinatorDenied("current worker authorization is required")
            replay = self._admit_command(execution, provenance, linked_handoff=handoff_id)
            recording_only = replay is not None
            if recording_only and (not ordinary or replay.status is not CoordinatorStatus.UNCERTAIN
                    or marker.outcome is not ExecutionInvocationOutcome.RETURNED):
                return replay
            if recording_only:
                incomplete_evidence_fetch()  # Earlier process reads were not durably sealed.
            select_evidence_activity(identity.activity_id)
            reference = ExecutionCommandReference(execution.run_id, execution.idempotency_key.value,
                _execution_command_fingerprint(execution, provenance))
            transition = EffectAttemptTransition(EffectAttemptTransitionKind.STARTED, identity,
                request_fingerprint=original.request_fingerprint)
            start = StartEffectAttempt(request.identity.request_id, transition, original.intent,
                execution.authority, execution.fence)
            binding = dict(command_context=EffectCommandContext(command.context, reference),
                start=start, attempt=attempt, dispatch_id=original_dispatch_id, handoff_id=handoff_id)
            if recording_only and attempt.state.status is EffectAttemptStatus.SUCCEEDED:
                bound = self._invocation_service.bind_ordinary_handoff(**binding, for_execution=True, recording_only=True)
                return self._acknowledge_folded_handoff(execution, bound)
            with self._unit_of_work_factory() as uow, _joined_read(uow.stores.connection):
                stores = uow.stores
                request, run = _locked_request_and_run(stores, execution)
                if recording_only:
                    receipt = stores.execution.command_receipt_for_idempotency(execution.run_id, execution.idempotency_key.value)
                    if receipt is None or receipt.status is not ExecutionCommandReceiptStatus.INCOMPLETE:
                        return replay
                    result = self._invocation_service.recorded_ordinary_result(stores, marker, original.intent)
                    if result is None:
                        return replay
                (plan, base, desired), events, read = stores.configuration_preparation._snapshot(request, run)
                activity = plan.plan.activity(original.intent.activity_id)
                projection = project_activity_journal(plan.plan, activity_journal_events(events))
                schedule = derive_schedule(plan.plan, projection.state)
                if (projection.uncertain or schedule.failed or tuple(item.activity_id for item in schedule.running)
                        != (activity.activity_id,) or (not ordinary and not prepared_replacement_handoff_candidate(original.intent))
                        or attempt.state.status is not EffectAttemptStatus.STARTED or attempt.state.recovery_decision is not None
                        or not self._runtime_profile_ready(original.intent)):
                    raise ExecutionCoordinatorConflict("original activity is not available for continuation")
                material = stores.configuration_preparation._material(stores, request, run, activity, read)
                if ordinary:
                    from .runtime_effects import _runtime_effect_intent_for_material
                    fresh = _runtime_effect_intent_for_material(material, activity)
                else:
                    fresh, _ = stores.configuration_preparation._proposal(stores, identity, material, activity, read)
                if fresh != original.intent:
                    raise ExecutionCoordinatorConflict("activity material differs from the approved original")
                realization = ActivityRealizationContext(activity, request, run, plan, base, desired,
                    registered_products=material.registered_products, authority=execution.authority, fence=execution.fence,
                    intent_event=attempt.original_start_event, image_pull_authorities=material.image_pull_authorities,
                    runtime_authorities=material.runtime_authorities, runtime_authority_deliveries=material.runtime_authority_deliveries,
                    ingress_authorities=material.ingress_authorities, ingress_resources=material.ingress_resources,
                    generated_ingress_secrets=material.generated_ingress_secrets)
            if ordinary:
                bound = self._invocation_service.bind_ordinary_handoff(**binding, for_execution=True, recording_only=recording_only)
            else:
                bound = self._invocation_service.bind_handoff(**binding)
            effect = runtime_effect_request_for_intent(original.intent,
                effect_id=attempt.original_start_event.event_id, secret_resolution_grants=())
            if not recording_only:
                result = self._adapter.execute_runtime(realization, effect, invocations=bound)
            if not ordinary:
                final = self._invocation_service.inspect_runtime_dispatch(bound)
                if final.disposition is not ExecutionInvocationDisposition.ADMITTED or final.outcome in (
                        None, ExecutionInvocationOutcome.PENDING):
                    raise ExecutionInvocationConflict(final.invocation_id)
            # The ordinary result is checked against locked evidence in the fold transaction.
            result = _admit_runtime_result(effect, _admit_managed_installation_result(realization, effect, result))
            outcome = ExecutionEffectOutcome(identity, original.request_fingerprint, result)
            fold = FoldEffectAttempt(request.identity.request_id, effect_outcome_transition(outcome),
                execution.authority, execution.fence, failure=effect_outcome_failure(outcome), outcome=outcome)
            self._fold_service.execute_handoff(fold, bound)
            observed = self._classify_current(self._load_context(execution), 1)
            self._complete_command(execution, observed, provenance)
            return observed

    def _acknowledge_folded_handoff(self, execution, bound):
        """Finish B's receipt when the exact fold committed before B could acknowledge it."""
        from .execution_invocation_service import _capture_invocation_limit
        from .postgres.configuration_evidence import _joined_read

        with self._unit_of_work_factory() as uow, _capture_invocation_limit(), _joined_read(uow.stores.connection):
            stores = uow.stores
            reference = bound.context.receipt
            # Serialize replay with both command identities before taking the receiver guard.
            self._invocation_service._lock_ordinary_command(stores, bound)
            receipt = stores.execution.command_receipt_for_idempotency(reference.run_id, reference.idempotency_key)
            if receipt is None or receipt.intent_fingerprint != reference.intent_fingerprint:
                raise ExecutionCoordinatorConflict("handoff command provenance changed")
            if receipt.status is ExecutionCommandReceiptStatus.COMPLETED:
                return _coordinator_result(receipt.result)
            request = self._invocation_service.require_recorded_handoff_outcome(uow, bound)
            run = stores.execution.get_run(execution.run_id)
            (plan, _, _), events, _ = stores.configuration_preparation._snapshot(request, run)
            event = bound.started.attempt.latest_transition_event
            settled = run.status is ActivityRunStatus.SUCCEEDED
            if (settled and (len(events) < 2 or events[-1].kind is not ActivityEventKind.RUN_SUCCEEDED
                        or events[-2] != event)) or (not settled and (not events or events[-1] != event)):
                raise ExecutionCoordinatorConflict("handoff outcome no longer matches the run history frontier")
            projection = project_activity_journal(plan.plan, activity_journal_events(events))
            schedule = derive_schedule(plan.plan, projection.state)
            if projection.uncertain or schedule.failed or schedule.running or (settled and not schedule.successful):
                raise ExecutionCoordinatorConflict("handoff outcome no longer matches the approved plan")
            if settled:
                result = ExecutionCoordinatorResult(run, CoordinatorStatus.COMPLETED, 1)
            elif schedule.ready:
                result = ExecutionCoordinatorResult(run, CoordinatorStatus.PROGRESSED, 1, schedule.ready[0].activity_id.value)
            elif schedule.successful:
                # The run lifecycle owns the missing RUN_SUCCEEDED event. A recording
                # replay cannot create that additional transition.
                return ExecutionCoordinatorResult(run, CoordinatorStatus.UNCERTAIN)
            else:
                raise ExecutionCoordinatorConflict("handoff receipt has no verifiable result")
            lease = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            if lease.request != request or lease.expired:
                raise ExecutionCoordinatorDenied("current worker lease is required")
            saved = stores.execution.complete_command_receipt(reference.run_id, reference.idempotency_key,
                intent_fingerprint=reference.intent_fingerprint, completed_at=self._clock(),
                result=replace(_command_result_record(result), evidence_reads=current_evidence_reads(partial=True)))
            if saved is None:
                raise ExecutionCoordinatorConflict("handoff completion receipt is invalid")
            uow.commit()
            return result

    def _record_preparation_failure(self, command, provenance, failure):
        if not failure.preparation_exit_acknowledged:
            return "unacknowledged"
        from control_plane_kit_operations._configuration_preparation import _configuration_accounting
        try:
            # Fresh evidence allowance and transaction; no external effect or retry.
            with _configuration_accounting(command.run_id, active=False):
                with self._unit_of_work_factory() as uow:
                    store = uow.stores.execution
                    store.lock_command_idempotency(command.run_id, command.idempotency_key.value)
                    _locked_request_and_run(uow.stores, command)
                    receipt = store.command_receipt_for_idempotency(command.run_id,
                        command.idempotency_key.value, for_update=True)
                    if receipt is not None and receipt.diagnostic is not None:
                        diagnostic = receipt.diagnostic
                        if (diagnostic.phase, diagnostic.category) != (failure.phase, failure.category):
                            return "unacknowledged"
                    else:
                        ordinal, _ = store.command_diagnostic_frontier(command.run_id)
                        diagnostic = ExecutionCommandDiagnostic(failure.phase, failure.category,
                            self._clock(), ordinal, current_evidence_reads(partial=True))
                    store.record_command_diagnostic(command.run_id, command.idempotency_key.value,
                        intent_fingerprint=_execution_command_fingerprint(command, provenance),
                        fence=command.fence, diagnostic=diagnostic)
                    uow.commit()
            return "recorded"
        except Exception:
            # Commit-before-ack may have persisted. Never claim absence or retry.
            return "unacknowledged"

    async def _execute_managed_command(
        self,
        command: ExecuteManagedActivityRun,
        accounting,
    ) -> ExecutionCoordinatorResult:
        if type(command) is not ExecuteManagedActivityRun:
            raise InvalidOperationCommand("managed execution command is invalid")
        provenance = self._managed_provenance(command)
        execution = command.execution
        replay = self._admit_command(execution, provenance)
        if replay is not None:
            return replay
        context = self._load_context(execution)
        refused = self._managed_preflight(context, command.context)
        if refused is not None:
            self._complete_command(execution, refused, provenance)
            return refused
        command_context = None
        if self._permission_policy is not None:
            command_context = EffectCommandContext(command.context, ExecutionCommandReference(
                execution.run_id, execution.idempotency_key.value,
                _execution_command_fingerprint(execution, provenance)))
        steps = self._execution_steps(execution, managed=True, command_context=command_context)
        reply = None
        try:
            while True:
                try:
                    work = steps.send(reply)
                except StopIteration as completed:
                    result = completed.value
                    break
                active = accounting.active
                accounting.active = False
                try:
                    reply = await self._execute_health(command, work, command_context=command_context)
                finally:
                    accounting.active = active
        finally:
            steps.close()
        self._complete_command(execution, result, provenance)
        return result

    def _managed_provenance(self, command):
        if type(command) not in (ExecuteManagedActivityRun, ReobserveConnectorConnection):
            raise InvalidOperationCommand("managed execution command is invalid")
        command.__post_init__()
        execution = command.execution
        _require_operate_scope(execution.authority)
        context = command.context
        provenance = ManagedExecutionCommandIntent.from_context(context,
            predecessor=command.predecessor if type(command) is ReobserveConnectorConnection else None)
        if (context.actor_id != execution.authority.worker_id
                or any(scope not in context.granted_scopes for scope in execution.authority.scopes)
                or PolicyScope.EXECUTION_OPERATE not in context.granted_scopes):
            raise ExecutionCoordinatorDenied("managed execution caller does not hold worker authority")
        return provenance

    def _signed_successor_target(self, stores, context, caller, intent):
        """Select once per binding under the workspace lifecycle lock, after replay."""
        workspace = context.request.identity.workspace_id
        required = {}
        try:
            pair = tuple(validate_graph(DEFAULT_GRAPH_CODEC.decode(snapshot.graph_descriptor))
                for snapshot in (context.base_graph, context.desired_graph))
            for graph in pair:
                graph.require_valid()
            for activity in context.plan.activities:
                operation = activity.operation
                if type(operation) not in (ObserveManagementBootstrap, ObserveNodeHealth):
                    continue
                resolved = resolve_management_observation(operation, *pair,
                    expected_operation=context.plan.activity(activity.activity_id).operation)
                runtime_id = operation.target.runtime_id
                runtime = resolved.selected_graph.graph.runtimes[runtime_id]
                authority = self._managed_runtime_authority(context, runtime.authority_ref, runtime.kind)
                required[(runtime_id, authority.authority_ref.reference_id, authority.registration_id)] = authority
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
            raise ExecutionCoordinatorDenied("signed management plan is unavailable") from None

        selections = []
        target = None
        for key in sorted(required):
            authority = required[key]
            selected = stores.managed_runtime_assignments.select(workspace_id=workspace,
                runtime_id=key[0], authority=authority, capability_policy=self._permission_policy.capability_policy)
            if (type(selected) is not ManagedRuntimeSelection or selected.workspace_id != workspace
                    or (selected.runtime_id, selected.authority_ref.reference_id, selected.registration_id) != key):
                raise ExecutionCoordinatorDenied("management binding is unavailable")
            selections.append(selected)
            if (selected.runtime_id == intent.operation.target.runtime_id
                    and selected.authority_ref == intent.authority_ref and authority.runtime_kind is intent.runtime_kind):
                target = selected
        if target is None or self._managed_preflight(context, caller, selections=tuple(selections)) is not None:
            raise ExecutionCoordinatorDenied("signed health dispatch is unavailable")
        return target

    def _managed_preflight(self, context, caller, *, selections=None):
        if type(context) is _ConfigurationReplayContext:
            # This context can only hand the exact original to observation.
            # Any subsequent fresh step reloads complete policy material.
            return None
        guarded = self._guard_runtime_management(context, 0, managed_execution=True)
        if guarded is not None:
            return guarded
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
        if (context.plan_record.derivation_profile in (PlanDerivationProfile.MANAGED_HTTP_SAMPLE_BOOTSTRAP_V1,
                    PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1, PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
                    PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1)
                and context.run.status is not ActivityRunStatus.RUNNING):
            return None
        expected = tuple(activity.activity_id for activity in context.plan.activities
            if type(activity.operation) in (ObserveManagementBootstrap, ObserveNodeHealth))
        if not expected:
            return None
        required = (PolicyScope.NODE_CONTROL_READ, PolicyScope.NODE_CONTROL_EXECUTE,
            PolicyScope.DELEGATION_KEY_USE, PolicyScope.SECRET_PROVIDER_USE)
        if self._permission_policy is None and any(scope not in caller.granted_scopes for scope in required):
            raise ExecutionCoordinatorDenied("managed health scope is missing")
        selected = None
        if self._managed_health is not None and self._health_signing_authority is not None:
            try:
                inputs = dict(plan=context.plan,
                    current=DEFAULT_GRAPH_CODEC.decode(context.base_graph.graph_descriptor),
                    desired=DEFAULT_GRAPH_CODEC.decode(context.desired_graph.graph_descriptor),
                    registered_products=context.registered_products,
                    runtime_authorities=context.runtime_authorities)
                selected = (self._managed_health.select(**inputs) if selections is None
                    else self._managed_health.qualify_selected(**inputs, selections=selections))
            except Exception:
                pass
        if (type(selected) is not tuple or selected != expected
                or any(type(value) is not ActivityId for value in selected)):
            return ExecutionCoordinatorResult(context.run, CoordinatorStatus.UNSUPPORTED)
        return None

    async def _execute_health(self, command, work, *, admitted_attempt=None, command_context=None,
            managed_target=None, successor=None):
        execution, context, activity = command.execution, work.context, work.activity
        select_evidence_activity(activity.activity_id.value)
        native = is_native_connection_operation(activity.operation)
        required = (PolicyScope.NODE_CONTROL_READ, PolicyScope.NODE_CONTROL_EXECUTE)
        if not native or self._permission_policy is None:
            required += (PolicyScope.DELEGATION_KEY_USE, PolicyScope.SECRET_PROVIDER_USE)
        if any(scope not in command.context.granted_scopes for scope in required):
            if self._permission_policy is not None and admitted_attempt is None:
                return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                    0, activity.activity_id.value)
            raise ExecutionCoordinatorDenied("managed health scope is missing")
        intent = _runtime_effect_intent_for_context(context, activity)
        preparation = None
        invocations = None
        if admitted_attempt is None:
            if not native and self._permission_policy is not None and (
                    self._invocation_service is None or self._managed_health_registration is None
                    or self._managed_health_registration.invocation_profile != _SIGNED_INVOCATION_PROFILE):
                return ExecutionCoordinatorResult(context.run, CoordinatorStatus.UNSUPPORTED,
                    0, activity.activity_id.value)
            start = StartEffectAttempt(context.request.identity.request_id,
                EffectAttemptTransition(EffectAttemptTransitionKind.STARTED,
                    EffectAttemptIdentity(intent.source.run_id, activity.activity_id.value, 1),
                    request_fingerprint=runtime_effect_intent_fingerprint(intent)),
                intent, execution.authority, execution.fence)
            options = {}
            if self._permission_policy is not None:
                managed_target = self._current_management_selection(context, intent)
                options = dict(command_context=command_context,
                    managed_target=managed_target)
            try:
                if native:
                    started = self._start_service.execute(start, **options)
                else:
                    health_start = StartHealthEffectAttempt(start, command.context)
                    health = self._start_service.execute_health(health_start, **options)
                    started, preparation = health.start, health.preparation
            except EffectAttemptStartDenied:
                if self._permission_policy is None:
                    raise
                return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                    0, activity.activity_id.value)
            if type(started) is ExistingAttempt:
                return None
            if type(started) is not NewlyStarted:
                raise ExecutionCoordinatorConflict("managed health start result is invalid")
            if not native and self._permission_policy is not None:
                invocations = self._invocation_service.bind_health(command_context=command_context,
                    start=health_start, started=health, managed_target=options["managed_target"])
            attempt = started.attempt
        else:
            attempt = admitted_attempt
            if not native:
                health_start, health = successor
                preparation = health.preparation
                invocations = self._invocation_service.bind_health(command_context=command_context,
                    start=health_start, started=health, managed_target=managed_target)
        realization = context.realization_context(activity, attempt.original_start_event)
        request = runtime_effect_request_for_intent(intent,
            effect_id=attempt.original_start_event.event_id, secret_resolution_grants=())
        selected_runtime = self._selected_managed_runtime(context, intent)
        if native:
            intent_record, runtime, realization = self._managed_dispatch_authority(
                command, attempt, selected_runtime, realization=realization, expected_intent=intent,
                managed_target=managed_target)
            response = NativeConnectionReadFailure()
            cancelled = None
            try:
                if realization is not None:
                    observed = (await self._managed_health.observe_connection(realization, request, runtime)
                        if self._permission_policy is None else
                        await self._managed_health.observe_connection(realization, request, runtime,
                            managed_target=managed_target))
                    if type(observed) in (NativeConnectionObservation, NativeConnectionRefused):
                        if type(observed) is NativeConnectionObservation:
                            observed.__post_init__()
                            if (observed.effect_id != request.effect_id
                                    or observed.activity_id != request.activity_id.value):
                                raise ValueError("native read correlation mismatch")
                        response = observed
            except asyncio.CancelledError as error:
                cancelled = error
            except Exception:
                pass
            try:
                folded = self._fold_service.execute_native(FoldNativeConnectionObservation(
                    context.request.identity.request_id, attempt.state.identity, response,
                    command.context, execution.authority, execution.fence, intent_record, runtime))
            except Exception:
                if cancelled is not None:
                    raise cancelled from None
                raise
            if cancelled is not None:
                raise cancelled
            return folded

        # Original grants begin at the next integral second. Await at most that
        # fraction once, then reload current authority; never extend or resign.
        now = datetime.now(timezone.utc).timestamp()
        delay = max(0.0, preparation.transit_grant.not_before - now)
        if delay >= 1.0:
            raise ExecutionCoordinatorDenied("original health grant is not yet usable")
        if delay:
            await asyncio.sleep(delay)
        intent_record, runtime, _ = self._managed_dispatch_authority(command, attempt, selected_runtime,
            expected_intent=intent, managed_target=managed_target)
        authority = self._health_signing_authority.execute(
            _reload_for_start(health_start.start, attempt.state.identity, command.context))
        result = _uncertain_runtime_result(request, boundary="managed-health", reason="read-failed")
        cancelled = None
        try:
            if invocations is None:
                observed = await self._managed_health.observe_signed(realization, request, authority)
            else:
                observed = await self._managed_health.observe_signed(realization, request, authority,
                    invocations=invocations, managed_target=managed_target)
            if type(observed) is ReceiverHealthReadResult:
                observed.__post_init__()
                if observed.request != authority.preparation.request:
                    raise ValueError("signed health correlation mismatch")
                if _health_succeeded(activity.operation, observed.outcome):
                    result = RuntimeEffectResult.succeeded(request.effect_id,
                        evidence={"health": observed.descriptor()})
                else:
                    result = RuntimeEffectResult.failed(request.effect_id, RuntimeEffectFailure(
                        "node-health-not-healthy", "authenticated node health is not healthy",
                        {"health": observed.descriptor()}))
        except ExecutionInvocationDenied:
            if invocations is None:
                raise
            return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                1, activity.activity_id.value)
        except ExecutionInvocationControlError:
            raise
        except asyncio.CancelledError as error:
            cancelled = error
        except Exception:
            pass
        final = None
        if invocations is not None:
            try:
                final = self._invocation_service.inspect_health_dispatch(invocations)
                if final.disposition is ExecutionInvocationDisposition.PLANNED:
                    raise ExecutionInvocationPlanned(final.invocation_id)
                if final.disposition is ExecutionInvocationDisposition.DENIED:
                    raise ExecutionInvocationDenied(final.invocation_id)
                if cancelled is None and final.outcome is ExecutionInvocationOutcome.PENDING:
                    raise ExecutionInvocationConflict(final.invocation_id)
                if not _timely_health_return(final, preparation):
                    result = _uncertain_runtime_result(request, boundary="managed-health",
                        reason="return-outside-grant" if final.outcome is ExecutionInvocationOutcome.RETURNED
                        else "read-failed")
            except ExecutionInvocationDenied:
                if cancelled is not None:
                    raise cancelled from None
                return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                    1, activity.activity_id.value)
            except Exception:
                if cancelled is not None:
                    raise cancelled from None
                raise
        outcome = ExecutionEffectOutcome(attempt.state.identity, attempt.state.request_fingerprint, result)
        try:
            folded = self._fold_service.execute_health(GuardedHealthEffectFold(
                FoldEffectAttempt(context.request.identity.request_id,
                    effect_outcome_transition(outcome), execution.authority, execution.fence,
                    effect_outcome_failure(outcome), outcome), command.context, intent_record,
                preparation, runtime, transport=final), signing_authority=self._health_signing_authority)
        except Exception:
            if cancelled is not None:
                raise cancelled from None
            raise
        if cancelled is not None:
            raise cancelled
        return folded

    def _selected_managed_runtime(self, context, intent):
        return self._managed_runtime_authority(context, intent.authority_ref, intent.runtime_kind)

    def _managed_runtime_authority(self, context, authority_ref, runtime_kind):
        selected = tuple(value for value in context.runtime_authorities
            if value.workspace_id == context.request.identity.workspace_id
                and value.authority_ref == authority_ref
                and value.runtime_kind is runtime_kind)
        if len(selected) != 1:
            raise ExecutionCoordinatorDenied("managed runtime authority is unavailable")
        return selected[0]

    def _current_management_selection(self, context, intent):
        """Select the pinned target; the start owner rechecks it at admission."""
        with self._unit_of_work_factory() as uow:
            pinned = require_managed_effect_plan(uow.stores, intent, context.request)
            runtime = self._selected_managed_runtime(context, intent)
            if runtime.authority_ref != pinned.authority_ref:
                raise ExecutionCoordinatorConflict("management selection differs from pinned plan")
            return uow.stores.managed_runtime_assignments.select(
                workspace_id=context.request.identity.workspace_id,
                runtime_id=intent.operation.target.runtime_id, authority=runtime,
                capability_policy=self._permission_policy.capability_policy)

    def _managed_dispatch_authority(self, command, attempt, selected_runtime, *,
            realization=None, expected_intent=None, managed_target=None):
        with self._unit_of_work_factory() as uow:
            stores = uow.stores
            request, run = _locked_request_and_run(stores, command.execution)
            if (request.identity.workspace_id != command.context.workspace_id
                    or run.status is not ActivityRunStatus.RUNNING
                    or stores.execution.get_latest_run_for_request_for_update(request.identity.request_id) != run
                    or stores.effect_attempts.get_for_update(attempt.state.identity) != attempt
                    or attempt.state.status is not EffectAttemptStatus.STARTED):
                raise ExecutionCoordinatorDenied("managed read admission is no longer current")
            intent = stores.effect_attempt_intents.get(attempt.state.identity)
            _require_managed_plan(stores, intent, request)
            authority = stores.runtime_authorities.get_active_for_update(
                command.context.workspace_id, intent.intent.authority_ref)
            if authority != selected_runtime:
                raise ExecutionCoordinatorDenied("managed read runtime authority changed")
            if self._permission_policy is not None:
                try:
                    if type(managed_target) is not ManagedRuntimeSelection:
                        raise ValueError
                    managed_target.__post_init__()
                    if (intent.intent != expected_intent
                            or (managed_target.installation_id, managed_target.workspace_id,
                                managed_target.runtime_id, managed_target.authority_ref,
                                managed_target.registration_id) != (
                                self._permission_policy.installation_id, command.context.workspace_id,
                                intent.intent.operation.target.runtime_id, authority.authority_ref,
                                authority.registration_id)):
                        raise ValueError
                    self._permission_policy.capability_policy.require(managed_target.capability_id)
                except (ValueError, TypeError, AttributeError):
                    raise ExecutionCoordinatorDenied("managed dispatch target is unavailable") from None
            observed = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            if observed.request != request or observed.expired:
                raise ExecutionCoordinatorDenied("managed read lease expired")
            if realization is not None:
                if (intent.intent != expected_intent
                        or realization.intent_event != attempt.original_start_event
                        or realization.plan_record != stores.activity_history.get_plan(request.identity.plan_id)):
                    raise ExecutionCoordinatorDenied("native observation context changed")
                realization = self._native_connector_installation(stores, realization)
            uow.commit()
        return intent, authority, realization

    def _native_connector_installation(self, stores, realization):
        """Join accepted provenance inside fresh admission, never across effects."""
        if realization.plan_record.derivation_profile not in (
                PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1,
                *PlanDerivationProfile.managed_updates(),
                PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1,
                PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
                PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1):
            return realization
        resolved = _native_connector_observation(realization)
        workspace = stores.workspaces.get(realization.request.identity.workspace_id)
        plan = realization.plan_record
        if (workspace.current_graph_id != plan.base_graph_id
                or workspace.current_realized_projection_id != plan.base_realized_projection_id):
            raise ExecutionCoordinatorDenied("native observation current pins changed")
        from control_plane_kit_operations._configuration_preparation import _ACCOUNTING, _execution_context
        accounting = _ACCOUNTING.get()
        if (accounting is None or accounting.owner != realization.run.run_id
                or accounting.execution_context != _execution_context()):
            raise ExecutionCoordinatorDenied("native observation accounting is unavailable")
        active = accounting.active
        accounting.active = True
        try:
            if plan.derivation_profile is PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1:
                runtime_id = resolved.operation.target.runtime_id
                runtime = resolved.selected_graph.graph.runtimes[runtime_id]
                proof = self._unit_of_work_factory().read_run_connector_installation(
                    workspace_id=workspace.workspace_id, request_id=realization.request.identity.request_id,
                    plan_id=plan.plan_id, run_id=realization.run.run_id, activity_id=realization.activity.activity_id.value,
                    node_id=resolved.connector_node.node_id, authority_ref=runtime.authority_ref, fence=realization.fence)
                return None if proof is None else replace(realization, run_connector_installation=proof)
            proof = stores.configuration_acceptance.read_current_connector_installation(
                workspace.workspace_id, expected_current_graph_id=plan.base_graph_id,
                expected_current_realized_projection_id=plan.base_realized_projection_id,
                runtime_id=resolved.operation.target.runtime_id, node_id=resolved.connector_node.node_id)
        finally:
            accounting.active = active
        if type(proof) is not CurrentConnectorInstallationRead:
            raise ExecutionCoordinatorConflict("native connector installation read is invalid")
        CurrentConnectorInstallationRead.__post_init__(proof)
        if proof.state != "complete":
            return None
        return replace(realization, connector_installation=proof.installation)

    def _cleanup_dispatch_matches(self, attempt, context, request):
        """Prove the committed registration before using pre-start context."""
        unavailable = False
        reservation = None
        try:
            with self._unit_of_work_factory() as uow:
                reservation = uow.stores.configuration_cleanup_ownership.get(attempt.state.identity)
        except (OperationsRecordError, KeyError, ValueError):
            unavailable = True
        if (unavailable or reservation is None
                or reservation.status is not EffectAttemptStatus.STARTED
                or reservation.identity != attempt.state.identity
                or reservation.original_event_id != request.effect_id
                or reservation.request_fingerprint != attempt.state.request_fingerprint
                or reservation.request_id != request.source.request_id
                or reservation.workspace_id != request.source.workspace_id):
            raise ExecutionCoordinatorConflict("cleanup dispatch evidence is unavailable")
        selected = tuple(value for value in context.runtime_authorities
            if type(value) is RegisteredRuntimeAuthority
                and value.workspace_id == reservation.workspace_id
                and value.authority_ref == reservation.authority_ref
                and value.runtime_kind is reservation.runtime_kind)
        return (len(selected) == 1 and selected[0].registration_id == reservation.registration_id
            and selected[0].status.value == "active"
            and request.authority_ref == reservation.authority_ref
            and request.runtime_kind is reservation.runtime_kind)

    @measured_execution
    async def reobserve(self, command: ReobserveConnectorConnection) -> ExecutionCoordinatorResult:
        if type(command) is not ReobserveConnectorConnection:
            raise InvalidOperationCommand("connector reobservation command is invalid")
        from control_plane_kit_operations._configuration_preparation import _configuration_accounting
        with _configuration_accounting(command.execution.run_id, active=False) as accounting:
            self._configure_run(command.execution.run_id)
            return await self._reobserve(command, accounting)

    async def _reobserve(
        self,
        command: ReobserveConnectorConnection,
        accounting,
    ) -> ExecutionCoordinatorResult:
        if type(command) is not ReobserveConnectorConnection:
            raise InvalidOperationCommand("connector reobservation command is invalid")
        provenance = self._managed_provenance(command)
        execution = command.execution
        # Read-only replay lookup precedes every latest-predecessor predicate.
        # Fresh admission repeats this lookup while holding the write locks.
        replay = self._admit_command(execution, provenance, admit=False)
        if replay is not None:
            return replay
        context = self._load_context(execution,
            material_activity_id=command.predecessor.activity_id)
        if self._managed_preflight(context, command.context) is not None:
            raise ExecutionCoordinatorDenied("native reobservation capability is unavailable")
        options = {}
        if self._permission_policy is not None:
            try:
                activity = context.plan.activity(ActivityId(command.predecessor.activity_id))
                select_evidence_activity(activity.activity_id.value)
                intent = _runtime_effect_intent_for_context(context, activity)
                options["managed_target"] = self._current_management_selection(context, intent)
            except (KeyError, ValueError):
                raise ExecutionCoordinatorConflict("native predecessor selection is unavailable") from None
        admitted = self._admit_reobservation(command, provenance, context, **options)
        if type(admitted) is ExecutionCoordinatorResult:
            return admitted
        activity = context.plan.activity(ActivityId(command.predecessor.activity_id))
        active = accounting.active
        accounting.active = False
        try:
            folded = await self._execute_health(command, _HealthExecution(context, activity),
                admitted_attempt=admitted, managed_target=options.get("managed_target"))
        finally:
            accounting.active = active
        observed = self._classify_current(self._load_context(execution), 1)
        status = {
            EffectAttemptStatus.UNCERTAIN: CoordinatorStatus.UNCERTAIN,
            EffectAttemptStatus.UNSUPPORTED: CoordinatorStatus.UNSUPPORTED,
            EffectAttemptStatus.FAILED: CoordinatorStatus.FAILED,
        }.get(folded.attempt.state.status, observed.status)
        result = ExecutionCoordinatorResult(observed.run, status, 1, activity.activity_id.value)
        self._complete_command(execution, result, provenance)
        return result

    def _admit_reobservation(self, command, provenance, context, *, managed_target=None):
        execution = command.execution
        fingerprint = _execution_command_fingerprint(execution, provenance)
        with self._unit_of_work_factory() as uow:
            stores = uow.stores
            stores.execution.lock_command_idempotency(execution.run_id, execution.idempotency_key.value)
            request, run = _locked_request_and_run(stores, execution)
            if request.identity.workspace_id != provenance.workspace_id:
                raise ExecutionCoordinatorDenied("native reobservation workspace does not match")
            receipt = stores.execution.command_receipt_for_idempotency(execution.run_id,
                execution.idempotency_key.value, for_update=True)
            if receipt is not None:
                if receipt.intent_fingerprint != fingerprint:
                    raise ExecutionCoordinatorConflict("execution command idempotency key conflicts with prior intent")
                return (_coordinator_result(receipt.result)
                    if receipt.status is ExecutionCommandReceiptStatus.COMPLETED
                    else ExecutionCoordinatorResult(run, CoordinatorStatus.UNCERTAIN))
            if (run.status is not ActivityRunStatus.RUNNING
                    or stores.execution.get_latest_run_for_request_for_update(request.identity.request_id) != run):
                raise ExecutionCoordinatorConflict("native reobservation run is not current")
            try:
                prior = stores.effect_attempts.get_for_update(command.predecessor)
                intent = stores.effect_attempt_intents.get(command.predecessor)
            except (KeyError, OperationsRecordError):
                raise ExecutionCoordinatorConflict("native predecessor truth is unavailable") from None
            if (prior.state.status is not EffectAttemptStatus.NOT_READY
                    or prior.state.recovery_decision is not None
                    or not is_native_connection_operation(intent.intent.operation)
                    or intent.request_id != request.identity.request_id
                    or intent.original_start_event != prior.original_start_event
                    or intent.request_fingerprint != prior.state.request_fingerprint):
                raise ExecutionCoordinatorConflict("native predecessor is not a completed wait")
            retained = stores.effect_outcomes.get(command.predecessor, prior.latest_transition_event.event_id)
            if (type(retained.outcome) is not NativeConnectionEffectOutcome
                    or retained.attempt != prior or retained.workspace_id != provenance.workspace_id):
                raise ExecutionCoordinatorConflict("native predecessor outcome is incongruent")
            try:
                stores.effect_attempts.get_for_update(provenance.successor)
            except KeyError:
                pass
            else:
                raise ExecutionCoordinatorConflict("native predecessor already has a successor")
            _require_native_plan(stores, intent, request)
            plan = stores.activity_history.get_plan(run.plan_id)
            events = stores.execution.events_for_run(run.run_id)
            projection = project_activity_journal(plan.plan, activity_journal_events(events))
            schedule = derive_schedule(plan.plan, projection.state)
            history = tuple(event for event in events if event.activity_id == command.predecessor.activity_id)
            if (projection.uncertain or schedule.running or schedule.failed
                    or projection.state.step(SagaStepId(command.predecessor.activity_id)).status is not SagaStepStatus.WAITING
                    or not history or history[-1] != prior.latest_transition_event):
                raise ExecutionCoordinatorConflict("native predecessor is not the current waiting step")
            denied = False
            if self._permission_policy is not None:
                bound = (type(managed_target) is ManagedRuntimeSelection
                    and managed_target.installation_id == self._permission_policy.installation_id
                    and managed_target.workspace_id == provenance.workspace_id
                    and managed_target.runtime_id == intent.intent.operation.target.runtime_id
                    and managed_target.authority_ref == intent.intent.authority_ref)
                decision = self._permission_policy.evaluate_in_unit_of_work(uow, command.context,
                    required_scopes=(PolicyScope.EXECUTION_OPERATE, PolicyScope.NODE_CONTROL_READ,
                        PolicyScope.NODE_CONTROL_EXECUTE), managed_target=managed_target if bound else None)
                denied = not bound or not decision.allowed
            runtime = stores.runtime_authorities.get_active_for_update(provenance.workspace_id, intent.intent.authority_ref)
            if runtime != self._selected_managed_runtime(context, intent.intent):
                raise ExecutionCoordinatorDenied("native reobservation runtime authority changed")
            clock = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            if clock.request != request or clock.expired:
                raise ExecutionCoordinatorDenied("native reobservation lease expired")
            receipt = ExecutionCommandReceiptRecord(run_id=execution.run_id,
                idempotency_key=execution.idempotency_key.value, intent_fingerprint=fingerprint,
                worker_id=execution.authority.worker_id, authority_scopes=execution.authority.scopes,
                claim_generation=execution.fence.generation, max_effects=1, admitted_at=clock.observed_at,
                initial_run=run, managed_intent=provenance)
            if denied:
                result = ExecutionCoordinatorResult(run, CoordinatorStatus.AUTHORIZATION_DENIED,
                    0, command.predecessor.activity_id)
                receipt = replace(receipt, status=ExecutionCommandReceiptStatus.COMPLETED,
                    completed_at=clock.observed_at, result=replace(_command_result_record(result),
                        evidence_reads=current_evidence_reads()))
                if stores.execution.add_command_receipt(receipt) != receipt:
                    raise ExecutionCoordinatorConflict("native denial acknowledgement is incongruent")
                uow.commit()
                return result
            state = fold_effect_attempt(None, EffectAttemptTransition(EffectAttemptTransitionKind.STARTED,
                provenance.successor, request_fingerprint=intent.request_fingerprint,
                prior_attempt=command.predecessor), fence=EffectAttemptFence(execution.fence.worker_id,
                    execution.fence.generation))
            event = ActivityEventRecord(self._id_factory(), run.run_id,
                stores.execution.next_event_ordinal(run.run_id), ActivityEventKind.STEP_OBSERVATION_RESTARTED,
                clock.observed_at, activity_id=command.predecessor.activity_id,
                evidence=BoundedEvidence.from_mapping({"effect_attempt": EffectAttemptEventEvidence(
                    state.identity.attempt, effect_attempt_state_fingerprint(state)).descriptor()}))
            attempt = EffectAttemptRecord(state, event, event)
            successor_intent = EffectAttemptIntentRecord(state.identity, event, intent.intent)
            if (stores.execution.add_event(event) != event
                    or stores.effect_attempt_intents.insert(successor_intent) != successor_intent
                    or stores.effect_attempts.insert_absent(attempt) != attempt
                    or stores.execution.add_command_receipt(receipt) != receipt):
                raise ExecutionCoordinatorConflict("native reobservation acknowledgement is incongruent")
            uow.commit()
        return attempt

    def _admit_command(
        self,
        command: ExecuteActivityRun,
        managed_intent: ManagedExecutionCommandIntent | None = None,
        *,
        admit: bool = True,
        linked_handoff: str | None = None,
    ) -> ExecutionCoordinatorResult | None:
        fingerprint = _execution_command_fingerprint(command, managed_intent)
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            stores.execution.lock_command_idempotency(
                command.run_id,
                command.idempotency_key.value,
            )
            request, run = _locked_request_and_run(stores, command)
            if managed_intent is not None and managed_intent.workspace_id != request.identity.workspace_id:
                raise ExecutionCoordinatorDenied("managed execution workspace does not match")
            receipt = stores.execution.command_receipt_for_idempotency(
                command.run_id,
                command.idempotency_key.value,
                for_update=True,
            )
            # Keep replay of historical ordinary receipts, including a matching
            # legacy key. Newly issued handoff keys belong only to the linked action.
            import re
            if re.fullmatch(r"reobservation-[0-9a-f]{64}", command.idempotency_key.value):
                from .health_reobservation import load_health_reobservation
                aid = "health-reobservation:" + command.idempotency_key.value.removeprefix("reobservation-")
                if receipt is None or load_health_reobservation(stores, aid) is not None:
                    raise ExecutionCoordinatorDenied("health reobservation key belongs to its approved command")
            dedicated = re.fullmatch(r"handoff-([0-9a-f]{64})", command.idempotency_key.value)
            if dedicated is not None:
                from .prepared_replacement_handoff_approval import load_handoff
                link = load_handoff(stores, dedicated.group(1))
                if ((linked_handoff is None and (link is not None or receipt is None))
                        or (linked_handoff is not None and (link is None or link["handoff_id"] != linked_handoff))):
                    raise ExecutionCoordinatorDenied("replacement handoff command belongs to its approved action")
            elif linked_handoff is not None:
                raise ExecutionCoordinatorDenied("replacement handoff command key is invalid")
            if receipt is not None:
                if receipt.intent_fingerprint != fingerprint:
                    raise ExecutionCoordinatorConflict(
                        "execution command idempotency key conflicts with prior intent"
                    )
                if receipt.status is ExecutionCommandReceiptStatus.COMPLETED:
                    assert receipt.result is not None
                    return _coordinator_result(receipt.result)
                return ExecutionCoordinatorResult(
                    run,
                    CoordinatorStatus.UNCERTAIN,
                )
            if not admit:
                return None
            stores.execution.add_command_receipt(
                ExecutionCommandReceiptRecord(
                    run_id=command.run_id,
                    idempotency_key=command.idempotency_key.value,
                    intent_fingerprint=fingerprint,
                    worker_id=command.authority.worker_id,
                    authority_scopes=command.authority.scopes,
                    claim_generation=command.fence.generation,
                    max_effects=command.max_effects,
                    admitted_at=self._clock(),
                    initial_run=run,
                    managed_intent=managed_intent,
                )
            )
            unit_of_work.commit()
        return None

    def _complete_command(
        self,
        command: ExecuteActivityRun,
        result: ExecutionCoordinatorResult,
        managed_intent: ManagedExecutionCommandIntent | None = None,
    ) -> None:
        select_evidence_activity(None)
        fingerprint = _execution_command_fingerprint(command, managed_intent)
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            stores.execution.lock_command_idempotency(
                command.run_id,
                command.idempotency_key.value,
            )
            completed = stores.execution.complete_command_receipt(
                command.run_id,
                command.idempotency_key.value,
                intent_fingerprint=fingerprint,
                completed_at=self._clock(),
                result=replace(_command_result_record(result), evidence_reads=current_evidence_reads()),
            )
            if completed is None:
                raise ExecutionCoordinatorConflict(
                    "execution command completion receipt is invalid"
                )
            unit_of_work.commit()

    def _execute_admitted(
        self,
        command: ExecuteActivityRun,
    ) -> ExecutionCoordinatorResult:
        steps = self._execution_steps(command)
        try:
            next(steps)
        except StopIteration as completed:
            return completed.value
        finally:
            steps.close()
        raise ExecutionCoordinatorConflict("synchronous execution reached an awaited health effect")

    def _runtime_profile_ready(self, intent):
        dispatcher = self._adapter
        if type(dispatcher) is ActivityExecutionDispatcher:
            dispatcher = dispatcher.runtime
        return (self._invocation_service is not None and type(dispatcher) is RuntimeInterpreterDispatcher
            and adapter_accepts_invocations(dispatcher.interpreters.get(intent.runtime_kind), "execute_with_authority")
            and adapter_is_qualified(dispatcher.interpreters.get(intent.runtime_kind), intent, "execute_with_authority")
            and (not ordinary_verification_candidate(intent)
                or dispatcher.interpreters[intent.runtime_kind].ordinary_verification_invocations))

    def _original_runtime_marker(self, command_context, start, attempt):
        """Current command lock, original immutable history; never observation authority."""
        try:
            if type(command_context) is not EffectCommandContext:
                raise ExecutionInvocationConflict()
            with self._unit_of_work_factory() as uow:
                stores, reference = uow.stores, command_context.receipt
                stores.execution.lock_command_idempotency(reference.run_id, reference.idempotency_key)
                request = stores.execution.get_request(start.request_id)
                run = stores.execution.get_run(reference.run_id)
                _require_execution_binding(stores, command_context, request, run, start.authority, start.fence)
                return stores.execution.original_final_invocation(attempt.state.identity,
                    original_event_id=attempt.original_start_event.event_id,
                    request_fingerprint=attempt.state.request_fingerprint,
                    kind=(ExecutionInvocationKind.ORDINARY_VERIFICATION_ACQUISITION
                        if ordinary_verification_candidate(start.intent) else ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH))
        except ExecutionInvocationControlError:
            raise
        except Exception:
            raise ExecutionInvocationConflict() from None

    def _original_runtime_selection(self, identity, intent, *, marker=None):
        try:
            with self._unit_of_work_factory() as uow:
                original = marker if marker is not None else uow.stores.runtime_effect_origins.get(identity)
                runtime = (None if original is None else uow.stores.runtime_authorities.get_registration(
                    intent.source.workspace_id, intent.authority_ref, original.runtime_registration_id))
                return original, runtime
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ExecutionInvocationConflict() from None

    def _execution_steps(self, command: ExecuteActivityRun, *, managed: bool = False, command_context=None):
        attempted = 0
        current: ExecutionCoordinatorResult | None = None
        for _ in range(command.max_effects):
            select_evidence_activity(None)
            context = self._load_context(command)
            guarded = self._guard_runtime_management(context, attempted, managed_execution=managed)
            if guarded is not None:
                return guarded
            current = self._classify_current(context, attempted)
            if current.status not in (
                CoordinatorStatus.PROGRESSED,
                CoordinatorStatus.IN_FLIGHT,
            ):
                return current
            activity = current.activity_id
            if activity is None:
                raise ExecutionCoordinatorConflict("ready activity identity is missing")
            planned = context.plan.activity(ActivityId(activity))
            select_evidence_activity(activity)
            if type(planned.operation) in (ObserveManagementBootstrap, ObserveNodeHealth):
                if current.status is CoordinatorStatus.IN_FLIGHT:
                    return current
                folded = yield _HealthExecution(context, planned)
                if (type(folded) is ExecutionCoordinatorResult
                        and folded.status in (CoordinatorStatus.AUTHORIZATION_DENIED, CoordinatorStatus.UNSUPPORTED)):
                    return replace(folded, effects_attempted=attempted + folded.effects_attempted)
                if folded is None:
                    return ExecutionCoordinatorResult(context.run, CoordinatorStatus.IN_FLIGHT,
                        attempted, planned.activity_id.value)
                attempted += 1
                status = folded.attempt.state.status
                if status in (EffectAttemptStatus.UNCERTAIN, EffectAttemptStatus.UNSUPPORTED,
                        EffectAttemptStatus.FAILED):
                    observed = self._classify_current(self._load_context(command))
                    return ExecutionCoordinatorResult(observed.run, {
                        EffectAttemptStatus.UNCERTAIN: CoordinatorStatus.UNCERTAIN,
                        EffectAttemptStatus.UNSUPPORTED: CoordinatorStatus.UNSUPPORTED,
                        EffectAttemptStatus.FAILED: CoordinatorStatus.FAILED,
                    }[status], attempted, planned.activity_id.value)
                continue
            legacy = False
            match planned.operation:
                case (
                    AllocatePublicIngress()
                    | RemovePublicIngress()
                    | AddSocketConnection()
                    | SwitchSocketConnection()
                    | RemoveSocketConnection()
                ):
                    legacy = True
                case _:
                    pass
            if current.status is CoordinatorStatus.IN_FLIGHT and legacy:
                return current
            if legacy:
                try:
                    selected_event = self._record_step_event(
                        command, planned, ActivityEventKind.STEP_STARTED,
                        BoundedEvidence.from_mapping({"phase": "intent"}), command_context=command_context)
                except EffectPermissionDenied:
                    return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                        attempted, planned.activity_id.value)
                attempted += 1
            else:
                selected_event = None
            service_failure = None
            service_message = None
            started: EffectAttemptStartResult | None = None
            intent = None
            transition = None
            runtime_candidate, prepared_runtime, invocations = False, None, None
            reconcile_prepared = False
            ordinary_verification = False
            if not legacy:
                identity = EffectAttemptIdentity(RunId(context.run.run_id), planned.activity_id.value, 1)
                if type(context) is _ConfigurationReplayContext:
                    intent = context.original.intent
                elif context.configuration_intent is not None:
                    intent = context.configuration_intent
                else:
                    from control_plane_kit_operations._configuration_preparation import _propose_configuration
                    intent = _propose_configuration(identity, _runtime_effect_intent_for_context(context, planned))
                ordinary_verification = self._permission_policy is not None and ordinary_verification_candidate(intent)
                runtime_candidate = self._permission_policy is not None and (runtime_preparation_candidate(intent)
                    or ordinary_verification)
                if runtime_candidate:
                    if intent.authority_ref is None and current.status is not CoordinatorStatus.IN_FLIGHT:
                        return ExecutionCoordinatorResult(context.run, CoordinatorStatus.UNSUPPORTED,
                            attempted, planned.activity_id.value)
                    selected = tuple(value for value in context.runtime_authorities
                        if value.workspace_id == intent.source.workspace_id
                            and value.authority_ref == intent.authority_ref and value.runtime_kind is intent.runtime_kind)
                    if len(selected) == 1 and (prepared_runtime_dispatch_supported(intent, selected[0])
                            or (ordinary_verification and type(selected[0].authority) in (
                                LocalDockerSocketAuthority, RemoteDockerTlsAuthority))):
                        prepared_runtime = selected[0]
                        if current.status is not CoordinatorStatus.IN_FLIGHT and not self._runtime_profile_ready(intent):
                            return ExecutionCoordinatorResult(context.run, CoordinatorStatus.UNSUPPORTED,
                                attempted, planned.activity_id.value)
                transition = EffectAttemptTransition(
                    EffectAttemptTransitionKind.STARTED,
                    EffectAttemptIdentity(
                        intent.source.run_id,
                        planned.activity_id.value,
                        1,
                    ),
                    request_fingerprint=runtime_effect_intent_fingerprint(intent),
                )
                start_command = StartEffectAttempt(
                    request_id=context.request.identity.request_id,
                    transition=transition,
                    intent=intent,
                    authority=command.authority,
                    fence=command.fence,
                )
                try:
                    options = {} if command_context is None else dict(command_context=command_context)
                    started = self._start_service.execute(start_command, **options)
                except EffectAttemptStartNotFound:
                    service_failure = "not-found"
                    service_message = "effect attempt start truth was not found"
                except EffectAttemptStartConflict:
                    service_failure = "conflict"
                    service_message = "effect attempt start truth is invalid"
                except EffectAttemptStartDenied:
                    if self._permission_policy is not None:
                        return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                            attempted, planned.activity_id.value)
                    service_failure = "denied"
                    service_message = "effect attempt start authority is invalid"
                attempted += 1
            selected_conflict = None
            attempt = None
            existing = False
            if not legacy and service_failure is None:
                assert transition is not None
                if type(started) not in (NewlyStarted, ExistingAttempt):
                    selected_conflict = "effect attempt service result is invalid"
                else:
                    attempt = started.attempt
                    invalid_attempt = type(attempt) is not EffectAttemptRecord
                    if not invalid_attempt:
                        try:
                            attempt = EffectAttemptRecord(
                                attempt.state,
                                attempt.original_start_event,
                                attempt.latest_transition_event,
                            )
                        except OperationsRecordError:
                            invalid_attempt = True
                    if invalid_attempt:
                        selected_conflict = "effect attempt service result is invalid"
                    elif (
                        attempt.state.identity != transition.identity
                        or attempt.state.request_fingerprint
                        != transition.request_fingerprint
                        or attempt.state.fence.worker_id != command.fence.worker_id
                        or attempt.state.fence.generation != command.fence.generation
                        or attempt.original_start_event.run_id != command.run_id
                        or attempt.original_start_event.activity_id
                        != planned.activity_id.value
                        or attempt.original_start_event.kind
                        is not ActivityEventKind.STEP_STARTED
                    ):
                        selected_conflict = "effect attempt start result is invalid"
                    else:
                        existing = started.__class__ is ExistingAttempt

            if (self._permission_policy is not None and existing and intent.authority_ref is None
                    and attempt.state.status is EffectAttemptStatus.STARTED):
                return ExecutionCoordinatorResult(context.run, CoordinatorStatus.UNSUPPORTED,
                    attempted, planned.activity_id.value)

            if runtime_candidate and service_failure is None and selected_conflict is None:
                marker = self._original_runtime_marker(command_context, start_command, attempt)
                if existing:
                    # Current local selection cannot exempt ambiguous original
                    # history; admitted work needs a separate fresh observation.
                    if ordinary_verification:
                        if marker is None:
                            raise ExecutionInvocationConflict()
                        # Inspect the original family before marker shortcuts. It
                        # never authorizes continuing an interrupted sequence.
                        if type(self._invocation_service) is not ExecutionInvocationService:
                            raise ExecutionInvocationConflict(marker.invocation_id)
                        original_context = replace(command_context, receipt=marker.command)
                        original_bound = self._invocation_service.bind_runtime(command_context=original_context,
                            start=start_command, started=NewlyStarted(attempt))
                        self._invocation_service.inspect_ordinary_verification(original_bound)
                        return ExecutionCoordinatorResult(context.run, CoordinatorStatus.UNSUPPORTED,
                            attempted, planned.activity_id.value)
                    if marker is not None:
                        if marker.disposition is ExecutionInvocationDisposition.PLANNED:
                            raise ExecutionInvocationPlanned(marker.invocation_id)
                        if marker.disposition is ExecutionInvocationDisposition.DENIED:
                            raise ExecutionInvocationDenied(marker.invocation_id)
                    from .runtime_effect_origins import original_runtime_observation_supported
                    original, original_runtime = self._original_runtime_selection(attempt.state.identity, intent, marker=marker)
                    if original is None:
                        raise ExecutionInvocationConflict()
                    if not original_runtime_observation_supported(intent, original_runtime):
                        return ExecutionCoordinatorResult(context.run, CoordinatorStatus.UNSUPPORTED,
                            attempted, planned.activity_id.value)
                    requires_original = marker is None or not prepared_runtime_observation_supported(intent)
                    if (type(self._reconciliation_service) is not EffectAttemptReconciliationService
                            or not self._reconciliation_service._prepared_invocation_ready(
                                self._permission_policy, self._invocation_service, original=requires_original)):
                        raise ExecutionInvocationConflict()
                    reconcile_prepared = True
                elif prepared_runtime is not None:
                    if marker is None or not self._runtime_profile_ready(intent):
                        raise ExecutionInvocationConflict()
                    try:
                        profile_builder = (ordinary_verification_invocation_profile if ordinary_verification
                            else prepared_runtime_invocation_profile)
                        profile = profile_builder(intent,
                            original_event_id=attempt.original_start_event.event_id, runtime_authority=prepared_runtime,
                            **({"plan": context.plan_record} if ordinary_verification else {}))
                    except (ValueError, TypeError, AttributeError):
                        raise ExecutionInvocationConflict() from None
                    if (marker.runtime_registration_id != prepared_runtime.registration_id
                            or marker.target_fingerprint != profile.target_fingerprint):
                        raise ExecutionInvocationConflict(marker.invocation_id)
                    invocations = self._invocation_service.bind_runtime(command_context=command_context,
                        start=start_command, started=started)
                elif marker is not None:
                    raise ExecutionInvocationConflict(marker.invocation_id)

            realization = None
            if legacy or (
                service_failure is None
                and selected_conflict is None
                and not existing
            ):
                if selected_event is None:
                    assert attempt is not None
                    selected_event = attempt.original_start_event
                realization = context.realization_context(planned, selected_event)

            if legacy:
                assert realization is not None
                try:
                    if (self._permission_policy is not None and isinstance(planned.operation,
                            (AllocatePublicIngress, RemovePublicIngress))):
                        if not hasattr(self._adapter, "execute_ingress"):
                            legacy_outcome = ActivityExecutionOutcome.unsupported(FailureEvidence(
                                FailureCategory.OPERATOR_REVIEW, "ingress.admission-owner-missing",
                                "dynamic ingress requires its invocation admission owner"))
                        else:
                            legacy_outcome = self._adapter.execute_ingress(realization,
                                command_context=command_context)
                    else:
                        legacy_outcome = self._adapter.execute(realization)
                except Exception as error:  # noqa: BLE001 - adapter uncertainty.
                    legacy_outcome = ActivityExecutionOutcome.uncertain(
                        FailureEvidence(
                            FailureCategory.UNCERTAIN,
                            "adapter-result-unknown",
                            "adapter raised before a durable result was recorded",
                            BoundedEvidence.from_mapping(
                                {"exception_type": type(error).__name__}
                            ),
                        )
                    )
                legacy_outcome = self._record_outcome(
                    command,
                    planned,
                    legacy_outcome,
                )
                if legacy_outcome.kind is not EffectResultKind.SUCCEEDED:
                    classified = self._classify_current(
                        self._load_context(command)
                    )
                    if legacy_outcome.kind is EffectResultKind.UNSUPPORTED:
                        status = CoordinatorStatus.UNSUPPORTED
                    elif legacy_outcome.kind is EffectResultKind.UNCERTAIN:
                        status = CoordinatorStatus.UNCERTAIN
                    else:
                        status = CoordinatorStatus.FAILED
                    return ExecutionCoordinatorResult(
                        classified.run,
                        status,
                        attempted,
                        planned.activity_id.value,
                    )
            elif service_failure is None and selected_conflict is None and existing:
                assert attempt is not None
                if attempt.state.recovery_decision is not None:
                    selected_conflict = (
                        "effect attempt recovery requires explicit recovery authority"
                    )
                else:
                    reconciled: EffectAttemptFoldResult | None = None
                    try:
                        options = dict(command_context=command_context) if reconcile_prepared else {}
                        reconciled = self._reconciliation_service.execute(
                            ReconcileEffectAttempt(
                                context.request.identity.request_id,
                                attempt.state.identity,
                                command.authority,
                                command.fence,
                            ), **options,
                        )
                    except ExecutionInvocationDenied:
                        if not reconcile_prepared:
                            raise
                        return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                            attempted, planned.activity_id.value)
                    except ExecutionInvocationControlError:
                        raise
                    except EffectAttemptReconciliationNotFound:
                        service_failure = "not-found"
                        service_message = (
                            "effect attempt reconciliation truth was not found"
                        )
                    except EffectAttemptReconciliationConflict:
                        service_failure = "conflict"
                        service_message = (
                            "effect attempt reconciliation truth is invalid"
                        )
                    except EffectAttemptReconciliationDenied:
                        service_failure = "denied"
                        service_message = (
                            "effect attempt reconciliation authority is invalid"
                        )
                    if service_failure is None:
                        invalid_result = False
                        result_type = type(reconciled)
                        if result_type is NewlyFolded:
                            try:
                                reconciled = NewlyFolded(
                                    reconciled.attempt,
                                    reconciled.outcome_record,
                                )
                            except OperationsRecordError:
                                invalid_result = True
                        elif result_type is ExistingFold:
                            try:
                                reconciled = ExistingFold(
                                    reconciled.attempt,
                                    reconciled.outcome_record,
                                )
                            except OperationsRecordError:
                                invalid_result = True
                        else:
                            invalid_result = True
                        if invalid_result or (
                            reconciled.attempt.state.identity
                            != attempt.state.identity
                            or reconciled.attempt.state.request_fingerprint
                            != attempt.state.request_fingerprint
                        ):
                            selected_conflict = (
                                "effect attempt service result is invalid"
                            )
            elif service_failure is None and selected_conflict is None:
                assert attempt is not None
                assert intent is not None
                assert realization is not None
                request = runtime_effect_request_for_intent(
                    intent,
                    effect_id=attempt.original_start_event.event_id,
                    secret_resolution_grants=(),
                )
                if (self._permission_policy is not None and invocations is None and request.authority_ref is not None
                        and request.kind is RuntimeEffectKind.REALIZE_ACTIVITY):
                    from .runtime_effect_origins import unprepared_runtime_origin_supported
                    selected_runtime = _runtime_authority_for_request(realization, request)
                    origin, retained_runtime = self._original_runtime_selection(attempt.state.identity, intent)
                    if origin is not None:
                        if (origin.command != command_context.receipt or type(selected_runtime) is not RegisteredRuntimeAuthority
                                or replace(retained_runtime, status=selected_runtime.status) != selected_runtime):
                            raise ExecutionInvocationConflict()
                    elif (type(selected_runtime) is RegisteredRuntimeAuthority
                            and unprepared_runtime_origin_supported(intent, selected_runtime)):
                        raise ExecutionInvocationConflict()
                runtime_result = None
                uncertainty_reason = None
                cancelled = None
                if (type(request.operation) is CleanupConfigurationInstances
                        and not self._cleanup_dispatch_matches(attempt, realization, request)):
                    runtime_result = _unsupported_runtime_result(request,
                        "runtime.cleanup-registration-mismatch",
                        "cleanup dispatch registration differs from its committed reservation",
                        runtime_kind=request.runtime_kind)
                else:
                    try:
                        if invocations is None:
                            runtime_result = self._adapter.execute_runtime(realization, request)
                        else:
                            runtime_result = self._adapter.execute_runtime(realization, request, invocations=invocations)
                    except ExecutionInvocationDenied:
                        if invocations is None:
                            raise
                        if ordinary_verification:
                            try:
                                self._invocation_service.inspect_ordinary_verification(invocations)
                            except ExecutionInvocationDenied:
                                pass
                            else:
                                raise ExecutionInvocationConflict()
                        return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                            attempted, planned.activity_id.value)
                    except ExecutionInvocationControlError:
                        raise
                    except asyncio.CancelledError as error:
                        if invocations is None:
                            raise
                        cancelled = error
                        uncertainty_reason = "cancelled"
                    except Exception:  # noqa: BLE001 - provider faults become uncertainty.
                        uncertainty_reason = "exception"
                    else:
                        if type(runtime_result) is not RuntimeEffectResult:
                            uncertainty_reason = "invalid-result-type"
                        elif runtime_result.effect_id != request.effect_id:
                            uncertainty_reason = "effect-id-mismatch"
                if uncertainty_reason is not None:
                    runtime_result = _uncertain_runtime_result(
                        request, boundary="adapter", reason=uncertainty_reason,
                    )
                if invocations is not None:
                    try:
                        final = (self._invocation_service.inspect_ordinary_verification(invocations, runtime_result)
                            if ordinary_verification else self._invocation_service.inspect_runtime_dispatch(invocations))
                        if final.disposition is ExecutionInvocationDisposition.PLANNED:
                            raise ExecutionInvocationPlanned(final.invocation_id)
                        if final.disposition is ExecutionInvocationDisposition.DENIED:
                            raise ExecutionInvocationDenied(final.invocation_id)
                        if cancelled is None and final.outcome is ExecutionInvocationOutcome.PENDING:
                            raise ExecutionInvocationConflict(final.invocation_id)
                    except ExecutionInvocationDenied:
                        if cancelled is not None:
                            raise cancelled from None
                        return ExecutionCoordinatorResult(context.run, CoordinatorStatus.AUTHORIZATION_DENIED,
                            attempted, planned.activity_id.value)
                    except Exception:
                        if cancelled is not None:
                            raise cancelled from None
                        raise
                runtime_result = _admit_runtime_result(
                    request,
                    _admit_managed_installation_result(
                        realization, request, runtime_result,
                    ),
                )
                outcome = ExecutionEffectOutcome(
                    attempt.state.identity,
                    attempt.state.request_fingerprint,
                    runtime_result,
                )
                fold_command = FoldEffectAttempt(
                    request_id=context.request.identity.request_id,
                    transition=effect_outcome_transition(outcome),
                    authority=command.authority,
                    fence=command.fence,
                    failure=effect_outcome_failure(outcome),
                    outcome=outcome,
                )
                folded: EffectAttemptFoldResult | None = None
                try:
                    folded = self._fold_service.execute(fold_command)
                except EffectAttemptFoldNotFound:
                    service_failure = "not-found"
                    service_message = "effect attempt fold truth was not found"
                except EffectAttemptFoldConflict:
                    service_failure = "conflict"
                    service_message = "effect attempt fold truth is invalid"
                except EffectAttemptFoldDenied:
                    service_failure = "denied"
                    service_message = "effect attempt fold authority is invalid"
                except Exception:
                    if cancelled is not None:
                        raise cancelled from None
                    raise
                if cancelled is not None:
                    raise cancelled
                if service_failure is None:
                    invalid_result = False
                    result_type = type(folded)
                    if result_type is NewlyFolded:
                        try:
                            folded = NewlyFolded(
                                folded.attempt,
                                folded.outcome_record,
                            )
                        except OperationsRecordError:
                            invalid_result = True
                    elif result_type is ExistingFold:
                        try:
                            folded = ExistingFold(
                                folded.attempt,
                                folded.outcome_record,
                            )
                        except OperationsRecordError:
                            invalid_result = True
                    else:
                        invalid_result = True
                    if invalid_result or (
                        folded.attempt.state.identity
                        != attempt.state.identity
                        or folded.attempt.state.request_fingerprint
                        != attempt.state.request_fingerprint
                    ):
                        selected_conflict = "effect attempt service result is invalid"

            if service_failure == "not-found":
                raise ExecutionCoordinatorNotFound(service_message) from None
            if service_failure == "denied":
                raise ExecutionCoordinatorDenied(service_message) from None
            if service_failure == "conflict":
                selected_conflict = service_message
            if selected_conflict is not None:
                raise ExecutionCoordinatorConflict(selected_conflict)
        select_evidence_activity(None)
        context = self._load_context(command)
        guarded = self._guard_runtime_management(context, attempted, managed_execution=managed)
        if guarded is not None:
            return guarded
        current = self._classify_current(context, attempted)
        return ExecutionCoordinatorResult(
            current.run,
            CoordinatorStatus.PROGRESSED
            if current.status is CoordinatorStatus.PROGRESSED
            else current.status,
            attempted,
            current.activity_id,
        )

    def _guard_runtime_management(
        self,
        context: "_CoordinatorContext",
        effects_attempted: int,
        *,
        managed_execution: bool = False,
    ) -> ExecutionCoordinatorResult | None:
        if type(context) is _ConfigurationReplayContext:
            return None
        # A changed current capability cannot relabel a completed original run.
        if context.run.status is not ActivityRunStatus.RUNNING:
            return None
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
        sample_supported = True
        from control_plane_kit_operations.http_sample_execution import requires_http_sample_execution
        if (requires_http_sample_execution(context.plan_record)
                or context.plan_record.derivation_profile is PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1):
            try:
                from control_plane_kit_operations.http_sample_execution import require_http_sample_plan_support
                from control_plane_kit_operations.runtime_adapter_registration import require_http_sample_execution_support
                from control_plane_kit_operations.managed_verification_execution import require_managed_verification_plan_support
                from control_plane_kit_operations.runtime_adapter_registration import require_managed_verification_execution_support
                dispatcher = self._adapter.runtime if type(self._adapter) is ActivityExecutionDispatcher else self._adapter
                if (not managed_execution or self._permission_policy is None
                        or type(self._invocation_service) is not ExecutionInvocationService
                        or type(dispatcher) is not RuntimeInterpreterDispatcher):
                    raise ValueError
                registration = dispatcher.interpreters.get(RuntimeKind.DOCKER)
                mixed = context.plan_record.derivation_profile is PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1
                expected_registration = (self._invocation_service.managed_verification_registration if mixed
                    else self._invocation_service.http_sample_registration)
                if registration is not expected_registration:
                    raise ValueError
                support = (self._invocation_service.managed_verification_support if mixed
                    else self._invocation_service.http_sample_support)
                require_execution = require_managed_verification_execution_support if mixed else require_http_sample_execution_support
                require_execution(support, registration)
                require_plan = require_managed_verification_plan_support if mixed else require_http_sample_plan_support
                require_plan(workspace_id=context.request.identity.workspace_id,
                    plan=context.plan_record, current=context.base_graph, desired=context.desired_graph,
                    products=context.registered_products, runtime_authorities=context.runtime_authorities,
                    support=support)
            except Exception:
                sample_supported = False
        # Existing authoritative lifecycle states retain their classification.
        # The ordinary classifier can write completion/failure for RUNNING, so
        # unsupported material must be intercepted before calling it.
        unsupported_cleanup = (context.plan_record.derivation_profile not in (
            PlanDerivationProfile.CONFIGURATION_CLEANUP_V1, PlanDerivationProfile.CONFIGURATION_CLEANUP_V2)
            and any(type(activity.operation) is CleanupConfigurationInstances for activity in context.plan.activities))
        if (context.plan_record.derivation_profile in (
                PlanDerivationProfile.CONFIGURATION_CLEANUP_V1, PlanDerivationProfile.CONFIGURATION_CLEANUP_V2)
                and context.plan_record.cleanup_proposal is not None
                and len(context.plan.activities) == 1
                and type(context.plan.activities[0].operation) is CleanupConfigurationInstances):
            # Cleanup has its own approved topology and atomic ownership
            # protocol. Management deployment shape is not its capability test.
            return None
        has_health = any(
            type(activity.operation) in (ObserveManagementBootstrap, ObserveNodeHealth)
            for activity in context.plan.activities
        )
        if sample_supported and not unsupported_cleanup and (managed_execution or not has_health) and not runtime_management_execution_is_unsupported(
            DEFAULT_GRAPH_CODEC.decode(context.base_graph.graph_descriptor),
            DEFAULT_GRAPH_CODEC.decode(context.desired_graph.graph_descriptor),
            context.plan,
            registered_products=context.registered_products,
            derivation_profile=context.plan_record.derivation_profile,
        ):
            return None
        if context.projection.uncertain:
            return ExecutionCoordinatorResult(
                context.run, CoordinatorStatus.UNCERTAIN, effects_attempted,
                activity_id=context.projection.uncertain[0].activity_id,
            )
        if context.schedule.running:
            return ExecutionCoordinatorResult(
                context.run, CoordinatorStatus.IN_FLIGHT, effects_attempted,
                activity_id=context.schedule.running[0].activity_id.value,
            )
        return ExecutionCoordinatorResult(
            context.run, CoordinatorStatus.UNSUPPORTED, effects_attempted,
        )

    def _classify_current(
        self,
        context: "_CoordinatorContext",
        effects_attempted: int = 0,
    ) -> ExecutionCoordinatorResult:
        if type(context) is _ConfigurationReplayContext:
            return ExecutionCoordinatorResult(context.run, CoordinatorStatus.IN_FLIGHT,
                effects_attempted, context.original.identity.activity_id)
        return self._classify_journal(context.run, context.projection, context.schedule,
            context.authority, context.fence, effects_attempted)

    def _classify_journal(self, run, projection, schedule, authority, fence, effects_attempted):
        if run.status is ActivityRunStatus.CLAIMED:
            raise ExecutionCoordinatorConflict("activity run must be started")
        if run.status is ActivityRunStatus.PAUSED:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.BLOCKED,
                effects_attempted,
            )
        if run.status is ActivityRunStatus.SUCCEEDED:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.COMPLETED,
                effects_attempted,
            )
        if run.status is ActivityRunStatus.FAILED:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.FAILED,
                effects_attempted,
            )
        if run.status in {ActivityRunStatus.CANCELLED, ActivityRunStatus.COMPENSATING}:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.BLOCKED,
                effects_attempted,
            )
        if run.status is not ActivityRunStatus.RUNNING:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.BLOCKED,
                effects_attempted,
            )

        if projection.uncertain:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.UNCERTAIN,
                effects_attempted,
                activity_id=projection.uncertain[0].activity_id,
            )
        if schedule.failed:
            failed_activity_ids = [
                value.activity_id.value for value in schedule.failed
            ]
            failure_details = (
                {"activity_id": failed_activity_ids[0]}
                if failed_activity_ids[1:] == []
                else {}
            )
            failure = FailureEvidence(
                FailureCategory.TERMINAL,
                "activity-step-failed",
                "one or more planned activities failed",
                BoundedEvidence.from_mapping(failure_details),
            )
            try:
                result = self._lifecycle.execute(
                    FailActivityRun(
                        run.run_id,
                        authority,
                        fence,
                        IdempotencyKey(f"coordinator:{run.run_id}:fail"),
                        failure,
                    )
                )
                run = result.run
            except RunLifecycleConflict:
                run = self._fresh_run(run.run_id)
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.FAILED,
                effects_attempted,
            )
        if schedule.running:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.IN_FLIGHT,
                effects_attempted,
                activity_id=schedule.running[0].activity_id.value,
            )
        if schedule.successful:
            result = self._lifecycle.execute(
                CompleteActivityRun(
                    run.run_id,
                    authority,
                    fence,
                    IdempotencyKey(f"coordinator:{run.run_id}:complete"),
                    BoundedEvidence.from_mapping({"result": "all-activities-succeeded"}),
                )
            )
            return ExecutionCoordinatorResult(
                result.run,
                CoordinatorStatus.COMPLETED,
                effects_attempted,
            )
        if schedule.ready:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.PROGRESSED,
                effects_attempted,
                activity_id=schedule.ready[0].activity_id.value,
            )
        if schedule.blocked or schedule.waiting:
            return ExecutionCoordinatorResult(
                run,
                CoordinatorStatus.BLOCKED,
                effects_attempted,
            )
        return ExecutionCoordinatorResult(
            run,
            CoordinatorStatus.BLOCKED,
            effects_attempted,
        )

    def _record_step_event(
        self,
        command: ExecuteActivityRun,
        activity: PlannedActivity,
        kind: ActivityEventKind,
        evidence: BoundedEvidence | None = None,
        failure: FailureEvidence | None = None,
        observations: tuple[ObservationRecord, ...] = (),
        *, command_context: EffectCommandContext | None = None,
    ) -> ActivityEventRecord:
        now = self._clock()
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            request, run = _locked_request_and_run(stores, command)
            if run.status is not ActivityRunStatus.RUNNING:
                raise ExecutionCoordinatorConflict("run is not executable")
            _validate_observations(
                observations,
                workspace_id=request.identity.workspace_id,
            )
            if self._permission_policy is not None and kind is ActivityEventKind.STEP_STARTED:
                original = _require_execution_binding(stores, command_context,
                    request, run, command.authority, command.fence)
                decision = self._permission_policy.evaluate_in_unit_of_work(unit_of_work, original,
                    required_scopes=(PolicyScope.EXECUTION_OPERATE,))
                if not decision.allowed:
                    raise EffectPermissionDenied("current legacy start permission is unavailable")
            event = stores.execution.add_event(
                ActivityEventRecord(
                    event_id=self._id_factory(),
                    run_id=run.run_id,
                    ordinal=stores.execution.next_event_ordinal(run.run_id),
                    kind=kind,
                    occurred_at=now,
                    activity_id=activity.activity_id.value,
                    evidence=_step_evidence(
                        command.fence,
                        evidence or BoundedEvidence(),
                    ),
                    failure=failure,
                )
            )
            for observation in observations:
                stores.observed_state.put(observation)
            unit_of_work.commit()
            return event

    def _record_outcome(
        self,
        command: ExecuteActivityRun,
        activity: PlannedActivity,
        outcome: ActivityExecutionOutcome,
    ) -> ActivityExecutionOutcome:
        now = self._clock()
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            request, run = _locked_request_and_run(stores, command)
            if run.status is not ActivityRunStatus.RUNNING:
                raise ExecutionCoordinatorConflict("run is not executable")
            if any(
                observation.workspace_id != request.identity.workspace_id
                for observation in outcome.observations
            ):
                outcome = ActivityExecutionOutcome.uncertain(
                    FailureEvidence(
                        FailureCategory.UNCERTAIN,
                        "adapter-observation-workspace-mismatch",
                        "adapter returned observation evidence for a different workspace",
                    )
                )
            try:
                event_evidence = _step_evidence(command.fence, outcome.evidence)
            except OperationsRecordError:
                outcome = ActivityExecutionOutcome.uncertain(
                    FailureEvidence(
                        FailureCategory.UNCERTAIN,
                        "adapter-evidence-envelope-invalid",
                        "adapter evidence could not enter durable step history",
                    )
                )
                event_evidence = _step_evidence(command.fence, outcome.evidence)
            kind = _outcome_event_kind(outcome.kind)
            event = ActivityEventRecord(
                event_id=self._id_factory(),
                run_id=run.run_id,
                ordinal=stores.execution.next_event_ordinal(run.run_id),
                kind=kind,
                occurred_at=now,
                activity_id=activity.activity_id.value,
                evidence=event_evidence,
                failure=outcome.failure,
            )
            stores.execution.add_event(event)
            for observation in outcome.observations:
                stores.observed_state.put(observation)
            unit_of_work.commit()
            return outcome

    def _load_context(self, command: ExecuteActivityRun, *, material_activity_id=None) -> "_CoordinatorContext":
        failure = []
        acknowledged = False
        try:
            return self._load_context_read(command, material_activity_id=material_activity_id,
                preparation_failure=failure)
        except Exception as error:
            if not failure:
                raise
            acknowledged = error is failure[0]
        # Raising outside the handler keeps raw preparation/cleanup causes out of chaining.
        raise ExecutionCommandPreparationFailure(failure[0].category,
            preparation_exit_acknowledged=acknowledged)

    def _load_context_read(self, command: ExecuteActivityRun, *, material_activity_id=None,
            preparation_failure) -> "_CoordinatorContext":
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            from control_plane_kit_operations._configuration_preparation import _ACCOUNTING
            accounting = _ACCOUNTING.get()
            active = accounting is not None and accounting.active
            if active:
                accounting.refused_limit = None
            try:
                request, run = _locked_request_and_run(stores, command)
                if active:
                    return self._configuration_context(stores, command, request, run,
                        material_activity_id=material_activity_id)
            except (KeyError, ValueError, TypeError, AttributeError) as error:
                if not active:
                    raise
                from control_plane_kit_operations.configuration_preparation import ConfigurationEvidenceCapacityError
                category = "evidence-capacity" if isinstance(error, ConfigurationEvidenceCapacityError) else "material-unavailable"
                if category == "evidence-capacity" and accounting.refused_limit is not None:
                    category = "evidence-" + accounting.refused_limit
                preparation_failure.append(ExecutionCommandPreparationFailure(category))
            if active:
                raise preparation_failure[0]
            missing_plan = False
            try:
                plan_record = stores.activity_history.get_plan(run.plan_id)
            except KeyError:
                missing_plan = True
            if missing_plan:
                raise ExecutionCoordinatorNotFound("activity plan was not found")
            for projection_id, graph_id, label in (
                (
                    plan_record.base_realized_projection_id,
                    plan_record.base_graph_id,
                    "base",
                ),
                (
                    plan_record.desired_realized_projection_id,
                    plan_record.desired_graph_id,
                    "desired",
                ),
            ):
                if projection_id is not None:
                    continue
                missing_authored = False
                try:
                    authored = stores.graphs.get(graph_id)
                except KeyError:
                    missing_authored = True
                if missing_authored:
                    raise ExecutionCoordinatorNotFound(
                        "pinned graph was not found"
                    )
                if authored.workspace_id != request.identity.workspace_id:
                    raise ExecutionCoordinatorConflict(
                        f"{label} graph must match execution workspace"
                    )
            missing_projection = False
            try:
                base_graph = (
                    stores.realized_graphs.get(
                        plan_record.base_realized_projection_id
                    )
                    if plan_record.base_realized_projection_id is not None
                    else stores.realized_graphs.identity_for_authored(
                        request.identity.workspace_id,
                        plan_record.base_graph_id,
                    )
                )
                desired_graph = (
                    stores.realized_graphs.get(
                        plan_record.desired_realized_projection_id
                    )
                    if plan_record.desired_realized_projection_id is not None
                    else stores.realized_graphs.identity_for_authored(
                        request.identity.workspace_id,
                        plan_record.desired_graph_id,
                    )
                )
            except KeyError:
                missing_projection = True
            if missing_projection:
                raise ExecutionCoordinatorNotFound("pinned graph was not found")
            if any(node.configuration_artifacts
                    for pinned in (base_graph, desired_graph)
                    for node in DEFAULT_GRAPH_CODEC.decode(pinned.graph_descriptor).nodes.values()):
                try:
                    return self._configuration_context(stores, command, request, run,
                        material_activity_id=material_activity_id)
                except (KeyError, ValueError, TypeError, AttributeError):
                    pass
                raise ExecutionCoordinatorConflict("configuration material is unavailable")
            registered_products = stores.registered_products.list_active(
                request.identity.workspace_id
            )
            image_pull_authorities = stores.image_pull_authorities.list_active(
                request.identity.workspace_id
            )
            runtime_authorities = stores.runtime_authorities.list_active(
                request.identity.workspace_id
            )
            runtime_authority_deliveries = (
                stores.runtime_authority_deliveries.list_active(
                    request.identity.workspace_id
                )
            )
            ingress_authorities = stores.ingress_authorities.list_active(
                request.identity.workspace_id
            )
            ingress_resources = stores.ingress_resources.list_cloudflare(
                request.identity.workspace_id
            )
            generated_ingress_secrets = (
                stores.generated_ingress_secrets.list_for_workspace(
                    request.identity.workspace_id
                )
            )
            events = stores.execution.events_for_run(run.run_id)
        journal = activity_journal_events(events)
        projection = project_activity_journal(plan_record.plan, journal)
        schedule = derive_schedule(plan_record.plan, projection.state)
        return _CoordinatorContext(
            request=request,
            run=run,
            plan_record=plan_record,
            base_graph=base_graph,
            desired_graph=desired_graph,
            registered_products=registered_products,
            image_pull_authorities=image_pull_authorities,
            runtime_authorities=runtime_authorities,
            runtime_authority_deliveries=runtime_authority_deliveries,
            ingress_authorities=ingress_authorities,
            ingress_resources=ingress_resources,
            generated_ingress_secrets=generated_ingress_secrets,
            events=events,
            projection=projection,
            schedule=schedule,
            authority=command.authority,
            fence=command.fence,
        )

    def _configuration_context(self, stores, command, request, run, *, material_activity_id=None):
        from control_plane_kit_core.runtime_effects import RuntimeEffectKind
        (plan, base, desired), events, read = stores.configuration_preparation._snapshot(request, run)
        if run.plan_id != plan.plan_id or request.identity.plan_id != plan.plan_id:
            raise ExecutionCoordinatorConflict("configuration run must use the pinned activity plan")
        projection = project_activity_journal(plan.plan, activity_journal_events(events))
        schedule = derive_schedule(plan.plan, projection.state)
        common = dict(request=request, run=run, plan_record=plan, base_graph=base,
            desired_graph=desired, events=events, projection=projection, schedule=schedule,
            authority=command.authority, fence=command.fence)
        # Locating an in-flight original is pure. In particular, the ordinary
        # classifier is not called here: it can complete or fail the run.
        if (material_activity_id is None and run.status is ActivityRunStatus.RUNNING and not projection.uncertain
                and not schedule.failed and schedule.running):
            identity = EffectAttemptIdentity(RunId(run.run_id), schedule.running[0].activity_id.value, 1)
            try:
                original = stores.effect_attempt_intents.get(identity)
            except KeyError:
                original = None
            if original is not None and original.intent.kind is RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1:
                return _ConfigurationReplayContext(**common, original=original)
        selected = schedule.running or schedule.ready
        activity = plan.plan.activity(selected[0].activity_id) if selected else None
        if material_activity_id is not None:
            activity = plan.plan.activity(ActivityId(material_activity_id))
            if not is_native_connection_operation(activity.operation):
                raise ExecutionCoordinatorConflict("reobservation material requires a native activity")
        material = stores.configuration_preparation._material(stores, request, run, activity, read)
        context = _CoordinatorContext(**common,
            registered_products=material.registered_products,
            image_pull_authorities=material.image_pull_authorities,
            runtime_authorities=material.runtime_authorities,
            runtime_authority_deliveries=material.runtime_authority_deliveries,
            ingress_authorities=material.ingress_authorities,
            ingress_resources=material.ingress_resources,
            generated_ingress_secrets=material.generated_ingress_secrets)
        # Keep the existing unsupported/terminal classification ahead of
        # translation; this pure check neither completes nor fails the run.
        if (material_activity_id is None and activity is not None and run.status is ActivityRunStatus.RUNNING
                and not projection.uncertain and not schedule.failed
                and not runtime_management_execution_is_unsupported(
                    DEFAULT_GRAPH_CODEC.decode(base.graph_descriptor),
                    DEFAULT_GRAPH_CODEC.decode(desired.graph_descriptor), plan.plan,
                    registered_products=material.registered_products,
                    derivation_profile=plan.derivation_profile)):
            identity = EffectAttemptIdentity(RunId(run.run_id), activity.activity_id.value, 1)
            intent, _ = stores.configuration_preparation._proposal(stores, identity, material, activity, read)
            context = replace(context, configuration_intent=intent)
        return context

    def _fresh_run(self, run_id: str) -> ActivityRunRecord:
        with self._unit_of_work_factory() as unit_of_work:
            return _get_run(unit_of_work.stores, run_id)


@dataclass(frozen=True)
class _ConfigurationReplayContext:
    """Catalog-free pinned snapshot whose sole next boundary is observation."""
    request: ExecutionRequestRecord
    run: ActivityRunRecord
    plan_record: ActivityPlanRecord
    base_graph: RealizedGraphProjectionRecord
    desired_graph: RealizedGraphProjectionRecord
    events: tuple[ActivityEventRecord, ...]
    projection: SagaJournalProjection
    schedule: ExecutionSchedule
    authority: ExecutionWorkerAuthority
    fence: ExecutionLeaseFence
    original: object

    @property
    def plan(self):
        return self.plan_record.plan


@dataclass(frozen=True)
class _CoordinatorContext:
    request: ExecutionRequestRecord
    run: ActivityRunRecord
    plan_record: ActivityPlanRecord
    base_graph: RealizedGraphProjectionRecord
    desired_graph: RealizedGraphProjectionRecord
    registered_products: tuple[RegisteredProduct, ...]
    image_pull_authorities: tuple[RegisteredImagePullAuthority, ...]
    runtime_authorities: tuple[RegisteredRuntimeAuthority, ...]
    runtime_authority_deliveries: tuple[RegisteredRuntimeAuthorityDelivery, ...]
    ingress_authorities: tuple[RegisteredIngressAuthority, ...]
    ingress_resources: tuple[CloudflareOwnedIngressResource, ...]
    generated_ingress_secrets: tuple[GeneratedIngressSecretReference, ...]
    events: tuple[ActivityEventRecord, ...]
    projection: SagaJournalProjection
    schedule: ExecutionSchedule
    authority: ExecutionWorkerAuthority
    fence: ExecutionLeaseFence
    configuration_intent: RuntimeEffectIntent | None = None

    def __post_init__(self) -> None:
        workspace_id = self.request.identity.workspace_id
        if self.run.admission.request_id != self.request.identity.request_id:
            raise ExecutionCoordinatorConflict("run must belong to execution request")
        if self.request.claim is None or self.request.claim.fence != self.fence:
            raise ExecutionCoordinatorDenied(
                "worker does not own the execution request claim"
            )
        if self.authority.worker_id != self.fence.worker_id:
            raise ExecutionCoordinatorDenied(
                "worker does not own the execution request claim"
            )
        if self.run.plan_id != self.plan_record.plan_id:
            raise ExecutionCoordinatorConflict("run must use pinned activity plan")
        if self.request.identity.plan_id != self.plan_record.plan_id:
            raise ExecutionCoordinatorConflict("request must use pinned activity plan")
        if self.plan_record.base_graph_id != self.base_graph.source_authored_graph_id:
            raise ExecutionCoordinatorConflict(
                "base graph source must match activity plan"
            )
        if (
            self.plan_record.desired_graph_id
            != self.desired_graph.source_authored_graph_id
        ):
            raise ExecutionCoordinatorConflict(
                "desired graph source must match activity plan"
            )
        if (
            self.plan_record.base_realized_projection_id is not None
            and self.plan_record.base_realized_projection_id
            != self.base_graph.projection_id
        ):
            raise ExecutionCoordinatorConflict(
                "base realized projection must match activity plan"
            )
        if (
            self.plan_record.desired_realized_projection_id is not None
            and self.plan_record.desired_realized_projection_id
            != self.desired_graph.projection_id
        ):
            raise ExecutionCoordinatorConflict(
                "desired realized projection must match activity plan"
            )
        if self.base_graph.workspace_id != workspace_id:
            raise ExecutionCoordinatorConflict("base graph must match execution workspace")
        if self.desired_graph.workspace_id != workspace_id:
            raise ExecutionCoordinatorConflict("desired graph must match execution workspace")
        for product in self.registered_products:
            if product.workspace_id != workspace_id:
                raise ExecutionCoordinatorConflict("registered product must match workspace")
        for pull_authority in self.image_pull_authorities:
            if pull_authority.workspace_id != workspace_id:
                raise ExecutionCoordinatorConflict(
                    "registered image pull authority must match workspace"
                )
        for runtime_authority in self.runtime_authorities:
            if runtime_authority.workspace_id != workspace_id:
                raise ExecutionCoordinatorConflict(
                    "registered runtime authority must match workspace"
                )
        for runtime_authority_delivery in self.runtime_authority_deliveries:
            if runtime_authority_delivery.workspace_id != workspace_id:
                raise ExecutionCoordinatorConflict(
                    "registered runtime authority delivery must match workspace"
                )
        for ingress_authority in self.ingress_authorities:
            if ingress_authority.workspace_id != workspace_id:
                raise ExecutionCoordinatorConflict(
                    "registered ingress authority must match workspace"
                )
        for ingress_resource in self.ingress_resources:
            if ingress_resource.workspace_id != workspace_id:
                raise ExecutionCoordinatorConflict(
                    "owned ingress resource must match workspace"
                )
        for generated_ingress_secret in self.generated_ingress_secrets:
            if generated_ingress_secret.workspace_id != workspace_id:
                raise ExecutionCoordinatorConflict(
                    "generated ingress secret must match workspace"
                )

    @property
    def plan(self) -> ActivityPlan:
        return self.plan_record.plan

    def realization_context(
        self,
        activity: PlannedActivity,
        intent_event: ActivityEventRecord,
    ) -> ActivityRealizationContext:
        return ActivityRealizationContext(
            activity=activity,
            request=self.request,
            run=self.run,
            plan_record=self.plan_record,
            base_graph=self.base_graph,
            desired_graph=self.desired_graph,
            registered_products=self.registered_products,
            authority=self.authority,
            fence=self.fence,
            intent_event=intent_event,
            image_pull_authorities=self.image_pull_authorities,
            runtime_authorities=self.runtime_authorities,
            runtime_authority_deliveries=self.runtime_authority_deliveries,
            ingress_authorities=self.ingress_authorities,
            ingress_resources=self.ingress_resources,
            generated_ingress_secrets=self.generated_ingress_secrets,
        )


from control_plane_kit_operations.runtime_effects import (
    _runtime_effect_intent_for_context,
    required_secret_uses_for_runtime_effect,
    secret_authorization_command,
)
from control_plane_kit_operations.effect_attempt_reconciliation_interpreter import (
    EffectAttemptReconciliationService,
)


def _get_run(stores: Any, run_id: str) -> ActivityRunRecord:
    missing_run = False
    try:
        run = stores.execution.get_run(run_id)
    except KeyError:
        missing_run = True
    if missing_run:
        raise ExecutionCoordinatorNotFound("activity run was not found")
    return run


def _get_run_for_update(stores: Any, run_id: str) -> ActivityRunRecord:
    missing_run = False
    try:
        run = stores.execution.get_run_for_update(run_id)
    except KeyError:
        missing_run = True
    if missing_run:
        raise ExecutionCoordinatorNotFound("activity run was not found")
    return run


def _get_request(stores: Any, request_id: str) -> ExecutionRequestRecord:
    missing_request = False
    try:
        request = stores.execution.get_request(request_id)
    except KeyError:
        missing_request = True
    if missing_request:
        raise ExecutionCoordinatorNotFound("execution request was not found")
    return request


def _get_request_for_update(stores: Any, request_id: str) -> ExecutionRequestRecord:
    missing_request = False
    try:
        request = stores.execution.get_request_for_update(request_id)
    except KeyError:
        missing_request = True
    if missing_request:
        raise ExecutionCoordinatorNotFound("execution request was not found")
    return request


def _locked_request_and_run(
    stores: Any,
    command: ExecuteActivityRun,
) -> tuple[ExecutionRequestRecord, ActivityRunRecord]:
    locator_run = _get_run(stores, command.run_id)
    request = _get_request_for_update(stores, locator_run.admission.request_id)
    run = _get_run_for_update(stores, command.run_id)
    if run.admission.request_id != request.identity.request_id:
        raise ExecutionCoordinatorConflict("activity run request linkage changed")
    _require_worker_owns(request, command.authority, command.fence)
    return request, run


def _validate_observations(
    observations: tuple[ObservationRecord, ...],
    *,
    workspace_id: str,
) -> None:
    for observation in observations:
        if observation.workspace_id != workspace_id:
            raise ExecutionCoordinatorConflict(
                "adapter observation must match execution workspace"
            )


def _require_worker_owns(
    request: ExecutionRequestRecord,
    authority: ExecutionWorkerAuthority,
    fence: ExecutionLeaseFence,
) -> None:
    if PolicyScope.EXECUTION_OPERATE not in authority.scopes:
        raise ExecutionCoordinatorDenied("scope execution:operate is missing")
    if (
        request.status is not ExecutionRequestStatus.CLAIMED
        or request.claim is None
        or request.claim.fence != fence
        or authority.worker_id != fence.worker_id
    ):
        raise ExecutionCoordinatorDenied("worker does not own the execution request claim")


def _step_evidence(
    fence: ExecutionLeaseFence,
    details: BoundedEvidence,
) -> BoundedEvidence:
    return BoundedEvidence.from_mapping(
        {
            "claim_generation": fence.generation,
            "details": details.descriptor(),
        }
    )


def _outcome_event_kind(kind: EffectResultKind) -> ActivityEventKind:
    try:
        return {
            EffectResultKind.SUCCEEDED: ActivityEventKind.STEP_SUCCEEDED,
            EffectResultKind.FAILED: ActivityEventKind.STEP_FAILED,
            EffectResultKind.UNSUPPORTED: ActivityEventKind.STEP_UNSUPPORTED,
            EffectResultKind.UNCERTAIN: ActivityEventKind.STEP_UNCERTAIN,
        }[kind]
    except KeyError:
        raise ExecutionCoordinatorConflict("unsupported adapter outcome") from None


def _require_operate_scope(authority: ExecutionWorkerAuthority) -> None:
    if PolicyScope.EXECUTION_OPERATE not in authority.scopes:
        raise ExecutionCoordinatorDenied("scope execution:operate is missing")


def _uncertain_runtime_result(
    request: RuntimeEffectRequest,
    *,
    boundary: str,
    reason: str,
) -> RuntimeEffectResult:
    if type(request.operation) is CleanupConfigurationInstances:
        return _unknown_cleanup_result(request, ConfigurationCleanupReason.PROVIDER_UNCERTAIN)
    return RuntimeEffectResult.uncertain(
        request.effect_id,
        RuntimeEffectFailure(
            "runtime.provider-result-unknown",
            "runtime provider result could not be admitted",
            details={"boundary": boundary, "reason": reason},
        ),
    )


def _unsupported_runtime_result(
    request: RuntimeEffectRequest,
    code: str,
    message: str,
    *,
    runtime_kind: RuntimeKind | None = None,
) -> RuntimeEffectResult:
    if type(request.operation) is CleanupConfigurationInstances:
        return _unknown_cleanup_result(request, ConfigurationCleanupReason.NOT_ATTEMPTED)
    details: dict[str, object] = {
        "activity_id": request.activity_id.value,
        "operation": type(request.operation).__name__,
    }
    if runtime_kind is not None:
        details["runtime_kind"] = runtime_kind.value
    return RuntimeEffectResult.unsupported(
        request.effect_id,
        RuntimeEffectFailure(
            code,
            message,
            details,
        )
    )


def _unknown_cleanup_result(request, reason):
    return configuration_cleanup_result(request, ConfigurationCleanupOutcomeSet(tuple(
        ConfigurationCleanupOutcome(ref, ConfigurationCleanupStatus.UNKNOWN, reason)
        for ref in request.operation.instances)))


def _admit_runtime_result(request, result):
    try:
        secret_installation_receipt_for_result(request, result)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return _uncertain_runtime_result(request,
            boundary="secret-installation", reason="receipt-unavailable")
    if type(request.operation) is CleanupConfigurationInstances:
        try:
            configuration_cleanup_outcomes(request, result)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return _unknown_cleanup_result(request, ConfigurationCleanupReason.PROVIDER_UNCERTAIN)
    return result


def _admit_managed_installation_result(context, request, result):
    from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
    if (
        type(context) is not ActivityRealizationContext
        or context.plan_record.derivation_profile
        not in (*PlanDerivationProfile.managed_updates(), PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1,
            PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
            PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1)
        or type(request.operation) is not ReconcileNode
        or result.kind is not EffectResultKind.SUCCEEDED
    ):
        return result
    try:
        correlation = configuration_invocation_correlation_for_request(request)
        receipt = configuration_installation_receipt_for_result(correlation, result)
        _require_replaced_installation(context.plan_record, request, receipt)
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return _uncertain_runtime_result(
            request,
            boundary="managed-installation",
            reason="replacement-receipt-unavailable",
        )
    return result


def _required_text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise InvalidOperationCommand(f"{field} must not be empty")


def _require_run_id(value: object) -> None:
    try:
        RunId(value)  # type: ignore[arg-type]
    except ValueError:
        valid = False
    else:
        valid = True
    if not valid:
        raise InvalidOperationCommand("run_id is malformed")
