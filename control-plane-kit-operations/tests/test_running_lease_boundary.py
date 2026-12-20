"""Historical renewal must be lawful at its own position in the journal."""
import unittest

from control_plane_kit_core.operations import RunId
from control_plane_kit_core.operations.lifecycle import ActivityEventKind as Event, ActivityRunStatus, RecoveryDecisionKind
from control_plane_kit_core.planning import ActivityDependency, ActivityId, ActivityPlan, PlannedActivity, RuntimeTarget, StartRuntime
from control_plane_kit_operations._execution_lease_recovery_support import require_recovery_eligible_journal
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.lifecycle import RunLifecycleConflict
from control_plane_kit_operations.records import (
    ActivityEventRecord, ActivityPlanRecord, ActivityPlanStatus, ActivityRunRecord, AdmittedRun,
    ExecutionLeaseRecoveryEvidence, RetryIdentity,
)


class RunningLeaseBoundaryTests(unittest.TestCase):
    def observation_checkpoint(self):
        from control_plane_kit_core.planning import NodeTarget, WaitForHealthy
        from control_plane_kit_operations.records import BoundedEvidence

        at = "2026-08-15T03:59:10Z"
        first = PlannedActivity(ActivityId("first"), StartRuntime(RuntimeTarget("one")))
        check = PlannedActivity(ActivityId("check"), WaitForHealthy(NodeTarget("node")),
                                (ActivityDependency(first.activity_id),))
        last = PlannedActivity(ActivityId("last"), StartRuntime(RuntimeTarget("two")),
                               (ActivityDependency(check.activity_id),))
        plan = ActivityPlanRecord("plan", "session", "current", "desired", ActivityPlanStatus.PLANNED,
                                  at, ActivityPlan((first, check, last)))
        run = ActivityRunRecord("run", "plan", AdmittedRun("request"), RetryIdentity(1),
                                ActivityRunStatus.RUNNING, at, started_at=at)
        kind = RecoveryDecisionKind.RENEW_EXPIRED_CLAIM
        fence = ExecutionLeaseFence("worker", 2)
        recovery = ExecutionLeaseRecoveryEvidence(kind, RunId("run"), ExecutionLeaseFence("worker", 1), fence)
        events = []
        def append(kind, **fields):
            i = len(events) + 1
            events.append(ActivityEventRecord(str(i), "run", i, kind, at, **fields))
        append(Event.RUN_OPENED)
        append(Event.RUN_STARTED)
        append(Event.STEP_STARTED, activity_id="first")
        append(Event.STEP_SUCCEEDED, activity_id="first")
        append(Event.RECOVERY_DECISION_RECORDED, recovery=recovery)
        append(Event.REQUEST_CLAIM_RENEWED)
        for step, attempt in ((Event.STEP_STARTED, 1), (Event.STEP_OBSERVATION_RESTARTED, 2),
                              (Event.STEP_SUCCEEDED, 2)):
            append(step, activity_id="check", evidence=BoundedEvidence.from_mapping(
                {"effect_attempt": {"attempt": attempt, "state_fingerprint": "a" * 64}}))
        return kind, fence, run, plan, tuple(events)

    def test_journal_alone_cannot_hide_a_missing_observation_handoff(self):
        with self.assertRaises(RunLifecycleConflict):
            require_recovery_eligible_journal(*self.observation_checkpoint())

    def check_history(self, renewal_after_success, *, resolved=False):
        at = "2026-08-15T03:59:10Z"
        first = PlannedActivity(ActivityId("first"), StartRuntime(RuntimeTarget("one")))
        second = PlannedActivity(ActivityId("second"), StartRuntime(RuntimeTarget("two")),
                                 (ActivityDependency(first.activity_id),))
        plan = ActivityPlanRecord("plan", "session", "current", "desired", ActivityPlanStatus.PLANNED,
                                  at, ActivityPlan((first, second)))
        run = ActivityRunRecord("run", "plan", AdmittedRun("request"), RetryIdentity(1),
                                ActivityRunStatus.RUNNING, at, started_at=at)
        old = ExecutionLeaseFence("worker", 1)
        new = ExecutionLeaseFence("worker", 2)
        kind = RecoveryDecisionKind.RENEW_EXPIRED_CLAIM
        recovery = ExecutionLeaseRecoveryEvidence(kind, RunId("run"), old, new)
        events = []
        def append(kind, **fields):
            ordinal = len(events) + 1
            events.append(ActivityEventRecord(str(ordinal), "run", ordinal, kind, at, **fields))

        append(Event.RUN_OPENED)
        append(Event.RUN_STARTED)
        append(Event.STEP_STARTED, activity_id="first")
        if resolved:
            append(Event.STEP_UNCERTAIN, activity_id="first")
            append(Event.STEP_UNCERTAINTY_RESOLVED_SUCCEEDED, activity_id="first")
        elif renewal_after_success:
            append(Event.STEP_SUCCEEDED, activity_id="first")
        append(Event.RECOVERY_DECISION_RECORDED, recovery=recovery)
        append(Event.REQUEST_CLAIM_RENEWED)
        if not renewal_after_success:
            append(Event.STEP_SUCCEEDED, activity_id="first")
        require_recovery_eligible_journal(kind, new, run, plan, tuple(events))

    def test_valid_prior_checkpoint_can_renew_again(self):
        self.check_history(renewal_after_success=True)

    def test_later_success_cannot_legitimize_an_in_flight_renewal(self):
        with self.assertRaises(RunLifecycleConflict):
            self.check_history(renewal_after_success=False)

    def test_recovery_decision_cannot_substitute_for_direct_success_at_prior_renewal(self):
        with self.assertRaises(RunLifecycleConflict):
            self.check_history(renewal_after_success=True, resolved=True)
