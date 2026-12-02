"""#1991 public selected-consumer preparation over real Operations history.

Uses the existing recording effect ports and execution loop, not live providers.
Every receiver origin is introduced by the actual public draft command.
"""
from dataclasses import replace
import json

from control_plane_kit_core.operations import ControlPlaneServiceRole
from control_plane_kit_core.planning import ManagementBootstrapStage, ObserveManagementBootstrap, ReconcileNode, StartNode
from control_plane_kit_core.products import ProductDescriptorCodec
from control_plane_kit_core.secret_selections import SecretVersionSelection
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
from control_plane_kit_operations.cpk_server import CpkServerApplicationError
from control_plane_kit_operations.graph_authoring import SecretVersionMetadata
from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
from tests import test_managed_application_chain as chain
from tests.secret_selection_authoring_fixture import admit_selection_reference
from tests.test_managed_configuration_update_admission import APPLICATION
from tests.test_managed_configuration_update_execution import ManagedConfigurationUpdateExecutionTests
from tests.test_managed_selected_update_admission import DELIVERY


class ManagedSelectedUpdateExecutionTests(chain.ManagedApplicationFixture):
    application_artifacts = (APPLICATION,)
    application_deliveries = (DELIVERY,)
    complete_initial = chain.ManagedUpdateExecutionTests.complete_initial
    prepare_content = ManagedConfigurationUpdateExecutionTests.prepare_content
    execute_content = ManagedConfigurationUpdateExecutionTests.execute_content
    test_missing_replacement_receipt_preserves_uncertainty_and_original_retry = (
        ManagedConfigurationUpdateExecutionTests.test_missing_replacement_receipt_preserves_uncertainty_and_original_retry)

    def setUp(self):
        super().setUp()
        self.metadata_reader = self
        self.metadata_calls = []
        self.family = "version"

    def expected_derivation_profile(self):
        if self.family == "retained-access":
            return PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1
        return (PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1 if self.family == "image"
            else PlanDerivationProfile.MANAGED_UPDATE_V1)

    def authored_graph(self):
        graph, documents, registry = super().authored_graph()
        for name, node in tuple(graph.nodes.items()):
            graph = graph.update_node(replace(node, metadata={**node.metadata,
                "oci_image": documents[name].product.image.execution_reference}))
        graph = DEFAULT_GRAPH_CODEC.decode(DEFAULT_GRAPH_CODEC.encode(graph))
        # Choose the existing ordering fixture with the eventual admitted input.
        # Return it unselected; only the public metadata-backed command selects it.
        selected = graph.update_node(replace(graph.node("api"), secret_selections=(
            SecretVersionSelection(DELIVERY.reference, DELIVERY.intent, "version-1"),)))
        ordered = self.native_before_path_graph(selected)
        graph = replace(graph, public_ingresses=ordered.public_ingresses)
        return graph, documents, registry

    def read_version(self, request):
        self.assertEqual(self.tracker.active, 0)
        self.assertEqual(request.provider_registration_id, self.consumer_provider.registration_id)
        self.assertEqual(request.reference_registration_id, self.consumer_reference.registration_id)
        self.assertEqual(request.selection.reference, DELIVERY.reference)
        self.assertEqual(request.selection.intent, DELIVERY.intent)
        self.metadata_calls.append(request)
        return SecretVersionMetadata(correlation_id=request.correlation_id,
            provider_registration_id=request.provider_registration_id,
            reference_registration_id=request.reference_registration_id,
            selection=request.selection, available=True)

    async def context(self, **values):
        return await self.invoke("read.receiver-authoring-context", ControlPlaneServiceRole.READS,
            path={"workspace_id": "workspace-a"}, payload=values)

    async def draft_command(self, verb, **values):
        context = await self.context()
        return await self.invoke("command.desired-topology-draft." + verb,
            ControlPlaneServiceRole.PLANNING, path={"workspace_id": "workspace-a"}, payload={
                "session_id": self.consumer_session,
                "receiver_lifecycle": context["expectation"], **values})

    async def select_draft(self, revision, key):
        pins = (await self.context())["expectation"]
        return await self.draft_command("select", draft_id=revision["draft_id"],
            revision=revision["revision"], expected_desired_graph_id=pins["desired_graph_id"],
            expected_desired_realized_projection_id=pins["desired_realized_projection_id"],
            expected_desired_graph_revision=pins["desired_graph_revision"], idempotency_key=key)

    async def select_version(self, graph, version, key):
        pins = (await self.context())["expectation"]
        selection = SecretVersionSelection(DELIVERY.reference, DELIVERY.intent, version)
        result = await self.invoke("command.desired-graph.set", ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"}, payload={
                "session_id": self.consumer_session, "graph": DEFAULT_GRAPH_CODEC.encode(graph),
                "expected_desired_graph_id": pins["desired_graph_id"],
                "expected_desired_realized_projection_id": pins["desired_realized_projection_id"],
                "expected_desired_graph_revision": pins["desired_graph_revision"],
                "receiver_lifecycle": pins, "idempotency_key": key,
                "explicit_secret_choices": {"api": [selection.descriptor()]}})
        # Author from declared input and the admitted explicit choice, never a redacted read.
        selected = graph.update_node(replace(graph.node("api"), secret_selections=(selection,)))
        with self.unit_of_work() as uow:
            stored = uow.stores.graphs.get(result["desired_graph_id"])
        self.assertEqual(DEFAULT_GRAPH_CODEC.decode(stored.graph_descriptor).node("api").secret_selections,
            selected.node("api").secret_selections)
        return selected

    def register_prerequisites(self):
        super().register_prerequisites()
        for delivery in self.graph.node("api").runtime_authority_deliveries:
            with self.unit_of_work() as uow:
                uow.stores.runtime_authority_deliveries.register(workspace_id="workspace-a", delivery=delivery,
                    admitted_by="operator-a", admitted_at=chain.now())
                uow.commit()
        if self.family == "retained-access":
            import control_plane_kit_operations as operations
            from tests.test_postgres_coordinator_permissions import _CurrentCoordinatorPermission
            _CurrentCoordinatorPermission.configure_permissions(self, self.worker.identity, installation="retained-image")
            with self.unit_of_work() as uow:
                runtime = uow.stores.runtime_authorities.get_active_for_update(
                    "workspace-a", self.graph.runtimes["docker"].authority_ref)
            assignments = operations.ManagedRuntimeAssignmentCommandService(self.unit_of_work,
                administration_policy=self.admin_policy, capability_policy=self.capabilities,
                clock=chain.now, id_factory=self.ids["session"])
            assignments.grant(operations.GrantManagedRuntimeAccess(self.admin_context, "workspace-a", "docker",
                runtime.authority_ref, runtime.registration_id, "local-docker", 0,
                operations.IdempotencyKey("retained-image-management")))

    async def invoke(self, route, role, **arguments):
        if self.family == "retained-access" and route == "command.deployment.execute":
            from control_plane_kit_core.planning import derive_schedule, project_activity_journal
            from control_plane_kit_operations.activity_journal import activity_journal_events
            from control_plane_kit_operations.workspace_permissions import WorkspaceContextResolver
            run_id = arguments["path"]["run_id"]
            command_key = (run_id, arguments["payload"]["idempotency_key"])
            with self.unit_of_work() as uow:
                run = uow.stores.execution.get_run(run_id)
                plan = uow.stores.activity_history.get_plan(run.plan_id).plan
                history = uow.stores.execution.events_for_run(run_id)
                receipt = uow.stores.execution.command_receipt_for_idempotency(*command_key)
            schedule = derive_schedule(plan, project_activity_journal(plan, activity_journal_events(history)).state)
            if receipt is None and schedule.ready:
                operation = schedule.ready[0].operation
                qualifies = type(operation) is ReconcileNode or (type(operation) is StartNode and self.qualified_original)
                if qualifies and operation.target.node_id == "api":
                    self.qualified_commands.add(command_key)
            if command_key in self.qualified_commands:
                app = self.application(permission_policy=self.policy, runtime_registration=chain.RuntimeAdapterRegistration(
                    self.runtime, exact_version_execute_with_authority=True, invocation_profile="cpk.semantic-invocations.v1"))
                arguments["app"] = replace(app, authority_mode="dynamic", workspace_context_resolver=
                    WorkspaceContextResolver(self.unit_of_work, installation_id=self.installation))
        return await super().invoke(route, role, **arguments)

    async def author_initial_desired(self):
        self.consumer_provider, self.consumer_reference = admit_selection_reference(
            self.unit_of_work, DELIVERY.reference, DELIVERY.intent)
        session = await self.invoke("command.operation-session.start", ControlPlaneServiceRole.LIFECYCLE,
            path={"workspace_id": "workspace-a"}, payload={
                "title": "Initial selected consumer", "idempotency_key": "consumer-session"})
        self.consumer_session = session["session_id"]
        original_context = await self.context()
        first = await self.draft_command("create", graph=DEFAULT_GRAPH_CODEC.encode(self.graph),
            title="Consumer from outset", idempotency_key="consumer-draft")
        with self.unit_of_work() as uow:
            original_revision = uow.stores.graphs.get(first["graph_id"])
        await self.select_draft(first, "select-consumer-unselected")
        first_context = await self.context(pending_draft={"draft_id": first["draft_id"], "expected_head_revision": 1})
        self.graph = await self.select_version(self.graph, "version-1", "initial-consumer-version")
        second = await self.draft_command("revise", graph=DEFAULT_GRAPH_CODEC.encode(self.graph),
            draft_id=first["draft_id"], expected_head_revision=1, idempotency_key="selected-consumer-revision")
        self.assertEqual(second["revision"], 2)
        await self.select_draft(second, "select-consumer-selected")
        context = await self.context(pending_draft={"draft_id": first["draft_id"], "expected_head_revision": 2})
        self.assertEqual(context["current"], original_context["current"])
        self.assertEqual(context["pending_draft"]["graph_id"], second["graph_id"])
        for original, pending in zip(first_context["pending_draft"]["receivers"],
                context["pending_draft"]["receivers"], strict=True):
            self.assertEqual(original["origin"], pending["origin"])
            self.assertEqual(original["configuration_artifact"], pending["configuration_artifact"])
            self.assertEqual(pending["origin"]["introducing_graph_id"], first["graph_id"])
            self.assertEqual(pending["origin"]["introducing_draft_id"], first["draft_id"])
            self.assertEqual(pending["binding"]["graph_id"], second["graph_id"])
            self.assertEqual(pending["binding"]["realized_projection_id"], context["pending_draft"]["realized_projection_id"])
            self.assertEqual(pending["lifecycle"], "pending")
        with self.unit_of_work() as uow:
            first_record = uow.stores.graphs.get(first["graph_id"])
            second_record = uow.stores.graphs.get(second["graph_id"])
        self.assertEqual(first_record, original_revision)
        self.assertEqual(DEFAULT_GRAPH_CODEC.decode(second_record.graph_descriptor).node("api").secret_selections,
            self.graph.node("api").secret_selections)
        self.assertIsNone(DEFAULT_GRAPH_CODEC.decode(first_record.graph_descriptor).node("api").secret_selections[0].descriptor()["version_id"])
        before = self.durable_snapshot(), self.effects()
        with self.assertRaises(CpkServerApplicationError):
            await self.context(pending_draft={"draft_id": first["draft_id"], "expected_head_revision": 1})
        with self.assertRaises(CpkServerApplicationError):
            await self.context(expected=first_context["expectation"])
        self.assertEqual((self.durable_snapshot(), self.effects()), before)
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.effects(), ((), (), (), (), ()))
        pins = context["expectation"]
        self.workspace = {**self.workspace, "desired_graph_revision": pins["desired_graph_revision"]}
        self.initial_selected_draft = second
        self.initial_receiver_context = context
        return {"authored_graph_id": pins["desired_graph_id"],
            "realized_projection_id": pins["desired_realized_projection_id"]}

    def check_initial_prepared(self):
        with self.unit_of_work() as uow:
            workspace = uow.stores.workspaces.get("workspace-a")
            prepared = uow.stores.graphs.get(self.plan_descriptor["desired_graph_id"])
            bindings = uow.stores.graphs.receiver_bindings("workspace-a", workspace.desired_graph_id,
                workspace.desired_realized_projection_id)
            introductions = tuple(uow.stores.graphs.receiver_introduction("workspace-a", value.receiver_id)
                for value in bindings)
        self.assertEqual(workspace.desired_graph_id, prepared.graph_id)
        self.assertNotEqual(prepared.graph_id, self.initial_selected_draft["graph_id"])
        self.assertEqual(DEFAULT_GRAPH_CODEC.decode(prepared.graph_descriptor).node("api"), self.graph.node("api"))
        self.assertEqual(workspace.current_graph_id, self.workspace["current_graph_id"])
        expected = {value["binding"]["receiver_id"]: value
            for value in self.initial_receiver_context["pending_draft"]["receivers"]}
        self.assertEqual(len(bindings), len(expected))
        self.assertEqual({value.receiver_id for value in bindings}, set(expected))
        origins = {value.receiver_id: value for value in introductions}
        for binding in bindings:
            original = expected[binding.receiver_id]
            for name, value in original["binding"].items():
                if name not in ("graph_id", "realized_projection_id"):
                    self.assertEqual(getattr(binding, name), value)
            for name, value in original["origin"].items():
                self.assertEqual(getattr(origins[binding.receiver_id], name), value)
            self.assertEqual((binding.graph_id, binding.realized_projection_id),
                (workspace.desired_graph_id, workspace.desired_realized_projection_id))
        with self.unit_of_work() as uow:
            actual = uow.stores.activity_history.get_plan(self.plan_id).plan
        stages = {value.operation.stage: value for value in actual.activities
            if type(value.operation) is ObserveManagementBootstrap}
        self.assertLess(actual.activities.index(stages[ManagementBootstrapStage.CONNECTOR_CONNECTED]),
            actual.activities.index(stages[ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH]),
            "selected fixture must retain native-before-PATH ordering without changing production dependencies")
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.effects(), ((), (), (), (), ()))

    async def desired_update(self):
        if self.family == "version":
            return await self.select_version(self.graph, "version-2", "replacement-consumer-version")
        if self.family == "content":
            return await ManagedConfigurationUpdateExecutionTests.desired_update(self)
        original = self.documents["api"].product
        successor = replace(original, identity=replace(original.identity, contract_revision=2),
            image=replace(original.image, digest="sha256:" + "b" * 64))
        document = ProductDescriptorCodec().encode_document(successor)
        await self.invoke("command.product.import", ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"}, payload={"descriptor_document": json.loads(document.content),
                "imported_at": chain.now(), "idempotency_key": "consumer-image"})
        self.documents["api-image-successor"] = document
        return self.graph.update_node(replace(self.graph.node("api"), metadata={
            "product_identity": successor.identity.key, "product_descriptor_digest": document.content_digest,
            "oci_image": successor.image.execution_reference}))

    async def test_declaration_prepare_retains_selected_version_without_provider_read(self):
        from control_plane_kit_core.delegation_keys import DelegationKeyPurpose
        from tests.test_managed_declaration_update_admission import declaration_successor, selected_wrapper
        from tests.test_managed_verifier_refresh import ManagedVerifierRefreshTests
        await self.complete_initial()
        _, configured = selected_wrapper(self.graph.node("api"))
        family, = (value for value in configured.verifiers
            if value.purpose is DelegationKeyPurpose.WORKLOAD_NODE_CONTROL_SURFACE_READ)
        ManagedVerifierRefreshTests.register_public(self, family.purpose, family.public_keys[0], active=True)
        desired, document = declaration_successor(self.graph, self.documents["api"].product,
            node_id="api", change_default=True)
        await self.invoke("command.product.import", ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"}, payload={
                "descriptor_document": json.loads(document.content),
                "imported_at": chain.now(), "idempotency_key": "selected-declaration-product"})
        payload = ManagedVerifierRefreshTests.prepare_payload(self, desired, "selected-declaration-prepare")
        baseline = tuple(self.metadata_calls), self.effects(), tuple(self.runtime.calls)
        with self.unit_of_work() as uow:
            previous = uow.stores.workspaces.get("workspace-a")
        prepared = await self.invoke("command.deployment.prepare", ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"}, payload=payload)
        self.assertEqual(prepared["status"], "approval-required")
        with self.unit_of_work() as uow:
            workspace = uow.stores.workspaces.get("workspace-a")
            stored = uow.stores.graphs.get(workspace.desired_graph_id)
            plan = uow.stores.activity_history.get_plan(prepared["plan_id"])
        selected = DEFAULT_GRAPH_CODEC.decode(stored.graph_descriptor).node("api")
        self.assertEqual(selected.secret_selections, self.graph.node("api").secret_selections)
        self.assertEqual(selected.secret_deliveries, self.graph.node("api").secret_deliveries)
        self.assertEqual(workspace.current_graph_id, previous.current_graph_id)
        self.assertEqual(workspace.current_realized_projection_id, previous.current_realized_projection_id)
        self.assertEqual([value.operation.target.node_id for value in plan.plan.activities
            if type(value.operation) is ReconcileNode], ["api", "gateway"])
        snapshot = self.durable_snapshot()
        replay = await self.invoke("command.deployment.prepare", ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"}, payload=payload, app=self.application())
        self.assertEqual(replay, prepared)
        self.assertEqual(self.durable_snapshot(), snapshot)
        self.assertEqual((tuple(self.metadata_calls), self.effects(), tuple(self.runtime.calls)), baseline)

    async def test_public_version_selection_prepares_executes_and_replays_exact_update(self):
        await self.prepare_content()
        result = await self.execute_content()
        self.assertEqual((result["coordinator_status"], result["run_status"]), ("completed", "succeeded"))
        update, = self.runtime.calls[len(self.origin_calls):]
        self.assertIs(type(update.operation), ReconcileNode)
        material, = update.products
        self.assertEqual(material.secret_selections[0].version_id, "version-2")
        self.assertEqual([request.selection.version_id for request in self.metadata_calls], ["version-1", "version-2"])
        self.assertEqual(self.history(), self.origin_history)
        original, = (value for value in self.origin_calls if type(value.operation) is StartNode
            and value.operation.target.node_id == "api")
        self.assertEqual(material.product.image, original.products[0].product.image)
        self.assertEqual(material.product.runtime_contract.configuration_artifacts,
            original.products[0].product.runtime_contract.configuration_artifacts)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                self.before_update.current_graph_id)
        accepted = await self.advance_selected_update()
        self.assertEqual(accepted.secret_selections, material.secret_selections)

    async def advance_selected_update(self):
        plan = self.update_plan
        advanced = await self.invoke("command.graph.advance-current", ControlPlaneServiceRole.LIFECYCLE,
            path={"workspace_id": "workspace-a", "run_id": self.update_run}, principal=self.worker,
            payload={"plan_id": self.record.plan_id,
                "expected_current_graph_id": self.before_update.current_graph_id,
                "expected_current_realized_projection_id": self.before_update.current_realized_projection_id,
                "desired_graph_id": plan["desired_graph_id"],
                "desired_realized_projection_id": plan["desired_realized_projection_id"],
                "expected_desired_graph_revision": plan["desired_graph_revision"],
                "claim_generation": self.update_generation, "idempotency_key": "advance-selected-version"})
        self.assertEqual(advanced["to_graph_id"], plan["desired_graph_id"])
        with self.unit_of_work() as uow:
            workspace = uow.stores.workspaces.get("workspace-a")
            accepted = uow.stores.graphs.get(workspace.current_graph_id)
        self.assertEqual(workspace.current_graph_id, plan["desired_graph_id"])
        return DEFAULT_GRAPH_CODEC.decode(accepted.graph_descriptor).node("api")

    async def test_existing_content_carries_exact_selected_version(self):
        self.family = "content"
        await self.prepare_content()
        result = await self.execute_content()
        self.assertEqual(result["coordinator_status"], "completed")
        update, = self.runtime.calls[len(self.origin_calls):]
        self.assertEqual(update.products[0].secret_selections[0].version_id, "version-1")
        application, = (value for value in update.products[0].product.runtime_contract.configuration_artifacts
            if value.artifact_id == "application")
        self.assertEqual(application.content, '{"mode":"green"}')
        self.assertNotEqual(application.content_digest, APPLICATION.content_digest)
        self.assertEqual(len(self.metadata_calls), 1)

    async def test_immutable_image_carries_exact_selected_version(self):
        self.family = "image"
        await self.prepare_content()
        result = await self.execute_content()
        self.assertEqual(result["coordinator_status"], "completed")
        update, = self.runtime.calls[len(self.origin_calls):]
        self.assertEqual(update.products[0].secret_selections[0].version_id, "version-1")
        self.assertEqual(update.products[0].product.image.digest, "sha256:" + "b" * 64)
        self.assertEqual(update.products[0].product.runtime_contract.configuration_artifacts,
            self.documents["api"].product.runtime_contract.configuration_artifacts)
        self.assertEqual(len(self.metadata_calls), 1)


    def configure_retained_access(self, *, qualified_original):
        from control_plane_kit_core.runtime_authority import (
            RuntimeAuthorityAccessDelivery, RuntimeAuthorityAccessDeliveryKind,
        )
        from tests.test_postgres_accepted_installation_sources import _TwoIngressRuntime
        self.runtime = _TwoIngressRuntime(self)
        self.qualified_original = qualified_original
        self.qualified_commands = set()
        self.family = "retained-access"
        delivery = RuntimeAuthorityAccessDelivery(self.graph.runtimes["docker"].authority_ref,
            RuntimeAuthorityAccessDeliveryKind.LOCAL_DOCKER_SOCKET_MOUNT)
        node = replace(self.graph.node("api"), runtime_authority_deliveries=(delivery,))
        self.graph = self.graph.update_node(node)
        selected = self.graph.update_node(replace(node, secret_selections=(
            SecretVersionSelection(DELIVERY.reference, DELIVERY.intent, "version-1"),)))
        self.graph = replace(self.graph, public_ingresses=self.native_before_path_graph(selected).public_ingresses)

    async def test_retained_access_replacement_is_bound_to_original_installed_receipts(self):
        from control_plane_kit_core.runtime_effect_observation import (
            runtime_effect_intent_for_request, runtime_effect_intent_fingerprint,
        )
        self.configure_retained_access(qualified_original=True)
        await self.prepare_content()
        original, = (request for request in self.origin_calls if type(request.operation) is StartNode
            and request.operation.target.node_id == "api")
        original_incarnation = self.runtime.containers["api"]
        result = await self.execute_content()
        self.assertEqual(result["coordinator_status"], "completed")
        update, = self.runtime.calls[len(self.origin_calls):]
        predecessor = update.retained_image_predecessor
        self.assertEqual(predecessor.prior_request_fingerprint,
            runtime_effect_intent_fingerprint(runtime_effect_intent_for_request(original)))
        self.assertEqual(predecessor.current_realization_fingerprint, original_incarnation)
        self.assertEqual(update.authority_deliveries, original.authority_deliveries)
        self.assertEqual(update.products[0].secret_selections, original.products[0].secret_selections)
        self.assertEqual(update.source.base_graph_id, self.before_update.current_graph_id)
        self.assertTrue(self.forged_managed_fold_refused)
        accepted = await self.advance_selected_update()
        self.assertEqual(accepted.metadata["product_descriptor_digest"], update.products[0].reference.descriptor_sha256.value)
        self.assertEqual(accepted.secret_selections, original.products[0].secret_selections)
        with self.unit_of_work() as uow:
            configuration = uow.stores.configuration_acceptance.read_current_configuration("workspace-a", node_id="api")
        self.assertTrue(configuration.bindings)
        self.assertEqual({binding.source.identity.activity_id for binding in configuration.bindings},
            {update.activity_id.value})

    async def interrupt_retained_replacement(self, *, lease_seconds=1800):
        from control_plane_kit_core.operations import EffectAttemptIdentity
        from control_plane_kit_core.runtime_effect_observation import (
            runtime_effect_intent_for_request, runtime_effect_intent_fingerprint,
        )
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict, ExecutionInvocationKind

        self.configure_retained_access(qualified_original=True)
        await self.prepare_content(lease_seconds=lease_seconds)
        incarnation = self.runtime.containers["api"]
        interrupted = []

        def interrupt_before_permit(request):
            self.assertIs(type(request.operation), ReconcileNode)
            predecessor = request.retained_image_predecessor
            self.assertEqual(predecessor.current_realization_fingerprint, incarnation)
            identity = EffectAttemptIdentity(request.source.run_id, request.activity_id.value, 1)
            with self.unit_of_work() as uow:
                marker = uow.stores.execution.original_final_invocation(
                    identity, original_event_id=request.effect_id,
                    request_fingerprint=runtime_effect_intent_fingerprint(runtime_effect_intent_for_request(request)),
                    kind=ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH)
                invocations = uow.stores.execution.command_invocations(marker.command).items
            self.assertEqual(marker.disposition.value, "planned")
            self.assertIsNone(marker.outcome)
            returned = [entry for entry in invocations if entry.kind is ExecutionInvocationKind.SECRET_RESOLUTION]
            self.assertTrue(returned)
            self.assertTrue(all(entry.outcome.value == "returned" for entry in returned))
            interrupted.append(marker)
            raise ExecutionInvocationConflict()

        self.runtime.before_dispatch = interrupt_before_permit
        with self.assertRaises(ExecutionInvocationConflict):
            await self.execute_content()
        marker, = interrupted
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.command_invocation(marker.command, marker.invocation_id), marker)
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                             self.before_update.current_graph_id)
        claims = self.connection.execute(
            "SELECT artifact_id FROM cpk_configuration_claims WHERE run_id=%s AND activity_id=%s "
            "AND attempt=%s AND protective ORDER BY artifact_id",
            (marker.command.run_id, marker.activity_id, marker.attempt)).fetchall()
        self.assertTrue(claims)
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
        self.assertEqual(self.runtime.containers["api"], incarnation)

        return marker

    async def test_interrupted_retained_replacement_keeps_its_original_planned_dispatch(self):
        await self.interrupt_retained_replacement()

    async def test_expired_pending_replacement_offers_an_inspectable_handoff_for_worker_b(self):
        import asyncio
        from control_plane_kit_core.policies import PolicyScope
        from time import monotonic
        from control_plane_kit_core.identity import AuthenticatedPrincipal
        from control_plane_kit_operations import GrantWorkspacePermissions, IdempotencyKey
        from tests.test_cpk_server_adapters import operator_principal

        marker = await self.interrupt_retained_replacement(lease_seconds=180)
        successor = replace(self.worker.identity, subject_id="worker-b")
        self.admin_policy = replace(self.admin_policy, known_identities=(*self.admin_policy.known_identities, successor))
        from control_plane_kit_operations import WorkspacePermissionCommandService, WorkspaceContextResolver
        from uuid import uuid4
        permissions = WorkspacePermissionCommandService(self.unit_of_work, administration_policy=self.admin_policy,
            clock=chain.now, id_factory=lambda: uuid4().hex)
        permissions.grant(GrantWorkspacePermissions(self.admin_context, marker.workspace_id, successor,
            (PolicyScope.EXECUTION_OPERATE,), 0, IdempotencyKey("grant-worker-b")))
        resolved = WorkspaceContextResolver(self.unit_of_work, installation_id=self.installation).resolve(
            AuthenticatedPrincipal(successor), marker.workspace_id)
        self.assertIn(PolicyScope.EXECUTION_OPERATE, resolved.granted_scopes)
        with self.unit_of_work() as uow:
            run = uow.stores.execution.get_run(marker.command.run_id)
        deadline = monotonic() + 185
        while True:
            with self.unit_of_work() as uow:
                observed = uow.stores.execution.observe_request_lease_for_update(run.admission.request_id)
            if observed.expired:
                break
            self.assertLess(monotonic(), deadline)
            await asyncio.sleep(0.5)
        self.assertEqual(observed.request.claim.fence.worker_id, self.worker.identity.subject_id)
        before = self.durable_snapshot(), tuple(self.runtime.calls)
        try:
            proposal = await self.invoke("read.prepared-replacement-handoff",
                ControlPlaneServiceRole.READS, path={"workspace_id": marker.workspace_id},
                payload={"run_id": marker.command.run_id, "activity_id": marker.activity_id,
                    "attempt": marker.attempt, "dispatch_id": marker.invocation_id, "next_worker_id": successor.subject_id},
                principal=operator_principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)))
        except CpkServerApplicationError as error:
            self.fail(f"eligible pending replacement has no handoff proposal: {error.status} {error.message}")
        self.assertEqual(proposal["status"], "approval-required")
        self.assertEqual(proposal["original_dispatch_id"], marker.invocation_id)
        self.assertEqual(proposal["next_worker_id"], successor.subject_id)
        self.assertEqual((self.durable_snapshot(), tuple(self.runtime.calls)), before)

    async def test_retained_access_replacement_requires_original_runtime_registration_proof(self):
        from control_plane_kit_operations.coordinator import ExecutionCommandPreparationFailure
        self.configure_retained_access(qualified_original=False)
        await self.prepare_content()
        original = self.runtime.containers["api"]
        with self.assertRaisesRegex(ExecutionCommandPreparationFailure, "material-unavailable"):
            await self.execute_content()
        self.assertEqual(self.runtime.containers["api"], original)
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                self.before_update.current_graph_id)

    async def check_registration_change_before_final_dispatch(self, change):
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict
        self.configure_retained_access(qualified_original=True)
        await self.prepare_content()
        original = self.runtime.containers["api"]
        changed = []

        def change_registration(request):
            self.assertIs(type(request.operation), ReconcileNode)
            with self.unit_of_work() as uow:
                change(uow.stores, request)
                uow.commit()
            changed.append(request.activity_id.value)

        self.runtime.before_dispatch = change_registration
        with self.assertRaises(ExecutionInvocationConflict):
            await self.execute_content()
        self.assertEqual(changed, [next(activity.activity_id.value for activity in self.record.plan.activities
            if type(activity.operation) is ReconcileNode)])
        self.assertEqual(self.runtime.containers["api"], original)
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                self.before_update.current_graph_id)

    async def test_retained_access_replacement_rechecks_delivery_before_final_dispatch(self):
        def revoke_delivery(stores, request):
            delivery, = request.authority_deliveries
            stores.runtime_authority_deliveries.revoke(request.source.workspace_id, delivery.authority_ref)

        await self.check_registration_change_before_final_dispatch(revoke_delivery)

    async def test_retained_private_pull_scope_rechecked_before_final_dispatch(self):
        from control_plane_kit_core.runtime_effects import ImagePullAuthority

        def register_pull(stores, request):
            material, = request.products
            self.assertIsNone(material.pull_authority)
            stores.image_pull_authorities.register(workspace_id=request.source.workspace_id,
                authority=ImagePullAuthority(material.product.image.registry, None, "secret://local/workspace-a/pull"),
                admitted_by="operator-a", admitted_at=chain.now())

        await self.check_registration_change_before_final_dispatch(register_pull)

    async def test_retained_private_pull_scope_at_plan_admission_and_fresh_effect(self):
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_core.runtime_effects import ImagePullAuthority
        from control_plane_kit_operations.admission import ExecutionAdmissionDenied
        from control_plane_kit_operations.workflows import InvalidOperationCommand
        from tests.test_cpk_server_adapters import operator_principal

        self.configure_retained_access(qualified_original=True)
        prepared = await self.prepare_content(prepare_only=True)
        workspace = {"workspace_id": "workspace-a"}
        session = await self.invoke("command.operation-session.start", ControlPlaneServiceRole.LIFECYCLE,
            path=workspace, payload={"title": "Recheck retained image", "idempotency_key": "private-pull-plan"})
        plan_input = dict(session_id=session["session_id"], expected_current_graph_id=self.record.base_graph_id,
            expected_desired_graph_id=self.record.desired_graph_id, expected_desired_graph_revision=self.record.desired_graph_revision)

        def register_pull(repository, reference):
            with self.unit_of_work() as uow:
                registered = uow.stores.image_pull_authorities.register(workspace_id="workspace-a",
                    authority=ImagePullAuthority("ghcr.io", repository, "secret://local/workspace-a/" + reference),
                    admitted_by="operator-a", admitted_at=chain.now())
                uow.commit()
            return registered

        register_pull("test/another-product", "unrelated")
        control = await self.invoke("command.deployment.plan", ControlPlaneServiceRole.PLANNING,
            path=workspace, payload=dict(plan_input, idempotency_key="unrelated-pull"))
        self.assertNotEqual(control["plan_id"], self.record.plan_id)
        matching = register_pull("test/chain-api", "matching")
        plans_before = self.rows("cpk_activity_plans")
        refused = "retained image replacement requires no image pull authority"
        with self.assertRaisesRegex(InvalidOperationCommand, refused):
            await self.invoke("command.deployment.plan", ControlPlaneServiceRole.PLANNING,
                path=workspace, payload=dict(plan_input, idempotency_key="matching-pull"))
        self.assertEqual(self.rows("cpk_activity_plans"), plans_before)
        await self.invoke("command.approval.decide", ControlPlaneServiceRole.APPROVAL,
            path=dict(workspace, approval_id=prepared["approval_request_id"]),
            payload={"session_id": self.record.session_id, "decision": "approved", "idempotency_key": "approve-retained"},
            principal=operator_principal(subject_id="manager-a", scopes=(PolicyScope.PLAN_APPROVE,)))
        admit = dict(session_id=self.record.session_id, approval_request_id=prepared["approval_request_id"], readiness=[])
        requests_before = self.rows("cpk_execution_requests")
        with self.assertRaisesRegex(ExecutionAdmissionDenied, refused):
            await self.invoke("command.deployment.admit", ControlPlaneServiceRole.ADMISSION,
                path=dict(workspace, plan_id=self.record.plan_id), payload=dict(admit, idempotency_key="matching-pull-admit"))
        self.assertEqual(self.rows("cpk_execution_requests"), requests_before)
        with self.unit_of_work() as uow:
            uow.stores.image_pull_authorities.revoke("workspace-a", matching.authority_id)
            uow.commit()
        admitted = await self.invoke("command.deployment.admit", ControlPlaneServiceRole.ADMISSION,
            path=dict(workspace, plan_id=self.record.plan_id), payload=dict(admit, idempotency_key="revoked-pull-admit"))
        claim = await self.invoke("command.run.claim", ControlPlaneServiceRole.LIFECYCLE,
            path=dict(workspace, run_id=admitted["execution_request_id"]), principal=self.worker,
            payload={"lease_duration_seconds": 1800, "idempotency_key": "claim-retained"})
        self.update_run, self.update_generation = claim["run_id"], claim["claim_generation"]
        await self.invoke("command.run.start", ControlPlaneServiceRole.EXECUTION,
            path=dict(workspace, run_id=self.update_run), principal=self.worker,
            payload={"claim_generation": self.update_generation, "idempotency_key": "start-retained"})
        self.health.responses.append(chain.NativeConnectionOutcome.CONNECTED)
        register_pull("test", "parent-repository")
        with self.assertRaisesRegex(InvalidOperationCommand, refused):
            await self.execute_content()
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                self.before_update.current_graph_id)
