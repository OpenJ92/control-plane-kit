"""A running lease renewal requires a corroborated direct outcome for each success."""
import unittest
from dataclasses import replace

from control_plane_kit_core.operations.lifecycle import ActivityEventKind
from tests.postgres_effect_attempt_fold_fixture import PostgresEffectAttemptFoldFixture


class PostgresRunningLeaseEvidenceTests(PostgresEffectAttemptFoldFixture, unittest.TestCase):
    def settled(self):
        with self.unit_of_work() as unit:
            return unit.stores.execution.effects_settled_for_lease_renewal("run-a")

    def test_direct_fold_establishes_settled_evidence(self):
        self.seed_fold_source("succeeded")
        self.assertFalse(self.settled())
        self.fold_service("direct-result").execute(self.fold_command("succeeded"))
        self.assertTrue(self.settled())


    def test_direct_success_without_effect_evidence_is_ineligible(self):
        self.reset_start_truth()
        start, uncertain = self.history_events("resolved-forward-failure")[2:4]
        with self.unit_of_work() as unit:
            unit.stores.execution.add_event(start)
            unit.stores.execution.add_event(replace(uncertain, kind=ActivityEventKind.STEP_SUCCEEDED))
            unit.commit()
        self.assertFalse(self.settled())

    def test_resolved_success_without_effect_evidence_is_ineligible(self):
        self.reset_start_truth()
        start, uncertain, resolution = self.history_events("resolved-forward-failure")[2:5]
        with self.unit_of_work() as unit:
            for event in (start, uncertain, replace(
                resolution, kind=ActivityEventKind.STEP_UNCERTAINTY_RESOLVED_SUCCEEDED
            )):
                unit.stores.execution.add_event(event)
            unit.commit()
        self.assertFalse(self.settled())
