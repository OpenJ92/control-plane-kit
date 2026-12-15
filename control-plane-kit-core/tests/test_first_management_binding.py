"""First callable edge on a retained workload, from a legacy route document."""
from dataclasses import replace
import unittest

import control_plane_kit_core as core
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
        extra = replace(peer_doc, target=replace(peer_doc.target, receiver_id="d" * 32,
            node_id=replace(peer_doc.target.node_id, value="other")))
        extra_file = replace(peer.configuration_artifacts[0],
            content=self.fx.wrapper_codec.encode_bytes(extra).decode(), source_digest=None)
        other = replace(peer, node_id="other", block_spec=replace(peer.block_spec, role_id="other"),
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
        node = replace(node, configuration_artifacts=(receiver,),
            public_environment=(*node.public_environment, greeting))
        desired = desired.update_node(node)
        old = replace(node, configuration_artifacts=(), public_environment=(greeting,),
            block_spec=replace(node.block_spec, capabilities=(), control_surfaces=(),
                verification=VerificationContract((HttpCheck(check_id="ready",
                    provider_socket="control", path="/ready"),))),
            metadata={**node.metadata, "product_identity": "examples/receiver/1",
                "product_descriptor_digest": "1" * 64,
                "oci_image": "registry.example.invalid/apps/receiver@sha256:" + "b" * 64})
        current = self.fx.with_routes(desired.update_node(old), replace(routes,
            targets=tuple(t for t in routes.targets if t.target_id != "retained-alias")))
        return current, desired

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
        stages = {a.operation.stage: a for a in plan.activities
                  if isinstance(a.operation, core.ObserveManagementBootstrap)}
        chain = [installs["workload"], installs["gateway"], *(stages[s] for s in (
            core.ManagementBootstrapStage.GATEWAY_LOCAL_READY,
            core.ManagementBootstrapStage.CONNECTOR_CONNECTED,
            core.ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH)), health]
        for prior, later in zip(chain, chain[1:]):
            self.assertIn(prior.activity_id, planning.predecessors(plan, later))
        self.assertEqual(self.codec.encode(current), legacy)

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
