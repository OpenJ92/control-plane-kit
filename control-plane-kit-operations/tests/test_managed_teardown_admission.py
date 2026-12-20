"""Canonical teardown shape is support evidence, never execution authority."""
from dataclasses import replace
import unittest

from control_plane_kit_core.planning import ActivityPlan, NodeTarget, StopNode, StartNode, RemoveNodeResource, RiskLevel
from control_plane_kit_core.topology import validate_graph
from control_plane_kit_core.lifecycle import ResourcePersistence
from control_plane_kit_core.algebra import BlockSpec
from control_plane_kit_core.configuration import ConfigurationArtifact, ConfigurationMediaType
from control_plane_kit_core.secrets import SecretEnvironmentDelivery, SecretReference, SecretUseIntent
from control_plane_kit_core.secret_selections import SecretVersionSelection
from control_plane_kit_operations.deployment_transitions import Deploy
from control_plane_kit_operations.plan_derivation import derive_activity_plan
from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
from control_plane_kit_operations.products import RegisteredProductStatus
from control_plane_kit_operations.runtime_management_admission import runtime_management_execution_is_unsupported
from control_plane_kit_operations.runtime_effects import runtime_effect_request_for_context
from control_plane_kit_operations.workflows import InvalidOperationCommand
from control_plane_kit_operations.ingress_authorities import OwnedIngressResourceStatus
from tests.managed_teardown_fixture import PROFILE, managed_teardown
from tests.test_runtime_effect_translation import _context, _cloudflare_resource


class ManagedTeardownAdmissionTests(unittest.TestCase):
    def test_explicit_lifecycle_rederives_both_directions_with_active_products(self):
        from control_plane_kit_operations.plan_derivation import decode_stored_activity_plan, encode_stored_activity_plan
        from control_plane_kit_operations.runtime_management_admission import runtime_management_plan_profile

        graph, empty, _, products = managed_teardown(self, explicit=True)
        for base, target in ((empty, graph), (graph, empty)):
            transition = Deploy(validate_graph(base), validate_graph(target))
            self.assertIs(runtime_management_plan_profile(transition, registered_products=products), PROFILE)
            plan = derive_activity_plan(transition, profile=PROFILE)
            self.assertTrue(plan.ready_for_execution)
            stored = encode_stored_activity_plan(plan, profile=PROFILE)
            self.assertEqual(decode_stored_activity_plan(stored), (plan, PROFILE))
            def refused(candidate=plan, available=products, profile=PROFILE):
                return runtime_management_execution_is_unsupported(base, target, candidate,
                    registered_products=available, derivation_profile=profile)
            self.assertFalse(refused())
            altered = replace(plan, activities=tuple(replace(item, dependencies=()) for item in plan.activities))
            self.assertNotEqual(plan, altered)
            self.assertTrue(refused(altered))
            self.assertTrue(refused(profile=PlanDerivationProfile.STRUCTURAL_V1))
            for selected in products:
                with self.subTest(base=base.name, removed=selected.reference.identity.key):
                    self.assertTrue(refused(available=tuple(item for item in products if item != selected)),
                                    "missing selected registration was accepted")
                with self.subTest(base=base.name, revoked=selected.reference.identity.key):
                    revoked = replace(selected, status=RegisteredProductStatus.REVOKED)
                    self.assertTrue(refused(available=tuple(revoked if item == selected else item for item in products)))

    def test_explicit_teardown_preserves_the_registered_retained_mount_contract(self):
        from control_plane_kit_core.lifecycle import ResourceLifecycle
        from control_plane_kit_core.products import ProductDescriptorCodec, RetainedDataMount
        from control_plane_kit_operations.plan_derivation import decode_stored_activity_plan, encode_stored_activity_plan
        from control_plane_kit_operations.products import RegisteredProduct

        graph, empty, _, products = managed_teardown(self, explicit=True)
        member = graph.node("api")
        original, = (p for p in products if p.reference.identity.key == member.metadata["product_identity"])
        product = original.descriptor_document.product
        lifecycle = ResourceLifecycle.owned_with_retained_data("records")
        mounts = (RetainedDataMount("records", "/var/lib/records"),)

        def selected(retention, bindings):
            contract = replace(product.runtime_contract, lifecycle=retention, retained_data_mounts=bindings)
            document = ProductDescriptorCodec().encode_document(replace(product, runtime_contract=contract))
            registration = RegisteredProduct.from_document(workspace_id=original.workspace_id,
                descriptor_document=document, source=original.source,
                imported_by=original.imported_by, imported_at=original.imported_at)
            candidate = graph.update_node(replace(member, lifecycle=retention, metadata={**member.metadata,
                "product_descriptor_digest": registration.reference.descriptor_sha256.value}))
            return candidate, tuple(registration if p == original else p for p in products)

        current, available = selected(lifecycle, mounts)
        node = current.node("api")
        transition = Deploy(validate_graph(current), validate_graph(empty))
        plan = derive_activity_plan(transition, profile=PROFILE)
        self.assertTrue(plan.ready_for_execution)
        stored = encode_stored_activity_plan(plan, profile=PROFILE)
        self.assertEqual(decode_stored_activity_plan(stored), (plan, PROFILE))

        def refused(base=current, candidate=plan, catalogue=available):
            return runtime_management_execution_is_unsupported(base, empty, candidate,
                registered_products=catalogue, derivation_profile=PROFILE)

        self.assertFalse(refused())
        self.assertTrue(refused(catalogue=products))
        self.assertTrue(refused(catalogue=tuple(p for p in products if p != original)))
        self.assertTrue(refused(candidate=replace(plan, activities=plan.activities[:-1])))
        changed = current.update_node(replace(node, lifecycle=ResourceLifecycle.owned_with_retained_data("other")))
        changed_plan = derive_activity_plan(Deploy(validate_graph(changed), validate_graph(empty)), profile=PROFILE)
        self.assertTrue(changed_plan.ready_for_execution)
        self.assertTrue(refused(changed, changed_plan))
        for retention, bindings in ((lifecycle, ()),
                (ResourceLifecycle.owned_with_retained_data("records", "unmapped"), mounts)):
            with self.subTest(mounts=len(bindings)):
                # The registered digest, image and lifecycle all match the graph.
                base, catalogue = selected(retention, bindings)
                candidate = derive_activity_plan(Deploy(validate_graph(base), validate_graph(empty)), profile=PROFILE)
                self.assertTrue(candidate.ready_for_execution)
                self.assertTrue(refused(base, candidate, catalogue))

    def test_explicit_lifecycle_rejects_removal_of_registered_retained_compute(self):
        from control_plane_kit_core.products import ProductDescriptorCodec
        from control_plane_kit_operations.products import RegisteredProduct

        graph, empty, _, products = managed_teardown(self, explicit=True)
        member = graph.node("api")
        original, = (item for item in products if item.reference.identity.key == member.metadata["product_identity"])
        product = original.descriptor_document.product
        retained = replace(product.runtime_contract,
            lifecycle=replace(member.lifecycle, compute=ResourcePersistence.RETAINED))
        document = ProductDescriptorCodec().encode_document(replace(product, runtime_contract=retained))
        registration = RegisteredProduct.from_document(workspace_id=original.workspace_id,
            descriptor_document=document, source=original.source, imported_by=original.imported_by,
            imported_at=original.imported_at)
        available = tuple(registration if item == original else item for item in products)
        # The digest really selects the retained product, but the authored
        # instance still says its compute may be removed.
        candidate = graph.update_node(replace(member, metadata={**member.metadata,
            "product_descriptor_digest": registration.reference.descriptor_sha256.value}))
        for base, target in ((empty, candidate), (candidate, empty)):
            with self.subTest(base=base.name):
                plan = derive_activity_plan(Deploy(validate_graph(base), validate_graph(target)), profile=PROFILE)
                self.assertTrue(plan.ready_for_execution)
                self.assertTrue(runtime_management_execution_is_unsupported(base, target, plan,
                    registered_products=available, derivation_profile=PROFILE))

    def test_explicit_lifecycle_checks_each_pin_and_allows_instance_content(self):
        graph, empty, _, products = managed_teardown(self, explicit=True)
        gateway = graph.node("gateway")
        alternate = replace(gateway, configuration_artifacts=tuple(
            replace(artifact, content=artifact.content + "\n", source_digest=None)
            if artifact.artifact_id == "gateway-health-transit" else artifact
            for artifact in gateway.configuration_artifacts))
        self.assertNotEqual(alternate, gateway)
        connector = graph.node("connector")
        for node, unsupported in (
                (alternate, False),
                (replace(connector, metadata={}), True),
                (replace(connector, metadata={**connector.metadata, "product_descriptor_digest": "0" * 64}), True),
                (replace(connector, metadata={**connector.metadata, "oci_image": "unregistered:fixture"}), True)):
            candidate = graph.update_node(node)
            for base, target in ((empty, candidate), (candidate, empty)):
                with self.subTest(base=base.name, node=node.node_id, pins=tuple(node.metadata)):
                    plan = derive_activity_plan(Deploy(validate_graph(base), validate_graph(target)), profile=PROFILE)
                    self.assertTrue(plan.ready_for_execution)
                    self.assertIs(runtime_management_execution_is_unsupported(base, target, plan,
                        registered_products=products, derivation_profile=PROFILE), unsupported)

    def test_only_complete_canonical_profiled_teardown_is_supported(self):
        current, desired, plan, products = managed_teardown(self)
        def refused(base=current, target=desired, candidate=plan, profile=PROFILE, catalogue=products):
            return runtime_management_execution_is_unsupported(base, target, candidate,
                registered_products=catalogue, derivation_profile=profile)
        self.assertFalse(refused())
        for profile in (None, PlanDerivationProfile.STRUCTURAL_V1, PROFILE.value):
            with self.subTest(profile=profile): self.assertTrue(refused(profile=profile))
        first = plan.activities[0]
        for candidate in (ActivityPlan(()), ActivityPlan((replace(first, dependencies=()),)),
                replace(plan, activities=(replace(first, operation=StartNode(NodeTarget("api"))), *plan.activities[1:]))):
            with self.subTest(candidate=candidate): self.assertTrue(refused(candidate=candidate))
        self.assertTrue(refused(target=replace(desired, runtimes=current.runtimes)))
        self.assertTrue(refused(base=desired, target=current))
        node = current.node("api")
        malformed = replace(current, nodes={**current.nodes, "api": replace(node, metadata={"product_identity": "private-invalid"})})
        self.assertTrue(refused(base=malformed))
        omitted = replace(current, nodes={**current.nodes, "api": replace(node, block_spec=BlockSpec("api"))})
        omitted_plan = derive_activity_plan(Deploy(validate_graph(omitted), validate_graph(desired)), profile=PROFILE)
        self.assertTrue(refused(base=omitted, candidate=omitted_plan))

        retained = replace(current, nodes={**current.nodes, "api": replace(node,
            lifecycle=replace(node.lifecycle, compute=ResourcePersistence.RETAINED))})
        retained_plan = derive_activity_plan(Deploy(validate_graph(retained), validate_graph(desired)), profile=PROFILE)
        self.assertFalse(refused(base=retained, candidate=retained_plan))
        self.assertFalse(any(isinstance(value.operation, RemoveNodeResource) and value.operation.target.node_id == "api"
                             for value in retained_plan.activities))
        self.assertTrue(refused(base=retained, candidate=plan))

    def test_lowering_requires_the_complete_pinned_activity_not_only_its_id(self):
        current, desired, plan, products = managed_teardown(self)
        activity = next(value for value in plan.activities if isinstance(value.operation, StopNode)
                        and value.operation.target.node_id == "api")
        context = _context(activity=activity, base_graph=current, desired_graph=desired, registered_products=products)
        context = replace(context, plan_record=replace(context.plan_record, plan=plan, derivation_profile=PROFILE))
        request = runtime_effect_request_for_context(context)
        self.assertEqual(request.operation, activity.operation)
        self.assertEqual(request.products[0].node_id, "api")
        self.assertEqual(request.authority_ref, current.runtimes["docker"].authority_ref)
        for candidate in (replace(activity, operation=StopNode(NodeTarget("gateway"))),
                replace(activity, risk=RiskLevel.LOW), replace(activity, operation=StartNode(NodeTarget("api")))):
            with self.subTest(candidate=candidate), self.assertRaises(InvalidOperationCommand):
                runtime_effect_request_for_context(replace(context, activity=candidate))
        with self.assertRaises(InvalidOperationCommand):
            runtime_effect_request_for_context(replace(context,
                plan_record=replace(context.plan_record, derivation_profile=None)))

    def test_connector_cleanup_after_ingress_removal_needs_no_new_token_delivery(self):
        current, desired, plan, products = managed_teardown(self)
        removed = replace(_cloudflare_resource(), ingress_id="management",
            status=OwnedIngressResourceStatus.REMOVED, removed_at="2026-07-28T08:05:00Z", removed_by_run_id="run-remove")
        historical = SecretEnvironmentDelivery("AUDIT_TOKEN", SecretReference("secret://workspace-a/original"),
            SecretUseIntent.APPLICATION_CONTROL_TOKEN)
        configuration = (ConfigurationArtifact("audit", "/etc/cpk/audit.json",
            ConfigurationMediaType.JSON, '{"audit":true}'),)
        for slots in ((), (historical,)):
            base = replace(current, nodes={**current.nodes, "connector": replace(current.node("connector"),
                secret_deliveries=slots, configuration_artifacts=configuration,
                secret_selections=tuple(SecretVersionSelection(value.reference, value.intent,
                    "historical-version") for value in slots))})
            selected = derive_activity_plan(Deploy(validate_graph(base), validate_graph(desired)), profile=PROFILE)
            for kind in (StopNode, RemoveNodeResource):
                activity = next(value for value in selected.activities if isinstance(value.operation, kind)
                                and value.operation.target.node_id == "connector")
                # The older helper creates a singleton plan. Restore the actual
                # dependent activity together with its complete pinned plan.
                context = _context(activity=replace(activity, dependencies=()), base_graph=base, desired_graph=desired,
                    registered_products=products, ingress_resources=(removed,))
                context = replace(context, activity=activity,
                    plan_record=replace(context.plan_record, plan=selected, derivation_profile=PROFILE))
                request = runtime_effect_request_for_context(context)
                self.assertEqual(request.products[0].product.runtime_contract.secret_deliveries, slots)
                self.assertEqual(request.products[0].product.runtime_contract.configuration_artifacts, configuration)
                self.assertEqual(request.products[0].node_id, "connector")
