"""A separately approved successor for a returned health read with no recorded result."""

from dataclasses import dataclass
from hashlib import sha256
import re

from control_plane_kit_core.identity import PrincipalIdentity, PrincipalKind, TrustedCommandContext
from control_plane_kit_core.operations import EffectAttemptIdentity, EffectAttemptStatus, RunId
from control_plane_kit_core.operations.lifecycle import ActivityEventKind, ActivityRunStatus, LifecycleOperationKind
from control_plane_kit_core.planning import WaitForHealthy, derive_schedule
from control_plane_kit_core.planning.saga import is_health_reobservation_operation, project_activity_journal
from control_plane_kit_core.runtime_effect_observation import RuntimeEffectIntent
from control_plane_kit_operations.activity_journal import activity_journal_events
from control_plane_kit_operations.effect_attempts import EffectAttemptRecord
from control_plane_kit_operations.health_effect_preparations import HealthEffectPreparationRecord, ReceiverHealthEffectPreparationRecord
from control_plane_kit_operations._execution_lease_recovery_support import locked_recovery_approval
from control_plane_kit_operations.execution_invocations import (
    ExecutionInvocationConflict, ExecutionInvocationDisposition as Disposition, ExecutionInvocationKind as Kind,
    ExecutionInvocationRecord,
    ExecutionInvocationOutcome as Outcome, SIGNED_CHECK_SCOPES, signed_health_invocation_target_fingerprint,
)
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.ordinary_verification_invocations import ordinary_verification_invocation_profile
from control_plane_kit_operations.postgres.configuration_evidence import _joined_read
from control_plane_kit_operations.prepared_replacement_handoff import (
    _ordinary_route, _ordinary_slot_is_exclusive, _require, _target,
)
from control_plane_kit_operations.prepared_replacement_handoff_approval import _require_permission
from control_plane_kit_operations.records import (
    CoordinatorStatus, ExecutionCommandReceiptRecord, ExecutionCommandReceiptStatus, OperationActionRecord,
)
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
    if attempt.state.identity.attempt > 2:
        return _recorded_chain_approval(stores, attempt, intent, marker)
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


def _recorded_health_successors(stores, plan, run, events):
    """Both terminal verdicts identify a worker. Only success can advance Current."""
    health = {activity.activity_id.value for activity in plan.activities
              if is_health_reobservation_operation(activity.operation)}
    restarted = {}
    for start in events:
        if start.kind is ActivityEventKind.STEP_OBSERVATION_RESTARTED and start.activity_id in health:
            restarted.setdefault(start.activity_id, []).append(start)
    successors = []
    if not restarted:
        return ()
    terminal = {ActivityEventKind.STEP_SUCCEEDED: "succeeded", ActivityEventKind.STEP_FAILED: "failed"}
    for event in events:
        if event.kind not in terminal or event.activity_id not in restarted:
            continue
        starts = restarted.pop(event.activity_id)
        start = starts[-1]
        try:
            number = start.evidence.descriptor()["effect_attempt"]["attempt"]
            identity = EffectAttemptIdentity(RunId(run.run_id), start.activity_id, number)
            # The outcome store validates the original approval and every signed
            # verdict against the declared checks during reconstruction.
            recorded = stores.effect_outcomes.get(identity, event.event_id)
            if (recorded.attempt.original_start_event == start
                    and recorded.attempt.latest_transition_event == event
                    and recorded.outcome.status.value == terminal[event.kind]
                    and number == len(starts) + 1 and start.ordinal < event.ordinal):
                # The store proved the signed ancestry. Bind each stored
                # attempt back to its exact event in this journal prefix.
                earlier = tuple(stores.effect_attempts.get(EffectAttemptIdentity(
                    identity.run_id, identity.activity_id, n)) for n in range(1, number))
                chain = (*earlier, recorded.attempt)
                root = chain[0].original_start_event
                if (root.kind is not ActivityEventKind.STEP_STARTED or root not in events
                        or any(item.original_start_event != restart
                               or item.state.prior_attempt != previous.state.identity
                               or previous.original_start_event.ordinal >= restart.ordinal
                               for previous, item, restart in zip(earlier, chain[1:], starts))):
                    raise ValueError("health observation restart history changed")
                successors.append(chain)
                continue
        except (KeyError, ValueError):
            pass
        raise ValueError("restarted health check lacks its signed outcome")
    if restarted:
        raise ValueError("restarted health check lacks its terminal event")
    return tuple(successors)


@dataclass(frozen=True, repr=False)
class _ObservationSettlement:
    links: dict[tuple[str, str], tuple[ExecutionLeaseFence, ...]]
    covered: frozenset[EffectAttemptIdentity]
    unsent: frozenset[str]


def verified_observation_links(stores, request, run, plan, events):
    return verified_observation_settlement(stores, request, run, plan, events).links


def verified_observation_settlement(stores, request, run, plan, events, *, require_success=False):
    """Reconstruct authorized worker changes using only this journal prefix."""
    from control_plane_kit_operations.lifecycle import RunLifecycleConflict

    if not any(e.kind is ActivityEventKind.STEP_OBSERVATION_RESTARTED for e in events):
        return _ObservationSettlement({}, frozenset(), frozenset())
    links, covered, unsent = {}, set(), set()
    try:
        for chain in _recorded_health_successors(stores, plan.plan, run, events):
            if require_success and chain[-1].latest_transition_event.kind is not ActivityEventKind.STEP_SUCCEEDED:
                raise ValueError("restarted health check lacks its signed success")
            # Only the terminal command can have a completed receipt.
            terminal = _renewal_fences(stores, request, plan, chain[-1], events)
            for previous, successor in zip(chain, chain[1:]):
                prior = previous.state.identity
                key = prior.activity_id, successor.original_start_event.event_id
                _require(key not in links and prior not in covered, "duplicate observation restart")
                covered.add(prior)
                links[key] = terminal if successor is chain[-1] else tuple(
                    ExecutionLeaseFence(a.state.fence.worker_id, a.state.fence.generation)
                    for a in (previous, successor))
                if prior.attempt > 1:
                    marker = stores.execution.original_final_invocation(prior,
                        original_event_id=previous.original_start_event.event_id,
                        request_fingerprint=previous.state.request_fingerprint, kind=Kind.SIGNED_HEALTH_TRANSPORT)
                    _require(marker is not None and marker.disposition is Disposition.PLANNED
                             and marker.decision is None and marker.outcome is None, "expected unsent transport")
                    unsent.add(marker.invocation_id)
        return _ObservationSettlement(links, frozenset(covered), frozenset(unsent))
    except (ExecutionInvocationConflict, KeyError, ValueError):
        raise RunLifecycleConflict("run still has unresolved execution work") from None


def _renewal_fences(stores, request, plan, second, events):
    """Recover the worker chain for an already verified terminal read."""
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
             and link["activity_id"] == prior.activity_id and link["attempt"] == prior.attempt
             and (not http or prior.attempt == 1) and second.state.identity.attempt == prior.attempt + 1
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
    # The receipt describes the instant of the terminal return. A later failure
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


def _route_digest(runtime_id, assignment, preparation):
    return permission_fingerprint(dict(runtime=runtime_id, assignment=assignment.assignment_id,
        revision=assignment.revision, request=preparation.request_digest.value,
        gateway=preparation.transit_grant.gateway_target.descriptor()))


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
    return runtime, _route_digest(runtime_id, assignment, preparation)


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
        details = _observation_details(request, plan, marker, command, rows, runtime.registration_id, route, checks)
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


def _observation_details(request, plan, marker, command, rows, registration_id, route, checks):
    workspace_id = marker.workspace_id
    run_id, activity_id, attempt = marker.command.run_id, marker.activity_id, marker.attempt
    dispatch_id = marker.invocation_id
    return dict(workspace_id=workspace_id, run_id=run_id, activity_id=activity_id, attempt=attempt,
        original_dispatch_id=dispatch_id, original_event_id=marker.original_event_id,
        original_request_fingerprint=marker.request_fingerprint, original_worker_id=command.worker_id,
        original_generation=command.claim_generation, request_id=request.identity.request_id,
        session_id=request.identity.session_id, plan_id=plan.plan_id, base_graph_id=plan.base_graph_id,
        desired_graph_id=plan.desired_graph_id, desired_revision=plan.desired_graph_revision,
        base_realized_projection_id=plan.base_realized_projection_id, desired_realized_projection_id=plan.desired_realized_projection_id,
        target_fingerprint=marker.target_fingerprint, runtime_registration_id=registration_id,
        route_fingerprint=route,
        family_fingerprint=permission_fingerprint({"rows": [r.descriptor() for r in rows]}),
        checks=checks, approval_request_id=request.approval_request_id,
        approval_decision_id=request.approval_decision_id)


@dataclass(frozen=True, repr=False)
class _SignedRead:
    """One decoded journal position. Only the summary may leave Operations."""
    effect: EffectAttemptRecord
    intent: RuntimeEffectIntent
    command: ExecutionCommandReceiptRecord
    preparation: HealthEffectPreparationRecord | ReceiverHealthEffectPreparationRecord
    keys: tuple[ExecutionInvocationRecord, ...]
    marker: ExecutionInvocationRecord

    @property
    def identity(self):
        return self.effect.state.identity

    @property
    def calls(self):
        return (*self.keys, self.marker)

    @property
    def returned(self):
        return tuple(k for k in self.keys if k.outcome is Outcome.RETURNED)


@dataclass(frozen=True, repr=False)
class _SignedHistory:
    reads: tuple[_SignedRead, ...]
    links: tuple[dict, ...]
    fingerprint: str

    @property
    def covered(self):
        return tuple(item.identity for item in self.reads)

    @property
    def tip(self):
        return self.reads[-1]

    def summary(self):
        return dict(root_attempt=self.reads[0].identity.attempt,
                    root_transport="returned-without-verdict",
                    transport=self.tip.marker.disposition.value,
                    returned_key_count=len(self.tip.returned))


def _signed_read(stores, request, plan, effect):
    identity = effect.state.identity
    saved = stores.effect_attempt_intents.get(identity)
    intent = saved.intent
    _require(is_health_reobservation_operation(intent.operation) and type(intent.operation) is not WaitForHealthy
             and saved.identity == identity and saved.original_start_event == effect.original_start_event
             and saved.workspace_id == request.identity.workspace_id and saved.request_id == request.identity.request_id
             and saved.request_fingerprint == effect.state.request_fingerprint
             and intent.source.plan_id == plan.plan_id and plan.plan.activity(intent.activity_id).operation == intent.operation,
             "signed observation intent changed")
    marker = stores.execution.original_final_invocation(identity, original_event_id=saved.original_start_event.event_id,
        request_fingerprint=saved.request_fingerprint, kind=Kind.SIGNED_HEALTH_TRANSPORT)
    preparation = stores.health_effect_preparations.get(identity)
    _require(marker is not None and marker.workspace_id == saved.workspace_id
             and marker.target_fingerprint == signed_health_invocation_target_fingerprint(preparation)
             and marker.original_event_id == preparation.original_event_id
             and marker.request_fingerprint == preparation.request_fingerprint, "signed transport changed")
    command = stores.execution.command_receipt_for_idempotency(identity.run_id.value, marker.command.idempotency_key)
    _require(command is not None and command.managed_intent is not None
             and command.worker_id == effect.state.fence.worker_id == command.managed_intent.actor.subject_id
             and command.claim_generation == effect.state.fence.generation
             and command.intent_fingerprint == marker.command.intent_fingerprint
             and command.initial_run.plan_id == plan.plan_id
             and command.initial_run.admission.request_id == saved.request_id,
             "signed command changed")
    slots = preparation.transit_authorization_id, preparation.workload_authorization_id
    _require(slots[0] != slots[1], "duplicate signing authorization")
    keys = tuple(stores.execution.command_invocation_for_slot(marker.command,
        activity_id=identity.activity_id, kind=Kind.SECRET_RESOLUTION, authorization_id=slot) for slot in slots)
    _require(all(key is None or (key.attempt == marker.attempt and key.workspace_id == marker.workspace_id
                 and key.original_event_id == marker.original_event_id and key.request_fingerprint == marker.request_fingerprint
                 and key.command == marker.command) for key in keys), "signed key evidence changed")
    return _SignedRead(effect, intent, command, preparation, tuple(k for k in keys if k is not None), marker)


def _require_open_read(item):
    if item.identity.attempt > 1:
        _require(item.marker.disposition is Disposition.PLANNED and item.marker.decision is None
                 and item.marker.outcome is None, "signed transport was already admitted or denied")
    _require(item.effect.state.status is EffectAttemptStatus.STARTED
             and item.effect.latest_transition_event == item.effect.original_start_event
             and item.effect.state.recovery_decision is None
             and item.command.status is ExecutionCommandReceiptStatus.INCOMPLETE,
             "signed observation already settled")
    _require(len(item.returned) == 2 and item.keys[0].decision == item.keys[1].decision,
             "two returned key lookups required")
    if item.identity.attempt == 1:
        _require(item.marker.outcome is Outcome.RETURNED and item.marker.decision == item.keys[0].decision,
                 "original signed read must have returned")


def _historical_assignment(stores, installation, item):
    from .managed_runtime_assignments import ManagedRuntimeAssignmentHistoryCursor, ManagedRuntimeAssignmentStatus
    decision = item.keys[0].decision
    _require(decision.assignment_revision is not None, "missing signed route evidence")
    binding = (installation, item.marker.workspace_id, item.intent.operation.target.runtime_id, item.intent.authority_ref)
    revision = decision.assignment_revision
    cursor = None if revision == 1 else ManagedRuntimeAssignmentHistoryCursor(*binding, revision - 1)
    history = stores.managed_runtime_assignments.history(*binding, limit=1, cursor=cursor)
    _require(history and history[0].resulting_assignment.revision == revision, "missing recorded assignment")
    assignment = history[0].resulting_assignment
    _require(assignment.status is ManagedRuntimeAssignmentStatus.ACTIVE
             and assignment.assignment_id == decision.assignment_id, "signed assignment changed")
    return assignment


def _recorded_rights(stores, installation, workspace, actor, revision, scopes):
    _require(type(revision) is int and revision > 0, "invalid recorded permission revision")
    rows = stores.workspace_permissions.history(installation, workspace, actor, limit=1, after=revision - 1)
    _require(rows and rows[0].revision == revision and set(scopes).issubset(rows[0].resulting_scopes),
             "missing recorded permission evidence")


def _signed_proposal(request, plan, item, registration_id, route, installation, worker, revision, prefix):
    """Rebuild the same proposal for display and later historical verification."""
    data = _observation_details(request, plan, item.marker, item.command, item.calls,
        registration_id, route, [item.preparation.request.kind.value])
    data.update(profile=_PROFILE, authorization_id=_authorization_id(item.marker.invocation_id),
        installation_id=installation, next_worker_identity=worker.descriptor(),
        next_worker_id=worker.subject_id, next_generation=item.command.claim_generation + 1,
        successor_permission_revision=revision)
    if item.identity.attempt == 1:
        # Preserve the exact first-successor wire fingerprint.
        data.update(status="approval-required")
    else:
        data.update(status="preview-only", next_action="request-approval", root_attempt=1,
            root_transport="returned-without-verdict", transport=item.marker.disposition.value,
            returned_key_count=len(item.returned), next_attempt=item.identity.attempt + 1,
            missing_scopes=[], history_fingerprint=prefix)
    return dict(data, proposal_fingerprint=permission_fingerprint(data))


def _require_signed_proposal(stores, request, plan, installation, previous, worker, prefix, link):
    assignment = _historical_assignment(stores, installation, previous)
    proposal = _signed_proposal(request, plan, previous, assignment.registration_id,
        _route_digest(assignment.runtime_id, assignment, previous.preparation),
        installation, worker, link.get("successor_permission_revision"), prefix)
    _require(link.get("status") == "approved" and
             all(link.get(k) == v for k, v in proposal.items() if k != "status"),
             "signed proposal changed")
    return assignment


def _signed_link(stores, request, plan, approval, installation, previous, current, prefix):
    """Reconstruct the approved proposal against historical grants and the original target."""
    _require_open_read(previous)
    marker, command = previous.marker, current.command
    link = load_health_reobservation(stores, _authorization_id(marker.invocation_id))
    _require(link is not None and link.get("status") == "approved", "signed approval evidence changed")
    assignment = _require_signed_proposal(stores, request, plan, installation, previous,
                                          command.managed_intent.actor, prefix, link)
    _require(command.idempotency_key == "reobservation-" + marker.invocation_id
             and command.max_effects == 1 and command.claim_generation == previous.command.claim_generation + 1,
             "signed approval evidence changed")
    if previous.identity.attempt == 1:
        _recorded_rights(stores, installation, marker.workspace_id, previous.command.managed_intent.actor,
            marker.decision.permission_revision, SIGNED_CHECK_SCOPES)
    actor = link["approved_by"]
    _recorded_rights(stores, installation, marker.workspace_id,
        PrincipalIdentity(actor["issuer"], actor["subject_id"], PrincipalKind.OPERATOR),
        link.get("approval_permission_revision"), (approval.required_scope,))
    _recorded_rights(stores, installation, marker.workspace_id, command.managed_intent.actor,
        link.get("successor_permission_revision"), SIGNED_CHECK_SCOPES)
    for key in current.returned:
        _require(key.decision.permission_revision == link["successor_permission_revision"]
                 and key.decision.assignment_id == assignment.assignment_id
                 and key.decision.assignment_revision == assignment.revision, "signed key authority changed")
    return link


def _signed_history(stores, request, plan, effects):
    """Fold existing ordered rows once, without fetching every earlier prefix per successor."""
    from .records import _signed_projection_validation
    installation = stores.workspace_permissions.installation_receipt()
    _require(installation is not None, "workspace authority unavailable")
    approval = stores.activity_history.get_approval_request(request.approval_request_id)
    def verify(previous, current, prefix):
        return _signed_link(stores, request, plan, approval, installation.installation_id, previous, current, prefix)

    with _signed_projection_validation():
        return _fold_signed_history((_signed_read(stores, request, plan, effect) for effect in effects), verify)


def _fold_signed_history(items, verify):
    """Read each position and validate each adjacent link once, including its prefix commitment."""
    reads, links, prefix = [], [], None
    for number, item in enumerate(items, 1):
        prior = reads[-1] if reads else None
        expected_kind = ActivityEventKind.STEP_OBSERVATION_RESTARTED if prior else ActivityEventKind.STEP_STARTED
        _require(item.identity.attempt == number and item.effect.original_start_event.kind is expected_kind
                 and item.effect.state.prior_attempt == (prior.identity if prior else None),
                 "signed observation chain is not contiguous")
        if prior:
            _require(item.intent == prior.intent
                     and item.effect.original_start_event.ordinal > prior.effect.original_start_event.ordinal,
                     "signed predecessor changed")
            link = verify(prior, item, prefix)
            prefix = permission_fingerprint({"previous": prefix, "link": link})
            links.append(link)
        reads.append(item)
    _require(links, "signed successor missing")
    return _SignedHistory(tuple(reads), tuple(links), prefix)


def _exclusive_chain(read, history):
    tip = history.tip.identity
    run, activity = tip.run_id.value, tip.activity_id
    calls = [call.invocation_id for item in history.reads for call in item.calls]
    # Only verified coordinates are exempt. Even an extra completed call on
    # this activity is evidence of a different family.
    row, = read.query("""
        SELECT EXISTS (SELECT FROM cpk_effect_attempts WHERE run_id=%s
                       AND activity_id<>%s AND status IN ('started','uncertain'))
            OR EXISTS (SELECT FROM cpk_execution_command_invocations WHERE run_id=%s
                       AND invocation_id<>ALL(%s::text[]) AND
                       (activity_id=%s OR disposition='planned' OR outcome IN ('pending','unknown')))
            OR EXISTS (SELECT FROM cpk_effect_attempt_outcomes WHERE run_id=%s AND activity_id=%s)
        """, (run, activity, run, calls, activity, run, activity), records=1, octets=1, cells=1)
    _require(row[0] is False, "another effect or invocation requires review")


def _read_chain(stores, read, request, plan, run_id, activity, number, *, terminal=None):
    from .receiver_execution_scopes import MAX_EFFECT_ROWS
    rows = read.bounded_rows("cpk_effect_attempts", (("attempt", "int", 12),),
        "run_id=%s AND activity_id=%s", (run_id, activity),
        maximum=MAX_EFFECT_ROWS, point=False, order="attempt")
    _require(len(rows) == number, "signed attempt is not the latest")
    return _signed_history(stores, request, plan, (
        terminal if terminal is not None and n == number else stores.effect_attempts.get(
            EffectAttemptIdentity(RunId(run_id), activity, n)) for n, in rows))


def _recorded_chain_approval(stores, attempt, intent, marker):
    """Check an admitted tip during insertion and on historical reads.

    The caller supplies the tip being recorded. Requiring a completed command
    or loading its outcome here would make recording depend on itself.
    """
    from .postgres.configuration_evidence import _active_read, _composed_read
    identity = attempt.state.identity
    evidence = _joined_read if _active_read(stores.connection) is not None else _composed_read
    with evidence(stores.connection) as read:
        request = stores.execution.get_request(intent.source.request_id)
        plan = stores.activity_history.get_plan(intent.source.plan_id)
        history = _read_chain(stores, read, request, plan, identity.run_id.value,
                              identity.activity_id, identity.attempt, terminal=attempt)
        tip = history.tip
        previous = history.reads[-2].preparation
        _require(tip.intent == intent and tip.marker == marker and marker.disposition is Disposition.ADMITTED
                 and len(tip.returned) == 2 and all(k.decision == marker.decision for k in tip.keys)
                 and tip.preparation.transit_key_registration_id == previous.transit_key_registration_id
                 and tip.preparation.workload_key_registration_id == previous.workload_key_registration_id,
                 "signed observation transport or key evidence changed")
        calls = [call.invocation_id for item in history.reads for call in item.calls]
        row, = read.query("""
            SELECT EXISTS (SELECT FROM cpk_execution_command_invocations WHERE run_id=%s
                           AND activity_id=%s AND invocation_id<>ALL(%s::text[]))
                OR EXISTS (SELECT FROM cpk_effect_attempt_outcomes WHERE run_id=%s
                           AND activity_id=%s AND attempt<>%s)
            """, (identity.run_id.value, identity.activity_id, calls, identity.run_id.value,
                  identity.activity_id, identity.attempt), records=1, octets=1, cells=1)
        _require(row[0] is False, "unrelated evidence in signed observation")
        return history.links[-1]


def _chain_at(stores, read, request, plan, run_id, activity, number):
    history = _read_chain(stores, read, request, plan, run_id, activity, number)
    _exclusive_chain(read, history)
    return history


def _chain_signing_approval(stores, request, plan, attempt, marker, *, final_transport):
    """Every signing admission must still be the one approved open tip."""
    from .postgres.configuration_evidence import _active_read, _composed_read
    identity = attempt.state.identity
    # The coordinator pauses preparation accounting during dispatch. Use
    # this signing transaction's own ledger then, preserving any active one.
    evidence = _joined_read if _active_read(stores.connection) is not None else _composed_read
    with evidence(stores.connection) as read:
        history = _chain_at(stores, read, request, plan, identity.run_id.value,
                            identity.activity_id, identity.attempt)
        tip, prior = history.tip, history.reads[-2]
        link = history.links[-1]
        _require(tip.effect == attempt and marker == tip.marker
                 and marker.disposition is Disposition.PLANNED
                 and tip.command.status is ExecutionCommandReceiptStatus.INCOMPLETE,
                 "signed successor changed")
        if final_transport:
            # A partial preparation may request another key, never a send.
            _require_open_read(tip)
        _require_original_signed_start(stores, plan, attempt.original_start_event)
        runtime, route = _signed_route(stores, request, prior.intent, prior.keys[0],
                                       prior.preparation, lock=True)
        _require(runtime.registration_id == link["runtime_registration_id"]
                 and route == link["route_fingerprint"]
                 and tip.preparation.transit_key_registration_id == prior.preparation.transit_key_registration_id
                 and tip.preparation.workload_key_registration_id == prior.preparation.workload_key_registration_id,
                 "approved route or signing keys changed")
        return link


def _require_current_keys(stores, preparation):
    """Check retained selections under lock without reusing either grant."""
    selected = []
    for name in ("transit", "workload"):
        grant = getattr(preparation, name + "_grant")
        key = stores.delegation_signing_keys.require_unambiguous_active(preparation.workspace_id, grant.purpose)
        _require(key.registration_id == getattr(preparation, name + "_key_registration_id")
                 and key.issuer == grant.issuer and key.key_id == grant.key_id, "signed key selection changed")
        selected.append(key)
    truth = stores.node_control_signing_authority.get_health_for_share(preparation)
    for key, family in zip(selected, (truth.transit, truth.workload)):
        _require(key.private_key_reference == family.reference.reference == family.authorization.reference,
                 "signed key reference changed")


def _successor_preview(stores, workspace, run_id, activity, number, dispatch, worker_id, *,
                       lock=False, approved=None):
    with _joined_read(stores.connection) as read:
        _, request, plan = _target(stores, read, workspace, run_id)
        _require(number < 2_147_483_647, "signed attempt number exhausted")
        history = _chain_at(stores, read, request, plan, run_id, activity, number)
        tip = history.tip
        _require(tip.marker.invocation_id == dispatch, "signed transport changed")
        _require_open_read(tip)
        _require_original_signed_start(stores, plan, tip.effect.original_start_event)
        if approved is None:
            _require(request.claim.fence == ExecutionLeaseFence(tip.command.worker_id, tip.command.claim_generation),
                     "successor lease changed")
            expired, = read.query("SELECT lease_expires_at<=statement_timestamp() FROM cpk_execution_requests WHERE request_id=%s",
                                  (request.identity.request_id,), records=1, octets=1, cells=1)
            _require(expired[0] is True, "successor lease is active")
        # The transport has no decision. Both returned key lookups attest the
        # same approved assignment. Compare that to the live selection.
        runtime, route = _signed_route(stores, request, tip.intent, tip.keys[0], tip.preparation, lock=lock)
        _require(runtime.registration_id == history.links[-1]["runtime_registration_id"], "signed runtime changed")
        worker = PrincipalIdentity(tip.command.managed_intent.actor.issuer, worker_id, PrincipalKind.WORKER)
        installation = history.links[-1]["installation_id"]
        binding = stores.workspace_permissions.get(installation, workspace, worker, for_update=lock)
        missing = set(SIGNED_CHECK_SCOPES).difference(binding.scopes if binding else ())
        if missing:
            _require(not lock, "successor permissions changed")
            return dict(history.summary(), status="blocked", next_action="grant-worker-permissions",
                attempt=number, next_attempt=number + 1, next_worker_id=worker_id,
                missing_scopes=sorted(s.value for s in missing))
        if lock:
            _require_current_keys(stores, tip.preparation)
        proposal = _signed_proposal(request, plan, tip, runtime.registration_id, route, installation,
                                    worker, binding.revision, history.fingerprint)
        if approved is None:
            return proposal
        _require(approved["status"] == "approved" and
                 all(approved.get(k) == v for k, v in proposal.items() if k != "status"),
                 "signed proposal changed")
        require_successor_rights(stores, approved, request, lock=lock)
        return tip.marker, tip.intent, tip.preparation


def read_health_reobservation(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, next_worker_id):
    receipt = load_health_reobservation(stores, _authorization_id(dispatch_id))
    if receipt is not None:
        locator = (workspace_id, run_id, activity_id, attempt, next_worker_id)
        recorded = tuple(receipt[key] for key in ("workspace_id", "run_id", "activity_id", "attempt", "next_worker_id"))
        _require(recorded == locator, "observation approval unavailable for this target")
        with _joined_read(stores.connection) as read:
            result = read.query("""
                SELECT lease_expires_at<=statement_timestamp() AND NOT EXISTS (
                    SELECT FROM cpk_effect_attempts WHERE run_id=%s AND activity_id=%s AND attempt=%s)
                FROM cpk_execution_requests WHERE request_id=%s AND workspace_id=%s
                  AND EXISTS (SELECT FROM cpk_execution_command_invocations
                              WHERE invocation_id=%s AND kind='signed-health-transport' AND run_id=%s)
                """, (run_id, activity_id, attempt + 1, receipt["request_id"], workspace_id, dispatch_id, run_id),
                records=1, octets=1, cells=1)
        if result and result[0][0] is True:
            return dict(status="blocked", reason="approved-without-start", attempt=attempt,
                        next_action="review-approval", authorization_id=receipt["authorization_id"])
        return receipt
    if attempt > 1:
        return _successor_preview(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, next_worker_id)
    return _preview(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, next_worker_id, lock=False)


def _lock_signed_commands(stores, workspace, run_id, activity, attempt, dispatch):
    """Serialize with admission and outcome writers in predecessor order."""
    from .receiver_execution_scopes import MAX_EFFECT_ROWS
    with _joined_read(stores.connection) as read:
        rows = read.bounded_rows("cpk_execution_command_invocations",
            (("attempt", "int", 12), ("command_key", "text", 800), ("invocation_id", "text", 64)),
            "workspace_id=%s AND run_id=%s AND activity_id=%s AND attempt<=%s AND kind='signed-health-transport'",
            (workspace, run_id, activity, attempt), maximum=MAX_EFFECT_ROWS, point=False, order="attempt")
    _require(len(rows) == attempt and rows[-1][2] == dispatch, "signed predecessor changed")
    for index, (number, key, _) in enumerate(rows, 1):
        _require(number == index and (index == 1 or key == "reobservation-" + rows[index-2][2]),
                 "signed command order changed")
        stores.execution.lock_command_idempotency(run_id, key)


class HealthReobservationApprovalService:
    def __init__(self, unit_of_work, *, installation_id=None):
        self._unit_of_work = unit_of_work
        self._installation_id = installation_id

    def approve(self, context, *, run_id, activity_id, attempt, dispatch_id, next_worker, proposal_fingerprint,
                idempotency_key, lease_duration_seconds=600):
        _require(attempt == 1, "later signed observations await settlement support")
        return self._approve(context, run_id=run_id, activity_id=activity_id, attempt=attempt,
            dispatch_id=dispatch_id, next_worker=next_worker, proposal_fingerprint=proposal_fingerprint,
            idempotency_key=idempotency_key, lease_duration_seconds=lease_duration_seconds)

    def _approve(self, context, *, run_id, activity_id, attempt, dispatch_id, next_worker, proposal_fingerprint,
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
            if attempt > 1:
                _require(locator[1] is Kind.SIGNED_HEALTH_TRANSPORT, "signed transport required")
                _lock_signed_commands(stores, workspace, run_id, activity_id, attempt, dispatch_id)
            else:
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
            preview = _successor_preview if attempt > 1 else _preview
            proposal = preview(stores, workspace, run_id, activity_id, attempt, dispatch_id, next_worker.subject_id, lock=True)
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
    if receipt["attempt"] > 1:
        _require(lock and not admitted, "signed successor requires locked start")
        return _successor_preview(stores, receipt["workspace_id"], receipt["run_id"], receipt["activity_id"],
            receipt["attempt"], receipt["original_dispatch_id"], receipt["next_worker_id"], lock=True, approved=receipt)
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
