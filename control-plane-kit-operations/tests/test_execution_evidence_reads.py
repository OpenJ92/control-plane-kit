"""Actual SQL transport counts, durable command replay and bounded attribution."""
import importlib
import importlib.util
import json
import unittest
from unittest import mock

from control_plane_kit_operations.postgres.configuration_evidence import _EvidenceRead, _Unavailable
from tests.postgres_effect_attempt_coordinator_fixture import PostgresEffectAttemptCoordinatorFixture

MODULE = 'control_plane_kit_operations.execution_read_measurement'


def api(test):
    test.assertIsNotNone(importlib.util.find_spec(MODULE), 'actual evidence measurement is missing')
    return importlib.import_module(MODULE)


class ExecutionEvidenceReadTests(unittest.TestCase):
    def test_actual_rows_include_rereads_not_reservations_or_identity_weights(self):
        m = api(self)
        connection = mock.Mock()
        connection.execute.return_value.fetchall.return_value = [('a',), ('b',)]
        with m.measure_execution_reads() as measurement:
            reader = _EvidenceRead(connection, standalone=True)
            reader.query('SELECT value', (), records=100, octets=1000, cells=1, identities=9)
            with m.activity_evidence_reads('activity-a'):
                reader.query('SELECT value', (), records=100, octets=1000, cells=1, identities=9)
            connection.execute.return_value.fetchall.return_value = []
            with m.activity_evidence_reads('empty'):
                reader.query('SELECT value', (), records=100, octets=1000, cells=1)
            value = measurement.snapshot()
        self.assertEqual(value.fetched_rows, 4)
        self.assertEqual(value.unattributed_rows, 2)
        self.assertEqual(value.activities, (('activity-a', 2),))
        self.assertEqual(value.overflow_rows, 0)

    def test_malformed_fetched_rows_count_and_failed_fetch_is_partial(self):
        m = api(self)
        connection = mock.Mock()
        connection.execute.return_value.fetchall.return_value = [('a', 'b')]
        with m.measure_execution_reads() as measurement:
            reader = _EvidenceRead(connection, standalone=True)
            with self.assertRaises(_Unavailable):
                reader.query('SELECT value', (), records=1, octets=100, cells=1)
            connection.execute.return_value.fetchall.side_effect = RuntimeError('lost cursor')
            with self.assertRaises(RuntimeError):
                reader.query('SELECT value', (), records=1, octets=100, cells=1)
            value = measurement.snapshot()
        self.assertEqual(value.fetched_rows, 1)
        self.assertEqual(value.state, 'partial')

    def test_nested_scope_restores_activity_and_overflow_never_becomes_overhead(self):
        m = api(self)
        with m.measure_execution_reads() as measurement:
            for index in range(40):
                with m.activity_evidence_reads('activity-' + str(index)):
                    m.fetched_evidence_rows(2)
            m.fetched_evidence_rows(3)
            value = measurement.snapshot()
        self.assertEqual(value.fetched_rows, 83)
        self.assertEqual(value.unattributed_rows, 3)
        self.assertGreater(value.overflow_rows, 0)
        self.assertEqual(sum(n for _, n in value.activities) + value.overflow_rows, 80)
        self.assertEqual(m.ExecutionEvidenceReads.from_descriptor(value.descriptor()), value)

    def test_descriptor_fit_never_breaks_existing_payload_or_loses_subtotal(self):
        m = api(self)
        with m.measure_execution_reads() as measurement:
            for index in range(16):
                with m.activity_evidence_reads('activity-' + str(index)):
                    m.fetched_evidence_rows(7)
            value = measurement.snapshot()
        fitted = m.with_evidence_reads({'existing': 'x' * 700}, value, maximum_bytes=1024)
        self.assertLessEqual(len(json.dumps(fitted, ensure_ascii=True).encode()), 1024)
        retained = m.ExecutionEvidenceReads.from_descriptor(fitted['evidence_reads'])
        self.assertEqual(retained.fetched_rows, 112)
        self.assertGreater(retained.overflow_rows, 0)
        full = {'existing': 'x' * 1000}
        self.assertEqual(m.with_evidence_reads(full, value, maximum_bytes=1024), full)

    def test_closed_measure_rejects_false_totals_and_bool_counts(self):
        m = api(self)
        base = dict(state='complete', fetched_rows=2, unattributed_rows=2, overflow_rows=0, activities=[])
        for bad in ({**base, 'fetched_rows': True}, {**base, 'fetched_rows': 3},
                    {**base, 'extra': 1}, {**base, 'state': 'estimated'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                m.ExecutionEvidenceReads.from_descriptor(bad)


class PostgresExecutionEvidenceReadTests(PostgresEffectAttemptCoordinatorFixture, unittest.TestCase):
    def test_completion_persists_actual_measure_and_exact_replay_does_not_charge_twice(self):
        api(self)
        harness = self.coordinator_harness()
        command = self.coordinator_command()
        result = harness.coordinator.execute(command)
        with self.unit_of_work() as uow:
            receipt = uow.stores.execution.command_receipt_for_idempotency(command.run_id, command.idempotency_key.value)
        self.assertIsNotNone(receipt.result.evidence_reads)
        measure = receipt.result.evidence_reads
        self.assertEqual(measure.state, 'complete')
        self.assertGreater(measure.fetched_rows, 0)
        self.assertEqual(harness.coordinator.execute(command), result)
        with self.unit_of_work() as uow:
            replay = uow.stores.execution.command_receipt_for_idempotency(command.run_id, command.idempotency_key.value)
        self.assertEqual(replay.result.evidence_reads, measure)

    def test_acknowledged_failure_retains_partial_sample_and_no_effect(self):
        m = api(self)
        from control_plane_kit_operations.coordinator import ExecutionCommandPreparationFailure
        harness = self.coordinator_harness()
        command = self.coordinator_command()

        def fail_after_read(_command):
            with self.unit_of_work() as uow:
                reader = _EvidenceRead(uow.stores.connection, standalone=True)
                with m.activity_evidence_reads('activity-a'):
                    reader.query("SELECT 'observed'::text", (), records=1, octets=64, cells=1)
            raise ExecutionCommandPreparationFailure('material-unavailable', preparation_exit_acknowledged=True)

        harness.coordinator._clock = lambda: '2098-01-01T00:00:21Z'
        with self.lease_observation('2098-01-01T00:00:22Z'), mock.patch.object(
                harness.coordinator, '_execute_admitted', side_effect=fail_after_read):
            with self.assertRaises(ExecutionCommandPreparationFailure) as caught:
                harness.coordinator.execute(command)
        self.assertEqual(caught.exception.diagnostic_status, 'recorded')
        with self.unit_of_work() as uow:
            receipt = uow.stores.execution.command_receipt_for_idempotency(command.run_id, command.idempotency_key.value)
        self.assertEqual(receipt.diagnostic.evidence_reads.state, 'partial')
        self.assertGreaterEqual(receipt.diagnostic.evidence_reads.fetched_rows, 1)
        self.assertEqual(receipt.diagnostic.evidence_reads.activities, (('activity-a', 1),))
        self.assertEqual(harness.adapter.runtime_calls, [])
