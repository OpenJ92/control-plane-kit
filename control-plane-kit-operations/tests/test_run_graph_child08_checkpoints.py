"""Public reader regressions for two retained child 08 upgrade checkpoints.

Only activity kinds, relationships and observed progress are historical here.
Run, actor, target, graph, journal IDs and timestamps belong to disposable fixtures.
"""
from dataclasses import replace
import unittest

from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
from control_plane_kit_core.node_control import NodeHealthReadKind
from control_plane_kit_core.operations.lifecycle import ActivityEventKind
from control_plane_kit_core.planning import (
    ActivityDependency, ActivityId, ActivityPlan, NodeTarget, PlannedActivity,
    ReconcileNode, WaitForHealthy,
)
from control_plane_kit_core.planning.management_observations import (
    ManagementBootstrapStage, ManagementObservationTarget, ObserveManagementBootstrap,
    ObserveNodeHealth, PlanGraphSide,
)
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.records import ActivityEventRecord
from tests import test_execution_coordinator as coordinator
from tests import test_postgres_http_sample_invocations as sample
from tests import test_run_graph_read as graph_reader
from tests.draft_catalogue_fixture import principal
from tests.runtime_management_fixtures import sdk_health_graph


def retained_upgrade_plan():
    management = ManagementObservationTarget("docker", PlanGraphSide.DESIRED_GRAPH, "a" * 64, "b" * 64)
    target = NodeTarget("api")
    stages = ManagementBootstrapStage

    def step(name, operation, *requires):
        return PlannedActivity(ActivityId(name), operation,
            tuple(ActivityDependency(ActivityId(predecessor)) for predecessor in requires))

    return ActivityPlan((
        step("connector", ObserveManagementBootstrap(management, stages.CONNECTOR_CONNECTED)),
        step("path", ObserveManagementBootstrap(management, stages.AUTHENTICATED_MANAGEMENT_PATH), "connector"),
        step("ingress", ObserveManagementBootstrap(management, stages.GATEWAY_INGRESS_READY), "path"),
        step("replace", ReconcileNode(target), "ingress"),
        step("liveness", ObserveNodeHealth(management, "api", "http", NodeHealthReadKind.LIVENESS),
             "path", "replace"),
        step("verify", WaitForHealthy(target), "path", "liveness", "replace"),
    ))


class RunGraphChild08CheckpointTests(graph_reader.RunGraphPostgresFixture, unittest.TestCase):
    def test_waiting_dependents_before_replacement_and_at_final_verification(self):
        plan = retained_upgrade_plan()
        graph = sdk_health_graph()
        coordinator.ExecutionCoordinatorTests.seed_execution_request(self, plan=plan, source_only=True,
            base_graph=graph, desired_graph=replace(graph, name="desired"))
        started, succeeded = ActivityEventKind.STEP_STARTED, ActivityEventKind.STEP_SUCCEEDED
        prefix = [(name, kind) for name in ("connector", "path", "ingress")
                  for kind in (started, succeeded)]
        self.start_run("a", plan, journal=[*prefix, ("replace", started)])
        early = {row["activity_id"]: row for row in self.read("run-a")["activities"]}
        self.assertEqual(early["replace"]["schedule_state"], "running")
        self.assertEqual(set(early["replace"]["waiting_dependents"]), {"liveness", "verify"})
        self.assertEqual(early["liveness"]["unmet_prerequisites"], ["replace"])
        self.assertEqual(set(early["verify"]["unmet_prerequisites"]), {"replace", "liveness"})

        # The old response remains a description of its snapshot as this same run progresses.
        with self.unit_of_work() as uow:
            execution = uow.stores.execution
            ordinal = execution.next_event_ordinal("run-a")
            for offset, (name, kind) in enumerate((("replace", succeeded), ("liveness", started),
                                                  ("liveness", succeeded), ("verify", started))):
                execution.add_event(ActivityEventRecord(f"followup-{offset}", "run-a", ordinal + offset,
                    kind, "2026-07-22T13:02:00Z", activity_id=name))
            uow.commit()
        later = {row["activity_id"]: row for row in self.read("run-a")["activities"]}
        self.assertEqual({row["activity_id"] for row in later.values() if row["schedule_state"] == "succeeded"},
                         {"connector", "path", "ingress", "replace", "liveness"})
        self.assertEqual(later["verify"]["schedule_state"], "running")
        self.assertEqual(set(later["verify"]["prerequisites"]), {"path", "replace", "liveness"})
        self.assertEqual(later["verify"]["unmet_prerequisites"], [])
        self.assertEqual(later["verify"]["waiting_dependents"], [])
        self.assertEqual(early["replace"]["schedule_state"], "running")


class RunGraphVerificationEvidenceTests(sample._HttpSampleFixture, unittest.TestCase):
    def history_events(self, history):
        opened, = super().history_events(history)
        # The recovery fixture offsets event times. This read needs the original run opening.
        return (replace(opened, occurred_at="2026-08-15T03:59:10Z"),)

    def test_original_acquisition_distinguishes_planned_pending_and_returned(self):
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadService

        _, port = self.sample_port(acquire=False)
        marker = port.marker
        context = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context(marker.workspace_id)
        reader = RunGraphReadService(self.unit_of_work)
        identity = EffectAttemptIdentity(RunId(marker.command.run_id), marker.activity_id, marker.attempt)
        with self.unit_of_work() as uow:
            original_fence = uow.stores.effect_attempts.get(identity).state.fence

        def detail():
            return reader.read(marker.workspace_id, marker.command.run_id, context=context,
                               activity_id=marker.activity_id).descriptor()

        def assert_call(document, disposition, outcome):
            invocation, = document["invocations"]
            self.assertEqual(invocation["invocation_id"], marker.invocation_id)
            self.assertEqual(invocation["activity_id"], marker.activity_id)
            self.assertEqual(invocation["kind"], "ordinary-verification-acquisition")
            self.assertEqual((invocation["disposition"], invocation["outcome"]), (disposition, outcome))
            attempt, = document["attempts"]
            self.assertEqual((attempt["worker_id"], attempt["claim_generation"]),
                             (original_fence.worker_id, original_fence.generation))
            self.assertIsNone(attempt["outcome"])

        before = detail()
        assert_call(before, "planned", None)
        permit = port.admit("ordinary-verification-acquisition")
        assert_call(detail(), "admitted", "pending")
        port.record_outcome(permit, "returned")
        assert_call(detail(), "admitted", "returned")
        assert_call(before, "planned", None)
