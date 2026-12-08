"""The run reader's owner joins and snapshot boundary on real PostgreSQL."""
import unittest

from psycopg.types.json import Jsonb

from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.execution_read_measurement import ExecutionEvidenceReads
from control_plane_kit_operations.read_services.run_graph import RunGraphReadError, RunGraphReadService
from control_plane_kit_operations.records import (
    CoordinatorStatus, ExecutionCommandDiagnostic, ExecutionCommandReceiptRecord,
    ExecutionCommandResultRecord, execution_command_intent_fingerprint,
)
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

    def test_historical_commands_keep_read_cost_unknown_on_run_and_activity(self):
        self.admitted()
        self.binding(key="private-idempotency-canary", generation=self.runtime_fence.generation)
        graph = self.inspect(self.unit_of_work)
        self.assertNotIn("private-idempotency-canary", str(graph))
        self.assertGreaterEqual(len(graph["commands"]), 2)
        for command in graph["commands"]:
            self.assertEqual(command["evidence_reads"], {"state": "unknown", "fetched_rows": None})
        for view in (graph, graph["activities"][0]):
            cost = view["evidence_reads"]
            self.assertIsNone(cost["fetched_rows"])
            self.assertEqual(cost["known_fetched_rows"], 0)
            self.assertEqual(cost["state"], "unknown")

    def test_run_graph_counts_command_once_and_keeps_partial_attribution_honest(self):
        bound, _, _ = self.admitted()
        measured = ExecutionEvidenceReads("complete", 11, 4, 0, (("start-runtime", 7),))
        with self.unit_of_work() as uow:
            store = uow.stores.execution
            run = store.get_run("run-a")
            result = ExecutionCommandResultRecord(run, CoordinatorStatus.PROGRESSED, 1, evidence_reads=measured)
            receipt = store.complete_command_receipt("run-a", bound.receipt.idempotency_key,
                intent_fingerprint=bound.receipt.intent_fingerprint, completed_at=self.clock(), result=result)
            self.assertIsNotNone(receipt)
            uow.commit()
        graph = self.inspect(self.unit_of_work)
        self.assertEqual(graph["commands"][0]["evidence_reads"], measured.descriptor())
        self.assertEqual(graph["evidence_reads"]["fetched_rows"], 11)
        self.assertEqual(graph["evidence_reads"]["unattributed_rows"], 4)
        self.assertEqual(graph["activities"][0]["evidence_reads"]["fetched_rows"], 7)

        interrupted = self.binding(key="private-interruption-canary", generation=self.runtime_fence.generation)
        with self.unit_of_work() as uow:
            store = uow.stores.execution
            ordinal, _ = store.command_diagnostic_frontier("run-a")
            clock = store.observe_request_lease_for_update("request-a")
            partial = ExecutionEvidenceReads("partial", 6, 1, 2, (("start-runtime", 3),))
            diagnostic = ExecutionCommandDiagnostic("execution-invocation", "evidence-byte-limit",
                clock.observed_at, ordinal, evidence_reads=partial)
            store.record_command_diagnostic("run-a", interrupted.receipt.idempotency_key,
                intent_fingerprint=interrupted.receipt.intent_fingerprint, fence=self.runtime_fence,
                diagnostic=diagnostic)
            uow.commit()
        self.binding(key="older-unmeasured-command", generation=self.runtime_fence.generation)
        graph = self.inspect(self.unit_of_work)
        self.assertNotIn("private-interruption-canary", str(graph))
        interrupted_view, = (c for c in graph["commands"] if "diagnostic" in c)
        self.assertEqual(interrupted_view["evidence_reads"], partial.descriptor())
        self.assertNotIn("evidence_reads", interrupted_view["diagnostic"])
        self.assertEqual(graph["evidence_reads"]["unattributed_rows"], 5)
        self.assertEqual(graph["evidence_reads"]["overflow_rows"], 2)
        for view, known in ((graph, 17), (graph["activities"][0], 10)):
            self.assertEqual(view["evidence_reads"]["state"], "partial")
            self.assertEqual(view["evidence_reads"]["known_fetched_rows"], known)
            self.assertIsNone(view["evidence_reads"]["fetched_rows"])
        # Reinspection cannot charge the graph for the cost of reading it.
        self.assertEqual(graph["evidence_reads"], self.inspect(self.unit_of_work)["evidence_reads"])

        self.connection.execute("""
            UPDATE cpk_execution_command_receipts SET result=jsonb_set(
              result, '{evidence_reads,activities,0,activity_id}', '"foreign-secret-canary"')
            WHERE run_id='run-a' AND idempotency_key=%s
            """, (bound.receipt.idempotency_key,))
        with self.assertRaises(RunGraphReadError) as failure:
            self.inspect(self.unit_of_work)
        self.assertEqual(failure.exception.category, "unavailable")
        self.assertNotIn("foreign-secret-canary", str(failure.exception))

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
    def test_run_graph_attributes_two_activities_and_keeps_command_overhead_once(self):
        self.seed_plans()
        with self.unit_of_work() as uow:
            store = uow.stores.execution
            run = store.get_run("run-a")
            scopes = (PolicyScope.EXECUTION_OPERATE,)
            fingerprint = execution_command_intent_fingerprint(run_id=run.run_id, worker_id="worker-a",
                authority_scopes=scopes, claim_generation=1, max_effects=2)
            for key, measure in (
                ("measured-two", ExecutionEvidenceReads("complete", 13, 3, 0, (("left", 7), ("root", 3)))),
                ("measured-zero", ExecutionEvidenceReads("complete", 0, 0, 0)),
            ):
                store.add_command_receipt(ExecutionCommandReceiptRecord(run.run_id, key, fingerprint,
                    "worker-a", scopes, 1, 2, run.created_at, run))
                result = ExecutionCommandResultRecord(run, CoordinatorStatus.PROGRESSED, 0, "final", measure)
                self.assertIsNotNone(store.complete_command_receipt(run.run_id, key,
                    intent_fingerprint=fingerprint, completed_at=run.created_at, result=result))
            uow.commit()
        whole = self.read("run-a")
        self.assertEqual(whole["evidence_reads"]["unit"], "evidence-rows-fetched")
        rows = {a["activity_id"]: a["evidence_reads"]["fetched_rows"] for a in whole["activities"]}
        self.assertEqual(rows, {"left": 7, "root": 3, "right": 0, "final": 0})
        self.assertEqual(whole["evidence_reads"]["fetched_rows"], 13)
        self.assertEqual(whole["evidence_reads"]["unattributed_rows"], 3)
        self.assertEqual(sorted(c["evidence_reads"]["fetched_rows"] for c in whole["commands"]), [0, 13])
        context = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("workspace-a")
        focused = RunGraphReadService(self.unit_of_work).read("workspace-a", "run-a",
            activity_id="left", context=context).descriptor()
        self.assertEqual(focused["evidence_reads"], whole["evidence_reads"])
        self.assertEqual(focused["activities"], [a for a in whole["activities"] if a["activity_id"] == "left"])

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
