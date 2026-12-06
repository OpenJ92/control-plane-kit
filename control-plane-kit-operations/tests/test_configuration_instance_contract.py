"""#1918 representation and translation refusal; no allocation state machine."""
from dataclasses import replace
import unittest

import rfc8785

from control_plane_kit_core.configuration import ConfigurationArtifact, ConfigurationMediaType
from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
from control_plane_kit_core.runtime_effects import RuntimeEffectKind
from control_plane_kit_core.runtime_effect_observation import runtime_effect_intent_fingerprint
from control_plane_kit_operations.runtime_effects import runtime_effect_request_for_context, _runtime_effect_intent_for_context
from control_plane_kit_operations._configuration_preparation import _propose_configuration
from control_plane_kit_operations.records import OperationsRecordError
from control_plane_kit_operations.workflows import InvalidOperationCommand
from tests.configuration_instance_fixture import configuration_language, configuration_ref, configuration_cleanup_activity
from tests.effect_attempt_intent_fixture import (
    EffectAttemptIntentFixture, _encode_runtime_effect_intent, _decode_runtime_effect_intent, product_material,
)
from tests.test_runtime_effect_translation import _context


class ConfigurationInstanceIntentTests(EffectAttemptIntentFixture, unittest.TestCase):
    def configuration_intent(self):
        m = configuration_language()
        self.assertTrue(hasattr(RuntimeEffectKind, "CONFIGURATION_ACTIVITY_V1"),
                        "missing #1918 configuration-activity.v1 capability")
        artifact = ConfigurationArtifact("service-config", "/etc/service/config.json",
            ConfigurationMediaType.JSON, '{"workers":2}')
        material = product_material()
        material = replace(material, product=replace(material.product,
            runtime_contract=replace(material.product.runtime_contract, configuration_artifacts=(artifact,))))
        return replace(self.intent(products=(material,), process_delivery=False),
            kind=RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1,
            configuration_instances=m.ConfigurationInstanceSelection((configuration_ref(digest=artifact.content_digest),)))

    def test_immutable_intent_preimage_preserves_exact_profile_selection_and_fingerprint(self):
        intent = self.configuration_intent()
        canonical = _encode_runtime_effect_intent(intent)
        reconstructed = _decode_runtime_effect_intent(canonical)
        self.assertEqual(canonical, rfc8785.dumps(intent.descriptor()))
        self.assertEqual(reconstructed, intent)
        self.assertEqual(reconstructed.configuration_instances, intent.configuration_instances)
        self.assertEqual(runtime_effect_intent_fingerprint(reconstructed), runtime_effect_intent_fingerprint(intent))
        changed = replace(intent, configuration_instances=configuration_language().ConfigurationInstanceSelection((
            replace(intent.configuration_instances.instances[0], allocation_id="other-incarnation"),)))
        self.assertNotEqual(_encode_runtime_effect_intent(changed), canonical)

    def test_persisted_intent_refuses_null_unknown_or_dropped_new_semantics(self):
        intent = self.configuration_intent()
        descriptor = intent.descriptor()
        absent = {k: v for k, v in descriptor.items() if k != "configuration_instances"}
        variants = [absent, {**descriptor, "configuration_instances": None},
            {**descriptor, "kind": "realize-activity"},
            {**descriptor, "configuration_instances": {**descriptor["configuration_instances"], "profile": "unknown"}},
            {**descriptor, "configuration_instances": {**descriptor["configuration_instances"], "extra": "canary-extra"}},
            {**self.intent().descriptor(), "configuration_instances": None}]
        for candidate in variants:
            with self.subTest(candidate_keys=tuple(candidate)):
                self.assert_intent_error(lambda: _decode_runtime_effect_intent(rfc8785.dumps(candidate)), "canary-extra")
        document = _encode_runtime_effect_intent(intent)
        self.assert_intent_error(lambda: _decode_runtime_effect_intent(b" " + document))
        duplicate = document[:-1] + b',"configuration_instances":null}'
        self.assert_intent_error(lambda: _decode_runtime_effect_intent(duplicate))

    def test_cleanup_preimage_preserves_original_candidates_without_current_products(self):
        activity = configuration_cleanup_activity()
        self.assertTrue(hasattr(RuntimeEffectKind, "CONFIGURATION_ACTIVITY_V1"))
        intent = self.intent(products=(), process_delivery=False,
            kind=RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1, operation=activity.operation)
        self.assertEqual(_decode_runtime_effect_intent(_encode_runtime_effect_intent(intent)), intent)
        self.assertNotIn("configuration_instances", intent.descriptor())
        self.assertEqual(intent.products, ())

    def test_reconcile_reuses_exact_slots_and_allocates_changed_material(self):
        identity = EffectAttemptIdentity(RunId("run-a"), "activity-a", 1)
        retained = ConfigurationArtifact("retained", "/etc/service/retained.json",
            ConfigurationMediaType.JSON, '{"value":1}')
        route = ConfigurationArtifact("route", "/etc/service/route.json",
            ConfigurationMediaType.JSON, '{"targets":["x"]}')
        material = product_material()
        material = replace(material, product=replace(material.product,
            runtime_contract=replace(material.product.runtime_contract,
                configuration_artifacts=(retained, route))))
        intent = self.intent(products=(material,), process_delivery=False)
        original = _propose_configuration(identity, intent)
        accepted = original.configuration_instances.instances

        changed_route = replace(route, content='{"targets":["x","y"]}')
        changed_material = replace(material, product=replace(material.product,
            runtime_contract=replace(material.product.runtime_contract,
                configuration_artifacts=(retained, changed_route))))
        proposed = _propose_configuration(identity,
            replace(intent, products=(changed_material,)), accepted)
        before = {value.artifact_id: value for value in accepted}
        after = {value.artifact_id: value for value in proposed.configuration_instances.instances}

        self.assertEqual(after["retained"], before["retained"])
        self.assertNotEqual(after["route"].allocation_id, before["route"].allocation_id)
        self.assertEqual(after["route"].content_digest, changed_route.content_digest)

        wrong_slot = replace(before["retained"], target_path="/etc/service/other.json")
        with self.assertRaisesRegex(OperationsRecordError,
                "accepted configuration material is unavailable"):
            _propose_configuration(identity, intent, (wrong_slot, before["route"]))

    def test_approved_additive_replacement_births_one_slot_and_preserves_exact_incumbent(self):
        identity = EffectAttemptIdentity(RunId("run-successor"), "replace", 1)
        previous = self.configuration_intent()
        accepted = previous.configuration_instances.instances
        product = previous.products[0]
        contract = product.product.runtime_contract
        added = ConfigurationArtifact("listener", "/etc/service/listener.json",
            ConfigurationMediaType.JSON, '{"enabled":true}')
        desired = replace(product, product=replace(product.product, runtime_contract=replace(contract,
            configuration_artifacts=(*contract.configuration_artifacts, added))))
        pending = replace(previous, products=(desired,), configuration_instances=None,
            kind=RuntimeEffectKind.REALIZE_ACTIVITY)
        with self.assertRaises(OperationsRecordError):
            _propose_configuration(identity, pending, accepted)
        selected = _propose_configuration(identity, pending, accepted, allow_new_slots=True)
        refs = {ref.artifact_id: ref for ref in selected.configuration_instances.instances}
        self.assertEqual(refs["service-config"], accepted[0])
        self.assertEqual(refs["listener"].content_digest, added.content_digest)
        self.assertNotEqual(refs["listener"].allocation_id, accepted[0].allocation_id)
        wrong = replace(accepted[0], artifact_id="departed")
        with self.assertRaises(OperationsRecordError):
            _propose_configuration(identity, pending, (wrong,), allow_new_slots=True)
        with self.assertRaises(OperationsRecordError):
            _propose_configuration(identity, pending, (replace(accepted[0], target_path="/different/location.json"),),
                allow_new_slots=True)

    def test_rotated_old_version_needs_an_independent_grant_bound_to_the_same_replacement(self):
        from control_plane_kit_core.planning import ReconcileNode, NodeTarget
        from control_plane_kit_core.runtime_effect_observation import runtime_effect_request_for_intent
        from control_plane_kit_core import runtime_effects
        from control_plane_kit_core.secret_version_grants import secret_material_commitment
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_operations.runtime_secret_uses import (
            required_prepared_runtime_secret_uses, secret_authorization_command)
        from control_plane_kit_core.environment import PublicStaticEnvironmentBinding
        previous_intent = self.configuration_intent()
        old = replace(previous_intent.products[0], pull_authority=None)
        old_selection, = old.secret_selections
        from control_plane_kit_core.secrets import SecretFileDelivery
        contract = replace(old.product.runtime_contract, secret_deliveries=(
            SecretFileDelivery("/run/secrets/policy.json", old_selection.reference, old_selection.intent),))
        old = replace(old, product=replace(old.product, runtime_contract=contract))
        added = ConfigurationArtifact("health", "/etc/service/health.json", ConfigurationMediaType.JSON, "{}")
        desired_contract = replace(contract, configuration_artifacts=(*contract.configuration_artifacts, added))
        new_selection = replace(old_selection, version_id="version-2")
        desired = replace(old, product=replace(old.product, runtime_contract=desired_contract), public_environment=(*old.public_environment,
            PublicStaticEnvironmentBinding("ENABLE_HEALTH", "true")), secret_selections=(new_selection,))
        identity = EffectAttemptIdentity(RunId("run-b"), "replace", 1)
        from tests.test_secret_version_dispatch import selected_context, RecordingVersionAdapter, VersionAuthorizer, registration
        from control_plane_kit_operations.runtime_effects import runtime_effect_request_for_context
        from control_plane_kit_core.runtime_effect_observation import runtime_effect_intent_for_request
        context = selected_context(with_authority=True, operation=ReconcileNode(NodeTarget("api")))
        coordinates = runtime_effect_intent_for_request(runtime_effect_request_for_context(context))
        intent = replace(coordinates, products=(desired,))
        prior_instances = previous_intent.configuration_instances
        intent = _propose_configuration(identity, intent, prior_instances.instances, allow_new_slots=True)
        language = getattr(runtime_effects, "ConfigurationPredecessor", None)
        self.assertIsNotNone(language, "configuration replacement must retain its prior selection")
        binding = language.for_materials(workspace_id=intent.source.workspace_id, plan_id=intent.source.plan_id,
            base_graph_id=intent.source.base_graph_id, desired_graph_id=intent.source.desired_graph_id,
            authority_ref=intent.authority_ref, previous=old, desired=desired, previous_instances=prior_instances,
            desired_instances=intent.configuration_instances, prior_request_fingerprint="1"*64,
            current_realization_fingerprint="2"*64)
        intent = replace(intent, configuration_predecessor=binding)
        self.assertEqual(_decode_runtime_effect_intent(_encode_runtime_effect_intent(intent)), intent)
        request = runtime_effect_request_for_intent(intent, effect_id=context.intent_event.event_id)
        self.assertEqual(set(required_prepared_runtime_secret_uses(request, None)), {old_selection, new_selection})
        options = dict(actor_subject="worker-a", requested_at="2026-12-05T10:00:00Z",
            actor_scopes=(PolicyScope.SECRET_PROVIDER_USE,), session_id="session-a")
        before = secret_authorization_command(request, old_selection, **options)
        after = secret_authorization_command(request, new_selection, **options)
        self.assertEqual(before.request_fingerprint, runtime_effect_intent_fingerprint(intent))
        self.assertEqual(after.request_fingerprint, before.request_fingerprint)
        self.assertEqual(before.selection_fingerprint, secret_material_commitment(intent.source.workspace_id, old))
        self.assertEqual(after.selection_fingerprint, secret_material_commitment(intent.source.workspace_id, desired))
        self.assertNotEqual(before.correlation_id, after.correlation_id)
        with self.assertRaises(InvalidOperationCommand):
            secret_authorization_command(request, replace(old_selection, version_id="unselected"), **options)

        from control_plane_kit_operations.coordinator import RuntimeInterpreterDispatcher
        from control_plane_kit_core.runtime_effects import EffectResultKind
        authorizer = VersionAuthorizer()
        successor_only = authorizer.authorize_version_resolution(after)
        # The provider returns the grant it has for the new version when the
        # dispatcher asks for the old one. No prepared dispatch can use it.
        authorizer.substitute = lambda grant: successor_only if grant.selection == old_selection else grant
        adapter = RecordingVersionAdapter()
        dispatcher = RuntimeInterpreterDispatcher({request.runtime_kind:
            registration(adapter, exact_version_execute_with_authority=True)}, secret_use_authorizer=authorizer)
        result = dispatcher.execute_runtime(context, request)
        self.assertIs(result.kind, EffectResultKind.UNSUPPORTED)
        self.assertEqual(result.failure.code, "secret.use-not-authorized")
        self.assertEqual(adapter.calls, [])
        self.assertIn(old_selection, [command.selection for command in authorizer.version_commands])


class ConfigurationCleanupTranslationTests(unittest.TestCase):
    def test_cleanup_without_pinned_runtime_refuses_before_generic_target_access(self):
        activity = configuration_cleanup_activity()
        context = _context(activity=activity)
        for translate in (lambda: runtime_effect_request_for_context(context),
                          lambda: _runtime_effect_intent_for_context(context, activity)):
            with self.assertRaisesRegex(InvalidOperationCommand, "cleanup requires the same authorized runtime in both pins"):
                translate()


from control_plane_kit_core.runtime_effect_observation import (
    runtime_effect_request_for_intent, runtime_effect_result_fingerprint,
)
import control_plane_kit_core.runtime_effects as runtime_effects
import control_plane_kit_operations.postgres.effect_outcome_store as outcome_store
from control_plane_kit_operations.effect_outcome_evidence import (
    ExecutionEffectOutcome, EffectAttemptOutcomeRecord, effect_outcome_failure,
)
from tests.effect_outcome_evidence_fixture import EffectOutcomeEvidenceFixture


class ConfigurationCleanupOutcomeCapacityTests(EffectOutcomeEvidenceFixture, unittest.TestCase):
    def test_fitting_complete_outcomes_pass_actual_history_encoder_and_input_admission(self):
        m = configuration_language()
        self.assertTrue(hasattr(runtime_effects, "configuration_cleanup_result"))
        activity = configuration_cleanup_activity()
        ref = configuration_ref()
        refs = tuple(replace(ref, allocation_id=f"{i:02d}" + "a" * 126,
            runtime_id="r" * 128, node_id="n" * 128, artifact_id="a" * 63,
            target_path="/" + "/".join(["a" * 127] * 4)) for i in range(3))
        operation = type(activity.operation)(instances=refs)
        intent = EffectAttemptIntentFixture.intent(self, products=(), process_delivery=False,
            activity_id="activity-a",
            kind=RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1, operation=operation)
        # Four UTF-8 bytes per character exercises maximal non-control event text
        # accepted by the actual durable owner; Core reserves even larger escaping.
        effect_id = "\U0001f642" * 512
        request = runtime_effect_request_for_intent(intent, effect_id=effect_id)
        request_fingerprint = runtime_effect_intent_fingerprint(intent)
        rows_by_case = (
            ("execution-succeeded", (("removed", None),) * 3),
            ("execution-failed", (("refused", "provenance-unproven"),) * 3),
            ("execution-uncertain", (("refused", "provenance-unproven"),
                ("unknown", "provider-uncertain"), ("retained-in-use", "in-use"))),
        )
        for story_name, statuses in rows_by_case:
            with self.subTest(story=story_name):
                rows = m.ConfigurationCleanupOutcomeSet(tuple(
                    m.ConfigurationCleanupOutcome(ref, m.ConfigurationCleanupStatus(status),
                        None if reason is None else m.ConfigurationCleanupReason(reason))
                    for ref, (status, reason) in zip(refs, statuses, strict=True)))
                result = runtime_effects.configuration_cleanup_result(request, rows)
                story = next(story for story in self.stories()
                    if story.name == story_name and not story.compensation)
                story = replace(story, value=result)
                outcome = ExecutionEffectOutcome(story.attempt.state.identity, request_fingerprint, result)
                self.assertEqual(outcome.identity.activity_id, intent.activity_id.value)
                self.assertEqual(outcome.identity.run_id, intent.source.run_id)
                attempt = self.direct_attempt_for(story, request_fingerprint=request_fingerprint,
                    original_event_id=effect_id, failure=effect_outcome_failure(outcome))
                record = EffectAttemptOutcomeRecord("workspace-a", outcome, attempt, ())
                admitted = outcome_store._require_record(record)
                document = outcome_store._encode_preimage(admitted)
                self.assertEqual(document, rfc8785.dumps(result.descriptor()))
                self.assertLessEqual(len(document), 8192)
                self.assertEqual(admitted.outcome.outcome_fingerprint, runtime_effect_result_fingerprint(result))
