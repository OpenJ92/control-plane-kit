"""First receiver save after a dispatched failure and a separate accepted replacement."""

from dataclasses import replace

from control_plane_kit_core.operations import ActivityRunStatus, ControlPlaneServiceRole
from control_plane_kit_core.planning import ActivityId, ActivityPlan, NodeTarget, PlannedActivity, ReconcileNode
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.products import ProductDescriptorCodec, ProductReference
from control_plane_kit_core.receiver_management_routes import ReceiverManagementRoutesCodec
from control_plane_kit_core.runtime_effects import RuntimeEffectFailure, RuntimeEffectResult
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
from control_plane_kit_operations.desired_topology_drafts import (
    CreateDesiredTopologyDraft, DesiredTopologyDraftCommandService, DesiredTopologyDraftError,
    ReviseDesiredTopologyDraft,
)
from control_plane_kit_operations.postgres.run_graph_read import RunGraphSnapshot
from control_plane_kit_operations.receiver_execution_scopes import (
    ExecutionReceiverScope, classify_receiver_scope_evidence,
)
from control_plane_kit_operations.receiver_lifecycle import ReceiverLifecycleExpectation
from control_plane_kit_operations.records import GraphVersionRecord
from control_plane_kit_operations.workflows import IdempotencyKey
from tests.accepted_graph_origin_fixture import accept_selected_fixture_origin, start_selected_fixture_run
from tests.draft_catalogue_fixture import principal
from tests.test_execution_coordinator import RecordingAdapter
from tests.test_managed_application_chain import management_routes, now
from tests.test_postgres_accepted_installation_sources import TwoIngressFixture


class ReceiverDraftPredecessorTests(TwoIngressFixture):
    def setUp(self):
        super().setUp()
        self.signed_api = self.graph.node("api")
        signed_document = self.documents["api"]
        self.configure_retained_reader()
        self.documents["signed-api"] = signed_document
        ordinary = self.documents["api"].product
        replacement = replace(ordinary, identity=replace(ordinary.identity, contract_revision=3),
            image=replace(ordinary.image, digest="sha256:" + "b" * 64))
        self.documents["replacement"] = ProductDescriptorCodec().encode_document(replacement)

    async def accept_retained_workload(self):
        # Before ingress, the ordinary workload has no receiver. Its replacement
        # can advance even when the earlier dispatch failed on the same node.
        await super().accept_retained_workload()
        document = self.documents["replacement"]
        reference = ProductReference.from_document(document)
        api = self.graph.node("api")
        replacement = replace(api, metadata={**api.metadata,
            "product_identity": reference.identity.key,
            "product_descriptor_digest": reference.descriptor_sha256.value,
            "oci_image": document.product.image.execution_reference})
        self.graph = self.graph.update_node(replacement)
        with self.unit_of_work() as uow:
            stores = uow.stores
            original = stores.graphs.get("retained-app")
            graph = DEFAULT_GRAPH_CODEC.decode(original.graph_descriptor).update_node(replacement)
            stores.graphs.save(GraphVersionRecord.from_graph(graph_id="replacement", workspace_id="workspace-a",
                version=stores.graphs.next_version_for_workspace("workspace-a"), graph=graph,
                created_by="operator-a", created_at=now()))
            stores.workspaces.set_desired_graph("workspace-a", "replacement")
            uow.commit()
        plan = ActivityPlan((PlannedActivity(ActivityId("replace-api"), ReconcileNode(NodeTarget("api"))),))
        scopes = (PolicyScope.PLAN_EXECUTE, PolicyScope.RUNTIME_AUTHORITY_USE)
        if self.with_failure:
            self.failed_run = self.dispatch_failure(plan, scopes)
        accept_selected_fixture_origin(self, plan, prefix="accepted-replacement", timestamp=now(),
            actor_scopes=scopes)
        with self.unit_of_work() as uow:
            workspace = uow.stores.workspaces.get("workspace-a")
        self.assertEqual(workspace.current_graph_id, "replacement")
        self.workspace.update(current_graph_id=workspace.current_graph_id,
            current_realized_projection_id=workspace.current_realized_projection_id,
            desired_graph_revision=workspace.desired_graph_revision)
        return {"authored_graph_id": workspace.desired_graph_id,
            "realized_projection_id": workspace.desired_realized_projection_id}

    def dispatch_failure(self, plan, scopes):
        _, engine, lifecycle, run_id, fence = start_selected_fixture_run(self, plan,
            workspace_id="workspace-a", prefix="failed-replacement", timestamp=now(), actor_scopes=scopes)

        def fail_after_change(context, request):
            return RuntimeEffectResult.failed(request.effect_id, RuntimeEffectFailure(
                "network-check-failed", "Network verification failed after replacement",
                {"replacement_performed": True}))

        adapter = RecordingAdapter(engine.tracker, fail_after_change)
        result = engine.coordinator(adapter, lifecycle=lifecycle, clock=now).execute(replace(
            engine.command(generation=fence.generation, idempotency_key="failed-replacement"), run_id=run_id))
        self.assertEqual(adapter.calls, ["replace-api"])
        self.assertIs(result.run.status, ActivityRunStatus.FAILED)
        return run_id

    def check_initial_prepared(self):
        super().check_initial_prepared()
        # Let the real publication owner close a different, undispatched run.
        with self.unit_of_work() as uow:
            record = uow.stores.activity_history.get_plan(self.plan_id)
        _, _, _, self.older_ingress, _ = start_selected_fixture_run(self, record.plan,
            workspace_id="workspace-a", prefix="older-ingress", timestamp=now(),
            actor_scopes=tuple(PolicyScope), derivation_profile=record.derivation_profile)
        self.assertEqual(self.connection.execute(
            "UPDATE cpk_execution_requests SET lease_expires_at=clock_timestamp() WHERE request_id=%s",
            ("older-ingress-request",)).rowcount, 1)

    async def publish_ingress(self):
        # Retained bootstrap reads the active run's registered dispatch receipt.
        read, *_ = await self.prepare_worker_connector_read()
        self.assertIsNotNone(read())
        for _ in range(len(self.plan.activities) + 1):
            result = await self.execute_one()
            if result["coordinator_status"] == "completed":
                break
            self.assertEqual(result["coordinator_status"], "progressed", result.get("activity_id"))
        self.assertEqual(result["run_status"], "succeeded")
        plan = self.plan_descriptor
        await self.invoke("command.graph.advance-current", ControlPlaneServiceRole.LIFECYCLE,
            path={"workspace_id": "workspace-a", "run_id": self.run_id}, principal=self.worker,
            payload={"plan_id": self.plan_id, "expected_current_graph_id": self.workspace["current_graph_id"],
                "expected_current_realized_projection_id": self.workspace["current_realized_projection_id"],
                "desired_graph_id": plan["desired_graph_id"],
                "desired_realized_projection_id": plan["desired_realized_projection_id"],
                "expected_desired_graph_revision": plan["desired_graph_revision"],
                "claim_generation": self.generation, "idempotency_key": "publish-ingress"})
        with self.unit_of_work() as uow:
            closure = RunGraphSnapshot(uow.stores).read("workspace-a", self.older_ingress).publication_closure
            self.assertEqual((closure.reason, closure.superseding_run_id), ("undispatched", self.run_id))

    def first_receiver(self):
        graph = self.graph.update_node(self.signed_api)
        gateway = graph.node("gateway")
        routes = ReceiverManagementRoutesCodec().encode_bytes(management_routes(graph.nodes)).decode()
        return graph.update_node(replace(gateway, configuration_artifacts=tuple(
            replace(item, content=routes, source_digest=None) if item.artifact_id == "gateway-health-targets"
            else item for item in gateway.configuration_artifacts)))

    def draft_truth(self):
        return self.durable_snapshot(), tuple(self.rows(table) for table in (
            "cpk_workspaces", "cpk_desired_topology_drafts", "cpk_desired_topology_draft_revisions",
            "cpk_graph_versions", "cpk_realized_graph_projections", "cpk_graph_receiver_bindings",
            "cpk_graph_receiver_introductions", "cpk_operation_actions"))

    async def prepare_revision(self, *, with_failure):
        self.with_failure = with_failure
        await self.publish_ingress()
        with self.unit_of_work() as uow:
            stores = uow.stores
            guard = stores.graphs.lock_receiver_lifecycle("workspace-a")
            workspace = stores.workspaces.get("workspace-a")
            evidence = stores.execution.receiver_scope_evidence("workspace-a",
                (ExecutionReceiverScope("docker", "api"),), guard)
            verdict = classify_receiver_scope_evidence(evidence)
        self.assertEqual(verdict.run_ids, (self.failed_run,) if with_failure else ())
        pins = ReceiverLifecycleExpectation(workspace.current_graph_id, workspace.current_realized_projection_id,
            workspace.desired_graph_id, workspace.desired_realized_projection_id, workspace.desired_graph_revision)
        self.drafts = DesiredTopologyDraftCommandService(self.unit_of_work, clock=now, id_factory=self.ids["draft"])
        editor = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_EDIT,)).command_context("workspace-a")
        session = self.plan_descriptor["session_id"]
        draft = self.drafts.execute(CreateDesiredTopologyDraft(editor, session, "Ordinary API",
            self.graph, IdempotencyKey("existing-draft"), receiver_lifecycle=pins))
        return ReviseDesiredTopologyDraft(editor, session, draft.draft_id, draft.revision, self.first_receiver(),
            IdempotencyKey("first-receiver"), receiver_lifecycle=pins)

    async def test_failed_dispatch_blocks_first_receiver_despite_later_success(self):
        command = await self.prepare_revision(with_failure=True)
        before = self.draft_truth()
        with self.assertRaisesRegex(DesiredTopologyDraftError, "receiver draft admission is unavailable"):
            try:
                self.drafts.execute(command)
            except DesiredTopologyDraftError as error:
                # Report only the bounded failure location and synthetic run identity.
                from traceback import extract_tb
                cause = error
                while cause.__context__ is not None:
                    cause = cause.__context__
                location = extract_tb(cause.__traceback__)[-1]
                print("receiver admission", self.failed_run, type(cause).__name__, location.name, location.lineno)
                raise
        self.assertTrue(self.draft_truth() == before, "refusal changed draft, graph or execution history")

    async def test_same_save_succeeds_without_failed_dispatch(self):
        command = await self.prepare_revision(with_failure=False)
        before = self.rows("cpk_workspaces"), self.durable_snapshot()
        saved = self.drafts.execute(command)
        self.assertEqual(saved.revision, command.expected_head_revision + 1)
        self.assertTrue((self.rows("cpk_workspaces"), self.durable_snapshot()) == before)
