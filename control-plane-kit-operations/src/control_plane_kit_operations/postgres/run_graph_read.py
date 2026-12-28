"""Correlate one run's recorded evidence in its caller's read-only transaction."""
from dataclasses import replace
from datetime import datetime

from control_plane_kit_core.operations import EffectAttemptStatus

from control_plane_kit_operations._execution_lease_recovery_support import locked_recovery_approval
from control_plane_kit_operations.competing_execution_retirement import load_publication_closure
from control_plane_kit_operations.effect_attempts import EffectAttemptEventEvidence
from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict, ExecutionInvocationKind
from control_plane_kit_operations.records import execution_command_public_id
from control_plane_kit_operations.runtime_management_targets import is_signed_management_health_operation
from control_plane_kit_operations.lifecycle import RunLifecycleError
from control_plane_kit_operations.receiver_execution_scopes import MAX_EFFECT_ROWS, ReceiverScopeCapacity
from control_plane_kit_operations.read_services.run_graph import RunGraphReadError, _PublicationClosure, project_run_graph

from . import effect_attempt_store
from .configuration_evidence import _Capacity, _Unavailable, _composed_read
from .execution import (
    _INVOCATION_READ_COLUMNS, _RECEIPT_READ_COLUMNS, _command_receipt, _invocation_row,
    _require_reobservation_origin, _require_verification_suffix_owner, _verification_handoff,
)
from .temporal import decode_postgres_timestamp


class RunGraphSnapshot:
    def __init__(self, stores):
        self._stores = stores

    def read(self, workspace_id, run_id, activity_id=None):
        category = "unavailable"
        with _composed_read(self._stores.connection) as read:
            try:
                return self._read(read, workspace_id, run_id, activity_id)
            except RunGraphReadError as error:
                category = error.category
            except (_Capacity, ReceiverScopeCapacity):
                category = "capacity"
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError,
                    RunLifecycleError, ExecutionInvocationConflict):
                # Some older owner decoders translate their nested read error.
                if read.accounting.refused_limit:
                    category = "capacity"
        raise RunGraphReadError(category)

    def _read(self, read, workspace_id, run_id, activity_id):
        stores = self._stores
        # Establish disclosure before loading even the run's size or payload.
        rows = read.query(
            """SELECT transaction_timestamp()::text,
                      EXISTS (SELECT 1 FROM cpk_activity_plans p
                              JOIN cpk_operation_sessions s ON s.session_id=p.session_id
                              WHERE p.plan_id=r.plan_id AND p.plan_id=q.plan_id
                                AND s.session_id=q.session_id AND s.workspace_id=q.workspace_id),
                      EXISTS (SELECT 1 FROM cpk_approval_requests a
                              JOIN cpk_operation_sessions s ON s.session_id=a.session_id
                              WHERE a.request_id=q.approval_request_id AND s.workspace_id=q.workspace_id)
               FROM cpk_activity_runs r JOIN cpk_execution_requests q ON q.request_id=r.request_id
               WHERE r.run_id=%s AND q.workspace_id=%s""",
            (run_id, workspace_id), records=1, octets=66, cells=3, identities=6,
        )
        if not rows:
            raise RunGraphReadError("missing")
        timestamp, scoped_plan, scoped_approval = rows[0]
        if not (scoped_plan and scoped_approval):
            raise _Unavailable
        snapshot_at = decode_postgres_timestamp(datetime.fromisoformat(timestamp))
        run = stores.execution.get_run(run_id)
        request = stores.execution.get_request(run.admission.request_id)
        session = stores.activity_history.get_session(request.identity.session_id)
        # This helper validates historical approval (including rotation children)
        # using selects only. No current policy or worker admission is replayed.
        _, _, plan = locked_recovery_approval(stores, request)
        if (request.identity.workspace_id != workspace_id or session.workspace_id != workspace_id
                or plan.plan_id != run.plan_id or plan.session_id != session.session_id):
            raise _Unavailable
        planned = {activity.activity_id.value: activity.operation for activity in plan.plan.activities}
        if activity_id is not None and activity_id not in planned:
            raise RunGraphReadError("missing")
        latest = read.bounded_rows("cpk_activity_runs", (("run_id", "text", 200), ("plan_id", "text", 2048)),
            "request_id=%s", (request.identity.request_id,), order="attempt DESC")
        if not latest or latest[0][1] != run.plan_id:
            raise _Unavailable
        latest_run_id = latest[0][0]
        events = stores.execution.events_for_run(run_id)
        if any(event.activity_id is not None and event.activity_id not in planned for event in events):
            raise _Unavailable
        where = "run_id=%s"
        params = (run_id,)
        if activity_id is not None:
            where += " AND activity_id=%s"
            params += (activity_id,)
        attempts = _attempts(stores, read, where, params, events, workspace_id, request, planned)
        _require_attempt_events(events, attempts, activity_id)
        commands = _commands(read, run, planned, events)
        calls = _invocations(stores.execution, read, where, params, request, planned, attempts, commands)
        _project_signed_histories(stores, request, plan, planned, attempts, calls)
        graph = project_run_graph(workspace_id=workspace_id, run=run, request=request, plan=plan,
            events=events, snapshot_at=snapshot_at, latest_run_id=latest_run_id,
            attempts=tuple(summary for _, summary in attempts.values()),
            commands=tuple(summary for _, summary in commands.values()),
            invocations=calls, activity_id=activity_id)
        if request.status.value == "abandoned":
            closure = load_publication_closure(stores, request, run)
            if closure is not None:
                return replace(graph, publication_closure=_PublicationClosure(
                    closure["reason"], closure["original"]["run_id"], closure["publication_action_id"]))
        return graph


def _outcome_summary(direct, event_id, operation):
    summary = dict(status=direct.attempt.state.status.value, profile=direct.outcome.profile.value,
                   event_id=event_id)
    if (direct.attempt.state.status is EffectAttemptStatus.UNCERTAIN
            and is_signed_management_health_operation(operation)):
        # Only the two closed operational reasons may leave the evidence store.
        failure = getattr(getattr(direct.outcome, "result", None), "failure", None)
        if (failure is not None and failure.code == "runtime.provider-result-unknown"
                and failure.details.get("boundary") == "managed-health"
                and failure.details.get("reason") in ("return-outside-grant", "read-failed")):
            summary["health_reason"] = failure.details["reason"]
    return summary


def _project_signed_histories(stores, request, plan, planned, attempts, calls):
    from control_plane_kit_operations.health_reobservation import _signed_history
    signed = {}
    for (activity, number), (record, _) in attempts.items():
        if is_signed_management_health_operation(planned[activity]):
            signed.setdefault(activity, []).append(record)
    retained = {activity: set() for activity, records in signed.items() if len(records) > 1}
    for call in calls:
        if call["activity_id"] in retained:
            retained[call["activity_id"]].add(call["invocation_id"])
    for activity, identifiers in retained.items():
        history = _signed_history(stores, request, plan, signed[activity])
        if identifiers != {call.invocation_id for item in history.reads for call in item.calls}:
            raise _Unavailable
        attempts[(activity, history.tip.identity.attempt)][1]["recovery"] = history.summary()


def _attempts(stores, read, where, params, events, workspace_id, request, planned):
    # Reuse the owner decoder against events already loaded for the journal.
    numbers = {"attempt", "fence_generation", "prior_attempt", "original_event_ordinal", "latest_event_ordinal"}
    columns = tuple((name, "int" if name in numbers else "text", 2048)
                    for name in effect_attempt_store._COLUMN_NAMES)
    rows = read.bounded_rows("cpk_effect_attempts", columns, where, params,
                             maximum=MAX_EFFECT_ROWS, point=False, order="activity_id,attempt")
    by_event = {event.event_id: event for event in events}
    attempts = {}
    for row in rows:
        record = effect_attempt_store._record_from_events(row, by_event[row[15]], by_event[row[18]])
        state = record.state
        summary = dict(activity_id=state.identity.activity_id, attempt=state.identity.attempt,
                       status=state.status.value, worker_id=state.fence.worker_id,
                       claim_generation=state.fence.generation, original_event_id=record.original_start_event.event_id,
                       latest_event_id=record.latest_transition_event.event_id, outcome=None)
        attempts[(state.identity.activity_id, state.identity.attempt)] = (record, summary)

    outcomes = read.bounded_rows("cpk_effect_attempt_outcomes",
        (("activity_id", "text", 200), ("attempt", "int", 12), ("direct_event_id", "text", 2048),
         ("request_id", "text", 2048), ("workspace_id", "text", 2048)), where, params,
        maximum=MAX_EFFECT_ROWS, point=False, order="activity_id,attempt")
    for step_id, number, event_id, request_id, outcome_workspace in outcomes:
        if outcome_workspace != workspace_id or request_id != request.identity.request_id:
            raise _Unavailable
        attempt, summary = attempts[(step_id, number)]
        direct = stores.effect_outcomes.get(attempt.state.identity, event_id)
        if (direct.workspace_id != workspace_id or direct.attempt.original_start_event != attempt.original_start_event
                or direct.attempt.state.request_fingerprint != attempt.state.request_fingerprint):
            raise _Unavailable
        decision = attempt.state.recovery_decision
        if decision is None:
            if direct.attempt != attempt:
                raise _Unavailable
        elif decision.uncertain_fingerprint != direct.attempt.state.outcome_fingerprint:
            raise _Unavailable
        summary["outcome"] = _outcome_summary(direct, event_id, planned[step_id])
    for attempt, summary in attempts.values():
        if (summary["outcome"] is None and attempt.state.status is not EffectAttemptStatus.STARTED
                and attempt.state.recovery_decision is None):
            raise _Unavailable
    return attempts


def _require_attempt_events(events, attempts, activity_id):
    # Legacy step events need not claim an effect attempt. A positive commitment
    # must resolve to its own retained row and agree with its first/last events.
    bounds = {}
    for event in events:
        if activity_id is not None and event.activity_id != activity_id:
            continue
        evidence = event.evidence.descriptor()
        if "effect_attempt" in evidence:
            commitment = EffectAttemptEventEvidence(**evidence["effect_attempt"])
            key = event.activity_id, commitment.attempt
            if key not in attempts:
                raise _Unavailable
            bounds.setdefault(key, [event.event_id, event.event_id])[1] = event.event_id

    for key, (record, _) in attempts.items():
        if (bounds.get(key) != [record.original_start_event.event_id, record.latest_transition_event.event_id]
                or (key[1] > 1 and (key[0], key[1] - 1) not in attempts)):
            raise _Unavailable


def _commands(read, run, planned, events):
    rows = read.bounded_rows("cpk_execution_command_receipts", _RECEIPT_READ_COLUMNS,
        "run_id=%s", (run.run_id,), maximum=MAX_EFFECT_ROWS, point=False, order="idempotency_key")
    commands = {}
    for row in rows:
        receipt = _command_receipt(row)
        key = receipt.idempotency_key
        if (receipt.run_id != run.run_id or receipt.initial_run.admission != run.admission
                or receipt.initial_run.plan_id != run.plan_id or receipt.initial_run.retry != run.retry
                or receipt.initial_run.created_at != run.created_at
                or (receipt.result is not None and receipt.result.activity_id is not None
                    and receipt.result.activity_id not in planned)):
            raise _Unavailable
        # Keys are arbitrary caller-supplied text. Expose only an opaque, run-scoped reference.
        diagnostic = receipt.diagnostic
        if diagnostic is not None:
            ordinal = diagnostic.last_committed_event_ordinal
            if (ordinal > len(events) or events[ordinal - 1].ordinal != ordinal
                    or datetime.fromisoformat(events[ordinal - 1].occurred_at) > datetime.fromisoformat(diagnostic.occurred_at)):
                raise _Unavailable
        command_id = execution_command_public_id(run.run_id, key)
        outcome = receipt.result or diagnostic
        commands[key] = receipt, dict(command_id=command_id, worker_id=receipt.worker_id,
                                      claim_generation=receipt.claim_generation, status=receipt.status.value,
                                      diagnostic=diagnostic, evidence_reads=outcome.evidence_reads if outcome else None)
    return commands


def _invocations(store, read, where, params, request, planned, attempts, commands):
    rows = read.bounded_rows("cpk_execution_command_invocations", _INVOCATION_READ_COLUMNS,
        where, params, maximum=MAX_EFFECT_ROWS, point=False, order="command_key,invocation_id")
    calls = tuple(_invocation_row(row) for row in rows)
    families = {}
    for call in calls:
        if call.kind is ExecutionInvocationKind.ORDINARY_VERIFICATION_ACQUISITION:
            coordinate = call.activity_id, call.attempt
            if coordinate in families:
                raise _Unavailable
            families[coordinate] = call
    # Obtain the decisions for this read-only snapshot in a single indexed
    # set lookup. A run with only original workers needs no per-attempt lookups.
    candidates = {"prepared-handoff:" + marker.invocation_id: marker for marker in families.values()}
    links = {}
    if candidates:
        found = read.bounded_rows("cpk_operation_actions", (("action_id", "text", 100),),
            "action_id=ANY(%s)", (list(candidates),), maximum=len(candidates), order="action_id")
        for action_id, in found:
            marker = candidates[action_id]
            link = _verification_handoff(store, marker)
            if link is None:
                raise _Unavailable
            links[marker.invocation_id] = link
    result = []
    for call in calls:
        receipt, command = commands[call.command.idempotency_key]
        if (call.workspace_id != request.identity.workspace_id or call.activity_id not in planned
                or call.command.run_id != receipt.run_id
                or call.command.intent_fingerprint != receipt.intent_fingerprint):
            raise _Unavailable
        if call.attempt is not None:
            attempt, _ = attempts[(call.activity_id, call.attempt)]
            if (attempt.original_start_event.event_id != call.original_event_id
                    or attempt.state.request_fingerprint != call.request_fingerprint):
                raise _Unavailable
            marker = families.get((call.activity_id, call.attempt))
            if call is marker:
                fence = attempt.state.fence
                if (receipt.worker_id, receipt.claim_generation) != (fence.worker_id, fence.generation):
                    raise _Unavailable
                if call.attempt > 1:
                    _require_reobservation_origin(store, call, receipt, attempt.state.prior_attempt)
            elif marker is not None:
                link = links.get(marker.invocation_id)
                if call.kind in (ExecutionInvocationKind.ORDINARY_VERIFICATION_CHECK, ExecutionInvocationKind.SECRET_RESOLUTION):
                    _require_verification_suffix_owner(marker, call, receipt, request, attempt.state.fence, link)
                elif link is not None:
                    raise _Unavailable
            elif marker is None and call.kind is ExecutionInvocationKind.ORDINARY_VERIFICATION_CHECK:
                raise _Unavailable
        result.append(dict(invocation_id=call.invocation_id, command_id=command["command_id"],
                           activity_id=call.activity_id, attempt=call.attempt, kind=call.kind.value,
                           disposition=call.disposition.value,
                           outcome=None if call.outcome is None else call.outcome.value))
    return tuple(result)
