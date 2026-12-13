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


class ConfigurationPredecessorTests(unittest.TestCase):
    """The old incarnation and its allocations are distinct from the successor's."""

    def pair(self):
        from control_plane_kit_core.environment import PublicStaticEnvironmentBinding
        request, base = image_transition()
        old = base["previous"]
        before = old.product.runtime_contract
        artifact = replace(before.configuration_artifacts[0], artifact_id="extra",
                           target_path="/etc/extra.json")
        successor = replace(old, public_environment=(*old.public_environment,
            PublicStaticEnvironmentBinding("EXTRA_SETTINGS", artifact.target_path)),
            product=replace(old.product, runtime_contract=replace(before,
                configuration_artifacts=(*before.configuration_artifacts, artifact))))
        selected = request.configuration_instances
        added = replace(selected.instances[0], artifact_id=artifact.artifact_id,
                        target_path=artifact.target_path, allocation_id="extra-file")
        next_instances = replace(selected, instances=(*selected.instances, added))
        return (replace(request, products=(successor,), configuration_instances=next_instances),
                dict(base, desired=successor, previous_instances=selected, desired_instances=next_instances))

    def test_configuration_pair_round_trip_and_same_image_without_expanding_runtime_access(self):
        request, args = self.pair()
        language = getattr(runtime_effects, "ConfigurationPredecessor", None)
        self.assertIsNotNone(language, "missing two-sided configuration predecessor")
        proof = language.for_materials(**args)
        self.assertEqual(language.from_descriptor(proof.descriptor()), proof)
        self.assertNotIn("configuration_predecessor", request.descriptor())
        bound = replace(request, configuration_predecessor=proof)
        intent = runtime_effect_intent_for_request(bound)
        self.assertEqual(runtime_effect_request_for_intent(intent, effect_id=bound.effect_id), bound)
        self.assertEqual(proof.previous_instances, args["previous_instances"])
        self.assertEqual(proof.previous, args["previous"])
        for changes in ({"source":replace(request.source, plan_id="different")},
                        {"authority_deliveries":(), "products":(replace(args["desired"],runtime_authority_deliveries=()),)},
                        {"configuration_instances":replace(request.configuration_instances, instances=tuple(
                            replace(ref,allocation_id="switched") if ref.artifact_id == "extra" else ref
                            for ref in request.configuration_instances.instances))}):
            with self.subTest(keys=tuple(changes)), self.assertRaises(ValueError):
                replace(bound, **changes)

    def test_pair_refuses_an_image_change_new_access_or_edit_to_an_existing_file(self):
        _, args = self.pair()
        desired = args["desired"]
        contract = desired.product.runtime_contract
        old_file = args["previous"].product.runtime_contract.configuration_artifacts[0]
        edited = replace(old_file, content='{"workers":5}', source_digest=None)
        edited_contract = replace(contract, configuration_artifacts=tuple(
            edited if artifact == old_file else artifact for artifact in contract.configuration_artifacts))
        changed_image = replace(desired.product.image, digest="sha256:" + "f"*64)
        for candidate in (replace(desired, product=replace(desired.product, image=changed_image)),
                          replace(desired, runtime_authority_deliveries=()),
                          replace(desired, product=replace(desired.product, runtime_contract=edited_contract))):
            with self.subTest(candidate=candidate.node_id), self.assertRaises(ValueError):
                runtime_effects.ConfigurationPredecessor.for_materials(**dict(args, desired=candidate))

    def test_content_edit_replaces_only_the_changed_allocation(self):
        _, args = self.pair()
        old = args["previous"]
        contract = old.product.runtime_contract
        first, other = contract.configuration_artifacts
        updated = replace(first, content='{"workers":6}', source_digest=None)
        successor = replace(old, product=replace(old.product, runtime_contract=replace(
            contract, configuration_artifacts=(updated, other))))
        prior = args["previous_instances"]
        changed, unchanged = prior.instances
        next_ref = replace(changed, allocation_id="new-file", content_digest=updated.content_digest)
        selected = replace(prior, instances=(next_ref, unchanged))
        args.update(desired=successor, desired_instances=selected)
        binding = runtime_effects.ConfigurationPredecessor
        proof = binding.for_materials(**args)
        self.assertEqual(binding.from_descriptor(proof.descriptor()), proof)
        self.assertEqual(proof.previous.runtime_authority_deliveries, successor.runtime_authority_deliveries)
        for invalid in ((replace(next_ref, allocation_id=changed.allocation_id), unchanged),
                        (next_ref, replace(unchanged, allocation_id="unrelated"))):
            with self.assertRaises(ValueError):
                binding.for_materials(**dict(args, desired_instances=replace(selected, instances=invalid)))
        with self.assertRaises(ValueError):
            binding.for_materials(**dict(args, desired=replace(successor, runtime_authority_deliveries=())))

    def test_credential_only_pair_preserves_product_mounts_and_file_allocations(self):
        from control_plane_kit_core.lifecycle import ResourceLifecycle
        from control_plane_kit_core.products import RetainedDataMount
        from control_plane_kit_core.secret_selections import SecretVersionSelection
        from control_plane_kit_core.secrets import SecretFileDelivery, SecretReference, SecretUseIntent

        _, args = self.pair()
        material = args["previous"]
        credential = SecretFileDelivery("/run/secrets/credentials", SecretReference("secret://workspace/access"),
            SecretUseIntent.SECRETS_PROVIDER_CREDENTIALS_DOCUMENT)
        contract = replace(material.product.runtime_contract,
            lifecycle=ResourceLifecycle.owned_with_retained_data("records"),
            retained_data_mounts=(RetainedDataMount("records", "/var/lib/records"),),
            secret_deliveries=(credential,))
        first = SecretVersionSelection(credential.reference, credential.intent, "v1")
        old = replace(material, product=replace(material.product, runtime_contract=contract), secret_selections=(first,))
        new = replace(old, secret_selections=(replace(first, version_id="v2"),))
        expanded = args["desired_instances"]
        args["desired_instances"] = args["previous_instances"]
        binding = runtime_effects.ConfigurationPredecessor
        for source, destination in ((old, new), (new, old)):
            proof = binding.for_materials(**dict(args, previous=source, desired=destination))
            self.assertEqual(binding.from_descriptor(proof.descriptor()), proof)
        with self.assertRaises(ValueError):
            binding.for_materials(**dict(args, previous=old, desired=new, desired_instances=expanded))
        with self.assertRaises(ValueError):
            binding.for_materials(**dict(args, previous=old, desired=old))

    def test_rotated_file_requires_distinct_issuer_commitments_for_old_and_new_versions(self):
        from control_plane_kit_core.secret_selections import SecretVersionSelection
        from control_plane_kit_core.secret_version_grants import secret_material_commitment
        from control_plane_kit_core.secrets import SecretFileDelivery, SecretReference, SecretUseIntent
        from tests.test_secret_version_grants import version_grant

        request, args = self.pair()
        delivery = SecretFileDelivery("/run/secrets/policy", SecretReference("secret://workspace/policy"),
                                      SecretUseIntent.APPLICATION_CONTROL_TOKEN)
        for side, version in (("previous", "old"), ("desired", "new")):
            material = args[side]
            contract = replace(material.product.runtime_contract, secret_deliveries=(delivery,))
            selection = SecretVersionSelection(delivery.reference, delivery.intent, version)
            args[side] = replace(material, product=replace(material.product, runtime_contract=contract),
                                 secret_selections=(selection,))
        proof = runtime_effects.ConfigurationPredecessor.for_materials(**args)
        bound = replace(request, products=(args["desired"],), configuration_predecessor=proof)
        desired_grant = version_grant(bound)
        old_grant = replace(desired_grant, authorization_id="suse_" + "7"*64,
                            selection=args["previous"].secret_selections[0],
                            selection_fingerprint=secret_material_commitment(bound.source.workspace_id, args["previous"]))
        both = replace(bound, secret_resolution_grants=(old_grant, desired_grant))
        self.assertEqual(both.descriptor(), bound.descriptor())
        with self.assertRaises(ValueError):
            replace(bound, secret_resolution_grants=(desired_grant,
                replace(old_grant, authorization_id=desired_grant.authorization_id)))
        failures = (
            replace(old_grant, selection_fingerprint=desired_grant.selection_fingerprint),
            replace(desired_grant, selection_fingerprint=old_grant.selection_fingerprint),
            replace(old_grant, selection=replace(old_grant.selection, version_id="foreign")),
        )
        for grant in failures:
            with self.subTest(version=grant.selection.version_id), self.assertRaises(ValueError):
                replace(bound, secret_resolution_grants=(grant,))
        with self.assertRaises(ValueError):
            replace(bound, configuration_predecessor=None, secret_resolution_grants=(old_grant,))

    def test_paired_access_versions_bind_both_sides_without_changing_allocations(self):
        from control_plane_kit_core.secret_selections import SecretVersionSelection
        from control_plane_kit_core.secrets import SecretEnvironmentDelivery, SecretFileDelivery, SecretReference, SecretUseIntent

        _, args = self.pair()
        material = args["previous"]
        intent = SecretUseIntent.APPLICATION_CONTROL_TOKEN
        deliveries = (SecretEnvironmentDelivery("ACCESS", SecretReference("secret://workspace/access"), intent),
                      SecretFileDelivery("/run/secrets/policy", SecretReference("secret://workspace/policy"), intent))
        contract = replace(material.product.runtime_contract, secret_deliveries=deliveries)
        first = tuple(SecretVersionSelection(d.reference, d.intent, "v1") for d in deliveries)
        old = replace(material, product=replace(material.product, runtime_contract=contract), secret_selections=first)
        new = replace(old, secret_selections=tuple(replace(s, version_id="v2") for s in first))
        paired = dict(args, previous=old, desired=new, desired_instances=args["previous_instances"])
        binding = runtime_effects.ConfigurationPredecessor
        proof = binding.for_materials(**paired)
        self.assertEqual(binding.from_descriptor(proof.descriptor()), proof)
        for changes in (dict(desired_instances=args["desired_instances"]),
                        dict(desired=replace(new, runtime_authority_deliveries=())),
                        dict(desired=replace(new, secret_selections=(first[0], new.secret_selections[1])))):
            with self.subTest(fields=list(changes)), self.assertRaises(ValueError):
                binding.for_materials(**{**paired, **changes})

        # Even when the graph pair agrees on delivery locations, only the
        # original environment/file pair of access inputs can use this profile.
        for incompatible in (
            (deliveries[0], SecretEnvironmentDelivery("SECOND", deliveries[1].reference, intent)),
            (deliveries[0], replace(deliveries[1], intent=SecretUseIntent.SECRETS_CUSTODY_ROOT_KEY)),
            (*deliveries, SecretFileDelivery("/run/secrets/duplicate", deliveries[0].reference, intent)),
        ):
            changed_contract = replace(contract, secret_deliveries=incompatible)
            product = replace(material.product, runtime_contract=changed_contract)
            choices = tuple(SecretVersionSelection(d.reference, d.intent, "v1") for d in incompatible[:2])
            source = replace(old, product=product, secret_selections=choices)
            destination = replace(source, secret_selections=tuple(replace(s, version_id="v2") for s in choices))
            with self.subTest(deliveries=incompatible), self.assertRaises(ValueError):
                binding.for_materials(**{**paired, "previous": source, "desired": destination})
