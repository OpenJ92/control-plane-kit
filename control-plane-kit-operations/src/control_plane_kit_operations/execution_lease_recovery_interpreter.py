"""Transactional interpreter for the execution-lease recovery language."""

from __future__ import annotations

import dataclasses
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any, Callable, Mapping

from control_plane_kit_core.identity import IdentityContractError, PrincipalIdentity, PrincipalKind, TrustedCommandContext
from control_plane_kit_core.operations import RunId
from control_plane_kit_core.operations.lifecycle import (
    ActivityEventKind,
    ActivityRunStatus,
    ExecutionRequestStatus,
    LifecycleOperationKind,
    RecoveryDecisionKind,
    RecoveryScope,
)
from control_plane_kit_core.planning import ExecutionSchedule
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations._execution_lease_recovery_support import (
    _CONSEQUENCE_KIND,
    locked_recovery_approval,
    require_recovery_eligible_journal,
    require_replay_run_evolution,
)
from control_plane_kit_operations.execution_lease_recovery import (
    AbandonExpiredExecutionClaim,
    ExecutionLeaseRecoveryCommand,
    ExecutionLeaseRecoveryResult,
    RecoveryAuthority,
    RenewActiveExecutionClaim,
    RenewExpiredExecutionClaim,
    TakeOverExpiredExecutionClaim,
)
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict
from control_plane_kit_operations.health_reobservation import verified_observation_links, verified_observation_settlement
from control_plane_kit_operations.lifecycle import (
    _require_receiver_execution_permission,
    ExecutionLeaseDuration,
    RunLifecycleConflict,
    RunLifecycleDenied,
    RunLifecycleIdempotencyConflict,
    RunLifecycleNotFound,
)
from control_plane_kit_operations.records import (
    ActivityEventRecord,
    ActivityPlanRecord,
    ActivityRunRecord,
    ClaimIdentity,
    ExecutionLeaseRecoveryEvidence,
    ExecutionRequestRecord,
    OperationActionRecord,
    OperationSessionStatus,
    OperationsRecordError,
)
from control_plane_kit_operations.workspace_permissions import (
    WorkspacePermissionDenied, current_workspace_context, permission_fingerprint,
)
from control_plane_kit_operations.workflows import IdempotencyKey


class ExecutionLeaseRecoveryCommandService:
    """Interpret one admitted recovery command as one atomic transaction."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], Any],
        *,
        id_factory: Callable[[], str],
        installation_id: str | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._id_factory = id_factory
        self._installation_id = installation_id

    def execute(
        self,
        command: ExecutionLeaseRecoveryCommand,
    ) -> ExecutionLeaseRecoveryResult:
        _require_scope(command)
        fingerprint = command.intent_fingerprint()
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            locator = _request(stores, command.request_id)
            history = stores.activity_history
            history.lock_action_idempotency(
                locator.identity.session_id,
                command.idempotency_key.value,
            )
            existing = _action_for_idempotency(
                history,
                locator.identity.session_id,
                command.idempotency_key.value,
            )
            if existing is not None:
                if existing.intent_fingerprint != fingerprint:
                    raise RunLifecycleIdempotencyConflict(
                        "idempotency key was reused with different recovery intent"
                    )
                result = _replay(stores, command, locator, existing)
                unit_of_work.commit()
                return result

            checkpoint = _inspect_claim(stores, locator, command.retained_run_id.value, command.expected_fence, _decision_kind(command))
            result = self._record(stores, checkpoint, command)
            unit_of_work.commit()
            return result

    def preview(self, context, *, run_id):
        """Inspect the exact settled checkpoint and return no dispatch authority."""
        with self._unit_of_work_factory() as unit:
            stores = unit.stores
            if type(context) is not TrustedCommandContext:
                raise WorkspacePermissionDenied("lease renewal requires a verified workspace identity")
            stores.graphs.lock_receiver_lifecycle(context.workspace_id)
            caller = _workspace_caller(stores, self._installation_id, context, PolicyScope.INSTANCE_WORKSPACE_READ)
            run, locator = _workspace_target(stores, context.workspace_id, run_id)
            try:
                checkpoint = _workspace_checkpoint(stores, locator, run)
            except RunLifecycleConflict as exc:
                return {"run_id": run_id, "eligible": False, "reason": _refusal_reason(exc)}
            return _proposal(checkpoint, caller.installation)

    def confirm(self, context, *, run_id, proposal_fingerprint, idempotency_key):
        """Check the exact preview again and atomically record one renewal."""
        if type(proposal_fingerprint) is not str or not re.fullmatch("[0-9a-f]{64}", proposal_fingerprint):
            raise ValueError("invalid lease renewal proposal fingerprint")
        _require_key(idempotency_key)
        with self._unit_of_work_factory() as unit:
            stores = unit.stores
            caller = _workspace_caller(stores, self._installation_id, context, PolicyScope.RECOVERY_RENEW_CLAIM,
                                       for_update=False)
            run, locator = _workspace_target(stores, context.workspace_id, run_id)
            key = caller.command_key(idempotency_key)
            history = stores.activity_history
            history.lock_action_idempotency(locator.identity.session_id, key.value)
            stores.graphs.lock_receiver_lifecycle(context.workspace_id)
            _workspace_caller(stores, caller.installation, context, PolicyScope.RECOVERY_RENEW_CLAIM)
            existing = history.action_for_idempotency(locator.identity.session_id, key.value)
            if existing is not None:
                receipt, previous_fence = _workspace_receipt(stores, existing, caller, locator, run)
                replay = caller.command(locator, run, previous_fence, proposal_fingerprint, key)
                if replay.intent_fingerprint() != existing.intent_fingerprint:
                    raise RunLifecycleIdempotencyConflict("confirmation differs from the recorded renewal")
                return receipt
            checkpoint = _workspace_checkpoint(stores, locator, run)
            if _proposal(checkpoint, caller.installation)["proposal_fingerprint"] != proposal_fingerprint:
                raise RunLifecycleConflict("the lease renewal proposal has changed")
            command = caller.command(locator, run, checkpoint.request.claim.fence, proposal_fingerprint, key)
            binding = caller.confirmation(locator.identity.workspace_id, proposal_fingerprint)
            result = self._record(stores, checkpoint, command, confirmation=binding)
            receipt = _receipt_fields(result.request, run, result.action, result.decision_event, result.consequence_event)
            unit.commit()
            return receipt

    def receipt(self, context, *, run_id, action_id):
        """Read the operator's existing receipt independently of the current fence."""
        _require_key(action_id, 512)
        with self._unit_of_work_factory() as unit:
            stores = unit.stores
            caller = _workspace_caller(stores, self._installation_id, context, PolicyScope.INSTANCE_WORKSPACE_READ)
            run, locator = _workspace_target(stores, context.workspace_id, run_id)
            action = stores.activity_history.workspace_lease_action(
                action_id, session_id=locator.identity.session_id, run_id=run_id, actor=caller.identity,
                installation=caller.installation, workspace=context.workspace_id, key_prefix=caller.key_prefix)
            receipt, _ = _workspace_receipt(stores, action, caller, locator, run)
            return receipt

    def _record(self, stores, checkpoint, command, *, confirmation=None):
        history = stores.activity_history
        guard, request, run = checkpoint.guard, checkpoint.request, checkpoint.run
        first_event_ordinal = stores.execution.next_event_ordinal(run.run_id)
        action_ordinal = history.next_action_ordinal(
            request.identity.session_id
        )
        result = self._plan_result(
            command,
            request,
            run,
            observed_at=checkpoint.observed_at,
            first_event_ordinal=first_event_ordinal,
            action_ordinal=action_ordinal,
            confirmation=confirmation,
        )
        persisted = _persist_claim(stores, command, result)
        if persisted != result.request:
            raise RunLifecycleConflict("execution claim changed during recovery")
        if stores.execution.add_event(result.decision_event) != result.decision_event:
            raise RunLifecycleConflict("recovery decision event was not preserved")
        if stores.execution.add_event(result.consequence_event) != result.consequence_event:
            raise RunLifecycleConflict("recovery consequence event was not preserved")
        if history.add_action(result.action) != result.action:
            raise RunLifecycleConflict("recovery action was not preserved")
        if guard is not None:
            locked_recovery_approval(stores, result.request)
            _require_receiver_execution_permission(stores, result.request, guard)
        return result

    def _plan_result(
        self,
        command: ExecutionLeaseRecoveryCommand,
        request: ExecutionRequestRecord,
        run: ActivityRunRecord,
        *,
        observed_at: str,
        first_event_ordinal: int,
        action_ordinal: int,
        confirmation=None,
    ) -> ExecutionLeaseRecoveryResult:
        prior_fence = command.expected_fence
        replacement_fence = _replacement_fence(command)
        planned_request = _planned_request(
            request,
            command,
            replacement_fence,
            observed_at,
        )
        recovery = ExecutionLeaseRecoveryEvidence(
            _decision_kind(command),
            command.retained_run_id,
            prior_fence,
            replacement_fence,
        )
        decision_event = ActivityEventRecord(
            self._id_factory(),
            run.run_id,
            first_event_ordinal,
            ActivityEventKind.RECOVERY_DECISION_RECORDED,
            observed_at,
            recovery=recovery,
        )
        consequence_event = ActivityEventRecord(
            self._id_factory(),
            run.run_id,
            first_event_ordinal + 1,
            _CONSEQUENCE_KIND[recovery.decision_kind],
            observed_at,
        )
        payload = _action_payload(planned_request, run, decision_event, consequence_event, command)
        if confirmation is not None:
            payload["workspace_confirmation"] = confirmation
        action = OperationActionRecord(
            self._id_factory(),
            request.identity.session_id,
            action_ordinal,
            LifecycleOperationKind.RECORD_RECOVERY_DECISION,
            command.authority.actor_id,
            payload,
            observed_at,
            command.idempotency_key.value,
            command.intent_fingerprint(),
        )
        return _result(
            planned_request,
            run,
            decision_event,
            consequence_event,
            action,
        )


@dataclasses.dataclass(frozen=True)
class _WorkspaceCaller:
    installation: str
    identity: PrincipalIdentity
    key_prefix: str

    def command_key(self, idempotency_key):
        return IdempotencyKey(self.key_prefix + sha256(idempotency_key.encode()).hexdigest())

    def confirmation(self, workspace, fingerprint):
        return {"installation_id": self.installation, "workspace_id": workspace,
                "actor": self.identity.descriptor(), "proposal_fingerprint": fingerprint}

    def command(self, request, run, fence, fingerprint, key):
        reference = permission_fingerprint(self.confirmation(request.identity.workspace_id, fingerprint))
        return RenewExpiredExecutionClaim(
            request.identity.request_id, RunId(run.run_id), fence,
            RecoveryAuthority(self.identity.subject_id, reference, (RecoveryScope.RENEW_CLAIM,)),
            ExecutionLeaseDuration(600), key,
        )


def _require_key(value, maximum=200):
    if (type(value) is not str or not value.strip() or len(value.encode()) > maximum
            or any(ord(char) < 32 for char in value)):
        raise ValueError("invalid lease renewal identifier")


def _workspace_caller(stores, configured_installation, context, scope, *, for_update=True):
    if type(context) is not TrustedCommandContext:
        raise WorkspacePermissionDenied("lease renewal requires a verified workspace identity")
    actor = context.principal.identity
    if scope is PolicyScope.RECOVERY_RENEW_CLAIM and actor.kind is not PrincipalKind.OPERATOR:
        raise WorkspacePermissionDenied("lease renewal requires an operator")
    enrollment = stores.workspace_permissions.installation_receipt()
    if enrollment is None or configured_installation not in (None, enrollment.installation_id):
        raise WorkspacePermissionDenied("workspace permission installation is unavailable")
    installation = enrollment.installation_id
    workspace = context.workspace_id
    record = stores.workspace_permissions.get(installation, workspace, actor, for_update=for_update)
    try:
        current = current_workspace_context(actor, workspace, record, context.granted_scopes)
    except IdentityContractError:
        raise WorkspacePermissionDenied("workspace renewal permission is unavailable") from None
    if scope not in current.granted_scopes:
        raise WorkspacePermissionDenied("workspace renewal permission is unavailable")
    binding = permission_fingerprint({"installation": installation, "workspace": workspace, "actor": actor.descriptor()})
    return _WorkspaceCaller(installation, actor, "lease-renewal:" + binding + ":")


def _workspace_target(stores, workspace, run_id):
    _require_key(run_id, 512)
    try:
        run = stores.execution.get_run(run_id, workspace_id=workspace)
        request = stores.execution.get_request(run.admission.request_id)
    except KeyError:
        raise RunLifecycleNotFound("workspace run was not found") from None
    if request.identity.workspace_id != workspace or request.identity.plan_id != run.plan_id:
        raise RunLifecycleNotFound("workspace run was not found")
    return run, request


def _workspace_checkpoint(stores, locator, run):
    if locator.claim is None or run.status is not ActivityRunStatus.RUNNING:
        raise RunLifecycleConflict("run is not awaiting a between-activity renewal")
    checkpoint = _inspect_claim(stores, locator, run.run_id, locator.claim.fence,
                                RecoveryDecisionKind.RENEW_EXPIRED_CLAIM)
    if checkpoint.schedule is None:
        raise RunLifecycleConflict("run is not awaiting a between-activity renewal")
    return checkpoint


def _refusal_reason(error):
    return {
        "renewal requires a settled activity boundary": "activity-boundary-unsettled",
        "expired execution claim remains active": "lease-active",
        "run still has unresolved execution work": "unsettled-effects",
        "the approved graph selection changed": "graph-selection-changed",
        "run is not awaiting a between-activity renewal": "run-not-running",
        "fresh execution permission is unavailable": "execution-conditions-changed",
    }.get(str(error), "checkpoint-ineligible")


def _proposal(checkpoint, installation):
    request, plan = checkpoint.request, checkpoint.plan
    completed, ready = checkpoint.schedule.succeeded, checkpoint.schedule.ready
    last_event = checkpoint.events[-1]
    value = {
        "eligible": True, "installation_id": installation,
        "workspace_id": request.identity.workspace_id, "request_id": request.identity.request_id,
        "run_id": checkpoint.run.run_id, "plan_id": plan.plan_id,
        "approval_request_id": request.approval_request_id, "approval_decision_id": request.approval_decision_id,
        "base_graph_id": plan.base_graph_id, "base_projection_id": plan.base_realized_projection_id,
        "desired_graph_id": plan.desired_graph_id, "desired_projection_id": plan.desired_realized_projection_id,
        "desired_revision": plan.desired_graph_revision, "worker_id": request.claim.worker_id,
        "generation": request.claim.generation, "lease_expires_at": request.claim.lease_expires_at,
        "checkpoint_ordinal": last_event.ordinal, "checkpoint_event_id": last_event.event_id,
        "completed_count": len(completed), "ready_count": len(ready),
        "completed_activity_ids": [step.activity_id.value for step in completed[:32]],
        "ready_activity_ids": [step.activity_id.value for step in ready[:32]],
        "lease_duration_seconds": 600,
    }
    return {**value, "proposal_fingerprint": permission_fingerprint(value)}


def _workspace_receipt(stores, action, caller, request, run):
    # Historical, exact records remain readable after a further renewal or completion.
    if (action is None or action.action_type is not LifecycleOperationKind.RECORD_RECOVERY_DECISION
            or action.session_id != request.identity.session_id or action.actor_id != caller.identity.subject_id
            or not re.fullmatch(caller.key_prefix + "[0-9a-f]{64}", action.idempotency_key or "")
            or action.payload.get("retained_run_id") != run.run_id
            or action.payload.get("execution_request_id") != request.identity.request_id):
        raise RunLifecycleNotFound("workspace lease renewal receipt was not found")
    binding = action.payload.get("workspace_confirmation")
    if (not isinstance(binding, Mapping) or binding.get("actor") != caller.identity.descriptor()
            or binding.get("workspace_id") != request.identity.workspace_id
            or binding.get("installation_id") != caller.installation):
        raise RunLifecycleNotFound("workspace lease renewal receipt was not found")
    fingerprint = binding.get("proposal_fingerprint")
    if type(fingerprint) is not str or not re.fullmatch("[0-9a-f]{64}", fingerprint):
        raise RunLifecycleConflict("the recorded lease renewal evidence has changed")
    decision = _event(stores, action.payload.get("decision_event_id"))
    consequence = _event(stores, action.payload.get("consequence_event_id"))
    recovery = decision.recovery
    if (decision.run_id != run.run_id or consequence.run_id != run.run_id
            or decision.kind is not ActivityEventKind.RECOVERY_DECISION_RECORDED
            or consequence.kind is not ActivityEventKind.REQUEST_CLAIM_RENEWED
            or consequence.ordinal != decision.ordinal + 1
            or decision.occurred_at != action.created_at or consequence.occurred_at != action.created_at
            or recovery is None or recovery.retained_run_id.value != run.run_id
            or recovery.decision_kind is not RecoveryDecisionKind.RENEW_EXPIRED_CLAIM
            or recovery.replacement_fence is None):
        raise RunLifecycleConflict("the recorded lease renewal evidence has changed")
    original = caller.command(request, run, recovery.prior_fence, fingerprint, IdempotencyKey(action.idempotency_key))
    expected = _action_payload(request, run, decision, consequence, original)
    expected["workspace_confirmation"] = caller.confirmation(request.identity.workspace_id, fingerprint)
    if action.payload != expected or action.intent_fingerprint != original.intent_fingerprint():
        raise RunLifecycleConflict("the recorded lease renewal evidence has changed")
    return _receipt_fields(request, run, action, decision, consequence), recovery.prior_fence


def _receipt_fields(request, run, action, decision, consequence):
    recovery = decision.recovery
    return {
        "action_id": action.action_id, "workspace_id": request.identity.workspace_id,
        "request_id": request.identity.request_id, "plan_id": run.plan_id, "run_id": run.run_id,
        "worker_id": recovery.prior_fence.worker_id, "previous_generation": recovery.prior_fence.generation,
        "generation": recovery.replacement_fence.generation, "decided_at": decision.occurred_at,
        "decision_event_id": decision.event_id, "consequence_event_id": consequence.event_id,
    }


@dataclasses.dataclass(frozen=True)
class _RecoveryCheckpoint:
    guard: Any
    request: ExecutionRequestRecord
    run: ActivityRunRecord
    plan: ActivityPlanRecord
    events: tuple[ActivityEventRecord, ...]
    schedule: ExecutionSchedule | None
    observed_at: str


def _settled_allocations(stores, workspace_id, plan, events):
    """Only provider-backed successes from the already verified journal count."""
    from control_plane_kit_core.planning import AllocatePublicIngress

    allocations = {a.activity_id.value for a in plan.plan.activities if type(a.operation) is AllocatePublicIngress}
    successes = set()
    for event in events:
        if event.kind is not ActivityEventKind.STEP_SUCCEEDED or event.activity_id not in allocations:
            continue
        try:
            start, = (e for e in events if e.activity_id == event.activity_id and e.kind is ActivityEventKind.STEP_STARTED)
            stores.ingress_invocations.require_settled_allocation(stores, workspace_id, start, event)
        except (ExecutionInvocationConflict, KeyError, ValueError):
            raise RunLifecycleConflict("run still has unresolved execution work") from None
        successes.add(event.event_id)
    return frozenset(successes)


def _inspect_claim(stores, locator, run_id, fence, kind):
    guard = (stores.graphs.lock_receiver_lifecycle(locator.identity.workspace_id)
             if kind is not RecoveryDecisionKind.ABANDON_EXPIRED_CLAIM else None)
    request = _request_for_update(stores, locator.identity.request_id)
    run = _latest_run_for_update(stores, locator.identity.request_id)
    session = _open_session(stores.activity_history, locator.identity.session_id)
    _require_locked_identity(run_id, locator, request, run, session.session_id)
    _require_first_state(kind, fence, request, run)
    _, _, plan = locked_recovery_approval(
        stores,
        request,
    )
    if guard is not None:
        _require_receiver_execution_permission(stores, request, guard)
    events = _events_for_run(stores, run.run_id)
    proof = verified_observation_settlement(stores, request, run, plan, events)
    schedule = require_recovery_eligible_journal(kind, fence, run, plan, events, observation_fences=proof.links)
    if kind is RecoveryDecisionKind.RENEW_EXPIRED_CLAIM and run.status is ActivityRunStatus.RUNNING:
        workspace = stores.workspaces.get(request.identity.workspace_id)
        if (plan.base_lineage is None or plan.desired_lineage is None
                or workspace.current_lineage != plan.base_lineage
                or workspace.desired_lineage != plan.desired_lineage
                or workspace.desired_graph_revision != plan.desired_graph_revision):
            raise RunLifecycleConflict("the approved graph selection changed")
        allocations = _settled_allocations(stores, request.identity.workspace_id, plan, events)
        if not stores.execution.effects_settled_for_lease_renewal(
                run.run_id, allocations=allocations, covered=proof.covered, unsent=proof.unsent):
            raise RunLifecycleConflict("run still has unresolved execution work")
    observation = stores.execution.observe_request_lease_for_update(
        request.identity.request_id
    )
    if observation.request != request:
        raise RunLifecycleConflict("execution request changed before recovery")
    _require_expiry(kind, observation.expired)

    return _RecoveryCheckpoint(guard, request, run, plan, events, schedule, observation.observed_at)


def _replay(
    stores: Any,
    command: ExecutionLeaseRecoveryCommand,
    locator: ExecutionRequestRecord,
    action: OperationActionRecord,
) -> ExecutionLeaseRecoveryResult:
    request = _request_for_update(stores, command.request_id)
    run = _run_for_request_for_update(
        stores,
        command.request_id,
        command.retained_run_id.value,
    )
    if (
        locator.identity != request.identity
        or run.run_id != command.retained_run_id.value
        or action.session_id != request.identity.session_id
        or action.idempotency_key != command.idempotency_key.value
        or action.actor_id != command.authority.actor_id
    ):
        raise RunLifecycleConflict("persisted recovery identity changed")
    require_replay_run_evolution(
        stores,
        request,
        run,
    )
    _, _, plan = locked_recovery_approval(stores, request)
    payload = action.payload
    if not isinstance(payload, Mapping):
        raise RunLifecycleConflict("persisted recovery action is malformed")
    decision_id = payload.get("decision_event_id")
    consequence_id = payload.get("consequence_event_id")
    if type(decision_id) is not str or type(consequence_id) is not str:
        raise RunLifecycleConflict("persisted recovery action is malformed")
    decision_event = _event(stores, decision_id)
    consequence_event = _event(stores, consequence_id)
    if isinstance(command, RenewExpiredExecutionClaim):
        events = _events_for_run(stores, run.run_id)
        before = tuple(event for event in events if event.ordinal < decision_event.ordinal)
        failed_before_renewal = any(event.kind is ActivityEventKind.RUN_FAILED for event in before)
        if failed_before_renewal and run.status is not ActivityRunStatus.FAILED:
            raise RunLifecycleConflict("failed renewal run history changed")
        if not failed_before_renewal:
            # Today's run may have completed. Validate the exact running prefix
            # that authorized the renewal, without consulting later successes.
            checkpoint = dataclasses.replace(run, status=ActivityRunStatus.RUNNING, settled_at=None)
            links = verified_observation_links(stores, request, checkpoint, plan, before)
            require_recovery_eligible_journal(_decision_kind(command), command.expected_fence,
                                              checkpoint, plan, before, observation_fences=links)
    result = _result(
        request,
        run,
        decision_event,
        consequence_event,
        action,
        replayed=True,
    )
    _require_replay_command(command, result)
    return result


def _persist_claim(
    stores: Any,
    command: ExecutionLeaseRecoveryCommand,
    result: ExecutionLeaseRecoveryResult,
) -> ExecutionRequestRecord:
    if isinstance(command, AbandonExpiredExecutionClaim):
        persisted = stores.execution.abandon_request_claim(
            command.request_id,
            expected_fence=command.expected_fence,
            observed_at=result.decision_event.occurred_at,
        )
    else:
        replacement = result.decision_event.recovery.replacement_fence
        assert replacement is not None
        persisted = stores.execution._rotate_request_claim(
            command.request_id,
            expected_fence=command.expected_fence,
            replacement_fence=replacement,
            observed_at=result.decision_event.occurred_at,
            lease_duration_seconds=command.lease_duration.seconds,
        )
    if persisted is None:
        raise RunLifecycleConflict("execution claim changed during recovery")
    return persisted


def _require_scope(command: ExecutionLeaseRecoveryCommand) -> None:
    required = {
        RecoveryDecisionKind.RENEW_ACTIVE_CLAIM: RecoveryScope.RENEW_CLAIM,
        RecoveryDecisionKind.RENEW_EXPIRED_CLAIM: RecoveryScope.RENEW_CLAIM,
        RecoveryDecisionKind.TAKE_OVER_EXPIRED_CLAIM: RecoveryScope.TAKE_OVER_CLAIM,
        RecoveryDecisionKind.ABANDON_EXPIRED_CLAIM: RecoveryScope.ABANDON_CLAIM,
    }[_decision_kind(command)]
    if required not in command.authority.scopes:
        raise RunLifecycleDenied("required recovery scope is missing")


def _require_locked_identity(
    run_id: str,
    locator: ExecutionRequestRecord,
    request: ExecutionRequestRecord,
    run: ActivityRunRecord,
    session_id: str,
) -> None:
    if (
        locator.identity != request.identity
        or request.identity.session_id != session_id
        or run.admission.request_id != request.identity.request_id
        or run.plan_id != request.identity.plan_id
        or run.run_id != run_id
    ):
        raise RunLifecycleConflict("recovery target identity changed")


def _require_first_state(
    kind: RecoveryDecisionKind,
    fence: ExecutionLeaseFence,
    request: ExecutionRequestRecord,
    run: ActivityRunRecord,
) -> None:
    if request.status is not ExecutionRequestStatus.CLAIMED or request.claim is None:
        raise RunLifecycleConflict("execution request is not claimed")
    if request.claim.fence != fence:
        raise RunLifecycleConflict("execution claim fence changed")
    if request.claim.fence.generation >= 2**63 - 1:
        raise RunLifecycleConflict("execution claim generation is exhausted")
    if kind is RecoveryDecisionKind.RENEW_EXPIRED_CLAIM and run.status is ActivityRunStatus.RUNNING:
        if run.started_at is None or run.settled_at is not None:
            raise RunLifecycleConflict("running lease renewal requires an open run")
        return
    expected_run_status = (
        ActivityRunStatus.CLAIMED
        if kind is RecoveryDecisionKind.RENEW_ACTIVE_CLAIM
        else ActivityRunStatus.FAILED
    )
    if run.status is not expected_run_status:
        raise RunLifecycleConflict("retained run status rejects recovery")
    if expected_run_status is ActivityRunStatus.FAILED and (
        run.started_at is None or run.settled_at is not None
    ):
        raise RunLifecycleConflict("failed retained run is not recoverable")


def _require_expiry(
    kind: RecoveryDecisionKind,
    expired: bool,
) -> None:
    if kind is RecoveryDecisionKind.RENEW_ACTIVE_CLAIM:
        if expired:
            raise RunLifecycleConflict("active execution claim has expired")
    elif not expired:
        raise RunLifecycleConflict("expired execution claim remains active")


def _require_replay_command(
    command: ExecutionLeaseRecoveryCommand,
    result: ExecutionLeaseRecoveryResult,
) -> None:
    recovery = result.decision_event.recovery
    assert recovery is not None
    if (
        recovery.decision_kind is not _decision_kind(command)
        or recovery.prior_fence != command.expected_fence
        or recovery.replacement_fence != _replacement_fence(command)
    ):
        raise RunLifecycleConflict("persisted recovery decision changed")
    if not isinstance(command, AbandonExpiredExecutionClaim) and (
        result.action.payload.get("lease_duration_seconds")
        != command.lease_duration.seconds
    ):
        raise RunLifecycleConflict("persisted recovery duration changed")
    if not isinstance(command, AbandonExpiredExecutionClaim):
        claim = result.request.claim
        assert claim is not None
        if (
            claim.claimed_at != result.decision_event.occurred_at
            or claim.lease_expires_at
            != _expires_at(
                result.decision_event.occurred_at,
                command.lease_duration.seconds,
            )
        ):
            raise RunLifecycleConflict("persisted recovery lease time changed")


def _planned_request(
    request: ExecutionRequestRecord,
    command: ExecutionLeaseRecoveryCommand,
    replacement: ExecutionLeaseFence | None,
    observed_at: str,
) -> ExecutionRequestRecord:
    if replacement is None:
        return dataclasses.replace(
            request,
            status=ExecutionRequestStatus.ABANDONED,
            claim=None,
        )
    return dataclasses.replace(
        request,
        claim=ClaimIdentity(
            replacement.worker_id,
            replacement.generation,
            observed_at,
            _expires_at(observed_at, command.lease_duration.seconds),
        ),
    )


def _replacement_fence(
    command: ExecutionLeaseRecoveryCommand,
) -> ExecutionLeaseFence | None:
    if isinstance(command, AbandonExpiredExecutionClaim):
        return None
    worker_id = (
        command.next_worker_id
        if isinstance(command, TakeOverExpiredExecutionClaim)
        else command.expected_fence.worker_id
    )
    return ExecutionLeaseFence(worker_id, command.expected_fence.generation + 1)


def _expires_at(observed_at: str, duration_seconds: int) -> str:
    try:
        parsed = datetime.fromisoformat(observed_at[:-1] + "+00:00")
        expires = (parsed + timedelta(seconds=duration_seconds)).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    else:
        timespec = "microseconds" if expires.microsecond else "seconds"
        return expires.isoformat(timespec=timespec).replace("+00:00", "Z")
    raise RunLifecycleConflict("recovery observation time is invalid")


def _action_payload(
    request: ExecutionRequestRecord,
    run: ActivityRunRecord,
    decision: ActivityEventRecord,
    consequence: ActivityEventRecord,
    command: ExecutionLeaseRecoveryCommand,
) -> dict[str, object]:
    recovery = decision.recovery
    assert recovery is not None
    payload: dict[str, object] = {
        "execution_request_id": request.identity.request_id,
        "plan_id": request.identity.plan_id,
        "retained_run_id": run.run_id,
        "decision_event_id": decision.event_id,
        "decision_event_kind": decision.kind.value,
        "decision_event_ordinal": decision.ordinal,
        "consequence_event_id": consequence.event_id,
        "consequence_event_kind": consequence.kind.value,
        "consequence_event_ordinal": consequence.ordinal,
        "recovery": recovery.descriptor(),
    }
    if not isinstance(command, AbandonExpiredExecutionClaim):
        payload["lease_duration_seconds"] = command.lease_duration.seconds
    return payload


def _decision_kind(command: ExecutionLeaseRecoveryCommand) -> RecoveryDecisionKind:
    if isinstance(command, RenewActiveExecutionClaim):
        return RecoveryDecisionKind.RENEW_ACTIVE_CLAIM
    if isinstance(command, RenewExpiredExecutionClaim):
        return RecoveryDecisionKind.RENEW_EXPIRED_CLAIM
    if isinstance(command, TakeOverExpiredExecutionClaim):
        return RecoveryDecisionKind.TAKE_OVER_EXPIRED_CLAIM
    return RecoveryDecisionKind.ABANDON_EXPIRED_CLAIM


def _request(stores: Any, request_id: str) -> ExecutionRequestRecord:
    try:
        request = stores.execution.get_request(request_id)
    except KeyError:
        read_failure = "missing"
    except (OperationsRecordError, ValueError):
        read_failure = "invalid"
    else:
        return request
    if read_failure == "missing":
        raise RunLifecycleNotFound("execution request was not found")
    raise RunLifecycleConflict("execution request history is invalid")


def _request_for_update(stores: Any, request_id: str) -> ExecutionRequestRecord:
    try:
        request = stores.execution.get_request_for_update(request_id)
    except KeyError:
        read_failure = "missing"
    except (OperationsRecordError, ValueError):
        read_failure = "invalid"
    else:
        return request
    if read_failure == "missing":
        raise RunLifecycleNotFound("execution request was not found")
    raise RunLifecycleConflict("execution request history is invalid")


def _latest_run_for_update(stores: Any, request_id: str) -> ActivityRunRecord:
    try:
        run = stores.execution.get_latest_run_for_request_for_update(request_id)
    except KeyError:
        read_failure = "missing"
    except (OperationsRecordError, ValueError):
        read_failure = "invalid"
    else:
        return run
    if read_failure == "missing":
        raise RunLifecycleNotFound("activity run was not found")
    raise RunLifecycleConflict("activity run history is invalid")


def _run_for_request_for_update(
    stores: Any,
    request_id: str,
    run_id: str,
) -> ActivityRunRecord:
    try:
        run = stores.execution.get_run_for_request_for_update(
            request_id,
            run_id,
        )
    except KeyError:
        read_failure = "missing"
    except (OperationsRecordError, ValueError):
        read_failure = "invalid"
    else:
        return run
    if read_failure == "missing":
        raise RunLifecycleNotFound("recovery retained run was not found")
    raise RunLifecycleConflict("recovery retained run history is invalid")


def _events_for_run(
    stores: Any,
    run_id: str,
) -> tuple[ActivityEventRecord, ...]:
    try:
        events = stores.execution.events_for_run(run_id)
    except (OperationsRecordError, ValueError):
        pass
    else:
        return events
    raise RunLifecycleConflict("activity event history is invalid")


def _event(stores: Any, event_id: str) -> ActivityEventRecord:
    try:
        event = stores.execution.get_event(event_id)
    except KeyError:
        read_failure = "missing"
    except (OperationsRecordError, ValueError):
        read_failure = "invalid"
    else:
        return event
    if read_failure == "missing":
        raise RunLifecycleNotFound("recovery event was not found")
    raise RunLifecycleConflict("recovery event history is invalid")


def _open_session(history: Any, session_id: str) -> Any:
    try:
        session = history.get_session_for_update(session_id)
    except KeyError:
        read_failure = "missing"
    except (OperationsRecordError, ValueError):
        read_failure = "invalid"
    else:
        read_failure = None
    if read_failure == "missing":
        raise RunLifecycleNotFound("operation session was not found")
    if read_failure == "invalid":
        raise RunLifecycleConflict("operation session history is invalid")
    if session.status is not OperationSessionStatus.OPEN:
        raise RunLifecycleConflict("operation session is not open")
    return session


def _action_for_idempotency(
    history: Any,
    session_id: str,
    idempotency_key: str,
) -> OperationActionRecord | None:
    try:
        action = history.action_for_idempotency(session_id, idempotency_key)
    except (OperationsRecordError, ValueError):
        pass
    else:
        return action
    raise RunLifecycleConflict("recovery action history is invalid")


def _result(
    request: ExecutionRequestRecord,
    run: ActivityRunRecord,
    decision: ActivityEventRecord,
    consequence: ActivityEventRecord,
    action: OperationActionRecord,
    *,
    replayed: bool = False,
) -> ExecutionLeaseRecoveryResult:
    try:
        return ExecutionLeaseRecoveryResult(
            request,
            run,
            decision,
            consequence,
            action,
            replayed,
        )
    except OperationsRecordError:
        pass
    raise RunLifecycleConflict("persisted recovery history is incongruent")


__all__ = ["ExecutionLeaseRecoveryCommandService"]
