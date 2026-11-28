"""#2134. Approved identity and prior installation evidence survive the effect boundary."""
from dataclasses import replace
import unittest

import rfc8785

from control_plane_kit_core import runtime_effects
from control_plane_kit_core.planning import NodeTarget, ReconcileNode, StartNode
from control_plane_kit_core.products import ProductDescriptorDigest
from control_plane_kit_core.runtime_effect_observation import (
    RuntimeEffectObservationRequest, runtime_effect_intent_fingerprint, runtime_effect_intent_for_request,
    runtime_effect_request_for_intent,
)
from control_plane_kit_core.types import RuntimeKind
from tests.test_configuration_effect_contract import selected_request
from tests.test_node_authority_delivery import AUTHORITY, DELIVERY


def image_transition():
    request = selected_request(ReconcileNode(NodeTarget("api")))
    old = replace(request.products[0], runtime_authority_deliveries=(DELIVERY,))
    identity = replace(old.reference.identity, contract_revision=2)
    new = replace(old, reference=replace(old.reference, identity=identity, descriptor_sha256=ProductDescriptorDigest("c"*64)),
        product=replace(old.product, identity=identity, image=replace(old.product.image, digest="sha256:"+"d"*64,
            provenance={"source-commit":"e"*40})))
    request = replace(request, products=(new,), authority_ref=AUTHORITY, authority_deliveries=(DELIVERY,))
    args = dict(workspace_id=request.source.workspace_id, plan_id=request.source.plan_id,
        base_graph_id=request.source.base_graph_id, desired_graph_id=request.source.desired_graph_id,
        authority_ref=AUTHORITY, previous=old, desired=new, prior_request_fingerprint="1"*64,
        current_realization_fingerprint="2"*64)
    return request, args


class RetainedImagePredecessorTests(unittest.TestCase):
    def language(self):
        result = getattr(runtime_effects, "RetainedImagePredecessor", None)
        self.assertTrue(callable(result), "missing retained image predecessor")
        return result

    def test_binding_survives_request_intent_observation_and_absence_preserves_legacy_wire(self):
        language = self.language()
        request, args = image_transition()
        binding = language.for_materials(**args)
        wire = binding.descriptor()
        self.assertEqual(language.from_descriptor(wire), binding)
        self.assertEqual(set(wire), {"profile","prior_reference","prior_image_digest","binding_fingerprint",
            "prior_request_fingerprint","current_realization_fingerprint"})
        self.assertNotIn(b"secret://", rfc8785.dumps(wire))
        self.assertNotIn(b"workers", rfc8785.dumps(wire))
        self.assertNotIn("retained_image_predecessor", request.descriptor())
        old_intent = runtime_effect_intent_for_request(request)
        self.assertNotIn("retained_image_predecessor", old_intent.descriptor())
        bound = replace(request, retained_image_predecessor=binding)
        intent = runtime_effect_intent_for_request(bound)
        self.assertEqual(intent.descriptor()["retained_image_predecessor"], wire)
        self.assertEqual(bound.descriptor()["retained_image_predecessor"], wire)
        self.assertEqual(runtime_effect_request_for_intent(intent, effect_id=bound.effect_id), bound)
        observed = RuntimeEffectObservationRequest(bound)
        self.assertEqual(observed.intent.retained_image_predecessor, binding)
        self.assertNotEqual(observed.request_fingerprint, runtime_effect_intent_fingerprint(old_intent))

    def test_binding_cannot_be_retargeted_to_another_request_or_tampered_with(self):
        language = self.language()
        request, args = image_transition()
        binding = language.for_materials(**args)
        for name in ("plan_id","base_graph_id","desired_graph_id"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                replace(request, source=replace(request.source, **{name:"different"}), retained_image_predecessor=binding)
        for mutation in ({"operation":StartNode(NodeTarget("api"))}, {"runtime_kind":RuntimeKind.EXTERNAL},
                         {"kind":runtime_effects.RuntimeEffectKind.REALIZE_ACTIVITY,"configuration_instances":None},
                         {"products":(replace(args["desired"],public_environment=()),)},
                         {"authority_ref":None,"authority_deliveries":(),"products":(
                             replace(args["desired"],runtime_authority_deliveries=()),)},
                         {"retained_image_predecessor":replace(binding, prior_request_fingerprint="3"*64)},
                         {"retained_image_predecessor":replace(binding, current_realization_fingerprint="3"*64)},
                         {"retained_image_predecessor":replace(binding, binding_fingerprint="3"*64)}):
            with self.subTest(fields=list(mutation)), self.assertRaises(ValueError):
                replace(request, **{"retained_image_predecessor":binding, **mutation})

    def test_only_same_family_image_changes_with_unchanged_instance_access_and_material(self):
        language = self.language()
        _, args = image_transition()
        old, new = args["previous"], args["desired"]
        for previous in (new, replace(old, node_id="foreign"), replace(old, runtime_id="elsewhere"),
                replace(old, public_environment=()), replace(old, socket_environment=()),
                replace(old, runtime_authority_deliveries=()), replace(old,
                    secret_selections=(replace(old.secret_selections[0],version_id="other-version"),)),
                replace(old, product=replace(old.product, runtime_contract=replace(old.product.runtime_contract,
                    configuration_artifacts=()))),
                replace(old, product=replace(old.product,image=replace(old.product.image,tag="other-tag"))),
                replace(old, product=replace(old.product,image=replace(old.product.image,repository="other/repository")))):
            with self.subTest(previous=previous.node_id), self.assertRaises(ValueError):
                language.for_materials(**{**args,"previous":previous})
        wire = language.for_materials(**args).descriptor()
        for invalid in ({**wire,"unknown":"forbidden"}, {**wire,"current_realization_fingerprint":"4"*63},
                        {**wire,"prior_reference":None}, {**wire,"profile":"unknown"}, {**wire,"prior_image_digest":"latest"}):
            with self.subTest(keys=tuple(invalid)), self.assertRaises(ValueError):
                language.from_descriptor(invalid)
