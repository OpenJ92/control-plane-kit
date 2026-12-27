"""A second observation is a separate, explicitly approved effect."""
import asyncio
import unittest

import control_plane_kit_operations as ops
from tests.test_postgres_ordinary_handoff_continuation import (
    _DeclaredSampleAdapter, _OrdinaryHandoffContinuationFixture,
)


class HealthReobservationApprovalTests(_OrdinaryHandoffContinuationFixture, unittest.TestCase):
    def stopped(self, *, persist=False):
        self.expire_claim()
        old = self.approval(self.b, self.preview(self.b))

        def lost_reply():
            raise ops.ExecutionInvocationConflict()

        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=persist,
                                         after_check_return=lost_reply)
        with self.assertRaises(ops.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(
                self.handoff_command(old), original_dispatch_id=self.marker.invocation_id,
                handoff_id=old["handoff_id"]))
        self.assertEqual(len(adapter.sends), 1)

    def new_preview(self):
        from control_plane_kit_operations.health_reobservation import read_health_reobservation
        with self.unit_of_work() as uow:
            return read_health_reobservation(uow.stores, self.workspace, self.run_id,
                self.marker.activity_id, self.marker.attempt, self.marker.invocation_id, self.c.subject_id)

    def test_expired_checked_attempt_requires_its_own_approval(self):
        self.stopped()
        with self.assertRaisesRegex(ValueError, "original worker lease is active"):
            self.new_preview()
        self.expire_claim()
        before = self.historical()
        proposal = self.new_preview()
        self.assertEqual(proposal["status"], "approval-required")
        from control_plane_kit_operations.health_reobservation import HealthReobservationApprovalService
        owner = HealthReobservationApprovalService(self.unit_of_work)
        args = dict(run_id=self.run_id, activity_id=self.marker.activity_id, attempt=self.marker.attempt,
                    dispatch_id=self.marker.invocation_id, next_worker=self.c, idempotency_key="observe-again",
                    proposal_fingerprint=proposal["proposal_fingerprint"])
        receipt = owner.approve(self.approver, **args)
        self.assertEqual(receipt, self.new_preview())
        from control_plane_kit_operations.health_reobservation import read_health_reobservation
        with self.unit_of_work() as uow, self.assertRaises(ValueError):
            read_health_reobservation(uow.stores, "other-workspace", self.run_id,
                self.marker.activity_id, self.marker.attempt, self.marker.invocation_id, self.c.subject_id)
        self.assertEqual(receipt, owner.approve(self.approver, **args))
        self.assertEqual(self.read()[0].generation, receipt["next_generation"])
        self.assertEqual(self.read()[0].worker_id, self.c.subject_id)
        self.assertEqual(self.historical(), before)
        from control_plane_kit_operations.health_reobservation import validate_health_reobservation
        from control_plane_kit_operations._configuration_preparation import _configuration_accounting
        def validated(admitted):
            with _configuration_accounting(self.run_id) as ledger, self.unit_of_work() as uow:
                result = validate_health_reobservation(uow.stores, receipt, admitted=admitted)
                return result, ledger.used.records
        complete, admission_reads = validated(False)
        (marker, intent, profile), repeated_reads = validated(True)
        self.assertEqual((marker, intent, profile), complete)
        self.assertLess(repeated_reads, admission_reads)
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict
        with self.unit_of_work() as uow, self.assertRaises(ExecutionInvocationConflict):
            uow.stores.execution.matching_approved_verification_family(marker, profile, "0" * 64)
        self.assertEqual(marker.invocation_id, self.marker.invocation_id)
        self.assertEqual(profile.target_fingerprint, self.marker.target_fingerprint)
        self.assertEqual(intent.activity_id.value, self.marker.activity_id)
        with self.assertRaises(ValueError):
            owner.approve(self.approver, **{**args, "idempotency_key": "second-approval"})
        from control_plane_kit_core.policies import PolicyScope
        self.permissions.revoke(ops.RevokeWorkspacePermissions(self.admin_context, self.workspace, self.c,
            (PolicyScope.DELEGATION_KEY_USE,), 1, ops.IdempotencyKey("revoke-reobservation-signer")))
        with self.unit_of_work() as uow, self.assertRaises(ValueError):
            validate_health_reobservation(uow.stores, receipt, admitted=True)

        self.expire_claim()
        before_expired_read = self.historical()
        self.assertEqual(self.new_preview(), receipt)
        self.assertEqual(self.historical(), before_expired_read)
        self.assertEqual(self.read()[0].generation, receipt["next_generation"])
        self.assertEqual(self.read()[0].worker_id, self.c.subject_id)

    def test_existing_verdict_or_live_lease_cannot_authorize_another_send(self):
        self.stopped(persist=True)
        with self.assertRaises(ValueError):
            self.new_preview()
        self.expire_claim()
        with self.assertRaises(ValueError):
            self.new_preview()
