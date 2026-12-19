from __future__ import annotations

import concurrent.futures
from dataclasses import replace
import inspect
import os
import unittest

import psycopg
from control_plane_kit_core.types import RuntimeKind
from control_plane_kit_operations.runtime_authorities import LocalDockerSocketAuthority
from tests.test_runtime_effect_translation import _admitted_node_delivery

from control_plane_kit_core.approval_subjects import ActivityPlanApprovalSubject
from control_plane_kit_core.algebra import (
    BlockSockets,
    DeploymentTopology,
    DockerRuntime,
    ProviderSocket,
)
from control_plane_kit_core.operations.lifecycle import (
    ExecutionRequestStatus,
    LifecycleOperationKind,
)
from control_plane_kit_core.planning import (
    ActivityId,
    ActivityImpact,
    ActivityPlan,
    ChangeTarget,
    NodeTarget,
    PlannedActivity,
    ReconcileNode,
    ReviewChange,
    ReviewReason,
    RiskLevel,
    StopNode,
    compile_activity_plan,
)
from control_plane_kit_core.planning.scenarios import switch_database_endpoint
from control_plane_kit_core.policies import ApprovalPolicy, PolicyScope
from control_plane_kit_core.public_ingress import (
    IngressAuthorityReference,
    NamedPublicIngress,
    PublicIngressTarget,
)
from control_plane_kit_core.products import (
    ContainerServerProduct,
    OciImageReference,
    ProductDescriptorCodec,
    ProductIdentity,
    ProductInstanceConfiguration,
    ProductRuntimeContract,
    instantiate_product,
)
from control_plane_kit_core.topology import (
    DeploymentGraph,
    FieldSubject,
    GraphSubject,
    StructuralField,
    compile_topology,
    diff_graphs,
    validate_graph,
)
from control_plane_kit_core.runtime_authority import RuntimeAuthorityReference
from control_plane_kit_core.types import Protocol
from control_plane_kit_operations.admission import (
    _require_authority_use_scopes,
    ExecutionAdmissionCommandService,
    ExecutionAdmissionConflict,
    ExecutionAdmissionDenied,
    ExecutionAdmissionIdempotencyConflict,
    ExecutionReadinessRequired,
    ExternalReadinessAttestation,
    RequestPlanExecution,
)
from control_plane_kit_operations.postgres import PostgresUnitOfWork, install_schema
from control_plane_kit_operations.records import (
    ActivityPlanRecord,
    ActivityPlanStatus,
    ApprovalDecisionKind,
    ApprovalDecisionRecord,
    ApprovalRequestRecord,
    GraphVersionRecord,
    RealizedGraphProjectionKind,
    RealizedGraphProjectionRecord,
    WorkspaceRecord,
)
from control_plane_kit_operations.workflows import (
    CloseOperationSession,
    IdempotencyKey,
    InvalidOperationCommand,
    OperationCommandService,
    StartOperationSession,
)


class Sequence:
    def __init__(self, *values: str) -> None:
        self._values = list(values)

    def __call__(self) -> str:
        return self._values.pop(0)


from tests.lifecycle_lock_fixture import LifecycleLockFixture, LIFECYCLE_LOCK, SESSION_LOCK, WORKSPACE_LOCK


class ExecutionAdmissionTests(LifecycleLockFixture, unittest.TestCase):
    def test_retained_ingress_refuses_an_ordinary_graph_with_or_without_a_plan(self):
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
        from control_plane_kit_operations.runtime_management_admission import (
            runtime_management_execution_is_unsupported,
        )
        current, desired = self.empty_graph("current"), self.product_graph()
        for plan in (None, self._base_plan):
            with self.subTest(missing=plan is None):
                self.assertTrue(runtime_management_execution_is_unsupported(current, desired,
                    plan, derivation_profile=PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1))

    def test_retained_ingress_refuses_to_queue_a_relabelled_ordinary_plan(self):
        from psycopg.types.json import Jsonb
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile, encode_stored_activity_plan
        self.assertTrue(self._base_plan.ready_for_execution)
        document = encode_stored_activity_plan(self._base_plan,
            profile=PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1)
        self.connection.execute("UPDATE cpk_activity_plans SET payload=%s WHERE plan_id='plan-a'",
            (Jsonb(document),))
        with self.assertRaises(ExecutionAdmissionDenied):
            self.admission_service().execute(self.command())
        for relation in ("cpk_execution_requests", "cpk_activity_runs", "cpk_effect_attempts"):
            self.assertEqual(self.connection.execute(f"SELECT count(*) FROM {relation}").fetchone()[0], 0)

    def test_http_sample_profile_cannot_admit_even_an_otherwise_ready_approved_plan(self):
        from psycopg.types.json import Jsonb
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile, encode_stored_activity_plan
        profile = getattr(PlanDerivationProfile, "MANAGED_HTTP_SAMPLE_BOOTSTRAP_V1", None)
        self.assertIsNotNone(profile, "explicit sample profile is missing")
        self.assertTrue(self._base_plan.ready_for_execution)
        self.connection.execute("UPDATE cpk_activity_plans SET payload=%s WHERE plan_id='plan-a'",
            (Jsonb(encode_stored_activity_plan(self._base_plan, profile=profile)),))
        with self.assertRaises(ExecutionAdmissionDenied):
            self.admission_service().execute(self.command())
        self.operation_service("other-session", "other-session-action").execute(
            StartOperationSession("workspace-a", "operator-a", "Other session", IdempotencyKey("other-session")))
        with self.unit_of_work() as uow:
            original = uow.stores.activity_history.get_plan("plan-a")
            uow.stores.activity_history.add_plan(replace(original, plan_id="other-plan", session_id="other-session"))
            uow.commit()
        from control_plane_kit_operations.admission import ExecutionAdmissionError
        with self.assertRaises(ExecutionAdmissionError) as caught:
            self.admission_service().execute(replace(self.command(), plan_id="other-plan"))
        self.assertIsInstance(caught.exception, ExecutionAdmissionConflict)
        self.assertEqual(str(caught.exception), "plan belongs to another session")
        for relation in ("cpk_execution_requests", "cpk_activity_runs", "cpk_effect_attempts"):
            self.assertEqual(self.connection.execute(f"SELECT count(*) FROM {relation}").fetchone()[0], 0)

    def test_admission_takes_both_command_keys_then_lifecycle_before_existing_rows(self):
        self.database_url = os.environ["CPK_OPERATIONS_TEST_DATABASE_URL"]
        def execute(uow):
            return ExecutionAdmissionCommandService(uow, clock=lambda: "2026-07-22T12:04:00Z",
                id_factory=Sequence("request-lock", "action-lock")).execute(self.command())
        with self.blocked_command(LIFECYCLE_LOCK, ("receiver-lifecycle:workspace-a",), execute) as future:
            self.assert_row_lockable(SESSION_LOCK, ("session-a",))
            self.assert_row_lockable(WORKSPACE_LOCK, ("workspace-a",))
            self.assert_advisory_available("operation-action:session-a:execute-a", available=False)
            self.assert_advisory_available("execution-admission:workspace-a:execute-a", available=False)
        self.assertFalse(future.result(timeout=1).replayed)

    def setUp(self, *, accepted_origin=None) -> None:
        if accepted_origin not in (None, "empty", "runtime"):
            raise ValueError("unknown fixture origin")
        database_url = os.environ.get("CPK_OPERATIONS_TEST_DATABASE_URL")
        if not database_url:
            raise RuntimeError(
                "CPK_OPERATIONS_TEST_DATABASE_URL is required. Run "
                "./control-plane-kit-operations/test.sh so Docker starts Postgres."
            )
        self.connection = psycopg.connect(database_url, autocommit=True)
        self.addCleanup(self.connection.close)
        install_schema(self.connection)
        self.connection.execute("TRUNCATE TABLE cpk_workspaces CASCADE")
        self.document = ProductDescriptorCodec().encode_document(
            self.product("hello-server")
        )
        if accepted_origin is not None:
            from tests.accepted_graph_origin_fixture import initialize_receiver_fixture_origin
            self.database_url = database_url
            initialize_receiver_fixture_origin(self, runtime_graph=(
                self.empty_graph("current") if accepted_origin == "runtime" else None))
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            if accepted_origin is None:
                stores.workspaces.create(WorkspaceRecord("workspace-a", "Workspace A"))
            current = GraphVersionRecord.from_graph(
                graph_id="graph-current",
                workspace_id="workspace-a",
                version=1,
                graph=self.empty_graph("current"),
                created_by="operator-a",
                created_at="2026-07-22T12:00:00Z",
            )
            desired = GraphVersionRecord.from_graph(
                graph_id="graph-desired",
                workspace_id="workspace-a",
                version=3 if accepted_origin == "runtime" else 2,
                graph=self.product_graph(),
                created_by="operator-a",
                created_at="2026-07-22T12:00:30Z",
            )
            if accepted_origin is None:
                stores.graphs.save(current)
            stores.graphs.save(desired)
            if accepted_origin is None:
                stores.workspaces.set_current_graph("workspace-a", current.graph_id)
            stores.workspaces.set_desired_graph("workspace-a", desired.graph_id)
            unit_of_work.commit()
        self.operation_service("session-a", "action-start").execute(
            StartOperationSession(
                "workspace-a",
                "operator-a",
                "Execute plan",
                IdempotencyKey("start"),
            )
        )
        self._base_plan = compile_activity_plan(
            diff_graphs(
                validate_graph(self.empty_graph("current")),
                validate_graph(self.product_graph()),
            )
        )
        self.seed_plan_truth(
            plan_id="plan-a",
            approval_request_id="approval-request-a",
            approval_decision_id="approval-decision-a",
            plan=self._base_plan,
        )

    def tearDown(self) -> None:
        self.connection.close()

    def unit_of_work(self) -> PostgresUnitOfWork:
        database_url = os.environ["CPK_OPERATIONS_TEST_DATABASE_URL"]
        return PostgresUnitOfWork(lambda: psycopg.connect(database_url))

    def operation_service(self, *ids: str) -> OperationCommandService:
        return OperationCommandService(
            self.unit_of_work,
            clock=lambda: "2026-07-22T12:01:00Z",
            id_factory=Sequence(*ids),
        )

    def admission_service(
        self,
        *ids: str,
        clock=None,
    ) -> ExecutionAdmissionCommandService:
        return ExecutionAdmissionCommandService(
            self.unit_of_work,
            clock=clock or (lambda: "2026-07-22T12:04:00Z"),
            id_factory=Sequence(*ids),
        )

    def command(
        self,
        *,
        workspace_id: str = "workspace-a",
        plan_id: str = "plan-a",
        approval_request_id: str = "approval-request-a",
        actor_id: str = "operator-a",
        scopes: tuple[PolicyScope, ...] = (PolicyScope.PLAN_EXECUTE,),
        key: str = "execute-a",
        readiness: tuple[ExternalReadinessAttestation, ...] = (),
    ) -> RequestPlanExecution:
        return RequestPlanExecution(
            workspace_id=workspace_id,
            session_id="session-a",
            plan_id=plan_id,
            approval_request_id=approval_request_id,
            actor_id=actor_id,
            actor_scopes=scopes,
            idempotency_key=IdempotencyKey(key),
            readiness=readiness,
        )

    def _seed_authority_delivery_plan(self, *, teardown=False):
        admission = _admitted_node_delivery()
        block = instantiate_product(
            self.document.product, "app",
            ProductInstanceConfiguration(runtime_authority_deliveries=(admission.delivery,)),
        )
        current = compile_topology(DeploymentTopology(
            "current", DockerRuntime(authority_ref=admission.authority_ref)))
        desired = compile_topology(DeploymentTopology(
            "desired", DockerRuntime(authority_ref=admission.authority_ref, children=(block,))))
        if teardown:
            current, desired = desired, current
        self.seed_graphs("delivery-base", current, "delivery-desired", desired)
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            stores.workspaces.set_current_graph("workspace-a", "delivery-base")
            stores.workspaces.set_desired_graph("workspace-a", "delivery-desired")
            stores.runtime_authorities.register(
                workspace_id="workspace-a", authority_ref=admission.authority_ref,
                runtime_kind=RuntimeKind.DOCKER, authority=LocalDockerSocketAuthority(),
                admitted_by="operator-a", admitted_at="2026-07-22T12:01:00Z",
            )
            stores.runtime_authority_deliveries.register(
                workspace_id="workspace-a", delivery=admission.delivery,
                admitted_by="operator-a", admitted_at="2026-07-22T12:01:00Z",
            )
            unit_of_work.commit()
        self.seed_plan_truth(
            plan_id="delivery-plan", approval_request_id="delivery-approval",
            approval_decision_id="delivery-decision", base_graph_id="delivery-base",
            desired_graph_id="delivery-desired",
            plan=compile_activity_plan(diff_graphs(validate_graph(current), validate_graph(desired))),
        )
        command = self.command(
            plan_id="delivery-plan", approval_request_id="delivery-approval",
            scopes=(PolicyScope.PLAN_EXECUTE, PolicyScope.RUNTIME_AUTHORITY_USE),
        )
        return admission, command

    def test_revocation_after_approval_blocks_new_execution_but_preserves_receipt(self) -> None:
        admission, command = self._seed_authority_delivery_plan()
        accepted = self.admission_service("delivery-execution", "delivery-action").execute(command)
        with self.unit_of_work() as unit_of_work:
            approved_plan = unit_of_work.stores.activity_history.get_plan("delivery-plan")
        # A distinct approved plan isolates revoked delivery admission from the
        # existing one-active-request-per-plan constraint. Keep the first receipt.
        self.seed_plan_truth(
            plan_id="revoked-plan", approval_request_id="revoked-approval",
            approval_decision_id="revoked-decision", plan=approved_plan.plan,
            base_graph_id=approved_plan.base_graph_id,
            desired_graph_id=approved_plan.desired_graph_id,
        )
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.runtime_authority_deliveries.revoke(
                "workspace-a", admission.authority_ref)
            unit_of_work.commit()
        replay = self.admission_service("unused", "unused").execute(command)
        self.assertEqual(replay.request, accepted.request)
        with self.assertRaises(ExecutionAdmissionDenied):
            self.admission_service("rejected-execution", "rejected-action").execute(
                self.command(
                    plan_id="revoked-plan", approval_request_id="revoked-approval",
                    scopes=(PolicyScope.PLAN_EXECUTE, PolicyScope.RUNTIME_AUTHORITY_USE),
                    key="fresh-after-revocation",
                )
            )
        with self.unit_of_work() as unit_of_work:
            with self.assertRaises(KeyError):
                unit_of_work.stores.execution.get_request("rejected-execution")

    def test_revoked_process_delivery_does_not_block_approved_teardown(self) -> None:
        admission, command = self._seed_authority_delivery_plan(teardown=True)
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.runtime_authority_deliveries.revoke(
                "workspace-a", admission.authority_ref)
            unit_of_work.commit()
        accepted = self.admission_service("teardown-execution", "teardown-action").execute(command)
        self.assertIs(accepted.request.status, ExecutionRequestStatus.QUEUED)
        self.assertEqual(accepted.request.identity.plan_id, "delivery-plan")

    def test_approved_current_plan_is_atomically_admitted_without_effect_dependency(
        self,
    ) -> None:
        result = self.admission_service("execution-a", "action-execute").execute(
            self.command()
        )

        self.assertEqual(result.request.identity.request_id, "execution-a")
        self.assertIs(result.request.status, ExecutionRequestStatus.QUEUED)
        self.assertIs(
            result.action.action_type,
            LifecycleOperationKind.ADMIT_EXECUTION,
        )
        self.assertEqual(result.action.payload["base_graph_id"], "graph-current")
        self.assertEqual(result.action.payload["desired_graph_id"], "graph-desired")
        self.assertNotIn(
            "effects",
            inspect.signature(ExecutionAdmissionCommandService.__init__).parameters,
        )

    def test_identical_replay_returns_original_and_changed_intent_conflicts(
        self,
    ) -> None:
        command = self.command()
        first = self.admission_service("execution-a", "action-execute").execute(
            command
        )
        replay = self.admission_service("unused-request", "unused-action").execute(
            command
        )

        self.assertFalse(first.replayed)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.request, first.request)
        self.assertEqual(replay.action, first.action)
        with self.assertRaises(ExecutionAdmissionDenied):
            self.admission_service("unused-request", "unused-action").execute(
                self.command(scopes=())
            )
        with self.assertRaises(ExecutionAdmissionIdempotencyConflict):
            self.admission_service("unused-request", "unused-action").execute(
                self.command(actor_id="operator-b")
            )

    def test_approval_cannot_be_reused_after_projection_cycles_back(self) -> None:
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            original = stores.workspaces.get("workspace-a")
            assert original.desired_realized_projection_id is not None
            projected = stores.realized_graphs.save(
                RealizedGraphProjectionRecord.from_graph(
                    projection_id="projection-rotation-b",
                    workspace_id="workspace-a",
                    source_authored_graph_id="graph-desired",
                    projection_kind=(
                        RealizedGraphProjectionKind.DELEGATION_VERIFIER
                    ),
                    projection_key="rotation-b",
                    graph=self.product_graph(),
                    created_by="operator-a",
                    created_at="2026-07-22T12:03:30Z",
                )
            )
            moved = stores.workspaces.compare_and_set_desired_projection(
                "workspace-a",
                expected_authored_graph_id="graph-desired",
                expected_realized_projection_id=(
                    original.desired_realized_projection_id
                ),
                expected_revision=original.desired_graph_revision,
                replacement_realized_projection_id=projected.projection_id,
            )
            assert moved is not None
            restored = stores.workspaces.compare_and_set_desired_projection(
                "workspace-a",
                expected_authored_graph_id="graph-desired",
                expected_realized_projection_id=projected.projection_id,
                expected_revision=moved.desired_graph_revision,
                replacement_realized_projection_id=(
                    original.desired_realized_projection_id
                ),
            )
            assert restored is not None
            unit_of_work.commit()

        self.assertEqual(restored.desired_graph_id, "graph-desired")
        self.assertEqual(
            restored.desired_realized_projection_id,
            original.desired_realized_projection_id,
        )
        self.assertGreater(
            restored.desired_graph_revision,
            original.desired_graph_revision,
        )
        with self.assertRaisesRegex(
            ExecutionAdmissionConflict,
            "plan graph references are stale",
        ):
            self.admission_service("unused", "unused").execute(self.command())

    def test_concurrent_identical_admission_converges(self) -> None:
        def submit(ids: tuple[str, str]):
            return self.admission_service(*ids).execute(self.command())

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = tuple(
                executor.map(
                    submit,
                    (("execution-a", "action-a"), ("execution-b", "action-b")),
                )
            )

        self.assertEqual(
            len({value.request.identity.request_id for value in results}),
            1,
        )
        self.assertEqual(sum(value.replayed for value in results), 1)

    def test_admission_replay_survives_close_but_new_admission_is_fenced(self) -> None:
        command = self.command()
        admitted = self.admission_service("execution-a", "action-a").execute(command)
        self.operation_service("action-close").execute(
            CloseOperationSession(
                "session-a",
                "operator-a",
                IdempotencyKey("close"),
            )
        )

        replay = self.admission_service("unused", "unused").execute(command)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.request, admitted.request)
        with self.assertRaisesRegex(ExecutionAdmissionConflict, "open session"):
            self.admission_service("execution-b", "action-b").execute(
                self.command(key="execute-after-close")
            )

        with self.unit_of_work() as unit_of_work:
            self.assertEqual(
                unit_of_work.stores.execution.get_request("execution-a"),
                admitted.request,
            )
            with self.assertRaises(KeyError):
                unit_of_work.stores.execution.get_request("execution-b")
            unit_of_work.commit()

    def test_late_action_failure_rolls_back_execution_request(self) -> None:
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.admission_service("execution-a", "action-start").execute(
                self.command()
            )

        with self.unit_of_work() as unit_of_work:
            with self.assertRaises(KeyError):
                unit_of_work.stores.execution.get_request("execution-a")

    def test_missing_scope_rejected_and_rejected_approval_rejected(self) -> None:
        with self.assertRaises(ExecutionAdmissionDenied):
            self.admission_service("unused", "unused").execute(
                self.command(scopes=())
            )

    def test_runtime_and_ingress_use_permissions_are_independent_from_registration(
        self,
    ) -> None:
        runtime_graph = compile_topology(
            DeploymentTopology(
                "runtime-authority",
                DockerRuntime(
                    authority_ref=RuntimeAuthorityReference("docker-local"),
                ),
            )
        )
        ingress_graph = DeploymentGraph(
            "ingress-authority",
            public_ingresses=(
                NamedPublicIngress(
                    ingress_id="gateway-public",
                    authority_ref=IngressAuthorityReference("cloudflare-openj92"),
                    target=PublicIngressTarget("gateway", "control"),
                    connector_node_id="cloudflared",
                    hostname="cpk-gateway-001.openj92.dev",
                ),
            ),
        )

        with self.assertRaisesRegex(
            ExecutionAdmissionDenied,
            "runtime-authority:use",
        ):
            _require_authority_use_scopes(
                (
                    PolicyScope.PLAN_EXECUTE,
                    PolicyScope.RUNTIME_AUTHORITY_REGISTER,
                ),
                self.empty_graph("current"),
                runtime_graph,
            )
        with self.assertRaisesRegex(
            ExecutionAdmissionDenied,
            "ingress-authority:use",
        ):
            _require_authority_use_scopes(
                (
                    PolicyScope.PLAN_EXECUTE,
                    PolicyScope.INGRESS_AUTHORITY_REGISTER,
                ),
                self.empty_graph("current"),
                ingress_graph,
            )

        _require_authority_use_scopes(
            (
                PolicyScope.RUNTIME_AUTHORITY_USE,
                PolicyScope.INGRESS_AUTHORITY_USE,
            ),
            runtime_graph,
            ingress_graph,
        )

        self.seed_plan_truth(
            plan_id="plan-rejected",
            approval_request_id="approval-request-rejected",
            approval_decision_id="approval-decision-rejected",
            plan=self._base_plan,
            decision=ApprovalDecisionKind.REJECTED,
        )
        with self.assertRaises(ExecutionAdmissionDenied):
            self.admission_service("unused", "unused").execute(
                self.command(
                    plan_id="plan-rejected",
                    approval_request_id="approval-request-rejected",
                )
            )

    def test_cleanup_without_exact_proposal_is_refused_before_clock_ids_or_writes(self) -> None:
        from tests.configuration_instance_fixture import configuration_cleanup_activity

        activity = configuration_cleanup_activity()
        self.seed_plan_truth(
            plan_id="plan-cleanup",
            approval_request_id="approval-cleanup",
            approval_decision_id="decision-cleanup",
            plan=ActivityPlan((activity,)),
        )
        before = self.connection.execute(
            "SELECT action_id FROM cpk_operation_actions ORDER BY action_id"
        ).fetchall()
        calls = []

        def forbidden_value():
            calls.append("clock-or-id")
            raise AssertionError("cleanup refusal must precede clock and ID allocation")

        service = ExecutionAdmissionCommandService(
            self.unit_of_work, clock=forbidden_value, id_factory=forbidden_value,
        )
        with self.assertRaisesRegex(ExecutionAdmissionConflict, "cleanup requires its exact approved proposal"):
            service.execute(self.command(
                plan_id="plan-cleanup", approval_request_id="approval-cleanup",
                scopes=(PolicyScope.PLAN_EXECUTE,),
            ))
        self.assertEqual(calls, [])
        self.assertEqual(self.connection.execute(
            "SELECT action_id FROM cpk_operation_actions ORDER BY action_id"
        ).fetchall(), before)
        with self.unit_of_work() as unit_of_work:
            self.assertIsNone(unit_of_work.stores.execution.request_for_idempotency(
                "workspace-a", "execute-a",
            ))

    def test_empty_plan_is_valid_planning_truth_but_not_executable_work(self) -> None:
        self.seed_plan_truth(
            plan_id="plan-empty",
            approval_request_id="approval-request-empty",
            approval_decision_id="approval-decision-empty",
            plan=ActivityPlan(()),
        )

        with self.assertRaises(ExecutionAdmissionConflict):
            self.admission_service("unused", "unused").execute(
                self.command(
                    plan_id="plan-empty",
                    approval_request_id="approval-request-empty",
                )
            )

        with self.unit_of_work() as unit_of_work:
            self.assertIsNone(
                unit_of_work.stores.execution.request_for_idempotency(
                    "workspace-a",
                    "execute-a",
                )
            )

    def test_destructive_plan_cannot_use_forged_non_destructive_approval(
        self,
    ) -> None:
        destructive = ActivityPlan(
            (
                PlannedActivity(
                    ActivityId("stop-node"),
                    StopNode(NodeTarget("node-a")),
                    risk=RiskLevel.HIGH,
                    impact=ActivityImpact.DESTRUCTIVE,
                ),
            )
        )
        self.seed_plan_truth(
            plan_id="plan-destructive",
            approval_request_id="approval-request-weak",
            approval_decision_id="approval-decision-weak",
            plan=destructive,
            max_risk=RiskLevel.HIGH,
            required_scope=PolicyScope.PLAN_APPROVE,
            destructive=False,
        )

        with self.assertRaises(ExecutionAdmissionDenied):
            self.admission_service("unused", "unused").execute(
                self.command(
                    plan_id="plan-destructive",
                    approval_request_id="approval-request-weak",
                )
            )

    def test_foreign_workspace_stale_graph_and_review_blocker_fail_closed(
        self,
    ) -> None:
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            stores.workspaces.create(WorkspaceRecord("workspace-b", "Workspace B"))
            unit_of_work.commit()

        with self.assertRaises(ExecutionAdmissionConflict):
            self.admission_service("unused", "unused").execute(
                self.command(workspace_id="workspace-b")
            )

        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.workspaces.set_desired_graph(
                "workspace-a",
                "graph-current",
            )
            unit_of_work.commit()
        with self.assertRaises(ExecutionAdmissionConflict):
            self.admission_service("unused", "unused").execute(self.command())
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.workspaces.set_desired_graph(
                "workspace-a",
                "graph-desired",
            )
            unit_of_work.commit()

        self.seed_plan_truth(
            plan_id="plan-review",
            approval_request_id="approval-request-review",
            approval_decision_id="approval-decision-review",
            plan=review_plan(),
        )
        with self.assertRaises(ExecutionAdmissionConflict):
            self.admission_service("unused", "unused").execute(
                self.command(
                    plan_id="plan-review",
                    approval_request_id="approval-request-review",
                )
            )

    def test_database_endpoint_switch_requires_reference_only_readiness(self) -> None:
        scenario = switch_database_endpoint()
        plan = compile_activity_plan(
            diff_graphs(
                validate_graph(scenario.current_graph),
                validate_graph(scenario.desired_graph),
            )
        )
        self.seed_graphs(
            "graph-database-current",
            scenario.current_graph,
            "graph-database-desired",
            scenario.desired_graph,
        )
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.workspaces.set_current_graph(
                "workspace-a",
                "graph-database-current",
            )
            unit_of_work.stores.workspaces.set_desired_graph(
                "workspace-a",
                "graph-database-desired",
            )
            unit_of_work.commit()
        self.seed_plan_truth(
            plan_id="plan-database",
            approval_request_id="approval-request-database",
            approval_decision_id="approval-decision-database",
            plan=plan,
            base_graph_id="graph-database-current",
            desired_graph_id="graph-database-desired",
        )
        command = self.command(
            plan_id="plan-database",
            approval_request_id="approval-request-database",
        )
        with self.assertRaises(ExecutionReadinessRequired):
            self.admission_service("unused", "unused").execute(command)

        reconcile = next(
            activity
            for activity in plan.activities
            if isinstance(activity.operation, ReconcileNode)
        )
        evidence = ExternalReadinessAttestation(
            activity_id=reconcile.activity_id.value,
            evidence_ref="migration-check/2026-07-22/a",
        )
        result = self.admission_service("execution-a", "action-execute").execute(
            self.command(
                plan_id="plan-database",
                approval_request_id="approval-request-database",
                readiness=(evidence,),
            )
        )
        self.assertEqual(
            result.action.payload["readiness"],
            [
                {
                    "activity_id": reconcile.activity_id.value,
                    "evidence_ref": "migration-check/2026-07-22/a",
                }
            ],
        )
        self.assertNotIn("password", repr(result.action.payload).lower())

    def test_readiness_evidence_rejects_values_urls_and_unbounded_text(self) -> None:
        for unsafe in (
            "https://evidence.example/check/a",
            "Bearer secret-value",
            "evidence/" + "x" * 257,
        ):
            with self.subTest(unsafe=unsafe[:24]):
                with self.assertRaises(InvalidOperationCommand):
                    ExternalReadinessAttestation("activity-a", unsafe)

    def test_readiness_evidence_cannot_claim_an_unrelated_activity(self) -> None:
        evidence = ExternalReadinessAttestation(
            self._base_plan.activities[0].activity_id.value,
            "migration-check/2026-07-22/a",
        )
        with self.assertRaises(ExecutionAdmissionConflict):
            self.admission_service("unused", "unused").execute(
                self.command(readiness=(evidence,))
            )

    def seed_graphs(
        self,
        current_id: str,
        current: DeploymentGraph,
        desired_id: str,
        desired: DeploymentGraph,
    ) -> None:
        with self.unit_of_work() as unit_of_work:
            for graph_id, graph, version in (
                (current_id, current, 3),
                (desired_id, desired, 4),
            ):
                unit_of_work.stores.graphs.save(
                    GraphVersionRecord.from_graph(
                        graph_id=graph_id,
                        workspace_id="workspace-a",
                        version=version,
                        graph=graph,
                        created_by="operator-a",
                        created_at="2026-07-22T12:00:30Z",
                    )
                )
            unit_of_work.commit()

    def seed_plan_truth(
        self,
        *,
        plan_id: str,
        approval_request_id: str,
        approval_decision_id: str,
        plan: ActivityPlan,
        decision: ApprovalDecisionKind = ApprovalDecisionKind.APPROVED,
        base_graph_id: str = "graph-current",
        desired_graph_id: str = "graph-desired",
        max_risk: RiskLevel | None = None,
        required_scope: PolicyScope | None = None,
        destructive: bool | None = None,
    ) -> None:
        requirement = ApprovalPolicy().requirement_for(plan)
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            history = stores.activity_history
            workspace = stores.workspaces.get("workspace-a")
            base_projection = (
                workspace.current_realized_projection_id
                if workspace.current_graph_id == base_graph_id
                else stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    base_graph_id,
                ).projection_id
            )
            desired_projection = (
                workspace.desired_realized_projection_id
                if workspace.desired_graph_id == desired_graph_id
                else stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    desired_graph_id,
                ).projection_id
            )
            history.add_plan(
                ActivityPlanRecord(
                    plan_id=plan_id,
                    session_id="session-a",
                    base_graph_id=base_graph_id,
                    desired_graph_id=desired_graph_id,
                    status=ActivityPlanStatus.PLANNED,
                    created_at="2026-07-22T12:01:30Z",
                    plan=plan,
                    base_realized_projection_id=base_projection,
                    desired_realized_projection_id=desired_projection,
                    desired_graph_revision=workspace.desired_graph_revision,
                )
            )
            history.add_approval_request(
                ApprovalRequestRecord(
                    request_id=approval_request_id,
                    session_id="session-a",
                    subject=ActivityPlanApprovalSubject(plan_id),
                    requested_by="operator-a",
                    requested_at="2026-07-22T12:02:00Z",
                    required_scope=required_scope or requirement.required_scope,
                    max_risk=requirement.max_risk if max_risk is None else max_risk,
                    destructive=(
                        requirement.destructive if destructive is None else destructive
                    ),
                )
            )
            history.add_approval_decision(
                ApprovalDecisionRecord(
                    decision_id=approval_decision_id,
                    request_id=approval_request_id,
                    actor_id="manager-a",
                    decision=decision,
                    scope=required_scope or requirement.required_scope,
                    decided_at="2026-07-22T12:03:00Z",
                )
            )
            unit_of_work.commit()

    def product(self, name: str) -> ContainerServerProduct:
        return ContainerServerProduct(
            identity=ProductIdentity("cpk-servers", name, 1),
            image=OciImageReference(
                "ghcr.io",
                f"openj92/control-plane-kit-servers/{name}",
                "sha256:" + "c" * 64,
                tag="v1",
            ),
            runtime_contract=ProductRuntimeContract(
                sockets=BlockSockets(providers=(ProviderSocket("http", Protocol.HTTP),))
            ),
            display_name=name,
            description="Server product used for admission tests.",
        )

    def product_graph(self) -> DeploymentGraph:
        block = instantiate_product(
            self.document.product,
            "app",
            ProductInstanceConfiguration(),
        )
        return compile_topology(
            DeploymentTopology("desired", DockerRuntime(children=(block,)))
        )

    def empty_graph(self, name: str) -> DeploymentGraph:
        return compile_topology(DeploymentTopology(name, DockerRuntime()))


def review_plan() -> ActivityPlan:
    return ActivityPlan(
        (
            PlannedActivity(
                ActivityId("review"),
                ReviewChange(
                    ChangeTarget(
                        FieldSubject(GraphSubject(), StructuralField.GRAPH_NAME)
                    ),
                    ReviewReason.AMBIGUOUS_CHANGE,
                ),
                risk=RiskLevel.HIGH,
            ),
        )
    )


if __name__ == "__main__":
    unittest.main()
