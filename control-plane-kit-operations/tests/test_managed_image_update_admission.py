"""Registered immutable-image admission through the existing managed profile."""
from dataclasses import replace
import unittest

from control_plane_kit_core.algebra import DeploymentTopology, ExternalRuntime
from control_plane_kit_core.planning import (
    ActivityPlan, ReconcileNode, compile_retained_image_ingress_activity_plan,
)
from control_plane_kit_core.products import ProductDescriptorCodec
from control_plane_kit_core.topology import DeploymentGraph, compile_topology, validate_graph
from control_plane_kit_operations.deployment_transitions import Deploy
from control_plane_kit_operations.plan_derivation import (
    PlanDerivationProfile, derive_activity_plan, decode_stored_activity_plan, encode_stored_activity_plan,
)
from control_plane_kit_operations.products import InlineDescriptorSource, RegisteredProduct, RegisteredProductStatus
from control_plane_kit_operations.runtime_effects import runtime_effect_request_for_context
from control_plane_kit_operations.runtime_management_admission import (
    runtime_management_execution_is_unsupported, runtime_management_plan_profile,
)
from tests.managed_update_fixture import managed_update_graphs
from tests.test_managed_configuration_update_admission import APPLICATION
from tests.test_runtime_effect_translation import _context


PROFILE = PlanDerivationProfile.MANAGED_UPDATE_V1


def retained_image_profile(test):
    profile = getattr(PlanDerivationProfile, "RETAINED_IMAGE_INGRESS_V1", None)
    test.assertIsNotNone(profile, "retained-image ingress derivation profile is missing")
    test.assertEqual(profile.value, "retained-image-ingress-v1")
    return profile


def registered_successor(predecessor, *, contract=None):
    product = predecessor.descriptor_document.product
    successor = replace(product, identity=replace(product.identity, contract_revision=2),
        image=replace(product.image, digest="sha256:" + "b" * 64),
        runtime_contract=product.runtime_contract if contract is None else contract)
    return RegisteredProduct.from_document(workspace_id=predecessor.workspace_id,
        descriptor_document=ProductDescriptorCodec().encode_document(successor),
        source=InlineDescriptorSource(), imported_by="operator-a", imported_at=predecessor.imported_at)


def selected_metadata(product):
    return {"product_identity": product.reference.identity.key,
        "product_descriptor_digest": product.reference.descriptor_sha256.value,
        "oci_image": product.descriptor_document.product.image.execution_reference}


class ManagedImageUpdateAdmissionTests(unittest.TestCase):
    def pair(self):
        graph, _, _, participants = managed_update_graphs(self, application_artifacts=(APPLICATION,))
        before, = (value for value in participants
            if value.reference.identity.key == graph.node("api-x").metadata["product_identity"])
        after = registered_successor(before)
        current = graph.update_node(replace(graph.node("api-x"), metadata=selected_metadata(before)))
        desired = current.update_node(replace(current.node("api-x"), metadata=selected_metadata(after)))
        return current, desired, (*participants, after), before, after

    def transition(self, current, desired):
        left, right = validate_graph(current), validate_graph(desired)
        left.require_valid()
        right.require_valid()
        return Deploy(left, right)

    def refused(self, current, desired, products):
        transition = self.transition(current, desired)
        plan = derive_activity_plan(transition, profile=PROFILE)
        self.assertTrue(plan.ready_for_execution, "counterexample must retain the valid Core image relation")
        self.assertIsNone(runtime_management_plan_profile(transition, registered_products=products))
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=PROFILE))

    def test_exact_active_pair_selects_profile_and_successor_material(self):
        current, desired, products, before, after = self.pair()
        transition = self.transition(current, desired)
        # Fresh preparation advances; explicitly recorded V1 still means V1.
        self.assertIs(runtime_management_plan_profile(transition, registered_products=products),
            retained_image_profile(self))
        plan = derive_activity_plan(transition, profile=PROFILE)
        self.assertTrue(plan.ready_for_execution)
        self.assertEqual(decode_stored_activity_plan(encode_stored_activity_plan(plan, profile=PROFILE)), (plan, PROFILE))
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=PROFILE))
        activity, = (value for value in plan.activities if type(value.operation) is ReconcileNode)
        context = _context(activity=replace(activity, dependencies=()), base_graph=current,
            desired_graph=desired, registered_products=products)
        context = replace(context, activity=activity, plan_record=replace(context.plan_record,
            plan=plan, derivation_profile=PROFILE))
        material, = runtime_effect_request_for_context(context).products
        self.assertEqual(material.reference, after.reference)
        self.assertEqual(material.product.image, after.descriptor_document.product.image)
        self.assertNotEqual(material.reference, before.reference)
        self.assertEqual(material.product.runtime_contract.configuration_artifacts,
            tuple(sorted(current.node("api-x").configuration_artifacts)))
        self.assertIsNone(material.pull_authority)
        for candidate in (ActivityPlan(()), replace(plan, activities=plan.activities[:-1])):
            self.assertTrue(runtime_management_execution_is_unsupported(current, desired, candidate,
                registered_products=products, derivation_profile=PROFILE))
        noop = self.transition(current, current)
        self.assertIs(runtime_management_plan_profile(noop, registered_products=products),
            PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1)

    def test_both_exact_registrations_must_be_available_and_active(self):
        current, desired, products, before, after = self.pair()
        for selected in (before, after):
            with self.subTest(selected=selected.reference.identity.key):
                self.refused(current, desired, tuple(value for value in products if value != selected))
                self.refused(current, desired, tuple(replace(value, status=RegisteredProductStatus.REVOKED)
                    if value == selected else value for value in products))
        node = desired.node("api-x")
        self.refused(current, desired.update_node(replace(node,
            metadata={**node.metadata, "product_descriptor_digest": "c" * 64})), products)

    def test_each_graph_image_must_match_its_selected_registered_document(self):
        current, desired, products, _, _ = self.pair()
        for side in (0, 1):
            with self.subTest(side=side):
                pair = [current, desired]
                node = pair[side].node("api-x")
                pair[side] = pair[side].update_node(replace(node, metadata={**node.metadata,
                    "oci_image": "ghcr.io/test/test-api-x@sha256:" + "c" * 64}))
                self.refused(*pair, products)

    def test_full_registered_contract_must_agree_beyond_selected_graph_slots(self):
        current, desired, products, before, after = self.pair()
        contract = before.descriptor_document.product.runtime_contract
        changed = replace(contract, configuration_artifacts=tuple(
            replace(value, content='{"mode":"different-default"}', source_digest=None)
            if value.artifact_id == "application" else value for value in contract.configuration_artifacts))
        incompatible = registered_successor(before, contract=changed)
        self.assertNotEqual(incompatible.reference, after.reference)
        self.assertNotEqual(incompatible.descriptor_document.product.runtime_contract, contract)
        self.assertEqual(current.node("api-x").configuration_artifacts, desired.node("api-x").configuration_artifacts)
        desired = desired.update_node(replace(desired.node("api-x"), metadata=selected_metadata(incompatible)))
        self.refused(current, desired, tuple(incompatible if value == after else value for value in products))


class RetainedImageIngressAdmissionTests(unittest.TestCase):
    pair = ManagedImageUpdateAdmissionTests.pair
    transition = ManagedImageUpdateAdmissionTests.transition

    def refused(self, current, desired, products):
        profile = retained_image_profile(self)
        transition = self.transition(current, desired)
        plan = derive_activity_plan(transition, profile=profile)
        self.assertTrue(plan.ready_for_execution,
            "registered counterexample must retain the valid Core image relation")
        self.assertIsNone(runtime_management_plan_profile(transition, registered_products=products))
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=profile))

    def test_exact_new_profile_derivation_wire_and_registered_material(self):
        profile = retained_image_profile(self)
        current, desired, products, before, after = self.pair()
        for left, right, selected in ((current, desired, after), (desired, current, before)):
            with self.subTest(selected=selected.reference.identity.key):
                transition = self.transition(left, right)
                self.assertIs(runtime_management_plan_profile(transition,
                    registered_products=products), profile)
                plan = derive_activity_plan(transition, profile=profile)
                self.assertEqual(plan, compile_retained_image_ingress_activity_plan(
                    transition.current, transition.desired))
                self.assertTrue(plan.activities)
                self.assertTrue(plan.ready_for_execution)
                self.assertNotEqual(plan, derive_activity_plan(transition, profile=PROFILE))
                wire = encode_stored_activity_plan(plan, profile=profile)
                self.assertEqual(wire["version"], 1)
                self.assertEqual(wire["derivation_profile"], profile.value)
                self.assertEqual(decode_stored_activity_plan(wire), (plan, profile))
                self.assertFalse(runtime_management_execution_is_unsupported(left, right, plan,
                    registered_products=products, derivation_profile=profile))
                activity, = (value for value in plan.activities if type(value.operation) is ReconcileNode)
                context = _context(activity=replace(activity, dependencies=()), base_graph=left,
                    desired_graph=right, registered_products=products)
                context = replace(context, activity=activity, plan_record=replace(context.plan_record,
                    plan=plan, derivation_profile=profile))
                material, = runtime_effect_request_for_context(context).products
                self.assertEqual(material.reference, selected.reference)
                self.assertEqual(material.product, selected.descriptor_document.product)
                self.assertIsNone(material.pull_authority)

    def test_exact_active_registration_image_and_full_contract_negative_laws(self):
        retained_image_profile(self)
        ManagedImageUpdateAdmissionTests.test_both_exact_registrations_must_be_available_and_active(self)
        ManagedImageUpdateAdmissionTests.test_each_graph_image_must_match_its_selected_registered_document(self)
        ManagedImageUpdateAdmissionTests.test_full_registered_contract_must_agree_beyond_selected_graph_slots(self)

    def test_recorded_profile_cannot_inherit_empty_fresh_teardown_or_unmanaged_exemptions(self):
        profile = retained_image_profile(self)
        current, desired, products, _, _ = self.pair()
        empty = DeploymentGraph("empty")
        unmanaged = compile_topology(DeploymentTopology("external-runtime", ExternalRuntime()))
        cases = ((current, current), (empty, desired), (current, empty),
            (empty, empty), (empty, unmanaged), (unmanaged, unmanaged))
        for left, right in cases:
            with self.subTest(left=left.name, right=right.name):
                transition = self.transition(left, right)
                for plan in (None, ActivityPlan(()), derive_activity_plan(transition, profile=profile)):
                    self.assertTrue(runtime_management_execution_is_unsupported(left, right, plan,
                        registered_products=products, derivation_profile=profile))
        self.assertIs(runtime_management_plan_profile(self.transition(current, current),
            registered_products=products), PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1)
        self.assertFalse(runtime_management_execution_is_unsupported(empty, empty, ActivityPlan(())))

    def test_new_profile_wire_remains_strict_and_action_marker_is_exact(self):
        from control_plane_kit_operations.plan_derivation import planning_derivation_matches_action
        profile = retained_image_profile(self)
        current, desired, _, _, _ = self.pair()
        plan = derive_activity_plan(self.transition(current, desired), profile=profile)
        wire = encode_stored_activity_plan(plan, profile=profile)
        for changed in ({**wire, "version": True}, {**wire, "version": 2},
                {**wire, "derivation_profile": profile}, {**wire, "derivation_profile": "unknown"},
                {**wire, "extra": "CANARY"}, {**wire, "plan": wire}):
            with self.subTest(keys=tuple(changed)), self.assertRaises(ValueError):
                decode_stored_activity_plan(changed)
        self.assertTrue(planning_derivation_matches_action(profile, {"derivation_profile": profile.value}))
        for evidence in ({}, {"derivation_profile": None}, {"derivation_profile": PROFILE.value},
                {"derivation_profile": profile}):
            self.assertFalse(planning_derivation_matches_action(profile, evidence))

    def test_recorded_profile_and_plan_substitution_refuse_without_reinterpreting_v1(self):
        profile = retained_image_profile(self)
        current, desired, products, _, _ = self.pair()
        transition = self.transition(current, desired)
        old = derive_activity_plan(transition, profile=PROFILE)
        new = derive_activity_plan(transition, profile=profile)
        self.assertNotEqual(old, new)
        for recorded, canonical, foreign in ((PROFILE, old, new), (profile, new, old)):
            with self.subTest(recorded=recorded):
                self.assertFalse(runtime_management_execution_is_unsupported(current, desired, canonical,
                    registered_products=products, derivation_profile=recorded))
                for candidate in (foreign, ActivityPlan(()),
                        replace(canonical, activities=canonical.activities[:-1])):
                    self.assertTrue(runtime_management_execution_is_unsupported(current, desired, candidate,
                        registered_products=products, derivation_profile=recorded))


def registered_bootstrap_graphs(test):
    from control_plane_kit_core.public_ingress import IngressAuthorityReference, NamedPublicIngress, PublicIngressTarget
    from control_plane_kit_core.topology.graph import Endpoint, LiteralAddress
    from control_plane_kit_core.types import Protocol

    _, graph, _, products = managed_update_graphs(test, workload_ids=("management-agent", "public-agent"))
    by_identity = {value.reference.identity.key: value for value in products}
    nodes = {key: replace(node, metadata=selected_metadata(by_identity[node.metadata["product_identity"]]))
             for key, node in graph.nodes.items()}
    # The two agents use the same registered product. The retained workload
    # serves HTTP and has no management surface before or after the change.
    plain = nodes.pop("connector")
    product = by_identity[plain.metadata["product_identity"]]
    agent = by_identity[nodes["public-agent"].metadata["product_identity"]].descriptor_document.product
    retained = registered_successor(product, contract=replace(product.descriptor_document.product.runtime_contract,
        sockets=agent.runtime_contract.sockets, provider_ports=agent.runtime_contract.provider_ports))
    nodes["workload"] = replace(plain, node_id="workload", block_spec=replace(plain.block_spec, role_id="workload"),
        sockets=agent.runtime_contract.sockets, endpoints={"http": Endpoint(LiteralAddress("http://workload:8000"), Protocol.HTTP)},
        metadata=selected_metadata(retained))
    management, = graph.public_ingresses
    runtime = replace(graph.runtimes["docker"], children=tuple(nodes))
    desired = replace(graph, nodes=nodes, runtimes={"docker": runtime}, public_ingresses=(
        replace(management, connector_node_id="management-agent"),
        NamedPublicIngress("app", IngressAuthorityReference("app-authority"), PublicIngressTarget("workload", "http"),
            "public-agent", "app.example.invalid")))
    current = replace(desired, nodes={"workload": nodes["workload"]}, public_ingresses=(),
        runtimes={"docker": replace(runtime, children=("workload",), management=None)})
    return current, desired, (*products, retained)


class ExistingRuntimeBootstrapExecutionBoundaryTests(unittest.TestCase):
    def test_approval_profile_never_admits_a_substituted_or_empty_worker_plan(self):
        current, desired, _, products = managed_update_graphs(self)
        profile = PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1
        transition = Deploy(validate_graph(current), validate_graph(desired))
        supported = derive_activity_plan(transition, profile=PlanDerivationProfile.MANAGED_UPDATE_V1)
        self.assertTrue(supported.ready_for_execution)
        for first, second, plan in ((current, desired, supported), (current, current, ActivityPlan(())),
                                    (DeploymentGraph("empty"), DeploymentGraph("empty"), None)):
            with self.subTest(activities=len(plan.activities) if plan else None):
                self.assertTrue(runtime_management_execution_is_unsupported(
                    first, second, plan, registered_products=products, derivation_profile=profile))

    def test_retained_bootstrap_requires_original_approved_plan_and_active_products(self):
        current, desired, products = registered_bootstrap_graphs(self)
        left, right = validate_graph(current), validate_graph(desired)
        left.require_valid()
        right.require_valid()
        profile = PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1
        transition = Deploy(left, right)
        self.assertEqual(runtime_management_plan_profile(transition, registered_products=products), profile)
        canonical = derive_activity_plan(transition, profile=profile)
        self.assertTrue(canonical.ready_for_execution)
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, canonical,
            registered_products=products, derivation_profile=profile))
        for available, approved, recorded in ((products[:-1], canonical, profile),
                (products, replace(canonical, activities=canonical.activities[:-1]), profile), (products, canonical, None)):
            self.assertTrue(runtime_management_execution_is_unsupported(current, desired, approved,
                registered_products=available, derivation_profile=recorded))

    def test_older_bootstrap_rows_require_registered_image_and_ingress_origin(self):
        from control_plane_kit_core.topology.graph import Endpoint, LiteralAddress
        from control_plane_kit_core.types import Protocol

        current, desired, products = registered_bootstrap_graphs(self)
        gateway = desired.node("gateway")
        profile = PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1
        for change in (replace(gateway, metadata={**gateway.metadata, "oci_image": "unregistered:fixture"}),
                replace(gateway, endpoints={"http": Endpoint(LiteralAddress("http://gateway:9999"), Protocol.HTTP)})):
            altered = desired.update_node(change)
            transition = Deploy(validate_graph(current), validate_graph(altered))
            plan = derive_activity_plan(transition, profile=profile)
            self.assertTrue(plan.ready_for_execution)
            self.assertTrue(runtime_management_execution_is_unsupported(current, altered, plan,
                registered_products=products, derivation_profile=profile))


class RetainedImageDeclaredChecksAdmissionTests(unittest.TestCase):
    def pair(self):
        from control_plane_kit_core.runtime_authority import (
            RuntimeAuthorityAccessDelivery, RuntimeAuthorityAccessDeliveryKind,
        )
        current, desired, products, old, new = ManagedImageUpdateAdmissionTests().pair()
        delivery = RuntimeAuthorityAccessDelivery(current.runtimes["docker"].authority_ref,
            RuntimeAuthorityAccessDeliveryKind.LOCAL_DOCKER_SOCKET_MOUNT)
        pair = tuple(graph.update_node(replace(graph.node("api-x"), runtime_authority_deliveries=(delivery,)))
            for graph in (current, desired))
        return *pair, products, old, new

    def test_registered_image_pair_with_retained_process_access_has_its_own_profile(self):
        current, desired, products, old, new = self.pair()
        transition = Deploy(validate_graph(current), validate_graph(desired))
        selected = runtime_management_plan_profile(transition, registered_products=products)
        self.assertEqual(getattr(selected, "value", None), "retained-image-declared-checks-v1")
        plan = derive_activity_plan(transition, profile=selected)
        self.assertTrue(plan.ready_for_execution)
        self.assertEqual(decode_stored_activity_plan(encode_stored_activity_plan(plan, profile=selected)),
            (plan, selected))
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=selected))
        for missing in (old, new):
            available = tuple(product for product in products if product != missing)
            with self.subTest(missing=missing.reference.identity.key):
                self.assertIsNone(runtime_management_plan_profile(transition, registered_products=available))
                self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
                    registered_products=available, derivation_profile=selected))
        for historical in (PROFILE, PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1):
            self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
                registered_products=products, derivation_profile=historical))

    def test_registered_successor_cannot_change_the_retained_tag_or_platform(self):
        from control_plane_kit_core.products import OciPlatform
        current, desired, products, _, new = self.pair()
        product = new.descriptor_document.product
        for image in (replace(product.image, tag="other-tag"),
                replace(product.image, platforms=(OciPlatform("linux", "s390x"),))):
            with self.subTest(image=image):
                upgraded = RegisteredProduct.from_document(workspace_id=new.workspace_id,
                    descriptor_document=ProductDescriptorCodec().encode_document(replace(product, image=image)),
                    source=InlineDescriptorSource(), imported_by="operator-a", imported_at=new.imported_at)
                changed = desired.update_node(replace(desired.node("api-x"), metadata=selected_metadata(upgraded)))
                transition = Deploy(validate_graph(current), validate_graph(changed))
                active = tuple(upgraded if row == new else row for row in products)
                profile = PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1
                plan = derive_activity_plan(transition, profile=profile)
                self.assertTrue(plan.ready_for_execution)
                self.assertIsNone(runtime_management_plan_profile(transition, registered_products=active))
                self.assertTrue(runtime_management_execution_is_unsupported(current, changed, plan,
                    registered_products=active, derivation_profile=profile))


class RetainedConfigurationAdmissionTests(unittest.TestCase):
    def registered_pair(self):
        from control_plane_kit_core.configuration import ConfigurationArtifactRequirement
        from control_plane_kit_core.environment import PublicStaticEnvironmentBinding

        current, _, products, old, unused = RetainedImageDeclaredChecksAdmissionTests().pair()
        product = old.descriptor_document.product
        contract = product.runtime_contract
        file = replace(APPLICATION, artifact_id="feature", target_path="/etc/application/feature.json")
        binding = PublicStaticEnvironmentBinding("APP_FEATURE_FILE", file.target_path)
        requirement = ConfigurationArtifactRequirement(file.artifact_id, file.target_path, file.media_type, file.file_mode)
        successor = replace(product, identity=replace(product.identity, contract_revision=2),
            runtime_contract=replace(contract, public_environment=(*contract.public_environment, binding),
                configuration_requirements=(*contract.configuration_requirements, requirement)))
        new = RegisteredProduct.from_document(workspace_id=old.workspace_id,
            descriptor_document=ProductDescriptorCodec().encode_document(successor),
            source=InlineDescriptorSource(), imported_by="operator-a", imported_at=old.imported_at)
        before = current.node("api-x")
        self.assertNotEqual((*before.public_environment, binding), new.descriptor_document.product.runtime_contract.public_environment)
        desired = current.update_node(replace(before, public_environment=(*before.public_environment, binding),
            configuration_artifacts=(*before.configuration_artifacts, file), metadata=selected_metadata(new)))
        return current, desired, tuple(p for p in products if p != unused) + (new,), old, new

    def test_same_image_registered_configuration_revision_is_selectable_and_canonical(self):
        current, desired, products, old, new = self.registered_pair()
        transition = Deploy(validate_graph(current), validate_graph(desired))
        profile = runtime_management_plan_profile(transition, registered_products=products)
        self.assertEqual(getattr(profile, "value", None), "retained-configuration-declared-checks-v1")
        plan = derive_activity_plan(transition, profile=profile)
        self.assertTrue(plan.ready_for_execution)
        self.assertEqual([a.operation.target.node_id for a in plan.activities if type(a.operation) is ReconcileNode],
            ["api-x"])
        self.assertEqual(decode_stored_activity_plan(encode_stored_activity_plan(plan, profile=profile)), (plan, profile))
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan, registered_products=products,
            derivation_profile=profile))
        for unavailable in (old, new):
            remaining = tuple(p for p in products if p != unavailable)
            self.assertIsNone(runtime_management_plan_profile(transition, registered_products=remaining))
            self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
                registered_products=remaining, derivation_profile=profile))
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, ActivityPlan(()),
            registered_products=products, derivation_profile=profile))
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1))

    def test_unregistered_configuration_cannot_be_added_to_the_same_catalog_entry(self):
        current, desired, products, _, _ = self.registered_pair()
        target = desired.node("api-x")
        desired = desired.update_node(replace(target, metadata=current.node("api-x").metadata))
        transition = Deploy(validate_graph(current), validate_graph(desired))
        self.assertIsNone(runtime_management_plan_profile(transition, registered_products=products))

    def test_same_image_does_not_authorize_other_catalog_changes(self):
        current, desired, products, _, new = self.registered_pair()
        product = new.descriptor_document.product
        # An image tag change is observable in the registered descriptor even
        # though the graph still pins the same registry, repository and digest.
        changed = replace(product, image=replace(product.image, tag="surprise"))
        altered = RegisteredProduct.from_document(workspace_id=new.workspace_id,
            descriptor_document=ProductDescriptorCodec().encode_document(changed),
            source=InlineDescriptorSource(), imported_by="operator-a", imported_at=new.imported_at)
        desired = desired.update_node(replace(desired.node("api-x"), metadata=selected_metadata(altered)))
        transition = Deploy(validate_graph(current), validate_graph(desired))
        available = tuple(p for p in products if p != new) + (altered,)
        profile = PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1
        plan = derive_activity_plan(transition, profile=profile)
        self.assertTrue(plan.ready_for_execution)
        self.assertIsNone(runtime_management_plan_profile(transition, registered_products=available))
        self.assertTrue(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=available, derivation_profile=profile))


class StatefulCredentialAdmissionTests(unittest.TestCase):
    profile = PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1

    def pair(self, *, mount_data=True):
        from control_plane_kit_core.lifecycle import ResourceLifecycle
        from control_plane_kit_core.products import RetainedDataMount
        from control_plane_kit_core.secret_selections import SecretVersionSelection
        from control_plane_kit_core.secrets import SecretFileDelivery, SecretReference, SecretUseIntent

        credential = SecretFileDelivery("/run/secrets/credentials.json", SecretReference("secret://provider/login"),
            SecretUseIntent.SECRETS_PROVIDER_CREDENTIALS_DOCUMENT)
        custody = SecretFileDelivery("/run/secrets/master.key", SecretReference("secret://provider/master"),
            SecretUseIntent.SECRETS_CUSTODY_ROOT_KEY)
        graph, _, _, catalog = managed_update_graphs(self, application_artifacts=(APPLICATION,),
            application_deliveries=(credential, custody))
        node = graph.node("api-x")
        original, = (p for p in catalog if p.reference.identity.key == node.metadata["product_identity"])
        product = original.descriptor_document.product
        lifecycle = ResourceLifecycle.owned_with_retained_data("store")
        contract = replace(product.runtime_contract, lifecycle=lifecycle,
            retained_data_mounts=(RetainedDataMount("store", "/var/lib/records"),) if mount_data else ())
        registered = RegisteredProduct.from_document(workspace_id=original.workspace_id,
            descriptor_document=ProductDescriptorCodec().encode_document(replace(product, runtime_contract=contract)),
            source=InlineDescriptorSource(), imported_by="operator-a", imported_at=original.imported_at)
        selections = tuple(SecretVersionSelection(d.reference, d.intent, "original") for d in (credential, custody))
        before = replace(node, lifecycle=lifecycle, metadata=selected_metadata(registered), secret_selections=selections)
        after = replace(before, secret_selections=tuple(replace(s, version_id="maintenance")
            if s.reference == credential.reference else s for s in before.secret_selections))
        products = tuple(registered if p == original else p for p in catalog)
        return graph.update_node(before), graph.update_node(after), products, registered

    def test_rotate_and_restore_admit_same_active_stateful_product_with_complete_mount_map(self):
        current, desired, products, registered = self.pair()
        for before, after in ((current, desired), (desired, current)):
            transition = Deploy(validate_graph(before), validate_graph(after))
            self.assertIs(runtime_management_plan_profile(transition, registered_products=products), self.profile)
            plan = derive_activity_plan(transition, profile=self.profile)
            self.assertTrue(plan.ready_for_execution)
            self.assertFalse(runtime_management_execution_is_unsupported(before, after, plan,
                derivation_profile=self.profile, registered_products=products))
            revoked = tuple(replace(p, status=RegisteredProductStatus.REVOKED) if p == registered else p for p in products)
            self.assertIsNone(runtime_management_plan_profile(transition, registered_products=revoked))
            self.assertTrue(runtime_management_execution_is_unsupported(before, after, plan,
                derivation_profile=self.profile, registered_products=revoked))

    def test_stateful_credential_replacement_refuses_unmapped_retained_data_at_both_admissions(self):
        before, after, products, _ = self.pair(mount_data=False)
        transition = Deploy(validate_graph(before), validate_graph(after))
        plan = derive_activity_plan(transition, profile=self.profile)
        self.assertTrue(plan.ready_for_execution, "the graph alone cannot prove the registered mount mapping")
        self.assertIsNone(runtime_management_plan_profile(transition, registered_products=products))
        self.assertTrue(runtime_management_execution_is_unsupported(before, after, plan,
            derivation_profile=self.profile, registered_products=products))

    def test_custody_rotation_and_unregistered_delivery_are_refused(self):
        from control_plane_kit_core.secrets import SecretUseIntent

        before, after, products, registered = self.pair()
        node = before.node("api-x")
        custody_change = replace(node, secret_selections=tuple(replace(s, version_id="another-key")
            if s.intent is SecretUseIntent.SECRETS_CUSTODY_ROOT_KEY else s for s in node.secret_selections))
        transition = Deploy(validate_graph(before), validate_graph(before.update_node(custody_change)))
        self.assertIsNone(runtime_management_plan_profile(transition, registered_products=products))

        # The graph can claim a valid rotation while pinning a product that
        # declares none of its deliveries. Both catalog consumers must refuse.
        product = registered.descriptor_document.product
        without = replace(product, runtime_contract=replace(product.runtime_contract, secret_deliveries=()))
        mismatch = RegisteredProduct.from_document(workspace_id=registered.workspace_id,
            descriptor_document=ProductDescriptorCodec().encode_document(without),
            source=InlineDescriptorSource(), imported_by="operator-a", imported_at=registered.imported_at)
        catalog = tuple(mismatch if p == registered else p for p in products)
        before, after = (g.update_node(replace(g.node("api-x"), metadata=selected_metadata(mismatch)))
            for g in (before, after))
        transition = Deploy(validate_graph(before), validate_graph(after))
        plan = derive_activity_plan(transition, profile=self.profile)
        self.assertTrue(plan.ready_for_execution)
        self.assertIsNone(runtime_management_plan_profile(transition, registered_products=catalog))
        self.assertTrue(runtime_management_execution_is_unsupported(before, after, plan,
            derivation_profile=self.profile, registered_products=catalog))


class PairedAccessRotationTests(unittest.TestCase):
    def test_one_reconciliation_for_paired_versions_both_directions(self):
        from control_plane_kit_core.secret_selections import SecretVersionSelection
        from control_plane_kit_core.secrets import SecretEnvironmentDelivery, SecretFileDelivery, SecretReference, SecretUseIntent

        intent = SecretUseIntent.APPLICATION_CONTROL_TOKEN
        login = SecretEnvironmentDelivery("ACCESS", SecretReference("secret://provider/access"), intent)
        policy = SecretFileDelivery("/run/secrets/policy", SecretReference("secret://provider/policy"), intent)
        graph, _, _, products = managed_update_graphs(self, application_artifacts=(APPLICATION,),
            application_deliveries=(login, policy))
        node = graph.node("api-x")
        registered, = (p for p in products if p.reference.identity.key == node.metadata["product_identity"])
        node = replace(node, metadata=selected_metadata(registered))
        old = tuple(SecretVersionSelection(d.reference, d.intent, "before") for d in (login, policy))
        new = tuple(replace(s, version_id="after") for s in old)
        before, after = (graph.update_node(replace(node, secret_selections=s)) for s in (old, new))
        for base, desired in ((before, after), (after, before)):
            transition = Deploy(validate_graph(base), validate_graph(desired))
            profile = runtime_management_plan_profile(transition, registered_products=products)
            self.assertIs(profile, PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1)
            plan = derive_activity_plan(transition, profile=profile)
            self.assertTrue(plan.ready_for_execution)
            self.assertEqual([a.operation.target.node_id for a in plan.activities
                              if type(a.operation) is ReconcileNode], ["api-x"])
            self.assertFalse(runtime_management_execution_is_unsupported(base, desired, plan,
                registered_products=products, derivation_profile=profile))
            self.assertTrue(runtime_management_execution_is_unsupported(base, desired, plan,
                registered_products=(), derivation_profile=profile))
