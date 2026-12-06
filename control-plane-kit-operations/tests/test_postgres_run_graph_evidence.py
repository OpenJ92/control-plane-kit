"""The run reader's owner joins and snapshot boundary on real PostgreSQL."""
import unittest

from psycopg.types.json import Jsonb

from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.read_services.run_graph import RunGraphReadError, RunGraphReadService
from control_plane_kit_operations.records import ExecutionCommandDiagnostic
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

    def test_command_diagnostic_stays_with_its_planned_dispatch(self):
        bound, _, _ = self.admitted()
        self.binding(key="another-command", generation=self.runtime_fence.generation)
        with self.unit_of_work() as uow:
            store = uow.stores.execution
            ordinal, _ = store.command_diagnostic_frontier("run-a")
            clock = store.observe_request_lease_for_update("request-a")
            diagnostic = ExecutionCommandDiagnostic("execution-invocation", "evidence-record-limit",
                                                    clock.observed_at, ordinal)
            store.record_command_diagnostic("run-a", bound.receipt.idempotency_key,
                intent_fingerprint=bound.receipt.intent_fingerprint, fence=self.runtime_fence,
                diagnostic=diagnostic)
            uow.commit()

        graph = self.inspect(self.unit_of_work)
        dispatch, = (call for call in graph["invocations"] if call["kind"] == "prepared-runtime-dispatch")
        self.assertEqual((dispatch["activity_id"], dispatch["disposition"], dispatch["outcome"]),
                         ("start-runtime", "planned", None))
        owner, = (cmd for cmd in graph["commands"] if cmd["command_id"] == dispatch["command_id"])
        other, = (cmd for cmd in graph["commands"] if cmd["command_id"] != dispatch["command_id"])
        self.assertEqual(owner.get("diagnostic"), diagnostic.descriptor())
        self.assertNotIn("diagnostic", other)

        self.connection.execute("""
            UPDATE cpk_execution_command_receipts
            SET diagnostic=jsonb_set(diagnostic, '{last_committed_event_ordinal}', '99999')
            WHERE run_id='run-a' AND idempotency_key=%s
            """, (bound.receipt.idempotency_key,))
        with self.assertRaises(RunGraphReadError) as failure:
            self.inspect(self.unit_of_work)
        self.assertEqual(failure.exception.category, "unavailable")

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
