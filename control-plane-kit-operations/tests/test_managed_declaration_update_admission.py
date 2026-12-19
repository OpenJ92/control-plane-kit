"""Registered successor truth composes with the accepted Core declaration law."""
from dataclasses import replace
import unittest

from control_plane_kit_core.algebra import DeploymentTopology, DockerRuntime
from control_plane_kit_core.capabilities import CapabilityName
from control_plane_kit_core.environment import PublicStaticEnvironmentBinding
from control_plane_kit_core.node_control import NodeHealthReadKind
from control_plane_kit_core.products import ProductInstanceConfiguration, instantiate_product
from control_plane_kit_core.topology import ManagementEdge, compile_topology, render_management_routes
from control_plane_kit_core.verification import HttpCheck, VerificationContract
from tests.receiver_admission_fixture import ReceiverAdmissionFixture
from control_plane_kit_core.planning import ReconcileNode
from control_plane_kit_core.products import ProductDescriptorCodec, ProductReference
from control_plane_kit_core.receiver_configuration import (
    ReceiverNodeControlConfigurationCodec, select_receiver_node_control_configuration_artifact,
)
from control_plane_kit_core.receiver_management_routes import ReceiverManagementRoutesCodec
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
from control_plane_kit_operations.products import InlineDescriptorSource, RegisteredProduct, RegisteredProductStatus
from tests.managed_update_fixture import managed_update_graphs
from tests.test_managed_configuration_update_admission import APPLICATION
from tests import test_managed_image_update_admission as image_fixtures
from tests.test_managed_image_update_admission import selected_metadata
from tests.test_runtime_effect_translation import _context
from control_plane_kit_operations.plan_derivation import (
    PlanDerivationProfile, derive_activity_plan, decode_stored_activity_plan, encode_stored_activity_plan,
)
from control_plane_kit_operations.runtime_management_admission import (
    runtime_management_execution_is_unsupported, runtime_management_plan_profile,
)
from control_plane_kit_operations.runtime_effects import runtime_effect_request_for_context


PROFILE = PlanDerivationProfile.MANAGED_UPDATE_V1
INGRESS = PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1
WRAPPERS = ReceiverNodeControlConfigurationCodec()
ROUTES = ReceiverManagementRoutesCodec()


def selected_wrapper(node):
    artifact = select_receiver_node_control_configuration_artifact(artifacts=node.configuration_artifacts,
        environment=node.public_environment + node.socket_environment, control_surfaces=node.block_spec.control_surfaces)
    return artifact, WRAPPERS.decode_bytes(artifact.content.encode())


def declaration_successor(graph, product, *, node_id="api-x", change_default=False, reverse=False):
    node = graph.node(node_id)
    artifact, configured = selected_wrapper(node)
    kinds = (NodeHealthReadKind.READINESS,) if reverse else (NodeHealthReadKind.LIVENESS, NodeHealthReadKind.READINESS)
    declaration = replace(configured.declaration, surface=replace(configured.declaration.surface, health_reads=kinds))
    wrapper = replace(artifact, content=WRAPPERS.encode_bytes(replace(configured, declaration=declaration)).decode(),
        source_digest=None)
    contract = replace(product.runtime_contract, control_surfaces=(declaration.surface,))
    if change_default:
        default = next(value for value in contract.configuration_artifacts if value.artifact_id == artifact.artifact_id)
        material = WRAPPERS.decode_bytes(default.content.encode())
        default = replace(default, content=WRAPPERS.encode_bytes(replace(material, declaration=declaration)).decode(),
            source_digest=None)
        contract = replace(contract, configuration_artifacts=tuple(default if value.artifact_id == default.artifact_id
            else value for value in contract.configuration_artifacts))
    successor = replace(product, identity=replace(product.identity, contract_revision=product.identity.contract_revision + 1),
        runtime_contract=contract)
    document = ProductDescriptorCodec().encode_document(successor)
    reference = ProductReference.from_document(document)
    desired = graph.update_node(replace(node, block_spec=replace(node.block_spec, control_surfaces=(declaration.surface,)),
        metadata={**node.metadata, "product_identity": reference.identity.key,
            "product_descriptor_digest": reference.descriptor_sha256.value},
        configuration_artifacts=tuple(wrapper if value.artifact_id == wrapper.artifact_id else value
            for value in node.configuration_artifacts)))
    gateway = desired.node("gateway")
    route = next(value for value in gateway.configuration_artifacts if value.artifact_id == "gateway-health-targets")
    routes = ROUTES.decode_bytes(route.content.encode())
    routes = replace(routes, targets=tuple(replace(value, declaration=declaration)
        if value.target == configured.target else value for value in routes.targets))
    desired = desired.update_node(replace(gateway, configuration_artifacts=tuple(replace(value,
        content=ROUTES.encode_bytes(routes).decode(), source_digest=None) if value.artifact_id == route.artifact_id else value
        for value in gateway.configuration_artifacts)))
    return DEFAULT_GRAPH_CODEC.decode(DEFAULT_GRAPH_CODEC.encode(desired)), document


class ManagedDeclarationUpdateAdmissionTests(unittest.TestCase):
    transition = image_fixtures.ManagedImageUpdateAdmissionTests.transition
    refused = image_fixtures.ManagedImageUpdateAdmissionTests.refused

    def registered(self, document):
        return RegisteredProduct.from_document(workspace_id="workspace-a", descriptor_document=document,
            source=InlineDescriptorSource(), imported_by="operator-a", imported_at="2026-10-17T18:00:00Z")

    def required_pair(self, *, reverse=False):
        from tests.required_configuration_fixture import required_registration, bind_document
        current, desired, products, before, after = self.pair(change_default=True, reverse=reverse)
        wrapper, _ = selected_wrapper(current.node("api-x"))
        required_before = required_registration(before, {wrapper.artifact_id})
        required_after = required_registration(after, {wrapper.artifact_id})
        products = tuple(required_before if value == before else required_after if value == after else value
            for value in products)
        return (current.update_node(bind_document(current.node("api-x"), required_before.descriptor_document)),
            desired.update_node(bind_document(desired.node("api-x"), required_after.descriptor_document)),
            products, required_before, required_after)

    def assert_required_admitted(self, current, desired, products):
        transition = self.transition(current, desired)
        plan = derive_activity_plan(transition, profile=PROFILE)
        self.assertTrue(plan.ready_for_execution)
        self.assertIs(runtime_management_plan_profile(transition, registered_products=products), PROFILE)
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=PROFILE))
        for activity in plan.activities:
            if type(activity.operation) is not ReconcileNode:
                continue
            context = _context(activity=replace(activity, dependencies=()), base_graph=current,
                desired_graph=desired, registered_products=products)
            context = replace(context, activity=activity, plan_record=replace(context.plan_record,
                plan=plan, derivation_profile=PROFILE))
            material, = runtime_effect_request_for_context(context).products
            self.assertEqual(material.product.runtime_contract.configuration_requirements, ())
            self.assertEqual(material.product.runtime_contract.configuration_artifacts,
                tuple(sorted(desired.node(activity.operation.target.node_id).configuration_artifacts)))
        return plan

    def test_required_configuration_declaration_successor_admits_both_directions(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                current, desired, products, before, after = self.required_pair(reverse=reverse)
                original = before.descriptor_document.content, after.descriptor_document.content
                self.assert_required_admitted(current, desired, products)
                self.assertEqual(before.descriptor_document.product.image, after.descriptor_document.product.image)
                self.assertEqual((before.descriptor_document.content, after.descriptor_document.content), original)

    def test_required_configuration_mixed_declarations_refuse_both_directions(self):
        from tests.required_configuration_fixture import required_registration, bind_document
        self.assert_required_admitted(*self.required_pair()[:3])
        for required_side in ("before", "after"):
            with self.subTest(required_side=required_side):
                current, desired, products, before, after = self.pair(change_default=True)
                selected = before if required_side == "before" else after
                wrapper, _ = selected_wrapper(current.node("api-x"))
                required = required_registration(selected, {wrapper.artifact_id})
                products = tuple(required if value == selected else value for value in products)
                if required_side == "before":
                    current = current.update_node(bind_document(current.node("api-x"), required.descriptor_document))
                else:
                    desired = desired.update_node(bind_document(desired.node("api-x"), required.descriptor_document))
                self.refused(current, desired, products)

    def test_required_configuration_successor_preserves_complete_contract_and_registration(self):
        from control_plane_kit_core.configuration import ConfigurationFileMode, ConfigurationMediaType
        from tests.required_configuration_fixture import bind_document
        current, desired, products, before, after = self.required_pair()
        self.assert_required_admitted(current, desired, products)
        for selected in (before, after):
            with self.subTest(missing=selected.reference.identity.key):
                self.refused(current, desired, tuple(value for value in products if value != selected))
                self.refused(current, desired, tuple(replace(value, status=RegisteredProductStatus.REVOKED)
                    if value == selected else value for value in products))
        contract = after.descriptor_document.product.runtime_contract
        requirement, = contract.configuration_requirements
        changes = (
            ("id", replace(requirement, artifact_id="other-control")),
            ("path", replace(requirement, target_path="/etc/cpk/other-control.json")),
            ("media", replace(requirement, media_type=ConfigurationMediaType.TEXT)),
            ("mode", replace(requirement, file_mode=ConfigurationFileMode.OWNER_READ_ONLY
                if requirement.file_mode is ConfigurationFileMode.READ_ONLY else ConfigurationFileMode.READ_ONLY)),
        )
        contracts = [(label, replace(contract, configuration_requirements=(value,))) for label, value in changes]
        contracts.append(("default", replace(contract, configuration_artifacts=tuple(
            replace(value, content='{"mode":"changed-default"}', source_digest=None)
            for value in contract.configuration_artifacts))))
        for label, candidate in contracts:
            with self.subTest(change=label):
                incompatible = self.registered(ProductDescriptorCodec().encode_document(replace(
                    after.descriptor_document.product, runtime_contract=candidate)))
                graph = desired.update_node(bind_document(desired.node("api-x"), incompatible.descriptor_document))
                self.refused(current, graph, tuple(incompatible if value == after else value for value in products))

    def pair(self, *, change_default=False, opaque=False, reverse=False):
        graph, _, _, products = managed_update_graphs(self, application_artifacts=(APPLICATION,))
        before, = [value for value in products if value.reference.identity.key == graph.node("api-x").metadata["product_identity"]]
        product = before.descriptor_document.product
        wrapper, configured = selected_wrapper(graph.node("api-x"))
        # Registered defaults are templates; they need not carry instance identity.
        template = replace(wrapper, content="{}" if opaque else WRAPPERS.encode_bytes(replace(configured,
            target=replace(configured.target, receiver_id="d" * 32))).decode(), source_digest=None)
        product = replace(product, runtime_contract=replace(product.runtime_contract, configuration_artifacts=tuple(
            template if value.artifact_id == wrapper.artifact_id else value for value in product.runtime_contract.configuration_artifacts)))
        before = self.registered(ProductDescriptorCodec().encode_document(product))
        products = tuple(before if value.reference.identity == before.reference.identity else value for value in products)
        graph = graph.update_node(replace(graph.node("api-x"), metadata=selected_metadata(before)))
        graph = DEFAULT_GRAPH_CODEC.decode(DEFAULT_GRAPH_CODEC.encode(graph))
        if reverse:
            graph, document = declaration_successor(graph, product, change_default=True)
            before = self.registered(document)
            products = tuple(before if value.reference.identity.name == before.reference.identity.name else value for value in products)
            product = before.descriptor_document.product
        desired, document = declaration_successor(graph, product, change_default=change_default, reverse=reverse)
        after = self.registered(document)
        return graph, desired, (*products, after), before, after

    def test_exact_registered_templates_and_selected_material_admit_both_directions(self):
        for change_default, opaque, reverse in ((False, True, False), (True, False, False), (True, False, True)):
            with self.subTest(change_default=change_default, opaque=opaque, reverse=reverse):
                current, desired, products, before, after = self.pair(
                    change_default=change_default, opaque=opaque, reverse=reverse)
                transition = self.transition(current, desired)
                plan = derive_activity_plan(transition, profile=PROFILE)
                self.assertTrue(plan.ready_for_execution)
                self.assertIs(runtime_management_plan_profile(transition, registered_products=products), PROFILE)
                self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan,
                    registered_products=products, derivation_profile=PROFILE))
                self.assertEqual(decode_stored_activity_plan(encode_stored_activity_plan(plan, profile=PROFILE)), (plan, PROFILE))
                reconciles = [value for value in plan.activities if type(value.operation) is ReconcileNode]
                self.assertEqual([value.operation.target.node_id for value in reconciles], ["api-x", "gateway"])
                for activity in reconciles:
                    context = _context(activity=replace(activity, dependencies=()), base_graph=current,
                        desired_graph=desired, registered_products=products)
                    context = replace(context, activity=activity, plan_record=replace(context.plan_record,
                        plan=plan, derivation_profile=PROFILE))
                    material, = runtime_effect_request_for_context(context).products
                    self.assertEqual(material.product.runtime_contract.configuration_artifacts,
                        tuple(sorted(desired.node(activity.operation.target.node_id).configuration_artifacts)))
                    if activity.operation.target.node_id == "api-x":
                        self.assertEqual(material.reference, after.reference)
                self.assertEqual(before.descriptor_document.product.image, after.descriptor_document.product.image)
                self.assertIs(runtime_management_plan_profile(self.transition(current, current), registered_products=products),
                    PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1)

    def test_exact_active_products_and_complete_contract_default_are_required(self):
        current, desired, products, before, after = self.pair(change_default=True)
        for selected in products:
            with self.subTest(missing=selected.reference.identity.key):
                self.refused(current, desired, tuple(value for value in products if value != selected))
                self.refused(current, desired, tuple(replace(value, status=RegisteredProductStatus.REVOKED)
                    if value == selected else value for value in products))
        product = after.descriptor_document.product
        wrapper, _ = selected_wrapper(desired.node("api-x"))
        for case in ("opaque", "unrelated", "template-verifier", "template-target"):
            artifacts = []
            for value in product.runtime_contract.configuration_artifacts:
                if case == "opaque" and value.artifact_id == wrapper.artifact_id:
                    value = replace(value, content="{}", source_digest=None)
                elif case == "unrelated" and value.artifact_id == "application":
                    value = replace(value, content='{"mode":"different-default"}', source_digest=None)
                elif case == "template-verifier" and value.artifact_id == wrapper.artifact_id:
                    configured = WRAPPERS.decode_bytes(value.content.encode())
                    configured = replace(configured, verifiers=tuple(replace(family, issuer="foreign-template-issuer")
                        for family in configured.verifiers))
                    value = replace(value, content=WRAPPERS.encode_bytes(configured).decode(), source_digest=None)
                elif case == "template-target" and value.artifact_id == wrapper.artifact_id:
                    configured = WRAPPERS.decode_bytes(value.content.encode())
                    configured = replace(configured, target=replace(configured.target, receiver_id="e" * 32))
                    value = replace(value, content=WRAPPERS.encode_bytes(configured).decode(), source_digest=None)
                artifacts.append(value)
            incompatible = self.registered(ProductDescriptorCodec().encode_document(replace(product,
                runtime_contract=replace(product.runtime_contract, configuration_artifacts=tuple(artifacts)))))
            candidate = desired.update_node(replace(desired.node("api-x"), metadata=selected_metadata(incompatible)))
            self.refused(current, candidate, tuple(incompatible if value == after else value for value in products))

    def test_core_ready_same_wrong_origin_and_wrong_registered_image_refuse(self):
        current, desired, products, _, _ = self.pair()
        wrong_origins = []
        for graph in (current, desired):
            gateway = graph.node("gateway")
            artifacts = []
            for artifact in gateway.configuration_artifacts:
                if artifact.artifact_id == "gateway-health-targets":
                    routes = ROUTES.decode_bytes(artifact.content.encode())
                    routes = replace(routes, targets=tuple(replace(value, origin="http://foreign:8000")
                        if value.target.node_id.value == "api-x" else value for value in routes.targets))
                    artifact = replace(artifact, content=ROUTES.encode_bytes(routes).decode(), source_digest=None)
                artifacts.append(artifact)
            wrong_origins.append(graph.update_node(replace(gateway, configuration_artifacts=tuple(artifacts))))
        self.refused(*wrong_origins, products)
        self.refused(*(graph.update_node(replace(graph.node("api-x"), metadata={**graph.node("api-x").metadata,
            "oci_image": "ghcr.io/test/test-api-x@sha256:" + "c" * 64})) for graph in (current, desired)), products)


class FirstReceiverAdmissionTests(unittest.TestCase):
    """The ordinary and receiver images both honor a saved instance override."""
    transition = image_fixtures.ManagedImageUpdateAdmissionTests.transition
    refused = image_fixtures.ManagedImageUpdateAdmissionTests.refused
    registered = ManagedDeclarationUpdateAdmissionTests.registered

    def pair(self):
        graph, _, _, products = managed_update_graphs(self, workload_ids=("api", "other"))
        api = graph.node("api")
        base, = (p for p in products if p.reference.identity.key == api.metadata["product_identity"])
        product = base.descriptor_document.product
        default = PublicStaticEnvironmentBinding("GREETING", "Hello World")
        authored = replace(default, value="Hello Jacob")
        receiver, doc = selected_wrapper(api)
        declaration = replace(doc.declaration, surface=replace(doc.declaration.surface,
            health_reads=(NodeHealthReadKind.LIVENESS, NodeHealthReadKind.READINESS)))
        receiver = replace(receiver, content=WRAPPERS.encode_bytes(replace(doc, declaration=declaration)).decode(),
            source_digest=None)
        old_contract = replace(product.runtime_contract, configuration_artifacts=(), control_surfaces=(),
            public_environment=(default,), capabilities=(CapabilityName.HEALTH_CHECKABLE,),
            verification=VerificationContract(tuple(HttpCheck(check_id=kind, provider_socket="http",
                path="/health/" + kind) for kind in ("live", "ready"))))
        new_contract = replace(product.runtime_contract, configuration_artifacts=(receiver,),
            public_environment=(*api.public_environment, default), control_surfaces=(declaration.surface,))
        old = self.registered(ProductDescriptorCodec().encode_document(replace(product, runtime_contract=old_contract)))
        new = image_fixtures.registered_successor(old, contract=new_contract)

        def instance(registration):
            product = registration.descriptor_document.product
            config = ProductInstanceConfiguration.from_contract(product.runtime_contract)
            config = replace(config, public_environment=tuple(
                authored if item.name == default.name else item for item in config.public_environment))
            block = instantiate_product(product, "api", config)
            return compile_topology(DeploymentTopology("service", DockerRuntime(children=(block,)))).node("api")

        def with_routes(value, edges):
            selected = replace(value, management_edges=edges)
            content = ROUTES.encode_bytes(render_management_routes(selected, "gateway")).decode()
            gateway = selected.node("gateway")
            artifacts = tuple(sorted(
                replace(item, content=content, source_digest=None)
                if item.artifact_id == "gateway-health-targets" else item for item in gateway.configuration_artifacts))
            return selected.update_node(replace(gateway, configuration_artifacts=artifacts))

        self_edge = ManagementEdge("self", "gateway", "gateway", "http", NodeHealthReadKind.READINESS)
        target = ManagementEdge("api", "gateway", "api", "http", NodeHealthReadKind.READINESS)
        current = replace(with_routes(graph.update_node(instance(old)), (self_edge,)), management_edges=())
        desired = with_routes(graph.update_node(instance(new)), (self_edge, target))
        return current, desired, tuple(p for p in products if p != base) + (old, new)

    def test_retained_management_ingress_never_reinterprets_a_saved_local_plan(self):
        current, desired, products = self.pair()
        transition = self.transition(current, desired)
        selected = runtime_management_plan_profile(transition, registered_products=products)
        self.assertEqual(selected, "retained-management-ingress-v1")
        previous = derive_activity_plan(transition, profile=PROFILE)
        fresh = derive_activity_plan(transition, profile=selected)
        self.assertNotEqual(fresh, previous)
        for plan, profile, wrong in ((previous, PROFILE, selected), (fresh, selected, PROFILE)):
            with self.subTest(profile=profile):
                self.assertTrue(plan.ready_for_execution)
                saved = encode_stored_activity_plan(plan, profile=profile)
                loaded, recorded = decode_stored_activity_plan(saved)
                self.assertIs(recorded, profile)
                self.assertEqual(loaded, derive_activity_plan(transition, profile=recorded))
                self.assertFalse(runtime_management_execution_is_unsupported(current, desired,
                    loaded, registered_products=products, derivation_profile=recorded))
                self.assertTrue(runtime_management_execution_is_unsupported(current, desired,
                    loaded, registered_products=products, derivation_profile=wrong))
                self.assertTrue(runtime_management_execution_is_unsupported(current, desired,
                    loaded, registered_products=products[:-1], derivation_profile=recorded))

    def test_retained_management_ingress_projects_the_saved_signed_targets(self):
        from control_plane_kit_operations.runtime_management_targets import (
            is_signed_management_health_operation, project_management_health_target,
        )
        current, desired, products = self.pair()
        transition = self.transition(current, desired)
        selected = runtime_management_plan_profile(transition, registered_products=products)
        self.assertEqual(selected, "retained-management-ingress-v1")
        plan = derive_activity_plan(transition, profile=selected)
        loaded, _ = decode_stored_activity_plan(encode_stored_activity_plan(plan, profile=selected))
        targets = [project_management_health_target(loaded, activity.activity_id, activity.operation,
            transition.current, transition.desired) for activity in loaded.activities
            if is_signed_management_health_operation(activity.operation)]
        self.assertCountEqual([target.target_node_id for target in targets], ["gateway", "gateway", "api"])
        for target in targets:
            self.assertEqual(target.gateway_node_id, "gateway")
            self.assertEqual(target.ingress.target.node_id, "gateway")

    def test_first_receiver_keeps_override_and_rechecks_the_recorded_plan(self):
        self._first_receiver_keeps_override_and_rechecks_the_recorded_plan(PROFILE)

    def test_ingress_first_receiver_keeps_override_and_rechecks_the_recorded_plan(self):
        self._first_receiver_keeps_override_and_rechecks_the_recorded_plan(INGRESS)

    def _first_receiver_keeps_override_and_rechecks_the_recorded_plan(self, profile):
        current, desired, products = self.pair()
        transition = self.transition(current, desired)
        plan = derive_activity_plan(transition, profile=profile)
        self.assertTrue(plan.ready_for_execution)
        self.assertEqual(decode_stored_activity_plan(encode_stored_activity_plan(plan, profile=profile)), (plan, profile))
        self.assertIs(runtime_management_plan_profile(transition, registered_products=products), INGRESS)
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=profile))
        changed = replace(plan, activities=tuple(replace(item, dependencies=())
            if type(item.operation) is ReconcileNode and item.operation.target.node_id == "gateway"
            else item for item in plan.activities))
        self.assertNotEqual(plan, changed)
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, changed,
            registered_products=products, derivation_profile=profile))

        for item in plan.activities:
            if type(item.operation) is not ReconcileNode:
                continue
            context = _context(activity=replace(item, dependencies=()), base_graph=current,
                desired_graph=desired, registered_products=products)
            context = replace(context, activity=item, plan_record=replace(context.plan_record,
                plan=plan, derivation_profile=profile))
            material, = runtime_effect_request_for_context(context).products
            node = desired.node(item.operation.target.node_id)
            self.assertEqual(material.public_environment, node.public_environment)
            self.assertEqual(material.product.runtime_contract.configuration_artifacts, node.configuration_artifacts)

    def test_first_binding_rejects_wrong_incarnation_on_either_replacement(self):
        self._first_binding_rejects_wrong_incarnation_on_either_replacement(PROFILE)

    def test_ingress_first_binding_rejects_wrong_incarnation_on_either_replacement(self):
        self._first_binding_rejects_wrong_incarnation_on_either_replacement(INGRESS)

    def _first_binding_rejects_wrong_incarnation_on_either_replacement(self, profile):
        from control_plane_kit_core.configuration_installation import (
            ConfigurationInstallationDisposition, ConfigurationInstallationReceipt,
        )
        from control_plane_kit_core.configuration_instances import ConfigurationInstanceRef, ConfigurationInstanceSelection
        from control_plane_kit_core.runtime_effects import FirstBindingPredecessor, RuntimeEffectKind
        from control_plane_kit_core.runtime_effect_observation import runtime_effect_intent_for_request
        from control_plane_kit_operations.effect_outcome_evidence import _require_replaced_installation
        from control_plane_kit_operations.runtime_effects import _products_for_context

        current, desired, products = self.pair()
        plan = derive_activity_plan(self.transition(current, desired), profile=profile)
        checked = []
        for item in plan.activities:
            if type(item.operation) is not ReconcileNode:
                continue
            context = _context(activity=replace(item, dependencies=()), base_graph=current,
                desired_graph=desired, registered_products=products)
            context = replace(context, activity=item, plan_record=replace(context.plan_record,
                plan=plan, derivation_profile=profile))
            request = runtime_effect_request_for_context(context)
            new, = request.products
            old, = _products_for_context(context, current, new.runtime_id, item)
            def instances(product, prefix):
                files = product.product.runtime_contract.configuration_artifacts
                if not files:
                    return None
                return ConfigurationInstanceSelection(tuple(ConfigurationInstanceRef(
                    (prefix if f.artifact_id == "gateway-health-targets" else "initial") + "-" + f.artifact_id,
                    request.source.workspace_id, new.runtime_id, new.node_id, f.artifact_id, f.target_path,
                    f.media_type, f.file_mode, f.content_digest) for f in files))
            proposed = instances(new, "next")
            binding = FirstBindingPredecessor.for_materials(workspace_id=request.source.workspace_id,
                plan_id=request.source.plan_id, base_graph_id=request.source.base_graph_id,
                desired_graph_id=request.source.desired_graph_id, authority_ref=request.authority_ref,
                previous=old, desired=new, previous_instances=instances(old, "prior"), desired_instances=proposed,
                prior_request_fingerprint="1"*64, current_realization_fingerprint="2"*64)
            request = replace(request, kind=RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1,
                configuration_instances=proposed, configuration_predecessor=binding)
            receipt = ConfigurationInstallationReceipt("a"*64, "b"*64,
                ConfigurationInstallationDisposition.REPLACED, "2"*64, "3"*64)
            for evidence in (request, runtime_effect_intent_for_request(request)):
                _require_replaced_installation(context.plan_record, evidence, receipt)
                with self.subTest(node=new.node_id, kind=type(evidence).__name__), self.assertRaises(ValueError):
                    _require_replaced_installation(context.plan_record, evidence,
                        replace(receipt, prior_realization_fingerprint="4"*64))
            checked.append(new.node_id)
        self.assertCountEqual(checked, ("api", "gateway"))

    def test_next_image_keeps_the_authored_value_and_binding(self):
        _, current, products = self.pair()
        product = products[-1].descriptor_document.product
        successor = self.registered(ProductDescriptorCodec().encode_document(replace(product,
            identity=replace(product.identity, contract_revision=3),
            image=replace(product.image, digest="sha256:" + "c" * 64))))
        node = current.node("api")
        desired = current.update_node(replace(node, metadata={**node.metadata, **selected_metadata(successor)}))
        selected = (*products, successor)
        transition = self.transition(current, desired)
        profile = PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1
        plan = derive_activity_plan(transition, profile=profile)
        self.assertTrue(plan.ready_for_execution)
        self.assertIs(runtime_management_plan_profile(transition, registered_products=selected), profile)
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=selected, derivation_profile=profile))
        self.assertEqual([item.operation.target.node_id for item in plan.activities
            if type(item.operation) is ReconcileNode], ["api"])
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=profile))

    def test_first_receiver_requires_both_products_registered_and_the_same_port(self):
        from tests.required_configuration_fixture import bind_document, required_registration
        current, desired, products = self.pair()
        for item in products:
            with self.subTest(product=item.reference.identity.key):
                self.refused(current, desired, tuple(p for p in products if p != item))
                self.refused(current, desired, tuple(replace(p, status=RegisteredProductStatus.REVOKED)
                    if p == item else p for p in products))
        *peers, old, new = products
        self.refused(current, desired, (*peers, replace(old, workspace_id="workspace-b"), new))
        self.refused(current, desired, (*products, new))
        product = old.descriptor_document.product
        contract = product.runtime_contract
        port, = contract.provider_ports
        for changed in (replace(contract, provider_ports=(replace(port, container_port=9001),)),
                        replace(contract, public_environment=())):
            wrong = self.registered(ProductDescriptorCodec().encode_document(replace(product, runtime_contract=changed)))
            before = current.update_node(bind_document(current.node("api"), wrong.descriptor_document))
            self.refused(before, desired, (*peers, wrong, new))
        required = required_registration(new)
        graph = desired.update_node(bind_document(desired.node("api"), required.descriptor_document))
        selected = (*peers, old, required)
        transition = self.transition(current, graph)
        self.assertIs(runtime_management_plan_profile(transition, registered_products=selected), INGRESS)
        plan = derive_activity_plan(transition, profile=PROFILE)
        self.assertFalse(runtime_management_execution_is_unsupported(current, graph, plan,
            registered_products=selected, derivation_profile=PROFILE))
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=PROFILE))


class FirstReceiverDraftTests(ReceiverAdmissionFixture, unittest.TestCase):
    def register_products(self, products):
        with self.unit_of_work() as uow:
            for item in products:
                uow.stores.registered_products.register(workspace_id=item.workspace_id,
                    descriptor_document=item.descriptor_document, source=InlineDescriptorSource(),
                    imported_by="operator-a", imported_at=item.imported_at)
            uow.commit()

    def test_first_receiver_requires_current_keys_for_both_replacements(self):
        self._first_receiver_requires_current_keys_for_both_replacements(PROFILE)

    def test_ingress_first_receiver_requires_current_keys_for_both_replacements(self):
        self._first_receiver_requires_current_keys_for_both_replacements(INGRESS)

    def _first_receiver_requires_current_keys_for_both_replacements(self, profile):
        from control_plane_kit_core.delegation_keys import DelegationKeyPurpose
        from control_plane_kit_operations._workload_verifier_authority import (
            WorkloadVerifierAuthorityUnavailable, require_verifier_refresh_authority,
        )
        from tests.postgres_health_effect_start_fixture import PostgresHealthEffectStartFixture
        from tests.test_managed_verifier_refresh import ManagedVerifierRefreshTests

        case = FirstReceiverAdmissionTests()
        current, desired, products = case.pair()
        self.register_products(products)
        transition = case.transition(current, desired)
        self.assertIs(runtime_management_plan_profile(transition, registered_products=products), INGRESS)
        plan = derive_activity_plan(transition, profile=profile)
        self.assertTrue(plan.ready_for_execution)
        replacements = {step.operation.target.node_id: step for step in plan.activities
                        if type(step.operation) is ReconcileNode}
        self.assertEqual(set(replacements), {"api", "gateway"})
        self.assertEqual(current.node("api").configuration_artifacts, ())
        _, receiver = selected_wrapper(desired.node("api"))
        PostgresHealthEffectStartFixture.seed_health_registrations(self)
        static, = (family for family in receiver.verifiers
                   if family.purpose is DelegationKeyPurpose.WORKLOAD_NODE_CONTROL_SURFACE_READ)
        ManagedVerifierRefreshTests.register_public(self, static.purpose, static.public_keys[0], active=True)
        for activity in (None, replacements["api"], replacements["gateway"]):
            for family in receiver.verifiers:
                with self.subTest(activity=activity and activity.activity_id, purpose=family.purpose), self.unit_of_work() as uow:
                    def check():
                        require_verifier_refresh_authority(uow.stores, "workspace-a", current, desired,
                            plan, profile, activity=activity)
                    check()
                    uow.stores.delegation_signing_keys.revoke("workspace-a", family.purpose,
                        family.issuer, family.public_keys[0].key_id, revoked_by="operator-a",
                        revoked_at="2026-12-15T12:00:00Z")
                    with self.assertRaises(WorkloadVerifierAuthorityUnavailable):
                        check()
                    # This transaction rolls back before testing the other family or effect.

    def test_queue_gate_rechecks_both_products_after_preparation(self):
        self._queue_gate_rechecks_both_products_after_preparation(PROFILE)

    def test_ingress_queue_gate_rechecks_both_products_after_preparation(self):
        self._queue_gate_rechecks_both_products_after_preparation(INGRESS)

    def _queue_gate_rechecks_both_products_after_preparation(self, profile):
        from control_plane_kit_operations.admission import ExecutionAdmissionCommandService, ExecutionAdmissionDenied
        from control_plane_kit_operations.runtime_authorities import LocalDockerSocketAuthority
        case = FirstReceiverAdmissionTests()
        current, desired, products = case.pair()
        self.register_products(products)
        runtime = desired.runtimes["docker"]
        with self.unit_of_work() as uow:
            uow.stores.runtime_authorities.register(workspace_id="workspace-a",
                authority_ref=runtime.authority_ref, runtime_kind=runtime.kind,
                authority=LocalDockerSocketAuthority(), admitted_by="operator-a", admitted_at=products[-1].imported_at)
            uow.commit()
        plan = derive_activity_plan(case.transition(current, desired), profile=profile)
        record = replace(_context().plan_record, plan=plan, derivation_profile=profile)
        service = ExecutionAdmissionCommandService(self.unit_of_work, clock=self.fail, id_factory=self.fail)
        for product in products[-2:]:
            with self.subTest(revision=product.reference.identity.contract_revision), self.unit_of_work() as uow:
                def check():
                    service._require_registered_plan_support(uow.stores, "workspace-a", record,
                        current, desired, record.base_realized_projection_id, record.desired_realized_projection_id)
                check()
                uow.stores.registered_products.revoke("workspace-a", product.reference)
                with self.assertRaises(ExecutionAdmissionDenied):
                    check()
                # Roll back this revocation before checking the other revision.
        from control_plane_kit_core.runtime_effects import ImagePullAuthority
        for name in ("api", "gateway"):
            node = desired.node(name)
            product, = (p for p in products if p.reference.identity.key == node.metadata["product_identity"])
            image = product.descriptor_document.product.image
            with self.subTest(pull_target=name), self.unit_of_work() as uow:
                uow.stores.image_pull_authorities.register(workspace_id="workspace-a",
                    authority=ImagePullAuthority(image.registry, image.repository, "secret://local/workspace-a/pull"),
                    admitted_by="operator-a", admitted_at=product.imported_at)
                with self.assertRaises(ExecutionAdmissionDenied):
                    service._require_registered_plan_support(uow.stores, "workspace-a", record,
                        current, desired, record.base_realized_projection_id, record.desired_realized_projection_id)

    def test_first_receiver_survives_postgres_draft_revision_and_preserves_workspace(self):
        current, desired, products = FirstReceiverAdmissionTests().pair()
        original = self.pins()
        self.register_products(products)
        draft = self.catalogue().execute(self.receiver_create(graph=current))
        revised = self.catalogue().execute(self.receiver_revise(draft, graph=desired))
        self.assertEqual(revised.revision, draft.revision + 1)
        with self.unit_of_work() as uow:
            for saved, expected in ((draft, current), (revised, desired)):
                record = uow.stores.graphs.get(saved.graph_id)
                self.assertEqual(record.graph_descriptor, DEFAULT_GRAPH_CODEC.encode(expected))
                self.assertEqual(DEFAULT_GRAPH_CODEC.decode(record.graph_descriptor), expected)
        self.assertEqual(self.pins(), original)
