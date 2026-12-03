"""Read the approved prerequisite graph and recorded history in one snapshot."""
from dataclasses import replace
from importlib import import_module
from importlib.util import find_spec
import os
import unittest
from unittest import mock
from uuid import uuid4

import psycopg
from psycopg import sql

from control_plane_kit_core.approval_subjects import ActivityPlanApprovalSubject
from control_plane_kit_core.operations.lifecycle import ActivityEventKind
from control_plane_kit_core.planning import (
    ActivityDependency, ActivityId, ActivityPlan, NodeTarget, PlannedActivity, StartNode,
)
from control_plane_kit_core.policies import ApprovalPolicy, PolicyScope
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.lifecycle import (
    ClaimAndOpenActivityRun, ExecutionLeaseDuration, ExecutionWorkerAuthority,
    RunLifecycleCommandService, StartActivityRun,
)
from control_plane_kit_operations.postgres import PostgresUnitOfWork, install_schema
from control_plane_kit_operations.records import (
    ActivityEventRecord, ApprovalDecisionKind, ApprovalDecisionRecord, ApprovalRequestRecord,
)
from control_plane_kit_operations.workflows import IdempotencyKey
from tests import test_execution_coordinator as coordinator_fixture
from tests.draft_catalogue_fixture import DraftCatalogueFixture, principal
from tests.receiver_authoring_context_fixture import ReceiverAuthoringContextFixture
from tests.receiver_scope_history_fixture import admit_fixture_plan


def diamond(*final_prerequisites):
    def step(name, *requires):
        return PlannedActivity(ActivityId(name), StartNode(NodeTarget(name)),
            tuple(ActivityDependency(ActivityId(predecessor)) for predecessor in requires))

    return ActivityPlan((step("root"), step("left", "root"), step("right", "root"),
                         step("final", *final_prerequisites)))


class RunGraphReadTests(unittest.TestCase):
    unit_of_work = DraftCatalogueFixture.unit_of_work
    measured_factory = ReceiverAuthoringContextFixture.measured_factory

    def setUp(self):
        self.database_url = os.environ["CPK_OPERATIONS_TEST_DATABASE_URL"]
        self.schema = "run_graph_" + uuid4().hex
        self.connection = psycopg.connect(self.database_url, autocommit=True)
        self.addCleanup(self.connection.close)
        namespace = sql.Identifier(self.schema)
        self.connection.execute(sql.SQL("CREATE SCHEMA {}").format(namespace))
        self.addCleanup(self.connection.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(namespace))
        self.connection.execute(sql.SQL("SET search_path TO {}").format(namespace))
        install_schema(self.connection)

    def seed_plans(self):
        first = diamond("left", "right")
        second = diamond("left")
        coordinator_fixture.ExecutionCoordinatorTests.seed_execution_request(
            self, plan=first, source_only=True)
        with self.unit_of_work() as uow:
            history = uow.stores.activity_history
            original = history.get_plan("plan-a")
            history.add_plan(replace(original, plan_id="plan-b", plan=second))
            uow.commit()
        self.start_run("a", first)
        self.start_run("b", second)

    def start_run(self, suffix, plan, *, plan_id=None, existing_approval=None):
        plan_id = plan_id or "plan-" + suffix
        approval = existing_approval or "approval-" + suffix
        if existing_approval is None:
            requirement = ApprovalPolicy().requirement_for(plan)
            with self.unit_of_work() as uow:
                history = uow.stores.activity_history
                history.add_approval_request(ApprovalRequestRecord(approval, "session-a",
                    ActivityPlanApprovalSubject(plan_id), "operator-a", "2026-07-22T12:03:00Z",
                    requirement.required_scope, requirement.max_risk, requirement.destructive))
                history.add_approval_decision(ApprovalDecisionRecord("decision-" + suffix, approval,
                    "manager-a", ApprovalDecisionKind.APPROVED, requirement.required_scope,
                    "2026-07-22T12:03:30Z"))
                uow.commit()
        request_id = "request-" + suffix
        run_id = "run-" + suffix
        admit_fixture_plan(self, request_id=request_id, plan_id=plan_id,
                           approval_request_id=approval, key="admit-" + suffix)
        worker = ExecutionWorkerAuthority("worker-a", (PolicyScope.EXECUTION_OPERATE,))
        ids = iter((run_id, "open-" + suffix, "claim-" + suffix,
                    "started-" + suffix, "start-action-" + suffix))
        owner = RunLifecycleCommandService(self.unit_of_work, clock=lambda: "2026-07-22T13:00:00Z",
                                          id_factory=lambda: next(ids))
        owner.execute(ClaimAndOpenActivityRun(request_id, worker, ExecutionLeaseDuration(600),
                                              IdempotencyKey("claim-" + suffix)))
        owner.execute(StartActivityRun(run_id, worker, ExecutionLeaseFence("worker-a", 1),
                                      IdempotencyKey("start-" + suffix)))
        started, succeeded = ActivityEventKind.STEP_STARTED, ActivityEventKind.STEP_SUCCEEDED
        with self.unit_of_work() as uow:
            execution = uow.stores.execution
            ordinal = execution.next_event_ordinal(run_id)
            for offset, (activity_id, event) in enumerate((
                ("root", started), ("root", succeeded), ("left", started),
                ("left", succeeded), ("right", started),
            )):
                execution.add_event(ActivityEventRecord(f"{run_id}-step-{offset}", run_id,
                    ordinal + offset, event, "2026-07-22T13:01:00Z", activity_id=activity_id))
            uow.commit()

    def reader_type(self):
        module = "control_plane_kit_operations.read_services.run_graph"
        self.assertIsNotNone(find_spec(module), "Missing Operations run graph reader (#2144)")
        service = getattr(import_module(module), "RunGraphReadService", None)
        self.assertTrue(callable(service), "Missing Operations run graph read service (#2144)")
        return service

    def read(self, run_id):
        factory, observations = self.measured_factory()
        service = self.reader_type()(factory)
        context = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("workspace-a")
        with mock.patch.object(PostgresUnitOfWork, "commit", side_effect=AssertionError("read committed")):
            result = service.read("workspace-a", run_id, context=context).descriptor()
        self.assertEqual(len(observations), 1)
        observed, = observations
        self.assertEqual(observed.observation_failures, [])
        self.assertEqual(set(observed.modes), {("repeatable read", "on")})
        self.assertTrue(observed.connection.closed)
        return result

    def test_one_edge_changes_eligibility_for_the_same_recorded_progress(self):
        self.seed_plans()
        for suffix, state, prerequisites, unmet, waiting in (
            ("a", "waiting", {"left", "right"}, ["right"], ["final"]),
            ("b", "ready", {"left"}, [], []),
        ):
            with self.subTest(suffix=suffix):
                run_id = "run-" + suffix
                result = self.read(run_id)
                self.assertEqual((result["workspace_id"], result["run_id"], result["plan_id"]),
                                 ("workspace-a", run_id, "plan-" + suffix))
                activities = {row["activity_id"]: row for row in result["activities"]}
                self.assertEqual(set(activities), {"root", "left", "right", "final"})
                self.assertEqual(activities["root"]["schedule_state"], "succeeded")
                self.assertEqual(activities["left"]["schedule_state"], "succeeded")
                self.assertEqual(activities["right"]["schedule_state"], "running")
                self.assertEqual(activities["right"]["waiting_dependents"], waiting)
                self.assertEqual(activities["final"]["schedule_state"], state)
                self.assertEqual(set(activities["final"]["prerequisites"]), prerequisites)
                self.assertEqual(activities["final"]["unmet_prerequisites"], unmet)
                self.assertEqual(self.read(run_id)["activities"], result["activities"])
