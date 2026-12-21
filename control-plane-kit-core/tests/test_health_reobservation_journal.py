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
        target = ManagementObservationTarget("runtime-a", PlanGraphSide.DESIRED_GRAPH, "a"*64, "b"*64)
        path = ObserveManagementBootstrap(target, ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH)
        ready = replace(path, stage=ManagementBootstrapStage.GATEWAY_INGRESS_READY)
        plan = ActivityPlan((
            PlannedActivity(ActivityId("check"), path),
            PlannedActivity(ActivityId("ready"), ready, (ActivityDependency(ActivityId("check")),)),
        ))
        prefix = (self.started, self.next)
        pending = project_activity_journal(plan, prefix)
        self.assertEqual(pending.in_flight, (self.next,))
        self.assertFalse(derive_schedule(plan, pending.state).ready)
        finished = project_activity_journal(plan, prefix + (self.passed,))
        self.assertEqual(finished.state.completion_order, (SagaStepId("check"),))
        self.assertEqual(tuple(x.activity_id.value for x in derive_schedule(plan, finished.state).ready),
                         ("ready",))
        for bad in (replace(self.passed, attempt=1), replace(self.passed, attempt=None),
                    replace(self.next, event_id="again", ordinal=3, attempt=3)):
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
