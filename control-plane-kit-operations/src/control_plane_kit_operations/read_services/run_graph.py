"""Read one approved activity graph together with evidence from one run."""

from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime

from control_plane_kit_core.identity import PrincipalKind, TrustedCommandContext
from control_plane_kit_core.operations.lifecycle import ActivityEventKind, ActivityRunStatus
from control_plane_kit_core.operations.run_identity import RunId
from control_plane_kit_core.planning.activity_plan import ActivityId
from control_plane_kit_core.planning.codec import activity_operation_descriptor
from control_plane_kit_core.planning.saga import derive_schedule, project_activity_journal
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.activity_journal import activity_journal_events
from control_plane_kit_operations.execution_read_measurement import ExecutionEvidenceReads
from control_plane_kit_operations.lifecycle import _RUN_TRANSITIONS
from control_plane_kit_operations.records import ExecutionCommandDiagnostic
from .errors import ReadModelError


class RunGraphReadError(ReadModelError):
    """Only a public category crosses the snapshot boundary."""

    _errors = {
        "malformed": (400, "run graph identity is malformed"),
        "forbidden": (403, "run graph inspection is forbidden"),
        "missing": (404, "run graph target was not found"),
        "capacity": (409, "run graph evidence exceeds capacity"),
        "unavailable": (409, "run graph evidence is unavailable"),
    }

    def __init__(self, category="unavailable"):
        self.category = category if category in self._errors else "unavailable"
        self.status, message = self._errors[self.category]
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class _ReadSubtotal:
    state: str = "unknown"
    known_fetched_rows: int = 0

    def descriptor(self):
        return {"state": self.state, "known_fetched_rows": self.known_fetched_rows,
                "fetched_rows": self.known_fetched_rows if self.state == "complete" else None}


@dataclass(frozen=True, slots=True)
class RunGraphActivity:
    activity_id: str
    operation: str
    schedule_state: str
    prerequisites: tuple[str, ...]
    unmet_prerequisites: tuple[str, ...]
    dependents: tuple[str, ...]
    waiting_dependents: tuple[str, ...]
    blocked_reason: str | None
    uncertain: bool
    evidence_reads: _ReadSubtotal = _ReadSubtotal()

    def descriptor(self):
        return {
            "activity_id": self.activity_id, "operation": self.operation,
            "schedule_state": self.schedule_state, "uncertain": self.uncertain,
            "prerequisites": list(self.prerequisites),
            "unmet_prerequisites": list(self.unmet_prerequisites),
            "dependents": list(self.dependents), "waiting_dependents": list(self.waiting_dependents),
            "blocked_reason": self.blocked_reason,
            "evidence_reads": self.evidence_reads.descriptor(),
        }


@dataclass(frozen=True, slots=True)
class _Claim:
    worker_id: str
    generation: int
    claimed_at: str
    lease_expires_at: str
    expired: bool


@dataclass(frozen=True, slots=True)
class _Outcome:
    event_id: str
    status: str
    profile: str
    health_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _SignedRecovery:
    root_attempt: int
    root_transport: str
    transport: str
    returned_key_count: int


@dataclass(frozen=True, slots=True)
class _Attempt:
    activity_id: str
    attempt: int
    worker_id: str
    claim_generation: int
    status: str
    original_event_id: str
    latest_event_id: str
    outcome: _Outcome | None
    recovery: _SignedRecovery | None = None

    def descriptor(self):
        value = asdict(self)
        if self.recovery is None:
            del value["recovery"]
        if self.outcome is not None and self.outcome.health_reason is None:
            del value["outcome"]["health_reason"]
        return value


@dataclass(frozen=True, slots=True)
class _Command:
    command_id: str
    worker_id: str
    claim_generation: int
    status: str
    diagnostic: ExecutionCommandDiagnostic | None = None
    evidence_reads: ExecutionEvidenceReads | None = None

    def descriptor(self):
        summary = {"command_id": self.command_id, "worker_id": self.worker_id,
                   "claim_generation": self.claim_generation, "status": self.status}
        if self.diagnostic is not None:
            summary["diagnostic"] = self.diagnostic.descriptor()
        summary["evidence_reads"] = (self.evidence_reads.descriptor() if self.evidence_reads is not None
                                     else {"state": "unknown", "fetched_rows": None})
        return summary


@dataclass(frozen=True, slots=True)
class _Invocation:
    invocation_id: str
    command_id: str
    activity_id: str
    attempt: int | None
    kind: str
    disposition: str
    outcome: str | None


@dataclass(frozen=True, slots=True)
class _PublicationClosure:
    reason: str
    superseding_run_id: str
    publication_action_id: str


@dataclass(frozen=True, slots=True)
class _RunReadSubtotal:
    rows: _ReadSubtotal = _ReadSubtotal()
    unattributed_rows: int = 0
    overflow_rows: int = 0

    def descriptor(self):
        return {**self.rows.descriptor(), "unit": "evidence-rows-fetched", "unattributed_rows": self.unattributed_rows,
                "overflow_rows": self.overflow_rows}


def _read_subtotals(commands, activities, planned):
    by_activity = defaultdict(int)
    total = overhead = overflow = measured = 0
    exact = bool(commands)
    for command in commands:
        reads = command.evidence_reads
        if reads is None:
            exact = False
            continue
        measured += 1
        total += reads.fetched_rows
        overhead += reads.unattributed_rows
        overflow += reads.overflow_rows
        exact = exact and reads.state == "complete"
        for activity_id, rows in reads.activities:
            if activity_id not in planned:
                raise RunGraphReadError("unavailable")
            by_activity[activity_id] += rows

    state = "unknown"
    if measured:
        state = "complete" if exact else "partial"
    # Overflow retains the count of fetched rows, but drops their activity IDs.
    # Missing/partial commands may have performed work on any planned activity.
    activity_state = "partial" if overflow else state
    return (_RunReadSubtotal(_ReadSubtotal(state, total), overhead, overflow),
            tuple(replace(activity, evidence_reads=_ReadSubtotal(activity_state, by_activity[activity.activity_id]))
                  for activity in activities))


@dataclass(frozen=True, slots=True)
class RunGraph:
    workspace_id: str
    run_id: str
    request_id: str
    approval_request_id: str
    approval_decision_id: str
    plan_id: str
    run_status: str
    snapshot_at: str
    last_event_ordinal: int
    claim: _Claim | None
    activity_id: str | None
    activities: tuple[RunGraphActivity, ...]
    attempts: tuple[_Attempt, ...]
    commands: tuple[_Command, ...]
    invocations: tuple[_Invocation, ...]
    publication_closure: _PublicationClosure | None = None
    evidence_reads: _RunReadSubtotal = _RunReadSubtotal()

    def descriptor(self):
        return {
            "workspace_id": self.workspace_id, "run_id": self.run_id,
            "request_id": self.request_id, "plan_id": self.plan_id,
            "approval_request_id": self.approval_request_id, "approval_decision_id": self.approval_decision_id,
            **({"publication_closure": asdict(self.publication_closure)} if self.publication_closure else {}),
            "run_status": self.run_status, "snapshot_at": self.snapshot_at,
            "last_event_ordinal": self.last_event_ordinal, "activity_id": self.activity_id,
            "claim": asdict(self.claim) if self.claim is not None else None,
            "activities": [activity.descriptor() for activity in self.activities],
            "attempts": [attempt.descriptor() for attempt in self.attempts],
            "commands": [command.descriptor() for command in self.commands],
            "evidence_reads": self.evidence_reads.descriptor(),
            "invocations": [asdict(invocation) for invocation in self.invocations],
        }


def _activities(plan, projection, activity_id):
    schedule = derive_schedule(plan, projection.state)
    states = {}
    for state in ("ready", "running", "waiting", "succeeded", "failed",
                  "compensating", "compensated", "compensation_failed"):
        for activity in getattr(schedule, state):
            states[activity.activity_id.value] = state
    reasons = {item.activity.activity_id.value: item.reason.value for item in schedule.blocked}
    states.update(dict.fromkeys(reasons, "blocked"))
    if activity_id is not None and activity_id not in states:
        raise RunGraphReadError("missing")

    uncertain = {event.activity_id for event in (*projection.uncertain, *projection.compensation_uncertain)}
    dependencies = {}
    unmet = {}
    dependents = defaultdict(list)
    waiting_dependents = defaultdict(list)
    for activity in plan.activities:
        key = activity.activity_id.value
        dependencies[key] = tuple(edge.predecessor.value for edge in activity.dependencies)
        unmet[key] = tuple(source for source in dependencies[key] if states[source] != "succeeded")
        for source in dependencies[key]:
            dependents[source].append(key)
        if states[key] == "waiting":
            for source in unmet[key]:
                waiting_dependents[source].append(key)

    result = []
    for activity in plan.activities:
        key = activity.activity_id.value
        if activity_id is None or key == activity_id:
            result.append(RunGraphActivity(
                key, activity_operation_descriptor(activity.operation)["kind"], states[key],
                dependencies[key], unmet[key], tuple(dependents[key]), tuple(waiting_dependents[key]),
                reasons.get(key), key in uncertain,
            ))
    return tuple(result)


# The journal also contains request, claim and activity events. They do not
# change the recorded run status. Reuse the lifecycle owner's ordinary states.
_JOURNAL_TRANSITIONS = {
    **_RUN_TRANSITIONS,
    ActivityEventKind.RUN_COMPENSATION_STARTED: ((ActivityRunStatus.FAILED,), ActivityRunStatus.COMPENSATING),
    ActivityEventKind.RUN_COMPENSATION_SUCCEEDED: ((ActivityRunStatus.COMPENSATING,), ActivityRunStatus.COMPENSATED),
    ActivityEventKind.RUN_COMPENSATION_FAILED: ((ActivityRunStatus.COMPENSATING,), ActivityRunStatus.PARTIALLY_FAILED),
    ActivityEventKind.RUN_UNCOMPENSATED_FAILURE_ACCEPTED: ((ActivityRunStatus.FAILED,), ActivityRunStatus.UNCOMPENSATED_FAILURE),
}


def _verify_journal(run, events):
    if (not events or events[0].kind is not ActivityEventKind.RUN_OPENED
            or events[0].occurred_at != run.created_at
            or any(event.run_id != run.run_id or event.ordinal != ordinal
                   for ordinal, event in enumerate(events, start=1))):
        raise RunGraphReadError("unavailable")
    state = ActivityRunStatus.CLAIMED
    for event in events[1:]:
        if event.kind is ActivityEventKind.RUN_OPENED:
            raise RunGraphReadError("unavailable")
        if event.kind in _JOURNAL_TRANSITIONS:
            allowed, next_state = _JOURNAL_TRANSITIONS[event.kind]
            if state not in allowed:
                raise RunGraphReadError("unavailable")
            state = next_state
    if state is not run.status:
        raise RunGraphReadError("unavailable")


def project_run_graph(*, workspace_id, run, request, plan, events, snapshot_at,
                      latest_run_id, attempts, commands, invocations, activity_id=None):
    """Derive topology and schedule from the approved plan and its complete journal."""
    if (request.identity.workspace_id != workspace_id
            or run.admission.request_id != request.identity.request_id
            or run.plan_id != request.identity.plan_id or run.plan_id != plan.plan_id
            or request.identity.session_id != plan.session_id):
        raise RunGraphReadError("unavailable")
    _verify_journal(run, events)
    projection = project_activity_journal(plan.plan, activity_journal_events(events))
    activities = _activities(plan.plan, projection, activity_id)
    command_views = tuple(_Command(**row) for row in commands)
    reads, activities = _read_subtotals(command_views, activities, {a.activity_id.value for a in plan.plan.activities})

    # A retry may have claimed the request for a newer run.
    claim = None
    if run.run_id == latest_run_id and request.claim is not None:
        current = request.claim
        expired = datetime.fromisoformat(current.lease_expires_at) <= datetime.fromisoformat(snapshot_at)
        claim = _Claim(current.worker_id, current.generation, current.claimed_at,
                       current.lease_expires_at, expired)
    attempt_views = []
    for row in attempts:
        outcome = _Outcome(**row["outcome"]) if row["outcome"] is not None else None
        recovery = _SignedRecovery(**row["recovery"]) if "recovery" in row else None
        attempt_views.append(_Attempt(**{**row, "outcome": outcome, "recovery": recovery}))
    return RunGraph(
        workspace_id, run.run_id, request.identity.request_id, request.approval_request_id,
        request.approval_decision_id, plan.plan_id,
        run.status.value, snapshot_at, events[-1].ordinal, claim, activity_id,
        activities, tuple(attempt_views), command_views,
        tuple(_Invocation(**row) for row in invocations), evidence_reads=reads,
    )


class RunGraphReadService:
    def __init__(self, snapshot_factory):
        self._snapshot_factory = snapshot_factory

    def read(self, workspace_id, run_id, *, context: TrustedCommandContext, activity_id=None):
        valid = False
        try:
            RunId(run_id)
            if activity_id is not None:
                ActivityId(activity_id)
            valid = (type(workspace_id) is str and bool(workspace_id.strip())
                     and len(workspace_id.encode("utf-8")) <= 2048
                     and all(ord(char) >= 32 for char in workspace_id))
        except (TypeError, ValueError):
            pass
        if not valid:
            raise RunGraphReadError("malformed")
        authorized = False
        try:
            if type(context) is TrustedCommandContext:
                checked = replace(context)
                authorized = (checked.workspace_id == workspace_id
                              and checked.principal.identity.kind is PrincipalKind.OPERATOR
                              and PolicyScope.INSTANCE_WORKSPACE_READ in checked.granted_scopes)
        except (AttributeError, TypeError, ValueError):
            pass
        if not authorized:
            raise RunGraphReadError("forbidden")
        category = "unavailable"
        try:
            with self._snapshot_factory().run_graph_snapshot() as reader:
                graph = reader.read(workspace_id, run_id, activity_id=activity_id)
                if (type(graph) is not RunGraph or graph.workspace_id != workspace_id
                        or graph.run_id != run_id or graph.activity_id != activity_id):
                    raise ValueError
                return graph
        except Exception as error:
            if type(error) is RunGraphReadError:
                category = error.category
        raise RunGraphReadError(category)


__all__ = ["RunGraph", "RunGraphActivity", "RunGraphReadError", "RunGraphReadService"]
