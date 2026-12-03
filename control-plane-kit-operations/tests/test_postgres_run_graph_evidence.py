"""The run reader's owner joins and snapshot boundary on real PostgreSQL."""
import unittest

from psycopg.types.json import Jsonb

from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.read_services.run_graph import RunGraphReadError, RunGraphReadService
from tests.draft_catalogue_fixture import principal
from tests.receiver_authoring_context_fixture import ReceiverAuthoringContextFixture
from tests.test_postgres_prepared_runtime_invocations import _PreparedRuntimeInvocationFixture
from tests.test_run_graph_read import RunGraphPostgresFixture


class PostgresRunGraphEvidenceTests(_PreparedRuntimeInvocationFixture, unittest.TestCase):
    measured_factory = ReceiverAuthoringContextFixture.measured_factory

    def inspect(self, factory):
        context = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("workspace-a")
        return RunGraphReadService(factory).read("workspace-a", "run-a",
                                                 activity_id="start-runtime", context=context).descriptor()

    def test_snapshot_keeps_matching_invocation_and_next_read_refuses_torn_descriptor(self):
        self.admitted()

        def corrupt_descriptor():
            # Both the registered attempt and indexed disposition survive intact.
            # Only the opaque descriptor disagrees with the stored invocation.
            changed = self.connection.execute("""
                UPDATE cpk_execution_command_invocations
                SET descriptor=jsonb_set(descriptor, '{workspace_id}', '"private-canary"')
                WHERE run_id='run-a' AND kind='prepared-runtime-dispatch'
                """)
            self.assertEqual(changed.rowcount, 1)

        factory, observed = self.measured_factory(after_data=corrupt_descriptor)
        result = self.inspect(factory)
        calls = [call for call in result["invocations"] if call["kind"] == "prepared-runtime-dispatch"]
        self.assertEqual([(call["disposition"], call["outcome"]) for call in calls], [("planned", None)])
        self.assertEqual(len(observed), 1)
        snapshot, = observed
        self.assertEqual(set(snapshot.modes), {("repeatable read", "on")})
        self.assertEqual(snapshot.observation_failures, [])
        self.assertEqual(snapshot.rollbacks, 1)
        self.assertTrue(snapshot.connection.closed)

        with self.assertRaises(RunGraphReadError) as failure:
            self.inspect(self.unit_of_work)
        self.assertEqual(failure.exception.category, "unavailable")
        self.assertNotIn("private-canary", str(failure.exception))

    def test_rejected_decision_cannot_substantiate_an_approved_activity_graph(self):
        self.admitted()
        changed = self.connection.execute("""
            UPDATE cpk_approval_decisions SET decision='rejected' WHERE decision_id=(
                SELECT approval_decision_id FROM cpk_execution_requests WHERE request_id='request-a')
            """)
        self.assertEqual(changed.rowcount, 1)
        with self.assertRaises(RunGraphReadError) as failure:
            self.inspect(self.unit_of_work)
        self.assertEqual(failure.exception.category, "unavailable")


class PostgresRunGraphCommitmentTests(RunGraphPostgresFixture, unittest.TestCase):
    def test_legacy_step_may_omit_a_commitment_but_an_explicit_attempt_must_exist(self):
        self.seed_plans()
        context = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("workspace-a")
        owner = RunGraphReadService(self.unit_of_work)

        def read(focus):
            return owner.read("workspace-a", "run-a", activity_id=focus, context=context).descriptor()

        self.assertEqual(read("right")["attempts"], [])
        changed = self.connection.execute(
            "UPDATE cpk_activity_events SET payload=jsonb_set(payload,'{evidence}',%s) "
            "WHERE run_id='run-a' AND event_type='step_started' AND payload->>'activity_id'='right'",
            (Jsonb({"effect_attempt": {"attempt": 1, "state_fingerprint": "e" * 64}}),))
        self.assertEqual(changed.rowcount, 1)
        for focus in (None, "right"):
            with self.subTest(focus=focus), self.assertRaises(RunGraphReadError) as failure:
                read(focus)
            self.assertEqual(failure.exception.category, "unavailable")
