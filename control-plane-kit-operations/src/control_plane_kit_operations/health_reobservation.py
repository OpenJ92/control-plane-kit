"""A separately approved successor for a returned health read with no recorded result."""

from hashlib import sha256
import re

from control_plane_kit_core.identity import PrincipalIdentity, PrincipalKind, TrustedCommandContext
from control_plane_kit_core.operations import EffectAttemptIdentity, EffectAttemptStatus, RunId
from control_plane_kit_core.operations.lifecycle import ActivityEventKind, ActivityRunStatus, LifecycleOperationKind
from control_plane_kit_core.planning import WaitForHealthy, derive_schedule
from control_plane_kit_core.planning.saga import is_health_reobservation_operation, project_activity_journal
from control_plane_kit_operations.activity_journal import activity_journal_events
from control_plane_kit_operations._execution_lease_recovery_support import locked_recovery_approval
from control_plane_kit_operations.execution_invocations import (
    ExecutionInvocationConflict, ExecutionInvocationDisposition as Disposition, ExecutionInvocationKind as Kind,
    ExecutionInvocationOutcome as Outcome, SIGNED_CHECK_SCOPES, signed_health_invocation_target_fingerprint,
)
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.ordinary_verification_invocations import ordinary_verification_invocation_profile
from control_plane_kit_operations.postgres.configuration_evidence import _joined_read
from control_plane_kit_operations.prepared_replacement_handoff import (
    _ordinary_route, _ordinary_slot_is_exclusive, _require, _target,
)
from control_plane_kit_operations.prepared_replacement_handoff_approval import _require_permission
from control_plane_kit_operations.records import CoordinatorStatus, ExecutionCommandReceiptStatus, OperationActionRecord
from control_plane_kit_operations.runtime_authorities import RegisteredRuntimeAuthorityStatus
from control_plane_kit_operations.workspace_permissions import WorkspacePermissionDenied, permission_fingerprint


_PROFILE = "signed-health-reobservation-v1"
_ACTION = LifecycleOperationKind.RECORD_RECOVERY_DECISION


def _authorization_id(dispatch_id):
    _require(type(dispatch_id) is str and re.fullmatch(r"[0-9a-f]{64}", dispatch_id),
             "invalid original invocation identity")
    return "health-reobservation:" + dispatch_id


def load_health_reobservation(stores, authorization_id):
    _require(type(authorization_id) is str and re.fullmatch(r"health-reobservation:[0-9a-f]{64}", authorization_id),
             "invalid health observation approval identity")
    row = stores.activity_history.prepared_handoff_action(authorization_id)
    if row is None:
        return None
    payload = row.payload
    actor = payload.get("approved_by")
    _require(row.action_type is _ACTION and payload.get("profile") == _PROFILE
             and row.action_id == authorization_id == payload.get("authorization_id")
             and authorization_id == _authorization_id(payload.get("original_dispatch_id"))
             and row.session_id == payload.get("session_id") and type(actor) is dict
             and actor.get("subject_id") == row.actor_id and actor.get("kind") == PrincipalKind.OPERATOR.value
             and row.idempotency_key and sha256(row.idempotency_key.encode()).hexdigest() == payload.get("approval_key_digest")
             and row.intent_fingerprint == permission_fingerprint(dict(payload)), "invalid recorded observation approval")
    return dict(payload)


def _require_only_authorized_successor(read, marker, rows, fence):
    # After approval the old attempt stays open as history. Only the next attempt,
    # under the one authorized worker command, may own other unfinished work.
    run_id = marker.command.run_id
    activity = marker.activity_id
    previous = marker.attempt
    successor_key = "reobservation-" + marker.invocation_id
    query = """
        SELECT EXISTS (
            SELECT FROM cpk_effect_attempts WHERE run_id=%s AND status IN ('started','uncertain')
              AND (activity_id,attempt) IS DISTINCT FROM (%s,%s)
              AND (activity_id,attempt,fence_worker_id,fence_generation) IS DISTINCT FROM (%s,%s,%s,%s)
        ) OR EXISTS (
            SELECT FROM cpk_execution_command_invocations WHERE run_id=%s
              AND invocation_id<>ALL(%s::text[])
              AND (disposition='planned' OR outcome IN ('pending','unknown') OR (activity_id,attempt)=(%s,%s))
              AND (activity_id,attempt,command_key) IS DISTINCT FROM (%s,%s,%s)
        ) OR EXISTS (
            SELECT FROM cpk_effect_attempt_outcomes WHERE run_id=%s AND activity_id=%s AND attempt=%s
        ) OR EXISTS (
            SELECT FROM cpk_effect_attempts WHERE run_id=%s AND activity_id=%s AND attempt>%s
        )
    """
    params = (run_id, activity, previous, activity, previous + 1, fence.worker_id, fence.generation, run_id,
              [r.invocation_id for r in rows], activity, previous, activity, previous + 1, successor_key,
              run_id, activity, previous, run_id, activity, previous + 1)
    blocked, = read.query(query, params, records=1, octets=1, cells=1)
    _require(blocked[0] is False, "another effect or observation requires review")


def _http_family(stores, workspace_id, intent, marker, plan, *, lock, approved_family):
    runtime_reader = stores.runtime_authorities.get_registration_for_update if lock else stores.runtime_authorities.get_registration
    runtime = runtime_reader(workspace_id, intent.authority_ref, marker.runtime_registration_id)
    profile = ordinary_verification_invocation_profile(intent, original_event_id=marker.original_event_id,
                                                      runtime_authority=runtime, plan=plan)
    _require(runtime.status is RegisteredRuntimeAuthorityStatus.ACTIVE and profile.target_fingerprint == marker.target_fingerprint
             and profile.http_sample and profile.checks and all(c.http_sample for c in profile.checks),
             "declared HTTP health checks required")
    if approved_family is None:
        rows = stores.execution.ordinary_verification_invocations(marker, profile)
    else:
        # This fingerprint belongs to a validated, committed approval. Every
        # call descriptor is read anew. The original immutable joins were
        # proved on approval; permissions, resources and fences remain live.
        rows = stores.execution.matching_approved_verification_family(marker, profile, approved_family)
    checks = [r for r in rows if r.kind is Kind.ORDINARY_VERIFICATION_CHECK]
    _require(len(rows) == profile.family_bound and len(checks) == len(profile.checks)
             and {r.target_fingerprint for r in checks} == {c.target_fingerprint for c in profile.checks}
             and all(r.disposition is Disposition.ADMITTED and r.outcome is Outcome.RETURNED
                     and r.verification_verdict is None for r in rows),
             "all original HTTP calls must have returned without classified verdicts")
    owner = checks[0].command
    _require(all(r.command == owner for r in rows if r.kind is not Kind.ORDINARY_VERIFICATION_ACQUISITION),
             "original checks have different owners")
    return profile, rows, owner, runtime


def signed_family(stores, identity, marker):
    """Read the two exact authorized key lookups and their single transport in order."""
    preparation = stores.health_effect_preparations.get(identity)
    _require(marker is not None and marker.kind is Kind.SIGNED_HEALTH_TRANSPORT
             and marker.target_fingerprint == signed_health_invocation_target_fingerprint(preparation)
             and marker.original_event_id == preparation.original_event_id
             and marker.request_fingerprint == preparation.request_fingerprint
             and marker.disposition is Disposition.ADMITTED, "signed transport changed")
    rows = tuple(stores.execution.command_invocation_for_slot(marker.command, activity_id=identity.activity_id,
        kind=Kind.SECRET_RESOLUTION, authorization_id=key)
        for key in (preparation.transit_authorization_id, preparation.workload_authorization_id))
    _require(all(row is not None and row.command == marker.command and row.attempt == marker.attempt
                 and row.original_event_id == marker.original_event_id and row.request_fingerprint == marker.request_fingerprint
                 and row.disposition is Disposition.ADMITTED and row.outcome is Outcome.RETURNED
                 and row.decision == marker.decision for row in rows)
             and marker.outcome is Outcome.RETURNED, "signed observation is incomplete")
    return preparation, (*rows, marker)


def signed_successor_approval(stores, attempt, intent, marker):
    """Prove the immutable link even when claim, keys or permissions have since changed."""
    prior = attempt.state.prior_attempt
    _require(prior is not None and prior.attempt == 1 and attempt.state.identity.attempt == 2
             and is_health_reobservation_operation(intent.operation) and type(intent.operation) is not WaitForHealthy
             and marker is not None and marker.kind is Kind.SIGNED_HEALTH_TRANSPORT
             and marker.attempt == 2 and marker.original_event_id == attempt.original_start_event.event_id
             and marker.request_fingerprint == attempt.state.request_fingerprint, "signed successor changed")
    first = stores.effect_attempts.get(prior)
    prior_marker = stores.execution.original_final_invocation(prior,
        original_event_id=first.original_start_event.event_id, request_fingerprint=first.state.request_fingerprint,
        kind=Kind.SIGNED_HEALTH_TRANSPORT)
    _, rows = signed_family(stores, prior, prior_marker)
    link = load_health_reobservation(stores, _authorization_id(prior_marker.invocation_id))
    parent = stores.execution.command_receipt_for_idempotency(marker.command.run_id, marker.command.idempotency_key)
    original = stores.execution.command_receipt_for_idempotency(prior.run_id.value, prior_marker.command.idempotency_key)
    _require(link is not None and link["status"] == "approved" and parent is not None
             and parent.managed_intent is not None and original is not None
             and original.status is ExecutionCommandReceiptStatus.INCOMPLETE
             and first.state.status is EffectAttemptStatus.STARTED and first.latest_transition_event == first.original_start_event
             and first.state.identity == prior and first.state.recovery_decision is None
             and first.state.request_fingerprint == marker.request_fingerprint
             and marker.command.idempotency_key == "reobservation-" + prior_marker.invocation_id
             and link["workspace_id"] == marker.workspace_id and link["request_id"] == intent.source.request_id
             and link["plan_id"] == intent.source.plan_id and link["run_id"] == prior.run_id.value
             and link["activity_id"] == prior.activity_id and link["attempt"] == 1
             and link["target_fingerprint"] == prior_marker.target_fingerprint
             and link["original_event_id"] == prior_marker.original_event_id
             and link["original_request_fingerprint"] == prior_marker.request_fingerprint
             and link["family_fingerprint"] == permission_fingerprint({"rows": [r.descriptor() for r in rows]})
             and link["original_generation"] == original.claim_generation == first.state.fence.generation
             and link["original_worker_id"] == original.worker_id == first.state.fence.worker_id
             and link["next_worker_identity"] == parent.managed_intent.actor.descriptor()
             and link["next_worker_id"] == parent.worker_id == attempt.state.fence.worker_id
             and link["next_generation"] == parent.claim_generation == attempt.state.fence.generation
             and parent.claim_generation == original.claim_generation + 1, "signed approval evidence changed")
    return link


def _require_original_signed_start(stores, plan, start):
    """Preview and locked approval must agree before the run-wide fence can move."""
    events = stores.execution.events_for_run(start.run_id)
    try:
        projection = project_activity_journal(plan.plan, activity_journal_events(events))
    except ValueError:
        projection = None
    _require(projection is not None and start in events
             and projection.in_flight == activity_journal_events((start,))
             and not projection.uncertain and not projection.compensation_in_flight
             and not projection.compensation_uncertain, "journal does not identify the original signed start")


def verified_observation_links(stores, request, run, plan, events):
    """Reconstruct authorized worker changes using only this journal prefix."""
    from control_plane_kit_operations.advancement import (
        CurrentGraphAdvancementIncomplete, _recorded_health_successors,
    )
    from control_plane_kit_operations.lifecycle import RunLifecycleConflict

    if not any(e.kind is ActivityEventKind.STEP_OBSERVATION_RESTARTED for e in events):
        return {}
    try:
        successors = _recorded_health_successors(stores, plan.plan, run, events)
        return {attempt.state.identity.activity_id: _renewal_fences(stores, request, plan, attempt, events)
                for attempt in successors}
    except (CurrentGraphAdvancementIncomplete, ExecutionInvocationConflict, KeyError, ValueError):
        raise RunLifecycleConflict("run still has unresolved execution work") from None


def _renewal_fences(stores, request, plan, second, events):
    """Recover the worker chain for an already verified terminal second read."""
    from control_plane_kit_operations.prepared_replacement_handoff_approval import load_handoff

    prior = second.state.prior_attempt
    first = stores.effect_attempts.get(prior)
    original = stores.effect_attempt_intents.get(prior)
    intent = original.intent
    _require(first.state.identity == prior and first.state.status is EffectAttemptStatus.STARTED
             and first.latest_transition_event == first.original_start_event and first.state.recovery_decision is None
             and second.state.prior_attempt == prior and first.state.request_fingerprint == original.request_fingerprint
             and second.state.request_fingerprint == original.request_fingerprint
             and original.original_start_event == first.original_start_event
             and original.request_id == request.identity.request_id and intent.source.plan_id == plan.plan_id
             and plan.plan.activity(intent.activity_id).operation == intent.operation,
             "observation predecessor changed")
    http = type(intent.operation) is WaitForHealthy
    marker = stores.execution.original_final_invocation(prior,
        original_event_id=first.original_start_event.event_id, request_fingerprint=original.request_fingerprint,
        kind=Kind.ORDINARY_VERIFICATION_ACQUISITION if http else Kind.SIGNED_HEALTH_TRANSPORT)
    _require(marker is not None, "original observation missing")
    link = load_health_reobservation(stores, _authorization_id(marker.invocation_id))
    worker = ExecutionLeaseFence(first.state.fence.worker_id, first.state.fence.generation)
    successor = ExecutionLeaseFence(second.state.fence.worker_id, second.state.fence.generation)
    receipt = stores.execution.command_receipt_for_idempotency(prior.run_id.value, "reobservation-" + marker.invocation_id)
    _require(link is not None and link["status"] == "approved" and link["workspace_id"] == request.identity.workspace_id
             and link["request_id"] == request.identity.request_id and link["plan_id"] == plan.plan_id
             and link["session_id"] == plan.session_id and link["run_id"] == prior.run_id.value
             and link["activity_id"] == prior.activity_id and link["attempt"] == prior.attempt == 1
             and link["original_event_id"] == marker.original_event_id
             and link["original_request_fingerprint"] == marker.request_fingerprint
             and link["approval_request_id"] == request.approval_request_id
             and link["approval_decision_id"] == request.approval_decision_id
             and receipt is not None and receipt.status is ExecutionCommandReceiptStatus.COMPLETED
             and receipt.managed_intent is not None and receipt.max_effects == 1
             and receipt.result.effects_attempted == 1 and receipt.initial_run.plan_id == plan.plan_id
             and receipt.initial_run.admission.request_id == request.identity.request_id
             and link["next_worker_identity"] == receipt.managed_intent.actor.descriptor()
             and link["next_worker_id"] == receipt.worker_id == successor.worker_id
             and link["next_generation"] == receipt.claim_generation == successor.generation,
             "observation command or authorization changed")
    # The receipt describes the instant of the second return. A later failure
    # elsewhere in this run cannot change the result at that boundary.
    prefix = tuple(e for e in events if e.ordinal <= second.latest_transition_event.ordinal)
    state = project_activity_journal(plan.plan, activity_journal_events(prefix)).state
    schedule = derive_schedule(plan.plan, state)
    result = receipt.result
    _require(result.run.run_id == prior.run_id.value and (
        (schedule.failed and second.latest_transition_event.kind is ActivityEventKind.STEP_FAILED
         and result.status is CoordinatorStatus.FAILED and result.run.status is ActivityRunStatus.FAILED
         and result.activity_id is None)
        or (schedule.successful and result.status is CoordinatorStatus.COMPLETED
         and result.run.status is ActivityRunStatus.SUCCEEDED and result.activity_id is None)
        or (not schedule.failed and schedule.ready and result.status is CoordinatorStatus.PROGRESSED
            and result.run.status is ActivityRunStatus.RUNNING
            and result.activity_id == schedule.ready[0].activity_id.value)),
        "observation receipt contradicts its journal checkpoint")
    sender = ExecutionLeaseFence(link["original_worker_id"], link["original_generation"])
    if http:
        # Acquisition may belong to A while the checks were transferred to B.
        # The original family verifies B's actual calls against that handoff.
        runtime = stores.runtime_authorities.get_registration(marker.workspace_id, intent.authority_ref,
                                                              marker.runtime_registration_id)
        profile = ordinary_verification_invocation_profile(intent, original_event_id=marker.original_event_id,
                                                          runtime_authority=runtime, plan=plan)
        rows = stores.execution.ordinary_verification_invocations(marker, profile)
        _require(permission_fingerprint({"rows": [r.descriptor() for r in rows]}) == link["family_fingerprint"],
                 "approved HTTP observation changed")
        handoff = load_handoff(stores, marker.invocation_id)
        if handoff is not None:
            _require(handoff["original_worker_id"] == worker.worker_id and handoff["original_generation"] == worker.generation
                     and handoff["next_worker_id"] == sender.worker_id and handoff["next_generation"] == sender.generation,
                     "original HTTP worker handoff changed")
            return worker, sender, successor
    _require(worker == sender, "observation worker changed")
    return worker, successor


def _signed_route(stores, request, intent, marker, preparation, *, lock):
    from .managed_effect_plan import require_managed_effect_plan
    from .managed_runtime_assignments import ManagedRuntimeAssignmentStatus
    require_managed_effect_plan(stores, intent, request)
    workspace = marker.workspace_id
    installation = stores.workspace_permissions.installation_receipt()
    _require(installation is not None, "workspace authority unavailable")
    runtime_id = intent.operation.target.runtime_id
    # Assignment writers lock the registration first. Use the initial row
    # only to locate it, then reject any change while waiting for the locks.
    binding = (installation.installation_id, workspace, runtime_id, intent.authority_ref)
    assignment = stores.managed_runtime_assignments.get(*binding)
    _require(assignment is not None and assignment.status is ManagedRuntimeAssignmentStatus.ACTIVE
             and assignment.assignment_id == marker.decision.assignment_id
             and assignment.revision == marker.decision.assignment_revision, "management assignment changed")
    reader = stores.runtime_authorities.get_registration_for_update if lock else stores.runtime_authorities.get_registration
    runtime = reader(workspace, intent.authority_ref, assignment.registration_id)
    if lock:
        _require(stores.managed_runtime_assignments.get(*binding, for_update=True) == assignment,
                 "management assignment changed")
    _require(runtime.status is RegisteredRuntimeAuthorityStatus.ACTIVE and runtime.runtime_kind is intent.runtime_kind,
             "signed runtime changed")
    return runtime, permission_fingerprint(dict(runtime=runtime_id, assignment=assignment.assignment_id,
        revision=assignment.revision, request=preparation.request_digest.value,
        gateway=preparation.transit_grant.gateway_target.descriptor()))


def _source(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, *, lock, before, approved_family=None):
    """Validate immutable original evidence, then bind current route and graph selection."""
    with _joined_read(stores.connection) as read:
        run, request, plan = _target(stores, read, workspace_id, run_id)
        identity = EffectAttemptIdentity(RunId(run_id), activity_id, attempt)
        effect = stores.effect_attempts.get(identity)
        original = stores.effect_attempt_intents.get(identity)
        intent = original.intent
        _require(attempt == 1 and effect.original_start_event.kind is ActivityEventKind.STEP_STARTED
                 and is_health_reobservation_operation(intent.operation) and original.workspace_id == workspace_id
                 and original.request_id == request.identity.request_id
                 and original.original_start_event == effect.original_start_event
                 and original.request_fingerprint == effect.state.request_fingerprint
                 and intent.source.plan_id == plan.plan_id and plan.plan.activity(intent.activity_id).operation == intent.operation,
                 "original health attempt or plan changed")
        _require(effect.state.status is EffectAttemptStatus.STARTED and effect.state.recovery_decision is None,
                 "original health attempt has already settled")
        signed = type(intent.operation) is not WaitForHealthy
        marker = stores.execution.original_final_invocation(identity, original_event_id=original.original_start_event.event_id,
            request_fingerprint=original.request_fingerprint, kind=Kind.SIGNED_HEALTH_TRANSPORT if signed else Kind.ORDINARY_VERIFICATION_ACQUISITION)
        _require(marker is not None and marker.invocation_id == dispatch_id and marker.workspace_id == workspace_id,
                 "health acquisition changed")
        if signed:
            profile, rows = signed_family(stores, identity, marker)
            owner = marker.command
            runtime, route = _signed_route(stores, request, intent, marker, profile, lock=lock)
            checks = [profile.request.kind.value]
        else:
            profile, rows, owner, runtime = _http_family(stores, workspace_id, intent, marker, plan,
                lock=lock, approved_family=approved_family)
            route = _ordinary_route(stores, plan, intent, profile, marker, lock=lock)
            checks = [c.check_id for c in profile.checks]
        command = stores.execution.command_receipt_for_idempotency(run_id, owner.idempotency_key)
        _require(command is not None and command.managed_intent is not None
                 and command.status is ExecutionCommandReceiptStatus.INCOMPLETE
                 and command.intent_fingerprint == owner.intent_fingerprint, "original worker command changed")
        if signed:
            _require(effect.latest_transition_event == effect.original_start_event
                     and effect.state.fence.worker_id == command.worker_id
                     and effect.state.fence.generation == command.claim_generation,
                     "signed attempt is no longer the original open start")
        if before:
            if signed:
                _require_original_signed_start(stores, plan, effect.original_start_event)
            _require(request.claim.fence == ExecutionLeaseFence(command.worker_id, command.claim_generation),
                     "original attempt or lease superseded")
            _ordinary_slot_is_exclusive(read, marker, tuple(r.invocation_id for r in rows if r != marker))
        else:
            _require_only_authorized_successor(read, marker, rows, request.claim.fence)
        details = dict(workspace_id=workspace_id, run_id=run_id, activity_id=activity_id, attempt=attempt,
            original_dispatch_id=dispatch_id, original_event_id=marker.original_event_id,
            original_request_fingerprint=original.request_fingerprint, original_worker_id=command.worker_id,
            original_generation=command.claim_generation, request_id=request.identity.request_id,
            session_id=request.identity.session_id, plan_id=plan.plan_id, base_graph_id=plan.base_graph_id,
            desired_graph_id=plan.desired_graph_id, desired_revision=plan.desired_graph_revision,
            base_realized_projection_id=plan.base_realized_projection_id, desired_realized_projection_id=plan.desired_realized_projection_id,
            target_fingerprint=marker.target_fingerprint, runtime_registration_id=runtime.registration_id,
            route_fingerprint=route,
            family_fingerprint=permission_fingerprint({"rows": [r.descriptor() for r in rows]}),
            checks=checks, approval_request_id=request.approval_request_id,
            approval_decision_id=request.approval_decision_id)
        return details, marker, intent, profile, command, request


def _binding(stores, workspace, identity, *, lock):
    installation = stores.workspace_permissions.installation_receipt()
    _require(installation is not None, "workspace authority unavailable")
    binding = stores.workspace_permissions.get(installation.installation_id, workspace, identity, for_update=lock)
    if binding is None or not set(SIGNED_CHECK_SCOPES).issubset(binding.scopes):
        raise WorkspacePermissionDenied("worker requires current signed check permissions")
    return installation.installation_id, binding.revision


def _preview(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, next_worker_id, *, lock):
    data, _, _, _, command, request = _source(stores, workspace_id, run_id, activity_id, attempt, dispatch_id,
                                                   lock=lock, before=True)
    with _joined_read(stores.connection) as read:
        expired, = read.query("SELECT lease_expires_at<=statement_timestamp() FROM cpk_execution_requests WHERE request_id=%s",
                              (data["request_id"],), records=1, octets=1, cells=1)
    _require(expired[0] is True, "original worker lease is active")
    worker = PrincipalIdentity(command.managed_intent.actor.issuer, next_worker_id, PrincipalKind.WORKER)
    installation, revision = _binding(stores, workspace_id, worker, lock=lock)
    data.update(profile=_PROFILE, authorization_id=_authorization_id(dispatch_id), status="approval-required",
                next_worker_id=next_worker_id, next_worker_identity=worker.descriptor(),
                next_generation=request.claim.generation + 1, installation_id=installation, successor_permission_revision=revision)
    data["proposal_fingerprint"] = permission_fingerprint(data)
    return data


def read_health_reobservation(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, next_worker_id):
    receipt = load_health_reobservation(stores, _authorization_id(dispatch_id))
    if receipt is not None:
        locator = (workspace_id, run_id, activity_id, attempt, next_worker_id)
        recorded = tuple(receipt[key] for key in ("workspace_id", "run_id", "activity_id", "attempt", "next_worker_id"))
        _require(recorded == locator, "observation approval unavailable for this target")
        return receipt
    return _preview(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, next_worker_id, lock=False)


class HealthReobservationApprovalService:
    def __init__(self, unit_of_work, *, installation_id=None):
        self._unit_of_work = unit_of_work
        self._installation_id = installation_id

    def approve(self, context, *, run_id, activity_id, attempt, dispatch_id, next_worker, proposal_fingerprint,
                idempotency_key, lease_duration_seconds=600):
        _require(type(context) is TrustedCommandContext and context.principal.identity.kind is PrincipalKind.OPERATOR
                 and type(next_worker) is PrincipalIdentity and next_worker.kind is PrincipalKind.WORKER
                 and type(proposal_fingerprint) is str and re.fullmatch(r"[0-9a-f]{64}", proposal_fingerprint)
                 and type(attempt) is int and attempt >= 1 and type(lease_duration_seconds) is int
                 and 1 <= lease_duration_seconds <= 3600 and type(idempotency_key) is str and 1 <= len(idempotency_key) <= 200
                 and all(ord(c) >= 32 for c in idempotency_key), "invalid health re-observation approval")
        aid = _authorization_id(dispatch_id)
        actor = context.principal.identity
        workspace = context.workspace_id
        expected = dict(workspace_id=workspace, run_id=run_id, activity_id=activity_id, attempt=attempt,
                        original_dispatch_id=dispatch_id, approved_by=actor.descriptor(), next_worker_identity=next_worker.descriptor(),
                        proposal_fingerprint=proposal_fingerprint, lease_duration_seconds=lease_duration_seconds,
                        approval_key_digest=sha256(idempotency_key.encode()).hexdigest())
        with self._unit_of_work() as uow:
            stores = uow.stores
            run = stores.execution.get_run(run_id)
            request = stores.execution.get_request(run.admission.request_id)
            _require(request.identity.workspace_id == workspace, "health attempt outside workspace")
            # Use the same command-before-session order as worker dispatch. A fresh
            # decision cannot race a final receipt from either historical worker.
            locator = stores.execution.prepared_handoff_command(workspace, run_id, activity_id, attempt, dispatch_id, health=True)
            _require(locator is not None and locator[1] in (Kind.ORDINARY_VERIFICATION_ACQUISITION, Kind.SIGNED_HEALTH_TRANSPORT),
                     "original acquisition unavailable")
            from control_plane_kit_operations.prepared_replacement_handoff_approval import load_handoff
            from control_plane_kit_operations.prepared_runtime_invocations import handoff_dispatch_command_key
            stores.execution.lock_command_idempotency(run_id, locator[0])
            prior_link = load_handoff(stores, dispatch_id)
            if prior_link is not None:
                stores.execution.lock_command_idempotency(run_id, handoff_dispatch_command_key(prior_link["handoff_id"]))
            stores.execution.lock_command_idempotency(run_id, "reobservation-" + dispatch_id)
            session = request.identity.session_id
            stores.activity_history.lock_action_idempotency(session, idempotency_key)
            guard = stores.graphs.lock_receiver_lifecycle(workspace)
            request = stores.execution.get_request_for_update(request.identity.request_id)
            stores.execution.get_run_for_request_for_update(request.identity.request_id, run_id)
            stores.activity_history.get_session_for_update(session)
            approval, _, _ = locked_recovery_approval(stores, request)
            enrolled = stores.workspace_permissions.installation_receipt()
            _require(enrolled is not None and self._installation_id in (None, enrolled.installation_id), "workspace authority unavailable")
            revision = _require_permission(stores, enrolled.installation_id, workspace, actor, approval.required_scope, context.granted_scopes)
            existing = load_health_reobservation(stores, aid)
            if existing is not None:
                _require(all(existing.get(k) == v for k, v in expected.items()), "different approval already owns this attempt")
                return existing
            _require(stores.activity_history.action_for_idempotency(session, idempotency_key) is None, "approval key already used")
            _require(stores.execution.command_receipt_for_idempotency(run_id, "reobservation-" + dispatch_id) is None,
                     "successor command already exists")
            proposal = _preview(stores, workspace, run_id, activity_id, attempt, dispatch_id, next_worker.subject_id, lock=True)
            _require(proposal["proposal_fingerprint"] == proposal_fingerprint and proposal["next_worker_identity"] == next_worker.descriptor(),
                     "re-observation proposal changed")
            from control_plane_kit_operations.effect_attempt_start_interpreter import _require_fresh_effect_receiver_permission
            predecessor = stores.effect_attempt_intents.get(EffectAttemptIdentity(RunId(run_id), activity_id, attempt))
            _require_fresh_effect_receiver_permission(stores, request, guard, predecessor.intent, compensation=False)
            observed = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            successor = ExecutionLeaseFence(next_worker.subject_id, proposal["next_generation"])
            _require(observed.expired and observed.request == request, "old worker lease is active")
            claimed = stores.execution._rotate_request_claim(request.identity.request_id, expected_fence=request.claim.fence,
                replacement_fence=successor, observed_at=observed.observed_at, lease_duration_seconds=lease_duration_seconds)
            _require(claimed is not None and claimed.claim.fence == successor, "claim changed")
            receipt = {**proposal, **expected, "status":"approved", "approved_at":observed.observed_at,
                       "approval_permission_revision":revision}
            stores.activity_history.add_action(OperationActionRecord(aid, session, stores.activity_history.next_action_ordinal(session),
                _ACTION, actor.subject_id, receipt, observed.observed_at, idempotency_key, permission_fingerprint(receipt)))
            uow.commit()
            return receipt


def validate_health_reobservation(stores, receipt, *, lock=False, admitted=False):
    data, marker, intent, profile, _, request = _source(stores, receipt["workspace_id"], receipt["run_id"],
        receipt["activity_id"], receipt["attempt"], receipt["original_dispatch_id"], lock=lock, before=False,
        approved_family=receipt["family_fingerprint"] if admitted else None)
    _require(all(receipt.get(k) == v for k, v in data.items()), "approved observation evidence changed")
    require_successor_rights(stores, receipt, request, lock=lock)
    return marker, intent, profile


def require_successor_rights(stores, receipt, request, *, lock):
    worker = PrincipalIdentity(receipt["next_worker_identity"]["issuer"], receipt["next_worker_id"], PrincipalKind.WORKER)
    installation, revision = _binding(stores, receipt["workspace_id"], worker, lock=lock)
    _require(installation == receipt["installation_id"] and revision == receipt["successor_permission_revision"],
             "worker permissions changed")
    approval, _, _ = locked_recovery_approval(stores, request)
    operator = receipt["approved_by"]
    operator_revision = _require_permission(stores, installation, receipt["workspace_id"],
        PrincipalIdentity(operator["issuer"], operator["subject_id"], PrincipalKind.OPERATOR), approval.required_scope)
    _require(operator_revision == receipt["approval_permission_revision"], "operator permission changed")
    observed = stores.execution.observe_request_lease_for_update(request.identity.request_id)
    _require(not observed.expired and observed.request.claim is not None and
             observed.request.claim.fence == ExecutionLeaseFence(worker.subject_id, receipt["next_generation"]),
             "successor lease changed")
