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
from tests.lifecycle_lock_fixture import LifecycleLockFixture
from tests.secret_selection_authoring_fixture import admit_selection_reference
from tests.test_managed_configuration_update_admission import APPLICATION
from tests.test_managed_configuration_update_execution import ManagedConfigurationUpdateExecutionTests
from tests.test_managed_selected_update_admission import DELIVERY


class ManagedSelectedUpdateExecutionTests(LifecycleLockFixture, chain.ManagedApplicationFixture):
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
        if self.family == "retained-configuration":
            return PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1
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
        if self.family in {"retained-access", "retained-configuration"}:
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
        if self.family in {"retained-access", "retained-configuration"} and route == "command.deployment.execute":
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
        node = self.graph.node("api")
        successor = replace(original, identity=replace(original.identity, contract_revision=2))
        if self.family == "retained-configuration":
            from control_plane_kit_core.configuration import ConfigurationArtifactRequirement
            from control_plane_kit_core.environment import PublicStaticEnvironmentBinding
            contract = original.runtime_contract
            artifact = replace(APPLICATION, artifact_id="feature", target_path="/etc/application/feature.json")
            binding = PublicStaticEnvironmentBinding("FEATURE_FILE", artifact.target_path)
            requirement = ConfigurationArtifactRequirement(artifact.artifact_id, artifact.target_path,
                artifact.media_type, artifact.file_mode)
            successor = replace(successor, runtime_contract=replace(contract,
                public_environment=(*contract.public_environment, binding),
                configuration_requirements=(*contract.configuration_requirements, requirement)))
            node = replace(node, public_environment=(*node.public_environment, binding),
                configuration_artifacts=(*node.configuration_artifacts, artifact))
        else:
            successor = replace(successor, image=replace(original.image, digest="sha256:" + "b" * 64))
        document = ProductDescriptorCodec().encode_document(successor)
        await self.invoke("command.product.import", ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"}, payload={"descriptor_document": json.loads(document.content),
                "imported_at": chain.now(), "idempotency_key": "consumer-image"})
        self.documents["api-image-successor"] = document
        updated = self.graph.update_node(replace(node, metadata={
            "product_identity": successor.identity.key, "product_descriptor_digest": document.content_digest,
            "oci_image": successor.image.execution_reference}))
        if self.family == "retained-configuration":
            return await self.select_version(updated, "version-2", "replacement-consumer-version")
        return updated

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

    async def test_same_image_configuration_replacement_advances_with_one_new_allocation(self):
        from control_plane_kit_core.secrets import SecretFileDelivery
        self.application_deliveries = (SecretFileDelivery("/run/secrets/application/policy",
            DELIVERY.reference, DELIVERY.intent),)
        self.graph, self.documents, self.registry = self.authored_graph()
        self.configure_retained_access(qualified_original=True)
        self.family = "retained-configuration"
        await self.prepare_content()
        original, = (request for request in self.origin_calls if type(request.operation) is StartNode
            and request.operation.target.node_id == "api")
        before = self.runtime.containers.copy()
        missing_old_call_refused = []
        def check_old_call(bound):
            from control_plane_kit_operations.execution_invocation_service import ExecutionInvocationConflict
            # This rollback-only transaction exercises the same final admission
            # proof with the desired version intact and its prior lookup missing.
            with self.unit_of_work() as uow:
                old, = [selection for selection in bound.profile.required_uses if selection.version_id == "version-1"]
                from control_plane_kit_core.runtime_effect_observation import runtime_effect_request_for_intent
                from control_plane_kit_operations.runtime_secret_uses import secret_authorization_command
                request = uow.stores.execution.get_request(bound.start.request_id)
                context = bound.context.original
                effect = runtime_effect_request_for_intent(bound.start.intent, effect_id=bound.marker.original_event_id)
                command = secret_authorization_command(effect, old, actor_subject=context.actor_id,
                    requested_at=bound.started.attempt.original_start_event.occurred_at, actor_scopes=context.granted_scopes,
                    session_id=request.identity.session_id)
                grant = uow.stores.secret_use_authorizations.for_correlation(bound.marker.workspace_id, command.correlation_id)
                self.assertIsNotNone(grant)
                def verify():
                    bound.service._require_configuration_resolutions(uow, bound, context, request, context.granted_scopes)
                with uow.stores.connection.transaction(force_rollback=True):
                    self.assertEqual(uow.stores.connection.execute(
                        "DELETE FROM cpk_execution_command_invocations WHERE authorization_id=%s",
                        (grant.authorization_id,)).rowcount, 1)
                    with self.assertRaises(ExecutionInvocationConflict):
                        verify()
                from control_plane_kit_operations.secret_providers import SecretProviderRegistrationError
                with uow.stores.connection.transaction(force_rollback=True):
                    uow.stores.secret_references.revoke(bound.marker.workspace_id, grant.reference_registration_id,
                        revoked_by="operator-a", revoked_at=chain.now())
                    with self.assertRaises(SecretProviderRegistrationError):
                        verify()
                verify()
                missing_old_call_refused.append(True)
        self.runtime.capture_original_port = check_old_call
        result = await self.execute_content()
        self.assertEqual(missing_old_call_refused, [True])
        self.assertEqual(result["coordinator_status"], "completed")
        update, = self.runtime.calls[len(self.origin_calls):]
        predecessor = update.configuration_predecessor
        self.assertEqual(predecessor.previous, original.products[0])
        self.assertEqual(predecessor.previous_instances, original.configuration_instances)
        self.assertEqual(predecessor.current_realization_fingerprint, before["api"])
        self.assertEqual(update.products[0].product.image, original.products[0].product.image)
        self.assertEqual(update.authority_deliveries, original.authority_deliveries)
        grants = {grant.selection.version_id: grant for grant in update.secret_resolution_grants}
        self.assertEqual(set(grants), {"version-1", "version-2"})
        self.assertNotEqual(grants["version-1"].authorization_id, grants["version-2"].authorization_id)
        self.assertNotEqual(self.runtime.containers["api"], before["api"])
        self.assertEqual({k:v for k,v in self.runtime.containers.items() if k != "api"},
                         {k:v for k,v in before.items() if k != "api"})
        old_slots = set(predecessor.previous_instances.instances)
        new_slots = set(update.configuration_instances.instances)
        added, = new_slots - old_slots
        self.assertTrue(old_slots < new_slots)
        self.assertEqual(added.artifact_id, "feature")
        await self.advance_selected_update()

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

    async def interrupt_retained_replacement(self, *, lease_seconds=1800, after_admission=False, capture_port=None,
            configuration=False):
        from control_plane_kit_core.operations import EffectAttemptIdentity
        from control_plane_kit_core.runtime_effect_observation import (
            runtime_effect_intent_for_request, runtime_effect_intent_fingerprint,
        )
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict, ExecutionInvocationKind

        if configuration:
            from control_plane_kit_core.secrets import SecretFileDelivery
            self.application_deliveries = (SecretFileDelivery("/run/secrets/application/policy",
                DELIVERY.reference, DELIVERY.intent),)
            self.graph, self.documents, self.registry = self.authored_graph()
        self.configure_retained_access(qualified_original=True)
        if configuration:
            self.family = "retained-configuration"
        await self.prepare_content(lease_seconds=lease_seconds)
        incarnation = self.runtime.containers["api"]
        interrupted = []

        def interrupt_at_permit(request):
            self.assertIs(type(request.operation), ReconcileNode)
            predecessor = request.configuration_predecessor if configuration else request.retained_image_predecessor
            self.assertEqual(predecessor.current_realization_fingerprint, incarnation)
            identity = EffectAttemptIdentity(request.source.run_id, request.activity_id.value, 1)
            with self.unit_of_work() as uow:
                marker = uow.stores.execution.original_final_invocation(
                    identity, original_event_id=request.effect_id,
                    request_fingerprint=runtime_effect_intent_fingerprint(runtime_effect_intent_for_request(request)),
                    kind=ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH)
                invocations = uow.stores.execution.command_invocations(marker.command).items
            if after_admission:
                self.assertEqual((marker.disposition.value, marker.outcome.value), ("admitted", "pending"))
            else:
                self.assertEqual(marker.disposition.value, "planned")
                self.assertIsNone(marker.outcome)
            returned = [entry for entry in invocations if entry.kind is ExecutionInvocationKind.SECRET_RESOLUTION]
            self.assertTrue(returned)
            self.assertTrue(all(entry.outcome.value == "returned" for entry in returned))
            interrupted.append(marker)
            raise ExecutionInvocationConflict()

        self.runtime.capture_original_port = capture_port
        if after_admission:
            self.runtime.after_dispatch_admission = interrupt_at_permit
        else:
            self.runtime.before_dispatch = interrupt_at_permit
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
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_operations.postgres import PostgresUnitOfWork
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadService
        from tests.draft_catalogue_fixture import principal

        marker = await self.interrupt_retained_replacement()
        reader = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context(marker.workspace_id)
        detail = RunGraphReadService(lambda: PostgresUnitOfWork(self.tracker._connect)).read(
            marker.workspace_id, marker.command.run_id, context=reader, activity_id=marker.activity_id,
        ).descriptor()
        calls = detail["invocations"]
        dispatch, = (call for call in calls if call["kind"] == "prepared-runtime-dispatch")
        self.assertEqual((dispatch["invocation_id"], dispatch["disposition"], dispatch["outcome"]),
                         (marker.invocation_id, "planned", None))
        with self.unit_of_work() as uow:
            original = uow.stores.execution.command_invocations(marker.command).items
        reads = [call for call in calls if call["kind"] == "secret-resolution"]
        self.assertEqual({call["invocation_id"] for call in reads},
                         {record.invocation_id for record in original if record.kind.value == "secret-resolution"})
        self.assertTrue(reads)
        self.assertTrue(all(call["outcome"] == "returned" for call in reads))
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)

    async def assert_handoff_refusal(self, marker, reason, *, competing_record=None):
        from control_plane_kit_core.policies import PolicyScope
        from tests.test_cpk_server_adapters import operator_principal

        before = self.durable_snapshot(), self.effects(), self.rows("cpk_operation_actions")
        with self.assertRaises(CpkServerApplicationError) as refused:
            await self.invoke("read.prepared-replacement-handoff", ControlPlaneServiceRole.READS,
                path={"workspace_id": marker.workspace_id}, payload={"run_id": marker.command.run_id,
                    "activity_id": marker.activity_id, "attempt": marker.attempt,
                    "dispatch_id": marker.invocation_id, "next_worker_id": "worker-b"},
                principal=operator_principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)))
        self.assertEqual(refused.exception.status, 409)
        self.assertIn(reason, refused.exception.message)
        self.assertEqual(refused.exception.descriptor()["error"].get("competing_record"), competing_record)
        self.assertEqual((self.durable_snapshot(), self.effects(), self.rows("cpk_operation_actions")), before)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.command_invocation(marker.command, marker.invocation_id), marker)

    async def admit_competing_plan(self, marker, *, label="second", check_refusals=True):
        from control_plane_kit_core.policies import PolicyScope
        from tests.test_cpk_server_adapters import operator_principal

        workspace = {"workspace_id": marker.workspace_id}
        session = await self.invoke("command.operation-session.start", ControlPlaneServiceRole.LIFECYCLE,
            path=workspace, payload={"title": "Second approval on the same target", "idempotency_key": f"{label}-session"})
        plan = await self.invoke("command.deployment.plan", ControlPlaneServiceRole.PLANNING,
            path=workspace, payload={"session_id": session["session_id"], "idempotency_key": f"{label}-plan",
                "expected_current_graph_id": self.record.base_graph_id,
                "expected_desired_graph_id": self.record.desired_graph_id,
                "expected_current_realized_projection_id": self.record.base_realized_projection_id,
                "expected_desired_realized_projection_id": self.record.desired_realized_projection_id,
                "expected_desired_graph_revision": self.record.desired_graph_revision})
        self.assertNotEqual(plan["plan_id"], self.record.plan_id)
        self.assertNotEqual(session["session_id"], self.record.session_id)
        with self.unit_of_work() as uow:
            second = uow.stores.activity_history.get_plan(plan["plan_id"])
            for field in ("base_graph_id", "desired_graph_id", "base_realized_projection_id",
                          "desired_realized_projection_id", "desired_graph_revision"):
                self.assertEqual(getattr(second, field), getattr(self.record, field))
        path = {**workspace, "plan_id": plan["plan_id"]}
        approval = await self.invoke("command.approval.request", ControlPlaneServiceRole.APPROVAL,
            path=path, payload={"session_id": session["session_id"], "idempotency_key": f"{label}-request"})
        requests = self.rows("cpk_execution_requests")
        await self.invoke("command.approval.decide", ControlPlaneServiceRole.APPROVAL,
            path={**workspace, "approval_id": approval["request_id"]}, payload={"session_id": session["session_id"],
                "decision": "approved", "idempotency_key": f"{label}-approval"},
            principal=operator_principal(subject_id="manager-a", scopes=(PolicyScope.PLAN_APPROVE,)))
        self.assertEqual(self.rows("cpk_execution_requests"), requests)
        if check_refusals:
            await self.assert_handoff_refusal(marker, "competing",
                competing_record={"kind": "approval", "id": approval["request_id"]})
        admission = await self.invoke("command.deployment.admit", ControlPlaneServiceRole.ADMISSION,
            path=path, payload={"session_id": session["session_id"], "approval_request_id": approval["request_id"],
                                "readiness": [], "idempotency_key": f"{label}-admit"})
        if check_refusals:
            await self.assert_handoff_refusal(marker, "competing",
                competing_record={"kind": "request", "id": admission["execution_request_id"]})

        return session, plan, approval, admission

    async def test_linked_handoff_refuses_a_separately_approved_plan_on_identical_pins(self):
        marker = await self.interrupt_retained_replacement()
        await self.admit_competing_plan(marker)

    async def test_retiring_exact_competitor_fences_execution_and_preserves_both_histories(self):
        import asyncio
        from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalKind
        from control_plane_kit_core.policies import PolicyScope
        import control_plane_kit_operations as operations
        from uuid import uuid4

        from control_plane_kit_operations.admission import ExecutionAdmissionConflict
        from control_plane_kit_operations.coordinator import ExecutionCoordinatorError
        from control_plane_kit_operations.lifecycle import RunLifecycleConflict, RunLifecycleDenied
        from control_plane_kit_operations.competing_execution_retirement import CompetingExecutionRetirementService, load_retirement
        marker = await self.interrupt_retained_replacement(lease_seconds=180)
        workspace = {"workspace_id": marker.workspace_id}
        session, plan, approval, admission = await self.admit_competing_plan(marker)
        claimed = await self.invoke("command.run.claim", ControlPlaneServiceRole.LIFECYCLE,
            path=dict(workspace, run_id=admission["execution_request_id"]), principal=self.worker,
            payload={"lease_duration_seconds": 120, "idempotency_key": "claim-later"})
        later_run = dict(workspace, run_id=claimed["run_id"])
        await self.invoke("command.run.start", ControlPlaneServiceRole.EXECUTION, path=later_run,
            principal=self.worker, payload={"claim_generation": claimed["claim_generation"], "idempotency_key": "start-later"})
        from control_plane_kit_core.planning.management_observations import ObserveManagementBootstrap, ObserveNodeHealth
        from tests.test_postgres_coordinator_permissions import _ControlledInvocationHealth
        self.health.responses.append(chain.NativeConnectionOutcome.CONNECTED)
        health = _ControlledInvocationHealth(self, self.health)
        app = self.application(permission_policy=self.policy, health_registration=
            operations.ManagedHealthAdapterRegistration(health, "cpk.semantic-invocations.v1"))
        observation_app = replace(app, authority_mode="dynamic", workspace_context_resolver=
            operations.WorkspaceContextResolver(self.unit_of_work, installation_id=self.installation))
        completed = []
        for number, activity in enumerate(self.record.plan.activities):
            if type(activity.operation) not in (ObserveManagementBootstrap, ObserveNodeHealth):
                break
            result = await self.invoke("command.deployment.execute", ControlPlaneServiceRole.EXECUTION,
                path=later_run, principal=self.worker, app=observation_app,
                payload={"claim_generation": claimed["claim_generation"],
                         "max_effects": 1, "idempotency_key": f"observe-later-{number}"})
            self.assertEqual(result["coordinator_status"], "progressed")
            completed.append(activity.activity_id.value)
        self.assertTrue(completed)
        self.assertEqual(len(health.final_calls), 2)
        self.assertEqual(len(health.preparation_calls), 4)

        def binding(stores, run_id):
            run = stores.execution.get_run(run_id)
            request = stores.execution.get_request(run.admission.request_id)
            return dict(run_id=run_id, request_id=request.identity.request_id,
                        approval_request_id=request.approval_request_id, plan_id=run.plan_id)
        with self.unit_of_work() as uow:
            original = binding(uow.stores, marker.command.run_id)
            later = binding(uow.stores, claimed["run_id"])
        owner = CompetingExecutionRetirementService(self.unit_of_work)
        actor = replace(self.worker.identity, subject_id="retirement-supervisor", kind=PrincipalKind.OPERATOR)
        successor = replace(self.worker.identity, subject_id="worker-b")
        policy = replace(self.admin_policy, known_identities=(*self.admin_policy.known_identities, actor, successor))
        permissions = operations.WorkspacePermissionCommandService(self.unit_of_work,
            administration_policy=policy, clock=chain.now, id_factory=lambda: uuid4().hex)
        permissions.grant(operations.GrantWorkspacePermissions(self.admin_context, marker.workspace_id,
            actor, (PolicyScope.PLAN_APPROVE,), 0, operations.IdempotencyKey("grant-supervisor")))
        permissions.grant(operations.GrantWorkspacePermissions(self.admin_context, marker.workspace_id,
            successor, (PolicyScope.EXECUTION_OPERATE,), 0, operations.IdempotencyKey("grant-successor")))
        context = operations.WorkspaceContextResolver(self.unit_of_work, installation_id=self.installation).resolve(
            AuthenticatedPrincipal(actor), marker.workspace_id)
        inputs = dict(original=original, later=later, idempotency_key="retire-second")
        with self.assertRaisesRegex(ValueError, "active"):
            owner.retire(context, **inputs)
        for _ in range(760):
            with self.unit_of_work() as uow:
                if all(uow.stores.execution.observe_request_lease_for_update(item["request_id"]).expired
                       for item in (original, later)):
                    break
            await asyncio.sleep(0.25)
        with self.assertRaises(ValueError):
            owner.retire(context, **dict(inputs, later=dict(later, plan_id=original["plan_id"])))
        history = self.rows("cpk_activity_events"), self.rows("cpk_approval_decisions")
        # An uncertain observation must block the complete retirement transaction.
        from contextlib import contextmanager
        @contextmanager
        def with_uncertain_attempt():
            with self.unit_of_work() as uow:
                changed = uow.stores.connection.execute(
                    "UPDATE cpk_effect_attempts SET status='uncertain' "
                    "WHERE run_id=%s AND status='succeeded'",
                    (later["run_id"],)).rowcount
                self.assertGreater(changed, 0)
                yield uow
        with self.assertRaisesRegex(ValueError, "unresolved"):
            CompetingExecutionRetirementService(with_uncertain_attempt).retire(context, **inputs)
        from control_plane_kit_operations.postgres import PostgresUnitOfWork
        from tests.test_postgres_effect_attempt_fold_rollback import _CommitFailureConnection
        def failed_commit():
            return PostgresUnitOfWork(lambda: _CommitFailureConnection(
                self.tracker._connect(), RuntimeError("retirement commit fault")))
        with self.assertRaisesRegex(RuntimeError, "retirement commit fault"):
            CompetingExecutionRetirementService(failed_commit).retire(context, **inputs)
        with self.unit_of_work() as uow:
            self.assertIsNone(load_retirement(uow.stores, later["approval_request_id"]))
            self.assertIsNotNone(uow.stores.execution.get_request(later["request_id"]).claim)
        receipt = owner.retire(context, **inputs)
        self.assertEqual(owner.retire(context, **inputs), receipt)
        self.assertEqual(receipt["original"], original)
        self.assertEqual(receipt["later"], later)
        self.assertEqual(history, (self.rows("cpk_activity_events"), self.rows("cpk_approval_decisions")))
        with self.unit_of_work() as uow:
            self.assertIsNone(uow.stores.execution.get_request(later["request_id"]).claim)
            self.assertEqual(uow.stores.execution.get_request(later["request_id"]).status.value, "abandoned")
            self.assertEqual(uow.stores.execution.command_invocation(marker.command, marker.invocation_id), marker)
        preview = await self.invoke("read.prepared-replacement-handoff", ControlPlaneServiceRole.READS,
            path=workspace, payload={"run_id": original["run_id"], "activity_id": marker.activity_id,
            "dispatch_id": marker.invocation_id, "attempt": marker.attempt, "next_worker_id": successor.subject_id})
        self.assertEqual((preview["status"], preview["run_id"]), ("approval-required", original["run_id"]))
        with self.assertRaises(ExecutionAdmissionConflict) as refused:
            await self.invoke("command.deployment.admit", ControlPlaneServiceRole.ADMISSION,
                path=dict(workspace, plan_id=plan["plan_id"]), payload={"session_id": session["session_id"],
                "approval_request_id": approval["request_id"], "readiness": [], "idempotency_key": "readmit-retired"})
        self.assertIn("retired", str(refused.exception))
        with self.assertRaises(RunLifecycleConflict):
            await self.invoke("command.run.claim", ControlPlaneServiceRole.LIFECYCLE,
                path=dict(workspace, run_id=later["request_id"]), principal=self.worker,
                payload={"lease_duration_seconds": 5, "idempotency_key": "reclaim-retired"})
        with self.assertRaises(RunLifecycleDenied):
            await self.invoke("command.run.start", ControlPlaneServiceRole.EXECUTION,
                path=later_run, principal=self.worker,
                payload={"claim_generation": claimed["claim_generation"], "idempotency_key": "restart-retired"})
        with self.assertRaises(ExecutionCoordinatorError):
            await self.invoke("command.deployment.execute", ControlPlaneServiceRole.EXECUTION, path=later_run,
                principal=self.worker, payload={"claim_generation": claimed["claim_generation"],
                "max_effects": 1, "idempotency_key": "execute-retired"})
        permissions.revoke(operations.RevokeWorkspacePermissions(self.admin_context, marker.workspace_id, actor,
            (PolicyScope.PLAN_APPROVE,), 1, operations.IdempotencyKey("revoke-supervisor")))
        with self.assertRaises(operations.WorkspacePermissionDenied):
            owner.retire(context, **inputs)
        _, _, _, third = await self.admit_competing_plan(marker, label="third", check_refusals=False)
        await self.assert_handoff_refusal(marker, "competing",
            competing_record={"kind": "request", "id": third["execution_request_id"]})

    async def test_linked_handoff_requires_observation_after_admission_without_provider_call(self):
        await self.require_observation_after_admission(configuration=False)

    async def test_configuration_handoff_refuses_an_admitted_original_dispatch(self):
        await self.require_observation_after_admission(configuration=True)

    async def require_observation_after_admission(self, *, configuration):
        import asyncio
        from time import monotonic

        marker = await self.interrupt_retained_replacement(lease_seconds=180, after_admission=True,
                                                          configuration=configuration)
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
        await self.assert_handoff_refusal(marker, "observation required")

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
        from control_plane_kit_operations.cpk_server import CpkServerExecutionCommandFailure
        self.configure_retained_access(qualified_original=False)
        await self.prepare_content()
        original = self.runtime.containers["api"]
        with self.assertRaises(CpkServerExecutionCommandFailure) as caught:
            await self.execute_content()
        self.assertEqual(caught.exception.descriptor()["error"]["diagnostic"]["category"], "material-unavailable")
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

    async def test_linked_handoff_approval_rotates_once_and_preserves_dispatch(self):
        await self.approve_interrupted_handoff()

    async def test_linked_successor_dispatches_one_replacement_and_records_its_own_reads(self):
        await self.verify_successor_replacement(configuration=False)

    async def test_configuration_successor_uses_both_versions_and_preserves_original_attempt(self):
        await self.verify_successor_replacement(configuration=True)

    async def test_configuration_successor_rechecks_permission_after_both_lookups(self):
        await self.verify_successor_replacement(configuration=True, revoke_before_dispatch=True)

    async def verify_successor_replacement(self, *, configuration, revoke_before_dispatch=False):
        from control_plane_kit_core.identity import AuthenticatedPrincipal, WorkspaceGrant
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_operations import GrantWorkspacePermissions, IdempotencyKey
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationKind
        from control_plane_kit_operations.prepared_runtime_invocations import handoff_dispatch_command_key

        marker, receipt, permissions, successor = await self.approve_interrupted_handoff(worker_execution=True, configuration=configuration)
        self.runtime.before_dispatch = None
        with self.unit_of_work() as uow:
            prefix = uow.stores.execution.events_for_run(marker.command.run_id)
        scopes = (PolicyScope.EXECUTION_OPERATE, PolicyScope.SECRET_PROVIDER_USE)
        def principal(scopes):
            return AuthenticatedPrincipal(successor, (WorkspaceGrant(marker.workspace_id, scopes),))
        async def execute(scopes):
            from control_plane_kit_operations.workspace_permissions import WorkspaceContextResolver
            app = self.application(permission_policy=self.policy, runtime_registration=chain.RuntimeAdapterRegistration(
                self.runtime, exact_version_execute_with_authority=True, invocation_profile="cpk.semantic-invocations.v1"))
            app = replace(app, authority_mode="dynamic", workspace_context_resolver=
                WorkspaceContextResolver(self.unit_of_work, installation_id=self.installation))
            return await self.invoke("command.prepared-replacement-handoff.execute", ControlPlaneServiceRole.EXECUTION,
                path={"workspace_id": marker.workspace_id, "run_id": marker.command.run_id},
                payload={"claim_generation": receipt["next_generation"], "dispatch_id": marker.invocation_id,
                    "handoff_id": receipt["handoff_id"]}, principal=principal(scopes), app=app)
        with self.assertRaises(CpkServerApplicationError) as denied:
            await execute((PolicyScope.EXECUTION_OPERATE,))
        self.assertEqual(denied.exception.status, 403)
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
        permissions.grant(GrantWorkspacePermissions(self.admin_context, marker.workspace_id, successor,
            scopes, 1, IdempotencyKey("grant-worker-b-resolve")))
        if revoke_before_dispatch:
            from control_plane_kit_operations import RevokeWorkspacePermissions
            def revoke_after_lookups(request):
                self.assertEqual({grant.selection.version_id for grant in request.secret_resolution_grants},
                                 {"version-1", "version-2"})
                permissions.revoke(RevokeWorkspacePermissions(self.admin_context, marker.workspace_id, successor,
                    (PolicyScope.SECRET_PROVIDER_USE,), 2, IdempotencyKey("revoke-after-resolution")))
            self.runtime.before_dispatch = revoke_after_lookups
            with self.assertRaises(CpkServerApplicationError) as stopped:
                await execute(scopes)
            self.assertEqual(stopped.exception.status, 403)
            self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
            with self.unit_of_work() as uow:
                denied = uow.stores.execution.command_invocation(marker.command, marker.invocation_id)
                self.assertEqual(denied.disposition.value, "denied")
                self.assertIsNone(denied.outcome)
            return
        result = await execute(scopes)
        self.assertEqual(len(self.runtime.calls), len(self.origin_calls) + 1)
        self.assertEqual(self.runtime.calls[-1].effect_id, marker.original_event_id)
        if configuration:
            update = self.runtime.calls[-1]
            previous = update.configuration_predecessor.previous
            self.assertEqual(previous.product.image, update.products[0].product.image)
            self.assertEqual({s.version_id for s in previous.secret_selections}, {"version-1"})
            self.assertEqual({s.version_id for s in update.products[0].secret_selections}, {"version-2"})
            grants = update.secret_resolution_grants
            self.assertEqual({(g.selection.reference, g.selection.version_id) for g in grants},
                             {(DELIVERY.reference, "version-1"), (DELIVERY.reference, "version-2")})
            self.assertEqual(len({g.authorization_id for g in grants}), 2)
        self.assertEqual(await execute(scopes), result)
        with self.unit_of_work() as uow:
            from control_plane_kit_core.operations import EffectAttemptIdentity, EffectAttemptStatus, RunId
            from control_plane_kit_operations.effect_permissions import ExecutionCommandReference
            history = uow.stores.execution.events_for_run(marker.command.run_id)
            self.assertEqual(tuple(history[:len(prefix)]), tuple(prefix))
            identity = EffectAttemptIdentity(RunId(marker.command.run_id), marker.activity_id, marker.attempt)
            completed = uow.stores.effect_attempts.get(identity)
            self.assertIs(completed.state.status, EffectAttemptStatus.SUCCEEDED)
            self.assertEqual(completed.original_start_event.event_id, marker.original_event_id)
            self.assertEqual(tuple(event for event in history[len(prefix):] if event.activity_id == marker.activity_id),
                (completed.latest_transition_event,))
            successor_command = uow.stores.execution.command_receipt_for_idempotency(marker.command.run_id,
                handoff_dispatch_command_key(receipt["handoff_id"]))
            ref = ExecutionCommandReference(marker.command.run_id, successor_command.idempotency_key,
                successor_command.intent_fingerprint)
            later = uow.stores.execution.command_invocations(ref).items
            original = uow.stores.execution.command_invocations(marker.command).items
            self.assertTrue(later)
            self.assertTrue(all(record.kind is ExecutionInvocationKind.SECRET_RESOLUTION
                and record.outcome.value == "returned" for record in later))
            self.assertTrue(all(uow.stores.secret_use_authorizations.get(marker.workspace_id, record.authorization_id)
                .actor_subject == successor.subject_id for record in later))
            self.assertTrue(set(record.authorization_id for record in later).isdisjoint(
                record.authorization_id for record in original))
            dispatch, = (record for record in original if record.kind is ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH)
            self.assertEqual((dispatch.invocation_id, dispatch.outcome.value), (marker.invocation_id, "returned"))
            self.assertEqual(uow.stores.workspaces.get(marker.workspace_id).current_graph_id, self.before_update.current_graph_id)
        self.assertEqual(len(self.runtime.calls), len(self.origin_calls) + 1)
        from control_plane_kit_operations.postgres.schema import install_schema
        install_schema(self.connection)

    async def approve_interrupted_handoff(self, *, worker_execution=False, configuration=False):
        import asyncio
        from time import monotonic
        from uuid import uuid4
        import control_plane_kit_operations as operations
        from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalKind
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_operations import prepared_runtime_invocations
        from importlib.util import find_spec

        self.assertIsNotNone(find_spec(prepared_runtime_invocations.__package__
            + ".prepared_replacement_handoff_approval"), "missing approval for the linked handoff")
        from control_plane_kit_operations.prepared_replacement_handoff import inspect_handoff
        from control_plane_kit_operations.prepared_replacement_handoff_approval import (
            PreparedReplacementHandoffApprovalService, load_handoff,
        )
        old_ports = []
        marker = await self.interrupt_retained_replacement(lease_seconds=180, capture_port=old_ports.append, configuration=configuration)
        original_port, = old_ports
        self.runtime.capture_original_port = None
        successor = replace(self.worker.identity, subject_id="worker-b")
        approver = replace(self.worker.identity, subject_id="supervisor", kind=PrincipalKind.OPERATOR)
        policy = replace(self.admin_policy, known_identities=(*self.admin_policy.known_identities, successor, approver))
        permissions = operations.WorkspacePermissionCommandService(self.unit_of_work,
            administration_policy=policy, clock=chain.now, id_factory=lambda: uuid4().hex)
        for identity, scope in ((successor, PolicyScope.EXECUTION_OPERATE), (approver, PolicyScope.PLAN_APPROVE)):
            permissions.grant(operations.GrantWorkspacePermissions(self.admin_context, marker.workspace_id,
                identity, (scope,), 0, operations.IdempotencyKey("grant-" + identity.subject_id)))
        context = operations.WorkspaceContextResolver(self.unit_of_work, installation_id=self.installation).resolve(
            AuthenticatedPrincipal(approver), marker.workspace_id)
        with self.unit_of_work() as uow:
            run = uow.stores.execution.get_run(marker.command.run_id)
            original_receipt = uow.stores.execution.command_receipt_for_idempotency(
                marker.command.run_id, marker.command.idempotency_key)
        deadline = monotonic() + 185
        while True:
            with self.unit_of_work() as uow:
                observation = uow.stores.execution.observe_request_lease_for_update(run.admission.request_id)
            if observation.expired:
                break
            self.assertLess(monotonic(), deadline)
            await asyncio.sleep(0.5)
        with self.unit_of_work() as uow:
            proposal = inspect_handoff(uow.stores, marker.workspace_id, marker.command.run_id,
                marker.activity_id, marker.attempt, marker.invocation_id, successor.subject_id)
        self.assert_handoff_refuses_rebound_material(marker, successor, proposal)
        owner = PreparedReplacementHandoffApprovalService(self.unit_of_work, installation_id=self.installation)
        inputs = dict(run_id=marker.command.run_id, activity_id=marker.activity_id, attempt=marker.attempt,
            dispatch_id=marker.invocation_id, next_worker=successor, proposal_fingerprint=proposal["proposal_fingerprint"],
            idempotency_key="handoff-approval-b")
        if worker_execution:
            receipt = owner.approve(context, **inputs)
            from control_plane_kit_operations.execution_invocation_service import ExecutionInvocationConflict
            with self.assertRaises(ExecutionInvocationConflict):
                original_port.admit("prepared-runtime-dispatch")
            return marker, receipt, permissions, successor
        with self.assertRaises(ValueError):
            owner.approve(context, **dict(inputs, proposal_fingerprint="f" * 64))
        permissions.revoke(operations.RevokeWorkspacePermissions(self.admin_context, marker.workspace_id, approver,
            (PolicyScope.PLAN_APPROVE,), 1, operations.IdempotencyKey("revoke-approval")))
        with self.assertRaises(ValueError):
            owner.approve(context, **inputs)
        with self.unit_of_work() as uow:
            self.assertIsNone(load_handoff(uow.stores, marker.invocation_id))
            self.assertEqual(uow.stores.execution.get_request(run.admission.request_id).claim, observation.request.claim)
        permissions.grant(operations.GrantWorkspacePermissions(self.admin_context, marker.workspace_id, approver,
            (PolicyScope.PLAN_APPROVE,), 2, operations.IdempotencyKey("restore-approval")))
        from control_plane_kit_operations.postgres import PostgresUnitOfWork
        from tests.test_postgres_effect_attempt_fold_rollback import _CommitFailureConnection
        from tests.test_postgres_health_effect_start_rollback import _CommitThenRaiseConnection

        def faulted_owner(connection_type, connect_db=None):
            def connect():
                return connection_type((connect_db or self.tracker._connect)(), RuntimeError("handoff commit fault"))
            return PreparedReplacementHandoffApprovalService(lambda: PostgresUnitOfWork(connect),
                installation_id=self.installation)

        with self.assertRaisesRegex(RuntimeError, "handoff commit fault"):
            faulted_owner(_CommitFailureConnection).approve(context, **inputs)
        with self.unit_of_work() as uow:
            self.assertIsNone(load_handoff(uow.stores, marker.invocation_id))
            self.assertEqual(uow.stores.execution.get_request(run.admission.request_id).claim, observation.request.claim)
        # Park the real approval after it locks the original dispatch. PostgreSQL
        # must see A waiting on that same lock before B commits and loses its reply.
        self.database_url = self.tracker.database_url
        old_factory = self.unit_of_work
        owner_a = operations.ExecutionInvocationService(lambda: old_factory(), permission_policy=self.policy, clock=chain.now)
        port = owner_a.bind_runtime(command_context=original_port.context, start=original_port.start,
                                    started=original_port.started)
        def approve_then_lose_ack(factory):
            faulted_owner(_CommitThenRaiseConnection, factory()._connection_factory).approve(context, **inputs)
        def old_final_permit(factory):
            nonlocal old_factory
            old_factory = factory
            return port.admit("prepared-runtime-dispatch")
        def original_lock(sql, params):
            return ("pg_advisory_xact_lock" in sql and
                    params == (f"execution-command:{marker.command.run_id}:{marker.command.idempotency_key}",))
        approved, old = self.opposing_commands(approve_then_lose_ack, old_final_permit,
            original_lock, connection_query=original_lock)
        with self.assertRaisesRegex(RuntimeError, "handoff commit fault"):
            approved.result()
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict
        with self.assertRaises(ExecutionInvocationConflict):
            old.result()
        # Replay through the normal configured application, without an admin HTTP
        # service. The scoped operator still needs its authoritative workspace grant.
        receipt = await self.invoke("command.prepared-replacement-handoff.approve", ControlPlaneServiceRole.APPROVAL,
            path={"workspace_id": marker.workspace_id}, principal=context.principal, surface="mcp",
            payload={key: value for key, value in dict(inputs, next_worker_identity=successor.descriptor()).items()
                     if key != "next_worker"})
        self.assertEqual(owner.approve(context, **inputs), receipt)
        wrong_installation = PreparedReplacementHandoffApprovalService(self.unit_of_work, installation_id="unrelated")
        with self.assertRaises(operations.WorkspacePermissionDenied):
            wrong_installation.approve(context, **inputs)
        with self.assertRaises(ValueError):
            owner.approve(context, **dict(inputs, idempotency_key="competing-handoff"))
        with self.unit_of_work() as uow:
            self.assertEqual(load_handoff(uow.stores, marker.invocation_id), receipt)
            self.assertEqual(uow.stores.execution.command_invocation(marker.command, marker.invocation_id), marker)
            self.assertEqual(uow.stores.execution.command_receipt_for_idempotency(
                marker.command.run_id, marker.command.idempotency_key), original_receipt)
            claim = uow.stores.execution.get_request(run.admission.request_id).claim
        self.assertEqual((claim.worker_id, claim.generation), (successor.subject_id, original_receipt.claim_generation + 1))
        self.assertEqual(receipt["next_worker_identity"], successor.descriptor())
        self.assertNotIn("original_command_key", receipt)
        self.assertNotIn("idempotency_key", receipt)
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
        from control_plane_kit_operations.postgres.schema import install_schema
        install_schema(self.connection)
        return marker, receipt, permissions, successor

    def assert_handoff_refuses_rebound_material(self, marker, successor, proposal):
        from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_core.secrets import SecretProviderEndpointReference
        from control_plane_kit_operations.prepared_replacement_handoff import (
            inspect_handoff, verify_handoff_material_bindings,
        )
        from control_plane_kit_operations.prepared_runtime_invocations import prepared_runtime_invocation_profile
        from control_plane_kit_operations.secret_providers import RegisterSecretProviderCommand, RegisterSecretReferenceCommand

        provider, reference = self.consumer_provider, self.consumer_reference
        identity = EffectAttemptIdentity(RunId(marker.command.run_id), marker.activity_id, marker.attempt)
        with self.unit_of_work() as uow:
            stores = uow.stores
            intent = stores.effect_attempt_intents.get(identity).intent
            runtime = stores.runtime_authorities.get_registration(marker.workspace_id,
                intent.authority_ref, marker.runtime_registration_id)
            profile = prepared_runtime_invocation_profile(intent, original_event_id=marker.original_event_id,
                runtime_authority=runtime)
            verify_handoff_material_bindings(stores, marker, profile, proposal, lock=True)
            # Rotate only the binding. The graph, reference name and selected
            # version still name the same values accepted by the original worker.
            common = dict(workspace_id=marker.workspace_id, admitted_by="operator-a", admitted_at=chain.now(),
                          actor_scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,))
            changed = stores.secret_providers.register(RegisterSecretProviderCommand(**common,
                provider_id=provider.provider_id, provider_kind=provider.provider_kind,
                display_name=provider.display_name, endpoint_reference=SecretProviderEndpointReference("replacement-backend"),
                credential_reference=provider.credential_reference, allowed_reference_prefixes=provider.allowed_reference_prefixes,
                allowed_intents=provider.allowed_intents, supersedes_registration_id=provider.registration_id).candidate())
            rebound = stores.secret_references.register(RegisterSecretReferenceCommand(**common,
                reference=reference.reference, allowed_intents=reference.allowed_intents,
                provider_registration_id=changed.registration_id, supersedes_registration_id=reference.registration_id).candidate())
            self.assertNotEqual(changed.registration_id, provider.registration_id)
            self.assertNotEqual(rebound.registration_id, reference.registration_id)
            self.assertEqual(rebound.reference, reference.reference)
            with self.assertRaisesRegex(ValueError, "original material registration changed"):
                inspect_handoff(stores, marker.workspace_id, marker.command.run_id, marker.activity_id,
                                marker.attempt, marker.invocation_id, successor.subject_id)
            with self.assertRaisesRegex(ValueError, "selected material registration changed"):
                verify_handoff_material_bindings(stores, marker, profile, proposal, lock=True)
            # No commit, so the following dispatch/replay uses the original binding.
        self.assertEqual(tuple(self.runtime.calls), self.origin_calls)
