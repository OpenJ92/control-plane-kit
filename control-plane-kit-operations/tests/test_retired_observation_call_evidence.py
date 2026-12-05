"""Every performed signed read must retain its transport and both authorized key uses."""
import unittest

from control_plane_kit_operations.postgres import competing_execution
from tests.test_postgres_health_invocation_service import _HealthInvocationServiceFixture


class RetiredObservationCallEvidenceTests(_HealthInvocationServiceFixture, unittest.TestCase):
    def test_missing_transport_or_either_key_use_refuses_observation_history(self):
        bound = self.bound_invocations()
        preparation = self.started.preparation
        roles = (("secret-resolution", preparation.transit_authorization_id),
                ("secret-resolution", preparation.workload_authorization_id),
                ("signed-health-transport", None))
        permits = []
        with self.admission_time():
            for kind, authorization in roles:
                permit = bound.admit(kind, authorization_id=authorization)
                bound.record_outcome(permit, "returned")
                permits.append(permit)
        observed = {self.marker.activity_id: self.start_value.intent.operation}
        def verify():
            competing_execution._require_observation_invocations(
                self.connection, self.bound.receipt.run_id, observed)

        verify()
        for (kind, authorization), permit in zip(roles, permits, strict=True):
            with self.subTest(kind=kind, workload=authorization == preparation.workload_authorization_id):
                with self.connection.transaction(force_rollback=True):
                    removed = self.connection.execute(
                        "DELETE FROM cpk_execution_command_invocations WHERE invocation_id=%s",
                        (permit.record.invocation_id,))
                    self.assertEqual(removed.rowcount, 1)
                    with self.assertRaises(ValueError):
                        verify()
        verify()
