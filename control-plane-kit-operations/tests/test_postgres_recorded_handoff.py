"""A handoff can finish from verified observations without another receiver call."""
import asyncio
import unittest

import control_plane_kit_operations as ops
from control_plane_kit_core.policies import PolicyScope

from tests.test_postgres_ordinary_handoff_continuation import (
    _DeclaredSampleAdapter, _OrdinaryHandoffContinuationFixture,
)


class PostgresRecordedHandoffTests(_OrdinaryHandoffContinuationFixture, unittest.TestCase):
    def prepared(self):
        self.expire_claim()
        receipt = self.approval(self.b, self.preview(self.b))
        return self.handoff_command(receipt), dict(
            original_dispatch_id=self.marker.invocation_id, handoff_id=receipt["handoff_id"])

    def test_one_complete_terminal_history_validation_per_handoff_fold(self):
        command, locator = self.prepared()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0])
        coordinator = self.coordinator(adapter)
        owner = coordinator._invocation_service
        validate = owner._ordinary_result
        validations = []

        def observed(stores, bound, result):
            validations.append((stores, result.effect_id))
            return validate(stores, bound, result)

        owner._ordinary_result = observed
        asyncio.run(coordinator.execute_handoff(command, **locator))
        self.assertEqual(len(adapter.sends), 1)
        self.assertEqual(len(validations), 1)
        self.assertEqual(self.historical()[0].state.status.value, "succeeded")

    def interrupted(self, *, persist=True):
        command, locator = self.prepared()
        def stop_after_return():
            raise ops.ExecutionInvocationConflict()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=persist,
            after_check_return=stop_after_return)
        with self.assertRaises(ops.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(len(adapter.sends), 1)
        self.assertEqual(self.historical()[0].state.status.value, "started")
        with self.unit_of_work() as uow:
            rows = uow.stores.execution.ordinary_verification_invocations(self.marker, self.old_port.profile)
            self.assertEqual(len(rows), 4)
            self.assertTrue(all(row.outcome.value == "returned" for row in rows))
            check, = (row for row in rows if row.kind.value == "ordinary-verification-check")
            self.assertEqual(check.verification_verdict is not None, persist)
        return command, locator, adapter

    def test_fresh_coordinator_records_verified_verdict_without_repeating_calls(self):
        command, locator, adapter = self.interrupted()
        with self.unit_of_work() as uow:
            before = uow.stores.execution.ordinary_verification_invocations(self.marker, self.old_port.profile)
        result = asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertIn(result.status.value, ("completed", "progressed"))
        self.assertEqual(self.historical()[0].state.status.value, "succeeded")
        self.assertEqual(asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator)), result)
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))
        with self.unit_of_work() as uow:
            after = uow.stores.execution.ordinary_verification_invocations(self.marker, self.old_port.profile)
            self.assertEqual(after, before)
            receipt = uow.stores.execution.command_receipt_for_idempotency(self.run_id, command.execution.idempotency_key.value)
            self.assertIsNotNone(receipt.result.evidence_reads)
            self.assertEqual(receipt.result.evidence_reads.state, "partial")
            self.assertGreater(receipt.result.evidence_reads.fetched_rows, 0)

    def test_historical_returns_without_verdict_remain_uncertain(self):
        command, locator, adapter = self.interrupted(persist=False)
        result = asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(result.status.value, "uncertain")
        self.assertEqual(self.historical()[0].state.status.value, "started")
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))

    def test_current_permission_required_to_record_an_already_returned_check(self):
        from control_plane_kit_operations.coordinator import ExecutionCoordinatorDenied
        command, locator, adapter = self.interrupted()
        self.permissions.revoke(ops.RevokeWorkspacePermissions(self.admin_context, self.workspace, self.b,
            (PolicyScope.DELEGATION_KEY_USE,), 1, ops.IdempotencyKey("record-after-revocation")))
        with self.assertRaises(ExecutionCoordinatorDenied):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(self.historical()[0].state.status.value, "started")
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))

    def test_incongruent_stored_verdict_cannot_be_read_or_used_for_recording(self):
        from dataclasses import replace
        from psycopg.types.json import Jsonb
        from control_plane_kit_core.verification import VerificationOutcome
        from control_plane_kit_operations.postgres.execution import validate_execution_invocation_rows
        from control_plane_kit_operations.postgres.current_data_validation import CurrentRowDrift

        self.interrupted()
        with self.unit_of_work() as uow:
            rows = uow.stores.execution.ordinary_verification_invocations(self.marker, self.old_port.profile)
            check, = (row for row in rows if row.verification_verdict is not None)
        verdict = check.verification_verdict
        for label, forged in (
            ("different check", replace(verdict, identity=replace(verdict.identity, check_id="live"))),
            ("different node", replace(verdict, identity=replace(verdict.identity, node_id="other-node"))),
            ("different graph", replace(verdict, identity=replace(verdict.identity, graph_id="other-graph"))),
            ("timeout with HTTP evidence", replace(verdict, outcome=VerificationOutcome.TIMED_OUT)),
            ("malformed below the byte limit", replace(verdict, outcome=VerificationOutcome.MALFORMED)),
            ("failed status reported as passed", replace(verdict, evidence=replace(verdict.evidence, status_code=503))),
        ):
            with self.subTest(label), self.unit_of_work() as uow:
                changed = uow.stores.connection.execute(
                    "UPDATE cpk_execution_command_invocations SET descriptor = %s WHERE invocation_id = %s",
                    (Jsonb(replace(check, verification_verdict=forged).descriptor()), check.invocation_id))
                self.assertEqual(changed.rowcount, 1)
                with self.assertRaises(ops.ExecutionInvocationConflict):
                    uow.stores.execution.ordinary_verification_invocations(self.marker, self.old_port.profile)
                with self.assertRaises(CurrentRowDrift):
                    validate_execution_invocation_rows(uow.stores.connection)

    def test_expired_successor_cannot_record_verified_samples(self):
        command, locator, adapter = self.interrupted()
        self.expire_claim()
        with self.assertRaises(ops.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(self.historical()[0].state.status.value, "started")
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))

    def test_revoked_transit_key_prevents_recording_without_an_external_call(self):
        from control_plane_kit_operations.delegation_signing_keys import (
            DelegationSigningKeyRegistrationService, RevokeDelegationSigningKeyCommand,
        )
        from control_plane_kit_operations.effect_attempt_fold import EffectAttemptFoldConflict
        from tests.test_managed_application_chain import now

        command, locator, adapter = self.interrupted()
        key = self.sample_keys["transit"]
        DelegationSigningKeyRegistrationService(self.unit_of_work).revoke(RevokeDelegationSigningKeyCommand(
            self.workspace, key.purpose, key.issuer, key.key_id, "supervisor", now(),
            (PolicyScope.DELEGATION_KEY_REVOKE,)))
        with self.assertRaises(EffectAttemptFoldConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(self.historical()[0].state.status.value, "started")
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))

    def test_restart_after_fold_acknowledges_same_outcome_without_another_fold(self):
        command, locator = self.prepared()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=True)
        worker = self.coordinator(adapter)
        def lose_response(*args):
            raise ConnectionError("worker exited after committing the fold")
        worker._complete_command = lose_response
        with self.assertRaisesRegex(ConnectionError, "after committing the fold"):
            asyncio.run(worker.execute_handoff(command, **locator))
        previous = self.historical()
        self.assertEqual(previous[0].state.status.value, "succeeded")
        self.assertEqual(asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator)).effects_attempted, 1)
        self.assertEqual(self.historical()[0], previous[0])
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))
        with self.unit_of_work() as uow:
            receipt = uow.stores.execution.command_receipt_for_idempotency(self.run_id, command.execution.idempotency_key.value)
            self.assertEqual(receipt.status.value, "completed")
        self.assertIsNotNone(receipt.result.evidence_reads)
        self.assertEqual(receipt.result.evidence_reads.state, 'partial')
        self.assertGreater(receipt.result.evidence_reads.fetched_rows, 0)
        asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        with self.unit_of_work() as uow:
            replay = uow.stores.execution.command_receipt_for_idempotency(self.run_id, command.execution.idempotency_key.value)
        self.assertEqual(replay.result.evidence_reads, receipt.result.evidence_reads)
        self.assertEqual(len(adapter.sends), 1)

    def test_failed_reply_contradicting_a_stored_pass_is_refused(self):
        from dataclasses import replace
        from control_plane_kit_core.runtime_effects import RuntimeEffectFailure, RuntimeEffectResult
        from control_plane_kit_core.verification import VerificationOutcome

        class ContradictoryReply(_DeclaredSampleAdapter):
            def execute_with_authority(self, request, authority, *, invocations):
                recorded, = super().execute_with_authority(request, authority, invocations=invocations).observations
                other = replace(recorded, outcome=VerificationOutcome.FAILED,
                    evidence=replace(recorded.evidence, status_code=503))
                return RuntimeEffectResult.failed(request.effect_id, RuntimeEffectFailure(
                    "verification-failed", "verification failed"), observations=(other,))

        command, locator = self.prepared()
        adapter = ContradictoryReply(self.sample_support()[0], persist_verdict=True)
        with self.assertRaises(ops.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))
        self.assertEqual(self.historical()[0].state.status.value, "started")
