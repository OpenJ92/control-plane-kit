"""First callable edge on a retained workload, from a legacy route document."""
from dataclasses import replace
import unittest

import control_plane_kit_core as core
from control_plane_kit_core.capabilities import CapabilityName
from control_plane_kit_core.products import (
    ContainerServerProduct, OciImageReference, ProductIdentity, ProductInstanceConfiguration,
    ProductRuntimeContract, ProviderRuntimePort, instantiate_product,
)
from control_plane_kit_core.verification import VerificationPolicy
from control_plane_kit_core.environment import PublicStaticEnvironmentBinding
from control_plane_kit_core.topology import GraphDescriptorCodec, validate_graph
from control_plane_kit_core.topology.graph import Endpoint, LiteralAddress
from control_plane_kit_core.types import Protocol
from control_plane_kit_core.verification import HttpCheck, VerificationContract
from tests import test_management_bootstrap_planning as planning


class FirstManagementBindingTests(unittest.TestCase):
    def setUp(self):
        self.codec = GraphDescriptorCodec()
        self.fx = planning.ManagedDeclarationUpdateTests()

    def pair(self):
        _, desired = self.fx.pair()
        gateway = desired.node("gateway")
        control = Endpoint(LiteralAddress("http://gateway:8000"), Protocol.HTTP)
        desired = desired.update_node(replace(gateway, endpoints={**gateway.endpoints, "control": control}))
        peer = desired.node("peer")
        peer_doc = self.fx.wrapper_codec.decode_bytes(peer.configuration_artifacts[0].content.encode())
        dual = self.fx.wrapper_codec.decode_bytes(
            self.fx.artifact(desired, "workload", "receiver").content.encode())
        extra = replace(dual, target=replace(peer_doc.target, receiver_id="d" * 32,
            node_id=replace(peer_doc.target.node_id, value="other")))
        extra_file = replace(peer.configuration_artifacts[0],
            content=self.fx.wrapper_codec.encode_bytes(extra).decode(), source_digest=None)
        other = replace(peer, node_id="other", block_spec=replace(peer.block_spec, role_id="other",
            control_surfaces=(dual.declaration.surface,)),
            configuration_artifacts=(extra_file,),
            endpoints={"control": Endpoint(LiteralAddress("http://other:8000"), Protocol.HTTP)})
        runtime = desired.runtimes["runtime"]
        desired = replace(desired, nodes={**desired.nodes, "other": other},
            runtimes={"runtime": replace(runtime, children=(*runtime.children, "other"))})
        routes = self.fx.routes(desired)
        routes = replace(routes, targets=(*routes.targets, core.ReceiverManagementRouteBinding(
            "other-alias", extra.target, extra.declaration, "http://other:8000")))
        desired = self.fx.with_routes(desired, routes)
        node = desired.node("workload")
        greeting = PublicStaticEnvironmentBinding("GREETING", "Hello Jacob")
        receiver = self.fx.artifact(desired, "workload", "receiver")
        self.revisions = {}
        def instance(revision, contract, digit):
            product = ContainerServerProduct(ProductIdentity("examples", "receiver", revision),
                OciImageReference("registry.example.invalid", "apps/receiver", "sha256:" + digit * 64),
                contract)
            self.revisions[revision] = product
            block = instantiate_product(product, "workload", ProductInstanceConfiguration.from_contract(contract))
            topology = planning.topology()
            graph = planning.compile_topology(replace(topology, root=replace(topology.root,
                children=(*topology.root.children[:2], block))))
            return graph.node("workload")

        policy = VerificationPolicy(maximum_attempts=5)
        ordinary = ProductRuntimeContract(sockets=node.sockets,
            provider_ports=(ProviderRuntimePort("control", 8000),), public_environment=(greeting,),
            capabilities=(CapabilityName.HEALTH_CHECKABLE,),
            verification=VerificationContract(tuple(HttpCheck(check_id=kind, provider_socket="control",
                path="/health/" + kind, policy=policy) for kind in ("live", "ready"))))
        managed = replace(ordinary, verification=VerificationContract(),
            capabilities=node.block_spec.capabilities, control_surfaces=node.block_spec.control_surfaces,
            configuration_artifacts=(receiver,), public_environment=(*node.public_environment, greeting))
        old = instance(1, ordinary, "b")
        desired = desired.update_node(instance(2, managed, "a"))
        current = self.fx.with_routes(desired.update_node(old), replace(routes,
            targets=tuple(t for t in routes.targets if t.target_id != "retained-alias")))
        return current, desired

    def test_first_binding_predecessor_is_explicit_and_cannot_be_retargeted(self):
        from control_plane_kit_core import runtime_effects as effects
        from control_plane_kit_core.configuration_instances import ConfigurationInstanceRef, ConfigurationInstanceSelection
        from control_plane_kit_core.products import ProductDescriptorCodec, ProductReference
        from control_plane_kit_core.runtime_effect_observation import (
            runtime_effect_intent_for_request, runtime_effect_request_for_intent,
        )
        from tests.test_node_authority_delivery import AUTHORITY
        from tests.test_runtime_effects import _source
        current, desired = self.pair()
        def material(graph, revision):
            product = self.revisions[revision]
            node = graph.node("workload")
            reference = ProductReference.from_document(ProductDescriptorCodec().encode_document(product))
            return effects.RuntimeProductMaterial(node.node_id, node.runtime_id, reference, product,
                node.public_environment, node.socket_environment)
        old, new = material(current, 1), material(desired, 2)
        artifact, = new.product.runtime_contract.configuration_artifacts
        receiver = self.fx.wrapper_codec.decode_bytes(artifact.content.encode())
        source = replace(_source(), workspace_id=receiver.target.workspace_id.value)
        selection = ConfigurationInstanceSelection((ConfigurationInstanceRef(
            "new-file", source.workspace_id, new.runtime_id, new.node_id, artifact.artifact_id,
            artifact.target_path, artifact.media_type, artifact.file_mode, artifact.content_digest),))
        plan = self.fx.compile(current, self.codec.decode(self.authored_wire(desired)))
        step, = (s for s in plan.activities if isinstance(s.operation, planning.ReconcileNode)
                 and s.operation.target.node_id == new.node_id)
        request = effects.RuntimeEffectRequest(effect_id=source.intent_event_id,
            kind=effects.RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1, runtime_kind=effects.RuntimeKind.DOCKER,
            source=source, activity_id=step.activity_id, operation=step.operation, authority_ref=AUTHORITY,
            products=(new,), configuration_instances=selection)
        language = getattr(effects, "FirstBindingPredecessor", None)
        self.assertIsNotNone(language, "first binding needs an accepted fileless predecessor")
        args = dict(workspace_id=source.workspace_id, plan_id=source.plan_id,
            base_graph_id=source.base_graph_id, desired_graph_id=source.desired_graph_id,
            authority_ref=AUTHORITY, previous=old, desired=new, previous_instances=None,
            desired_instances=selection, prior_request_fingerprint="1"*64, current_realization_fingerprint="2"*64)
        binding = language.for_materials(**args)
        self.assertIsNone(binding.previous_instances)
        self.assertEqual(language.from_descriptor(binding.descriptor()), binding)
        bound = replace(request, configuration_predecessor=binding)
        self.assertEqual(runtime_effect_request_for_intent(runtime_effect_intent_for_request(bound),
            effect_id=request.effect_id), bound)
        for change in (dict(previous_instances=selection), dict(previous=new),
                       dict(desired=replace(new, node_id="other")), dict(current_realization_fingerprint="")):
            with self.assertRaises(effects.RuntimeEffectContractError):
                language.for_materials(**dict(args, **change))
        with self.assertRaises(effects.RuntimeEffectContractError):
            replace(bound, source=replace(source, plan_id="another-plan"))

    def test_gateway_preserves_registration_and_every_other_allocation(self):
        from control_plane_kit_core import runtime_effects as effects
        from control_plane_kit_core.configuration_instances import ConfigurationInstanceRef, ConfigurationInstanceSelection
        from control_plane_kit_core.products import ProductDescriptorCodec, ProductReference, ProductDescriptorDigest
        from tests.test_node_authority_delivery import AUTHORITY
        current, desired = self.pair()
        workspace = self.fx.routes(current).gateway_target.workspace_id.value
        gateway = current.node("gateway")
        contract = ProductRuntimeContract(sockets=gateway.sockets,
            provider_ports=(ProviderRuntimePort("control", 8000), ProviderRuntimePort("transit", 8001)),
            configuration_artifacts=gateway.configuration_artifacts,
            capabilities=gateway.block_spec.capabilities, control_surfaces=gateway.block_spec.control_surfaces,
            gateway_transit=gateway.block_spec.gateway_transit)
        product = replace(self.revisions[1], identity=ProductIdentity("examples", "gateway", 1),
            runtime_contract=contract)
        ref = ProductReference.from_document(ProductDescriptorCodec().encode_document(product))
        def material(graph):
            files = graph.node("gateway").configuration_artifacts
            resolved = replace(product, runtime_contract=replace(contract, configuration_artifacts=files))
            return effects.RuntimeProductMaterial("gateway", "runtime", ref, resolved)
        def selection(graph, name):
            return ConfigurationInstanceSelection(tuple(ConfigurationInstanceRef(
                name if f.artifact_id == "management-routes" else "same-" + f.artifact_id,
                workspace, "runtime", "gateway", f.artifact_id, f.target_path,
                f.media_type, f.file_mode, f.content_digest) for f in graph.node("gateway").configuration_artifacts))
        args = dict(workspace_id=workspace, plan_id="plan", base_graph_id="base", desired_graph_id="desired",
            authority_ref=AUTHORITY, previous=material(current), desired=material(desired),
            previous_instances=selection(current, "first"), desired_instances=selection(desired, "next"),
            prior_request_fingerprint="1"*64, current_realization_fingerprint="2"*64)
        binding = effects.FirstBindingPredecessor.for_materials(**args)
        self.assertEqual(effects.FirstBindingPredecessor.from_descriptor(binding.descriptor()), binding)
        other = replace(ref, descriptor_sha256=ProductDescriptorDigest("f"*64))
        for change in (dict(desired=replace(args["desired"], reference=other)),
                       dict(desired_instances=selection(desired, "first"))):
            with self.assertRaises(effects.RuntimeEffectContractError):
                effects.FirstBindingPredecessor.for_materials(**dict(args, **change))

    def authored_wire(self, desired):
        wire = self.codec.encode(desired)
        wire["management_edges"] = {
            alias: {"gateway": "gateway", "member": member, "socket": "control", "check": "readiness"}
            for alias, member in (("self", "gateway"), ("peer-alias", "peer"),
                                  ("other-alias", "other"), ("retained-alias", "workload"))}
        return wire

    def test_first_binding_adds_one_route_and_orders_only_the_required_work(self):
        current, desired = self.pair()
        legacy = self.codec.encode(current)
        self.assertNotIn("management_edges", legacy)
        self.assertEqual(self.codec.encode(self.codec.decode(legacy)), legacy)
        self.assertTrue(validate_graph(current).valid)
        self.assertTrue(validate_graph(desired).valid)
        self.assertFalse(self.fx.compile(current, desired).ready_for_execution)
        wire = self.authored_wire(desired)
        authored = self.codec.decode(wire)
        self.assertEqual(self.codec.encode(authored), wire)
        before = self.fx.routes(current).targets
        after = self.fx.routes(authored).targets
        self.assertEqual(len(before), 3)
        self.assertEqual(tuple(t for t in after if t.target_id != "retained-alias"), before)
        self.assertEqual(len(after), 4)
        plan = self.fx.compile(current, authored)
        self.assertTrue(plan.ready_for_execution)
        installs = {a.operation.target.node_id: a for a in plan.activities
                    if isinstance(a.operation, planning.ReconcileNode)}
        self.assertEqual(set(installs), {"workload", "gateway"})
        health, = [a for a in plan.activities if isinstance(a.operation, core.ObserveNodeHealth)]
        self.assertEqual(health.operation.node_id, "workload")
        self.assertEqual(health.operation.health_kind.value, "readiness")
        self.assertEqual(health.operation.provider_socket_name, "control")
        stages = {a.operation.stage: a for a in plan.activities
                  if isinstance(a.operation, core.ObserveManagementBootstrap)}
        chain = [installs["workload"], installs["gateway"], *(stages[s] for s in (
            core.ManagementBootstrapStage.GATEWAY_LOCAL_READY,
            core.ManagementBootstrapStage.CONNECTOR_CONNECTED,
            core.ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH)), health]
        for prior, later in zip(chain, chain[1:]):
            self.assertIn(prior.activity_id, planning.predecessors(plan, later))
        self.assertEqual(self.codec.encode(current), legacy)

    def test_repeat_graph_validation_decodes_each_public_configuration_once_in_scope(self):
        from unittest.mock import patch
        from control_plane_kit_core import receiver_configuration as config
        from control_plane_kit_core.receiver_management_routes import ReceiverManagementRoutesCodec
        _, desired = self.pair()
        wire = self.authored_wire(desired)
        expected = self.codec.decode(wire)
        receiver = self.fx.wrapper_codec.decode_bytes(
            desired.node("peer").configuration_artifacts[0].content.encode())
        scope = getattr(config, "receiver_decode_scope", None)
        self.assertIsNotNone(scope, "transaction-local receiver decoding is unavailable")
        wrapper = config.ReceiverNodeControlConfigurationCodec
        routes = ReceiverManagementRoutesCodec
        with patch.object(wrapper, "decode", autospec=True, side_effect=wrapper.decode) as members, \
             patch.object(routes, "decode", autospec=True, side_effect=routes.decode) as gateways:
            with scope(receiver.target.workspace_id.value):
                self.assertEqual(self.codec.decode(wire), expected)
                self.assertEqual(self.codec.decode(wire), expected)
                def valid_count(calls):
                    return sum("targets" in args.args[1] for args in calls.call_args_list)
                self.assertEqual((members.call_count, valid_count(gateways)), (4, 1))
                # Cached parsing must not mask a changed selection on the same socket.
                wire["management_edges"]["peer-alias"]["check"] = "liveness"
                with self.assertRaises(ValueError):
                    self.codec.decode(wire)
                wire["management_edges"]["peer-alias"]["check"] = "readiness"
            with scope(receiver.target.workspace_id.value):
                self.assertEqual(self.codec.decode(wire), expected)
                self.assertEqual((members.call_count, valid_count(gateways)), (8, 2))

    def test_explicit_predecessor_adds_only_one_edge_and_the_same_dependencies(self):
        from control_plane_kit_core.topology import AddedChange, StructuralField, diff_graphs
        current, desired = self.pair()
        authored = self.codec.decode(self.authored_wire(desired))
        wire = self.authored_wire(current)
        del wire["management_edges"]["retained-alias"]
        explicit = self.codec.decode(wire)
        changes = diff_graphs(validate_graph(explicit), validate_graph(authored)).changes
        edge, = [item for item in changes if getattr(item.subject, "field", None) is StructuralField.MANAGEMENT_EDGE]
        self.assertIsInstance(edge, AddedChange)
        self.assertEqual(edge.subject.key, "retained-alias")
        self.assertTrue(self.fx.compile(explicit, authored).ready_for_execution)

    def retained_ingress(self, current, desired):
        pair = validate_graph(current), validate_graph(desired)
        for graph in pair:
            graph.require_valid()
        compiler = getattr(core, "compile_retained_management_ingress_activity_plan", None)
        self.assertTrue(callable(compiler), "missing retained management ingress compiler")
        return compiler(*pair)

    def assert_ingress_proof(self, current, desired, expected_members):
        graph = self.retained_ingress(current, desired)
        self.assertTrue(graph.ready_for_execution)
        old = self.fx.compile(current, desired)
        self.assertTrue(old.ready_for_execution)
        stage = core.ManagementBootstrapStage
        def stages(plan):
            return {a.operation.stage: a for a in plan.activities
                    if isinstance(a.operation, core.ObserveManagementBootstrap)}
        self.assertIn(stage.GATEWAY_LOCAL_READY, stages(old))
        by_stage = stages(graph)
        self.assertEqual(set(by_stage), {stage.CONNECTOR_CONNECTED,
            stage.AUTHENTICATED_MANAGEMENT_PATH, stage.GATEWAY_INGRESS_READY})
        connected = by_stage[stage.CONNECTOR_CONNECTED]
        path = by_stage[stage.AUTHENTICATED_MANAGEMENT_PATH]
        ready = by_stage[stage.GATEWAY_INGRESS_READY]
        self.assertEqual(ready.operation, replace(stages(old)[stage.GATEWAY_LOCAL_READY].operation,
            stage=stage.GATEWAY_INGRESS_READY))
        gateway, = (a for a in graph.activities if isinstance(a.operation, planning.ReconcileNode)
                    and a.operation.target.node_id == "gateway")
        for before, after in ((gateway, connected), (connected, path), (path, ready)):
            self.assertIn(before.activity_id, planning.predecessors(graph, after))
        health = {a.operation.node_id: a for a in graph.activities if isinstance(a.operation, core.ObserveNodeHealth)}
        self.assertEqual(set(health), expected_members)
        for item in health.values():
            self.assertIn(ready.activity_id, planning.predecessors(graph, item))
            self.assertEqual(item.operation.target, ready.operation.target)
        for item in old.activities:
            if item != stages(old)[stage.GATEWAY_LOCAL_READY]:
                self.assertEqual(graph.activity(item.activity_id).operation, item.operation)
        codec = planning.ActivityPlanDescriptorCodec()
        self.assertEqual(codec.decode(codec.encode(graph)), graph)
        self.assertEqual(self.fx.compile(current, desired), old)
        return graph

    def test_retained_ingress_proves_updated_routes_for_legacy_and_explicit_origins(self):
        current, desired = self.pair()
        wire = self.authored_wire(current)
        del wire["management_edges"]["retained-alias"]
        authored = self.codec.decode(self.authored_wire(desired))
        for origin in (current, self.codec.decode(wire)):
            with self.subTest(explicit=bool(origin.management_edges)):
                plan = self.assert_ingress_proof(origin, authored, {"workload"})
                installs = {a.operation.target.node_id: a for a in plan.activities
                            if isinstance(a.operation, planning.ReconcileNode)}
                self.assertIn(installs["workload"].activity_id, planning.predecessors(plan, installs["gateway"]))

    def test_retained_ingress_orders_peer_checks_on_add_and_before_removal(self):
        before, added, removed = planning.managed_update_graphs()
        self.assert_ingress_proof(before, added, {"workload", "added-workload"})
        plan = self.assert_ingress_proof(added, removed, {"workload"})
        stop, = (a for a in plan.activities if isinstance(a.operation, planning.StopNode))
        check, = (a for a in plan.activities if isinstance(a.operation, core.ObserveNodeHealth))
        self.assertIn(check.activity_id, planning.predecessors(plan, stop))

    def test_retained_ingress_requires_a_callable_gateway_self_route(self):
        current, desired = self.pair()
        before = self.authored_wire(current)
        del before["management_edges"]["retained-alias"]

        def membership_only(wire):
            graph = self.codec.decode(wire)
            routes = self.fx.routes(graph)
            graph = replace(graph, management_edges=tuple(
                replace(edge, socket=None, check=None) if edge.member == "gateway" else edge
                for edge in graph.management_edges))
            return self.fx.with_routes(graph, replace(routes, targets=tuple(
                route for route in routes.targets if route.target_id != "self")))

        old = membership_only(before)
        new = membership_only(self.authored_wire(desired))
        self.assertTrue(self.fx.compile(old, new).ready_for_execution)
        self.assertFalse(self.retained_ingress(old, new).ready_for_execution)

    def test_retained_ingress_refuses_other_authority_connector_or_ingress(self):
        from control_plane_kit_core.runtime_authority import RuntimeAuthorityReference
        current, desired = self.pair()
        desired = self.codec.decode(self.authored_wire(desired))
        ingress, = desired.public_ingresses
        connector = desired.node(ingress.connector_node_id)
        for changed in (
            replace(desired, runtimes={"runtime": replace(desired.runtimes["runtime"],
                authority_ref=RuntimeAuthorityReference("changed-authority"))}),
            desired.update_node(replace(connector, metadata={**connector.metadata, "revision": "changed"})),
            replace(desired, public_ingresses=(replace(ingress, hostname="other.example.invalid"),)),
        ):
            self.assertFalse(self.retained_ingress(current, changed).ready_for_execution)

    def test_whole_teardown_preserves_the_complete_resource_plan_for_explicit_edges(self):
        from control_plane_kit_core.topology import RemovedChange, StructuralField, diff_graphs

        empty = validate_graph(planning.empty())
        for count, graph in enumerate(self.pair(), 3):
            with self.subTest(bindings=count):
                application = planning.NamedPublicIngress("application",
                    planning.IngressAuthorityReference("application-authority"),
                    planning.PublicIngressTarget("workload", "control"), "other",
                    "application.example.invalid")
                legacy = replace(graph, public_ingresses=(*graph.public_ingresses, application))
                wire = self.authored_wire(legacy)
                if count == 3:
                    del wire["management_edges"]["retained-alias"]
                current = validate_graph(self.codec.decode(wire))
                current.require_valid()
                changes = diff_graphs(current, empty).changes
                removed = {c.subject.key for c in changes if isinstance(c, RemovedChange)
                           and getattr(c.subject, "field", None) is StructuralField.MANAGEMENT_EDGE}
                self.assertEqual(removed, set(wire["management_edges"]))
                expected = core.compile_graph_activity_plan(validate_graph(legacy), empty)
                self.assertTrue(expected.ready_for_execution)
                self.assertEqual(len(expected.activities), 14)
                plan = core.compile_graph_activity_plan(current, empty)
                reviews = [a.operation for a in plan.activities if isinstance(a.operation, planning.ReviewChange)]
                self.assertTrue(plan.ready_for_execution, reviews)
                self.assertEqual(plan, expected)
                self.assertEqual(self.codec.encode(current.graph), wire)

    def test_whole_teardown_preserves_retained_data_and_removes_only_compute_and_ingress(self):
        from control_plane_kit_core.lifecycle import ResourceLifecycle
        from control_plane_kit_core.planning import (
            RemoveNodeResource, RemovePublicIngress, RemoveRuntimeResource, StopNode, StopRuntime,
        )
        from control_plane_kit_core.topology import RemovedChange, StructuralField, diff_graphs

        _, legacy = self.pair()
        empty = validate_graph(planning.empty())
        for name in ("peer", "other"):
            legacy = legacy.update_node(replace(legacy.node(name),
                lifecycle=ResourceLifecycle.owned_with_retained_data(name + "-records")))
            wire = self.authored_wire(legacy)
            current = validate_graph(self.codec.decode(wire))
            current.require_valid()
            expected = core.compile_graph_activity_plan(validate_graph(legacy), empty)
            self.assertTrue(expected.ready_for_execution)
            plan = core.compile_graph_activity_plan(current, empty)
            with self.subTest(added=name):
                self.assertTrue(plan.ready_for_execution)
                self.assertEqual(plan, expected)
                self.assertEqual({a.operation.target.node_id for a in plan.activities
                    if isinstance(a.operation, RemoveNodeResource)}, set(legacy.nodes))
                self.assertEqual({type(a.operation) for a in plan.activities},
                    {StopNode, RemoveNodeResource, RemovePublicIngress, StopRuntime, RemoveRuntimeResource})
                self.assertEqual(self.codec.encode(current.graph), wire)
                self.assertEqual({c.subject.key for c in diff_graphs(current, empty).changes
                    if isinstance(c, RemovedChange) and getattr(c.subject, "field", None)
                    is StructuralField.MANAGEMENT_EDGE}, set(wire["management_edges"]))

    def test_teardown_refuses_retained_compute_foreign_resources_and_unsupported_data(self):
        from control_plane_kit_core.lifecycle import DataResourceSpec, ResourceLifecycle, ResourceOwnership, ResourcePersistence
        from control_plane_kit_core.public_ingress import PublicIngressLifecycle

        _, graph = self.pair()
        current = self.codec.decode(self.authored_wire(graph))
        runtime = current.runtimes["runtime"]
        ingress, = current.public_ingresses
        retained = ResourceLifecycle(ResourceOwnership.OWNED, ResourcePersistence.RETAINED)
        cases = {
            "runtime": replace(current, runtimes={"runtime": replace(runtime, lifecycle=retained)}),
            "gateway": current.update_node(replace(current.node("gateway"), lifecycle=ResourceLifecycle.external())),
            "member": current.update_node(replace(current.node("workload"), lifecycle=retained)),
            "attached": current.update_node(replace(current.node("peer"), lifecycle=ResourceLifecycle.attached())),
            "runtime-data": replace(current, runtimes={"runtime": replace(runtime,
                lifecycle=ResourceLifecycle.owned_with_retained_data("state"))}),
            "mixed-data": current.update_node(replace(current.node("peer"),
                lifecycle=ResourceLifecycle(ResourceOwnership.OWNED, ResourcePersistence.EPHEMERAL,
                    (DataResourceSpec("records"), DataResourceSpec("cache", ResourcePersistence.EPHEMERAL))))),
            "ingress": replace(current, public_ingresses=(replace(ingress, lifecycle=PublicIngressLifecycle.EXTERNAL),)),
        }
        for reason, before in cases.items():
            with self.subTest(reason=reason):
                plan = core.compile_graph_activity_plan(validate_graph(before), validate_graph(planning.empty()))
                self.assertFalse(plan.ready_for_execution)

    def test_edge_deletion_requires_whole_teardown(self):
        ordinary, managed = self.pair()
        current = self.codec.decode(self.authored_wire(managed))
        runtime = replace(ordinary.runtimes["runtime"], children=("workload",), management=None)
        private = replace(ordinary, runtimes={"runtime": runtime}, nodes={"workload": ordinary.node("workload")},
                          public_ingresses=())
        for desired in (managed, private):
            plan = core.compile_graph_activity_plan(validate_graph(current), validate_graph(desired))
            self.assertFalse(plan.ready_for_execution)

    def bootstrap_pair(self):
        from control_plane_kit_core.runtime_authority import RuntimeAuthorityReference

        base, _ = self.pair()
        runtime = replace(base.runtimes["runtime"], authority_ref=RuntimeAuthorityReference("test-docker"))
        management = replace(base.public_ingresses[0], connector_node_id="peer")
        application = planning.NamedPublicIngress("application",
            planning.IngressAuthorityReference("application-authority"),
            planning.PublicIngressTarget("workload", "control"), "other", "application.example.invalid")
        wire = self.authored_wire(replace(base, runtimes={"runtime": runtime},
                                         public_ingresses=(management, application)))
        del wire["management_edges"]["retained-alias"]
        desired = self.codec.decode(wire)
        retained = tuple(n for n in runtime.children if n in ("workload", "connector"))
        current = replace(base, nodes={n: base.node(n) for n in retained}, public_ingresses=(),
                          runtimes={"runtime": replace(runtime, management=None, children=retained)})
        return current, desired

    def test_bootstrap_consumes_only_the_new_infrastructure_bindings(self):
        before, after = self.bootstrap_pair()
        compile_pair = planning.ExistingRuntimeBootstrapTests().compile
        legacy = compile_pair(before, replace(after, management_edges=()))
        self.assertTrue(legacy.ready_for_execution)
        plan = compile_pair(before, after)
        self.assertTrue(plan.ready_for_execution)
        self.assertEqual(len(plan.activities), 10)
        starts = {a.operation.target.node_id for a in plan.activities if isinstance(a.operation, planning.StartNode)}
        self.assertEqual(starts, {"gateway", "peer", "other"})
        application, = [a for a in plan.activities if isinstance(a.operation, planning.AllocatePublicIngress)
                        and a.operation.target.ingress_id == "application"]
        path = planning.predecessors(plan, application)
        checks = [a for a in plan.activities if isinstance(a.operation, core.ObserveManagementBootstrap)]
        self.assertEqual(len(checks), 3)
        self.assertTrue(all(a.activity_id in path for a in checks))
        peer, = [a for a in plan.activities if isinstance(a.operation, core.ObserveNodeHealth)
                 and a.operation.node_id == "peer"]
        self.assertIn(peer.activity_id, path)
        self.assertFalse(core.compile_graph_activity_plan(validate_graph(before), validate_graph(after)).ready_for_execution)

    def fresh_infrastructure(self, after):
        members = ("gateway", "peer", "other")
        return replace(after, nodes={n: after.node(n) for n in members},
                        runtimes={"runtime": replace(after.runtimes["runtime"], children=members)},
                        public_ingresses=tuple(i for i in after.public_ingresses if i.connector_node_id == "peer"))

    def test_bootstrap_needs_a_callable_gateway_self_route(self):
        before, after = self.bootstrap_pair()
        routes = self.fx.routes(after)
        without_self = self.fx.with_routes(after, replace(routes, targets=tuple(
            route for route in routes.targets if route.target_id != "self")))
        member_only = replace(without_self, management_edges=tuple(
            replace(edge, socket=None, check=None) if edge.edge_id == "self" else edge
            for edge in after.management_edges))
        member_only = self.codec.decode(self.codec.encode(member_only))
        with self.subTest(start="retained"):
            self.assertFalse(planning.ExistingRuntimeBootstrapTests().compile(before, member_only).ready_for_execution)
        with self.subTest(start="fresh"):
            fresh = validate_graph(self.fresh_infrastructure(member_only))
            self.assertFalse(core.compile_graph_activity_plan(validate_graph(planning.empty()), fresh).ready_for_execution)

    def test_fresh_management_bindings_preserve_bootstrap_and_independent_review(self):
        _, after = self.bootstrap_pair()
        empty = validate_graph(planning.empty())
        # The unwrapped pair still needs a separate verification decision on a direct start.
        self.assertFalse(core.compile_graph_activity_plan(empty, validate_graph(after)).ready_for_execution)
        fresh = self.fresh_infrastructure(after)
        legacy = core.compile_graph_activity_plan(empty, validate_graph(replace(fresh, management_edges=())))
        self.assertTrue(legacy.ready_for_execution)
        plan = core.compile_graph_activity_plan(empty, validate_graph(fresh))
        self.assertTrue(plan.ready_for_execution)
        checks = [a for a in plan.activities if isinstance(a.operation, core.ObserveManagementBootstrap)]
        self.assertEqual(len(checks), 3)
        health = [a for a in plan.activities if isinstance(a.operation, core.ObserveNodeHealth)]
        self.assertEqual({a.operation.node_id for a in health}, {"peer", "other"})
        for observation in health:
            self.assertTrue(all(a.activity_id in planning.predecessors(plan, observation) for a in checks))

    def test_bootstrap_cannot_add_a_retained_member_or_substitute_liveness(self):
        before, after = self.bootstrap_pair()
        compile_pair = planning.ExistingRuntimeBootstrapTests().compile
        wire = self.codec.encode(after)
        wire["management_edges"]["extra"] = {"gateway": "gateway", "member": "workload"}
        self.assertFalse(compile_pair(before, self.codec.decode(wire)).ready_for_execution)
        wire = self.codec.encode(after)
        wire["management_edges"]["other-alias"]["check"] = "liveness"
        self.assertFalse(compile_pair(before, self.codec.decode(wire)).ready_for_execution)

    def test_selected_check_change_at_same_socket_is_visible_and_needs_review(self):
        from control_plane_kit_core.topology import ModifiedChange, StructuralField, diff_graphs
        _, desired = self.pair()
        wire = self.authored_wire(desired)
        authored = self.codec.decode(wire)
        wire["management_edges"]["retained-alias"]["check"] = "liveness"
        changed = self.codec.decode(wire)
        edit, = diff_graphs(validate_graph(authored), validate_graph(changed)).changes
        self.assertIsInstance(edit, ModifiedChange)
        self.assertIs(edit.subject.field, StructuralField.MANAGEMENT_EDGE)
        self.assertEqual(edit.subject.key, "retained-alias")
        self.assertEqual(self.fx.routes(authored), self.fx.routes(changed))
        self.fx.refused(authored, changed)
        from control_plane_kit_core.topology import management_ingress_for_health_read
        from control_plane_kit_core.node_control import NodeHealthReadKind
        from control_plane_kit_core.runtime_management import RuntimeManagementError
        management_ingress_for_health_read(validate_graph(authored), "workload", "control", NodeHealthReadKind.READINESS)
        with self.assertRaises(RuntimeManagementError):
            management_ingress_for_health_read(validate_graph(authored), "workload", "control", NodeHealthReadKind.LIVENESS)

    def test_first_receiver_cannot_discard_an_independent_probe(self):
        current, desired = self.pair()
        authored = self.codec.decode(self.authored_wire(desired))
        old = current.node("workload")
        live, ready = old.block_spec.verification.checks
        for checks in ((live, replace(ready, expected_body_sha256="f" * 64)),
                       (live, replace(ready, path="/inventory")),
                       (live, ready, replace(ready, check_id="other", path="/other"))):
            with self.subTest(checks=checks):
                previous = replace(old, block_spec=replace(old.block_spec, verification=VerificationContract(checks)))
                self.fx.refused(current.update_node(previous), authored)

    def test_legacy_transition_must_preserve_the_retained_peers_readiness_check(self):
        current, desired = self.pair()
        wire = self.authored_wire(desired)
        wire["management_edges"]["other-alias"]["check"] = "liveness"
        changed = self.codec.decode(wire)
        self.assertEqual(self.fx.routes(desired), self.fx.routes(changed))
        self.fx.refused(current, changed)

    def test_capability_metadata_must_follow_each_product_contract(self):
        current, desired = self.pair()
        authored = self.codec.decode(self.authored_wire(desired))
        before, after = current.node("workload"), authored.node("workload")
        self.assertNotEqual(before.metadata["capabilities"], after.metadata["capabilities"])
        for update in ({"capabilities": before.metadata["capabilities"]}, {"extra": True}):
            wrong = replace(after, metadata={**after.metadata, **update})
            self.fx.refused(current, authored.update_node(wrong))
        stale = replace(before, metadata={**before.metadata, "capabilities": after.metadata["capabilities"]})
        self.fx.refused(current.update_node(stale), authored)

    def test_member_without_a_call_has_no_route_and_no_new_start_dependency(self):
        current, desired = self.pair()
        wire = self.authored_wire(desired)
        wire["management_edges"]["observer"] = {"gateway": "gateway", "member": "connector"}
        graph = self.codec.decode(wire)
        self.assertEqual(self.fx.routes(graph), self.fx.routes(desired))
        self.assertEqual(self.codec.encode(graph), wire)
        self.assertFalse(self.fx.compile(current, graph).ready_for_execution)

    def test_inconsistent_management_edges_are_rejected_at_the_graph_boundary(self):
        from control_plane_kit_core.topology import GraphDescriptorError
        _, desired = self.pair()
        for edit in ({"gateway": "peer"}, {"member": "missing"}, {"check": "undeclared"},
                     {"socket": "absent"}, {"token": "forbidden"}, {"member": "peer"}):
            with self.subTest(edit=edit):
                wire = self.authored_wire(desired)
                wire["management_edges"]["retained-alias"].update(edit)
                with self.assertRaises(GraphDescriptorError):
                    self.codec.decode(wire)
        wire = self.authored_wire(desired)
        del wire["management_edges"]["peer-alias"]
        with self.assertRaises(GraphDescriptorError):
            self.codec.decode(wire)

    def test_rendering_ignores_old_route_file_and_refuses_unrelated_edits(self):
        from control_plane_kit_core.topology import render_management_routes
        current, desired = self.pair()
        authored = self.codec.decode(self.authored_wire(desired))
        old_file = self.fx.artifact(current, "gateway", "management-routes")
        stale = self.fx.with_artifact(authored, "gateway", "management-routes", old_file)
        self.assertEqual(render_management_routes(stale, "gateway"), self.fx.routes(desired))
        self.assertFalse(validate_graph(stale).valid)
        workload = authored.node("workload")
        changed = tuple(replace(item, value="different") if item.name == "GREETING" else item
                        for item in workload.public_environment)
        self.fx.refused(current, authored.update_node(replace(workload, public_environment=changed)))
        self.fx.refused(authored, current)

    def test_same_receiver_image_update_preserves_the_route(self):
        current, desired = self.pair()
        graph = self.codec.decode(self.authored_wire(desired))
        node = graph.node("workload")
        newer = graph.update_node(replace(node, metadata={**node.metadata,
            "product_identity": "examples/receiver/3", "product_descriptor_digest": "3" * 64,
            "oci_image": "registry.example.invalid/apps/receiver@sha256:" + "c" * 64}))
        self.assertTrue(self.fx.compile(graph, newer).ready_for_execution)
        self.assertEqual(self.fx.routes(graph), self.fx.routes(newer))
