"""An explicitly repeated health observation retains its own attempt coordinate."""
from dataclasses import replace
import unittest

from control_plane_kit_core.planning import ActivityId, ActivityPlan, NodeTarget, PlannedActivity, StartNode, WaitForHealthy
from control_plane_kit_core.planning import (
    ActivityDependency, ManagementBootstrapStage, ManagementObservationTarget,
    ObserveManagementBootstrap, PlanGraphSide,
)
from control_plane_kit_core.planning.saga import (
    ActivityJournalEvent, ActivityJournalEventKind as Kind, SagaStepId, project_activity_journal,
    derive_schedule,
)


class HealthReobservationJournalTests(unittest.TestCase):
    def setUp(self):
        self.target = NodeTarget("sample")
        activity = PlannedActivity(ActivityId("check"), WaitForHealthy(self.target))
        self.plan = ActivityPlan((activity,))
        self.started = ActivityJournalEvent("one", "run", 1, Kind.STEP_STARTED, "check", 1)
        self.next = ActivityJournalEvent("two", "run", 2, Kind.STEP_OBSERVATION_RESTARTED, "check", 2)
        self.passed = ActivityJournalEvent("three", "run", 3, Kind.STEP_SUCCEEDED, "check", 2)

    def test_fresh_check_replaces_only_the_active_observation_and_settles_its_own_result(self):
        projection = project_activity_journal(self.plan, (self.started, self.next))
        self.assertEqual(projection.in_flight, (self.next,))
        finished = project_activity_journal(self.plan, (self.started, self.next, self.passed))
        self.assertEqual(finished.state.completion_order, (SagaStepId("check"),))
        for bad in (replace(self.passed, attempt=1), replace(self.passed, attempt=None)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                project_activity_journal(self.plan, (self.started, self.next, bad))

    def test_authenticated_path_restarts_only_the_open_read_and_releases_its_dependent(self):
        plan = self.authenticated_plan()
        path = plan.activities[0].operation
        prefix = (self.started, self.next)
        pending = project_activity_journal(plan, prefix)
        self.assertEqual(pending.in_flight, (self.next,))
        self.assertFalse(derive_schedule(plan, pending.state).ready)
        finished = project_activity_journal(plan, prefix + (self.passed,))
        self.assertEqual(finished.state.completion_order, (SagaStepId("check"),))
        self.assertEqual(tuple(x.activity_id.value for x in derive_schedule(plan, finished.state).ready),
                         ("ready",))
        for bad in (replace(self.passed, attempt=1), replace(self.passed, attempt=None)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                project_activity_journal(plan, prefix + (bad,))
        for stage in ManagementBootstrapStage:
            if stage is path.stage:
                continue
            other = ActivityPlan((PlannedActivity(ActivityId("check"), replace(path, stage=stage)),))
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                project_activity_journal(other, prefix)

    def test_reobservation_cannot_replay_a_mutation_or_skip_the_prior_read(self):
        mutation = ActivityPlan((replace(self.plan.activities[0], operation=StartNode(self.target)),))
        with self.assertRaises(ValueError):
            project_activity_journal(mutation, (self.started, self.next))
        for history in ((self.next,), (self.started, replace(self.next, attempt=3)),
                        (self.started, replace(self.passed, attempt=1, ordinal=2), replace(self.next, ordinal=3))):
            with self.subTest(history=history), self.assertRaises(ValueError):
                project_activity_journal(self.plan, history)

    def authenticated_plan(self):
        target = ManagementObservationTarget("runtime-a", PlanGraphSide.DESIRED_GRAPH, "a"*64, "b"*64)
        path = ObserveManagementBootstrap(target, ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH)
        return ActivityPlan((
            PlannedActivity(ActivityId("check"), path),
            PlannedActivity(ActivityId("ready"), replace(path, stage=ManagementBootstrapStage.GATEWAY_INGRESS_READY),
                            (ActivityDependency(ActivityId("check")),)),
        ))

    def authenticated_history(self, last):
        return (self.started,) + tuple(
            ActivityJournalEvent(f"restart-{attempt}", "run", attempt,
                                 Kind.STEP_OBSERVATION_RESTARTED, "check", attempt)
            for attempt in range(2, last + 1))

    def test_success_preserves_independent_work_and_releases_only_the_direct_dependent(self):
        check, ready = self.authenticated_plan().activities
        other = PlannedActivity(ActivityId("other"), StartNode(self.target))
        later = PlannedActivity(ActivityId("later"), WaitForHealthy(self.target),
                                (ActivityDependency(ready.activity_id), ActivityDependency(other.activity_id)))
        plan = ActivityPlan((check, ready, other, later))
        history = self.authenticated_history(4)
        passed = ActivityJournalEvent("success-4", "run", 5, Kind.STEP_SUCCEEDED, "check", 4)
        for events, expected in ((history, {"other"}), (history + (passed,), {"other", "ready"})):
            journal = project_activity_journal(plan, events)
            self.assertEqual({a.activity_id.value for a in derive_schedule(plan, journal.state).ready}, expected)

    def test_four_authenticated_attempts_release_readiness_once_after_latest_success(self):
        plan = self.authenticated_plan()
        history = self.authenticated_history(4)
        for length in range(1, 5):
            with self.subTest(latest_attempt=length):
                # Restart 3 is the first link from a restart to another restart.
                pending = project_activity_journal(plan, history[:length])
                self.assertEqual(pending.in_flight, (history[length - 1],))
                self.assertEqual(pending.uncertain, ())
                self.assertEqual(pending.state.completion_order, ())
                self.assertEqual(derive_schedule(plan, pending.state).ready, ())
        passed = ActivityJournalEvent("success-4", "run", 5, Kind.STEP_SUCCEEDED, "check", 4)
        finished = project_activity_journal(plan, history + (passed,))
        self.assertEqual(finished.in_flight, ())
        self.assertEqual(finished.state.completion_order, (SagaStepId("check"),))
        self.assertEqual(tuple(a.activity_id.value for a in derive_schedule(plan, finished.state).ready), ("ready",))
        for kind in (Kind.STEP_SUCCEEDED, Kind.STEP_FAILED, Kind.STEP_UNSUPPORTED, Kind.STEP_UNCERTAIN):
            for stale in (1, 2, 3, None):
                with self.subTest(kind=kind, stale=stale), self.assertRaises(ValueError):
                    project_activity_journal(plan, history + (replace(passed, kind=kind, attempt=stale),))

    def test_generated_authenticated_chain_has_no_special_last_successor(self):
        plan = self.authenticated_plan()
        history = self.authenticated_history(32)
        pending = project_activity_journal(plan, history)
        self.assertEqual(pending.in_flight, (history[-1],))
        self.assertEqual(pending.state.completion_order, ())
        self.assertEqual(derive_schedule(plan, pending.state).ready, ())
        passed = ActivityJournalEvent("success-32", "run", 33, Kind.STEP_SUCCEEDED, "check", 32)
        finished = project_activity_journal(plan, history + (passed,))
        self.assertEqual(finished.in_flight, ())
        self.assertEqual(finished.state.completion_order, (SagaStepId("check"),))
        self.assertEqual(tuple(a.activity_id.value for a in derive_schedule(plan, finished.state).ready), ("ready",))

    def test_authenticated_chain_rejects_missing_duplicate_skipped_or_foreign_predecessors(self):
        plan = self.authenticated_plan()
        third = ActivityJournalEvent("restart-3", "run", 3, Kind.STEP_OBSERVATION_RESTARTED, "check", 3)
        prefix = (self.started, self.next)
        histories = {
            "missing start": (self.next, third),
            "bad root": (replace(self.started, attempt=2), replace(third, ordinal=2)),
            "missing second": (self.started, replace(third, ordinal=2)),
            "duplicate attempt": prefix + (replace(third, attempt=2),),
            "gap": prefix + (replace(third, attempt=4),),
            "fork": prefix + (replace(third, attempt=1),),
            "foreign activity": prefix + (replace(third, activity_id="ready"),),
            "foreign run": prefix + (replace(third, run_id="other-run"),),
        }
        for label, history in histories.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                project_activity_journal(plan, history)
        for attempt in (True, 0, -1, 2_147_483_648):
            with self.subTest(attempt=attempt), self.assertRaises(ValueError):
                replace(third, attempt=attempt)

    def test_authenticated_chain_cannot_restart_after_uncertainty_or_settlement(self):
        plan = self.authenticated_plan()
        prefix = self.authenticated_history(4)
        # Establish the valid prefix outside negative assertions, so rejection
        # at an earlier restart cannot accidentally satisfy these laws.
        self.assertEqual(project_activity_journal(plan, prefix).in_flight, (prefix[-1],))
        for kind in (Kind.STEP_UNCERTAIN, Kind.STEP_SUCCEEDED, Kind.STEP_FAILED, Kind.STEP_UNSUPPORTED):
            ended = ActivityJournalEvent("end-4", "run", 5, kind, "check", 4)
            restart = ActivityJournalEvent("restart-5", "run", 6, Kind.STEP_OBSERVATION_RESTARTED, "check", 5)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                project_activity_journal(plan, prefix + (ended, restart))
        uncertain = ActivityJournalEvent("uncertain-4", "run", 5, Kind.STEP_UNCERTAIN, "check", 4)
        pending = project_activity_journal(plan, prefix + (uncertain,))
        self.assertEqual(pending.in_flight, ())
        self.assertEqual(pending.uncertain, (uncertain,))
        self.assertFalse(derive_schedule(plan, pending.state).ready)
        for stale in (1, 2, 3, 4):
            delayed = ActivityJournalEvent("delayed", "run", 6, Kind.STEP_SUCCEEDED, "check", stale)
            with self.subTest(delayed_attempt=stale), self.assertRaises(ValueError):
                project_activity_journal(plan, prefix + (uncertain, delayed))
        resolution = ActivityJournalEvent("resolved", "run", 6, Kind.STEP_UNCERTAINTY_RESOLVED_SUCCEEDED, "check")
        resolved = project_activity_journal(plan, prefix + (uncertain, resolution))
        self.assertEqual(resolved.uncertain, ())
        self.assertEqual(resolved.state.completion_order, (SagaStepId("check"),))
        self.assertEqual(tuple(a.activity_id.value for a in derive_schedule(plan, resolved.state).ready), ("ready",))

    def test_numbered_resolution_must_name_the_uncertain_authenticated_attempt(self):
        plan = self.authenticated_plan()
        uncertain = ActivityJournalEvent("uncertain-4", "run", 5, Kind.STEP_UNCERTAIN, "check", 4)
        history = self.authenticated_history(4) + (uncertain,)
        for kind in (Kind.STEP_UNCERTAINTY_RESOLVED_SUCCEEDED, Kind.STEP_UNCERTAINTY_RESOLVED_FAILED,
                     Kind.STEP_UNCERTAINTY_ABANDONED):
            resolution = ActivityJournalEvent("resolution", "run", 6, kind, "check", 4)
            with self.subTest(kind=kind):
                resolved = project_activity_journal(plan, history + (resolution,))
                self.assertEqual(resolved.uncertain, ())
                expected = ("ready",) if kind is Kind.STEP_UNCERTAINTY_RESOLVED_SUCCEEDED else ()
                self.assertEqual(tuple(a.activity_id.value for a in derive_schedule(plan, resolved.state).ready),
                                 expected)
            for wrong in (2, 5):
                with self.subTest(kind=kind, attempt=wrong), self.assertRaises(ValueError):
                    project_activity_journal(plan, history + (replace(resolution, attempt=wrong),))

    def test_ordinary_http_still_rejects_a_third_observation(self):
        third = ActivityJournalEvent("restart-3", "run", 3, Kind.STEP_OBSERVATION_RESTARTED, "check", 3)
        with self.assertRaises(ValueError):
            project_activity_journal(self.plan, (self.started, self.next, third))
