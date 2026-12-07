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
from control_plane_kit_core.operations import RunId
from control_plane_kit_core.operations.lifecycle import ActivityEventKind, FailureCategory, RecoveryScope
from control_plane_kit_core.planning import (
    ActivityDependency, ActivityId, ActivityPlan, NodeTarget, PlannedActivity, StartNode,
)
from control_plane_kit_core.policies import ApprovalPolicy, PolicyScope
from control_plane_kit_operations.activity_run_retry import RetryFailedActivityRun
from control_plane_kit_operations.activity_run_retry_interpreter import ActivityRunRetryCommandService
from control_plane_kit_operations.receiver_execution_scopes import MAX_EVENTS
from control_plane_kit_operations.execution_lease_recovery import RecoveryAuthority
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.lifecycle import (
    ClaimAndOpenActivityRun, ExecutionLeaseDuration, ExecutionWorkerAuthority, FailActivityRun,
    RunLifecycleCommandService, StartActivityRun,
)
from control_plane_kit_operations.postgres import PostgresUnitOfWork, install_schema
from control_plane_kit_operations.records import (
    ActivityEventRecord, ApprovalDecisionKind, ApprovalDecisionRecord, ApprovalRequestRecord,
    FailureEvidence, WorkspaceRecord,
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


class RunGraphPostgresFixture:
    """Exercise the public reader over independently approved runs in one private schema."""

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

    def start_run(self, suffix, plan, *, journal=None):
        plan_id = "plan-" + suffix
        approval = "approval-" + suffix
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
        if journal is None:
            started, succeeded = ActivityEventKind.STEP_STARTED, ActivityEventKind.STEP_SUCCEEDED
            journal = (("root", started), ("root", succeeded), ("left", started),
                       ("left", succeeded), ("right", started))
        with self.unit_of_work() as uow:
            execution = uow.stores.execution
            ordinal = execution.next_event_ordinal(run_id)
            for offset, (activity_id, event) in enumerate(journal):
                execution.add_event(ActivityEventRecord(f"{run_id}-step-{offset}", run_id,
                    ordinal + offset, event, "2026-07-22T13:01:00Z", activity_id=activity_id))
            uow.commit()

    def reader_type(self):
        module = "control_plane_kit_operations.read_services.run_graph"
        self.assertIsNotNone(find_spec(module), "Missing Operations run graph reader (#2144)")
        service = getattr(import_module(module), "RunGraphReadService", None)
        self.assertTrue(callable(service), "Missing Operations run graph read service (#2144)")
        return service

    def read(self, run_id, *, workspace="workspace-a", measurements=None):
        factory, observations = self.measured_factory()
        service = self.reader_type()(factory)
        context = principal(workspace, scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context(workspace)
        if measurements is not None:
            measurements.append(observations)
        with mock.patch.object(PostgresUnitOfWork, "commit", side_effect=AssertionError("read committed")):
            result = service.read(workspace, run_id, context=context).descriptor()
        self.assertEqual(len(observations), 1)
        observed, = observations
        self.assertEqual(observed.observation_failures, [])
        self.assertEqual(set(observed.modes), {("repeatable read", "on")})
        self.assertTrue(observed.connection.closed)
        return result


class RunGraphReadTests(RunGraphPostgresFixture, unittest.TestCase):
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

    def test_authorized_foreign_run_and_unknown_run_have_the_same_missing_result(self):
        self.seed_plans()
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadError
        with self.unit_of_work() as uow:
            uow.stores.workspaces.create(WorkspaceRecord("workspace-other", "Other workspace"))
            uow.commit()
        errors = []
        for run_id in ("run-a", "unknown-run"):
            with self.assertRaises(RunGraphReadError) as caught:
                self.read(run_id, workspace="workspace-other")
            self.assertEqual(caught.exception.category, "missing")
            errors.append(str(caught.exception))
        self.assertEqual(errors[0], errors[1])
        self.assertNotIn("workspace-a", errors[0])
        self.assertNotIn("run-a", errors[0])

    def test_impossible_history_fails_closed_without_repair(self):
        self.seed_plans()
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadError
        with self.unit_of_work() as uow:
            execution = uow.stores.execution
            event = ActivityEventRecord("foreign-event", "run-a", execution.next_event_ordinal("run-a"),
                ActivityEventKind.STEP_SUCCEEDED, "2026-07-22T13:02:00Z", activity_id="private-foreign-target")
            execution.add_event(event)
            uow.commit()
        with self.assertRaises(RunGraphReadError) as caught:
            self.read("run-a")
        self.assertEqual(caught.exception.category, "unavailable")
        self.assertNotIn("private-foreign-target", str(caught.exception))
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.events_for_run("run-a")[-1], event)

    def test_large_unrelated_history_does_not_expand_reads_and_oversized_target_refuses(self):
        self.seed_plans()
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadError
        measurements = []
        before = self.read("run-a", measurements=measurements)
        # Exercise the journal's own collection bound even if unrelated
        # evidence reads have no cumulative row limit.
        event_count = 2 * MAX_EVENTS + 1
        self.connection.execute(
            """INSERT INTO cpk_activity_events (event_id, run_id, ordinal, event_type, occurred_at)
               SELECT 'run-b-renewal-' || n, 'run-b', 100+n, 'request_claim_renewed', %s
               FROM generate_series(1, %s) AS n""",
            ("2026-07-22T13:02:00Z", event_count))
        after = self.read("run-a", measurements=measurements)
        self.assertEqual(after["activities"], before["activities"])
        (first,), (second,) = measurements
        self.assertEqual(second.data_reads, first.data_reads)
        self.assertEqual(second.rows, first.rows)
        with self.assertRaises(RunGraphReadError) as caught:
            self.read("run-b", measurements=measurements)
        self.assertEqual(caught.exception.category, "capacity")
        observer, = measurements[-1]
        self.assertEqual(observer.observation_failures, [])
        self.assertTrue(observer.connection.closed)
        self.assertLess(observer.rows, event_count)

    def test_running_run_missing_its_started_event_has_no_complete_schedule(self):
        self.seed_plans()
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadError
        # The remaining ordinal sequence is contiguous. The durable run still
        # records a start, so its missing journal tail cannot mean zero progress.
        self.connection.execute("DELETE FROM cpk_activity_events WHERE run_id='run-a' AND ordinal > 1")
        with self.assertRaises(RunGraphReadError) as caught:
            self.read("run-a")
        self.assertEqual(caught.exception.category, "unavailable")
        with self.unit_of_work() as uow:
            events = uow.stores.execution.events_for_run("run-a")
            self.assertEqual([event.kind for event in events], [ActivityEventKind.RUN_OPENED])


    def test_duplicate_started_event_cannot_substantiate_the_running_run(self):
        self.seed_plans()
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadError
        with self.unit_of_work() as uow:
            execution = uow.stores.execution
            execution.add_event(ActivityEventRecord("duplicate-start", "run-a",
                execution.next_event_ordinal("run-a"), ActivityEventKind.RUN_STARTED, "2026-07-22T13:02:00Z"))
            uow.commit()
        with self.assertRaises(RunGraphReadError) as caught:
            self.read("run-a")
        self.assertEqual(caught.exception.category, "unavailable")


class RunGraphReadRetryTests(RunGraphPostgresFixture, unittest.TestCase):
    def test_two_runs_of_one_approved_plan_keep_separate_journals_and_claims(self):
        plan = coordinator_fixture.single_activity_plan()
        coordinator_fixture.ExecutionCoordinatorTests.seed_execution_request(self, plan=plan, source_only=True)
        self.start_run("a", plan, journal=(("start-api", ActivityEventKind.STEP_STARTED),
                                           ("start-api", ActivityEventKind.STEP_FAILED)))
        worker = ExecutionWorkerAuthority("worker-a", (PolicyScope.EXECUTION_OPERATE,))
        fence = ExecutionLeaseFence("worker-a", 1)
        lifecycle = RunLifecycleCommandService(self.unit_of_work, clock=lambda: "2026-07-22T13:02:00Z",
                                               id_factory=coordinator_fixture.Sequence("failed-a", "fail-action-a"))
        lifecycle.execute(FailActivityRun("run-a", worker, fence, IdempotencyKey("fail-a"),
                                          FailureEvidence(FailureCategory.TERMINAL, "failed", "Start failed")))
        prior = self.read("run-a")
        retry = ActivityRunRetryCommandService(self.unit_of_work,
            id_factory=coordinator_fixture.Sequence("run-b", "retry-decision", "run-b-opened", "retry-action"))
        retry.execute(RetryFailedActivityRun("request-a", RunId("run-a"), fence,
            RecoveryAuthority("operator-a", "authority-a", (RecoveryScope.OPERATE,)), IdempotencyKey("retry-a")))

        first = self.read("run-a")
        second = self.read("run-b")
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(first["plan_id"], second["plan_id"])
        self.assertEqual(first["run_status"], "failed")
        self.assertEqual(second["run_status"], "claimed")
        self.assertEqual(first["activities"], prior["activities"])
        self.assertEqual([(step["activity_id"], step["schedule_state"]) for step in first["activities"]],
                         [("start-api", "failed")])
        self.assertEqual([(step["activity_id"], step["schedule_state"]) for step in second["activities"]],
                         [("start-api", "ready")])
        self.assertIsNone(first["claim"])
        self.assertEqual(second["claim"]["generation"], fence.generation)


class RunGraphRouteTests(RunGraphPostgresFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.seed_plans()

    def route(self, surface, coordinates, payload=None, *, actor=None):
        from control_plane_kit_core.operations import ControlPlaneServiceRole
        from control_plane_kit_operations.cpk_server import CpkServerReadService
        from tests.draft_catalogue_fixture import CatalogueRequest

        if actor is None:
            actor = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,))
        payload = {} if payload is None else payload
        path = coordinates if surface == "http" else {}
        arguments = payload if surface == "http" else {**coordinates, **payload}
        request = CatalogueRequest(surface, "read.run-graph", ControlPlaneServiceRole.READS,
                                   path, arguments, actor)
        return CpkServerReadService(self.unit_of_work).handle(request)

    def test_both_route_frames_return_the_owner_projection(self):
        coordinates = {"workspace_id": "workspace-a", "run_id": "run-a"}
        for focus in ({}, {"activity_id": "final"}):
            context = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("workspace-a")
            owner = self.reader_type()(self.unit_of_work).read("workspace-a", "run-a", context=context,
                                                                **focus).descriptor()
            for surface in ("http", "mcp"):
                with self.subTest(surface=surface, focus=focus):
                    returned = self.route(surface, coordinates, focus)
                    # Each independent call observes the run at its own transaction time.
                    self.assertEqual({**returned, "snapshot_at": owner["snapshot_at"]}, owner)

    def test_request_scope_unknown_activity_and_malformed_focus_fail_closed(self):
        from control_plane_kit_operations.cpk_server import CpkServerApplicationError

        coordinates = {"workspace_id": "workspace-a", "run_id": "run-a"}
        for surface in ("http", "mcp"):
            for extra, actor, status in (({}, principal(scopes=()), 403),
                    ({"activity_id": "missing"}, None, 404), ({"activity_id": None}, None, 400),
                    ({"activity_id": 42}, None, 400), ({"limit": 1}, None, 400)):
                with self.subTest(surface=surface, extra=extra, status=status):
                    with self.assertRaises(CpkServerApplicationError) as raised:
                        self.route(surface, coordinates, extra, actor=actor)
                    self.assertEqual(raised.exception.status, status)

    def test_foreign_and_missing_are_indistinguishable_and_incomplete_evidence_is_refused(self):
        from control_plane_kit_operations.cpk_server import CpkServerApplicationError

        other = "workspace-other"
        with self.unit_of_work() as uow:
            uow.stores.workspaces.create(WorkspaceRecord(other, "Other workspace"))
            uow.commit()
        # Remove the start event while preserving the recorded running status.
        self.connection.execute("DELETE FROM cpk_activity_events WHERE run_id='run-a' AND ordinal=2")
        for surface in ("http", "mcp"):
            with self.subTest(surface=surface):
                for run_id in ("run-a", "unknown-run"):
                    with self.assertRaises(CpkServerApplicationError) as hidden:
                        self.route(surface, {"workspace_id": other, "run_id": run_id},
                                   actor=principal(other, scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)))
                    self.assertEqual((hidden.exception.status, hidden.exception.message),
                                     (404, "run graph target was not found"))
                with self.assertRaises(CpkServerApplicationError) as unavailable:
                    self.route(surface, {"workspace_id": "workspace-a", "run_id": "run-a"})
                self.assertEqual((unavailable.exception.status, unavailable.exception.message),
                                 (409, "run graph evidence is unavailable"))
