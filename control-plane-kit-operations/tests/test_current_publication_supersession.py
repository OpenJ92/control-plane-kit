"""Publication and an obsolete worker competing over one outgoing Current."""
import unittest
from dataclasses import replace
from uuid import uuid4

from control_plane_kit_core.operations import RunId
from control_plane_kit_core.operations.lifecycle import RecoveryScope
from control_plane_kit_operations.advancement import CurrentGraphAdvancementConflict
from control_plane_kit_operations.execution_lease_recovery import (
    RecoveryAuthority, RenewExpiredExecutionClaim,
)
from control_plane_kit_operations.execution_lease_recovery_interpreter import (
    ExecutionLeaseRecoveryCommandService,
)
from control_plane_kit_operations.lifecycle import ExecutionLeaseDuration, RunLifecycleConflict
from control_plane_kit_operations.workflows import IdempotencyKey
from tests.receiver_canonical_acceptance_fixture import ReceiverCanonicalAcceptanceFixture


class CurrentPublicationSupersessionTests(ReceiverCanonicalAcceptanceFixture, unittest.TestCase):
    def test_expired_undispatched_run_is_closed_atomically_with_current(self):
        self.desired_receiver("selected", graph=self.canonical_receiver_graph)
        self.plan_and_admit("older")
        older = self.ready_run("older")
        completed, _, plan = self.retained_success("selected")

        # A worker still holding a usable lease must keep publication blocked.
        with self.assertRaises(CurrentGraphAdvancementConflict):
            self.advance(completed, "publish")
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                             plan.base_graph_id)

        self.assertEqual(self.connection.execute(
            "UPDATE cpk_execution_requests SET lease_expires_at = clock_timestamp() "
            "WHERE request_id = %s", (older.request.identity.request_id,),
        ).rowcount, 1)
        advanced = self.advance(completed, "publish")
        self.assertEqual(self.advance(completed, "publish"), replace(advanced, replayed=True))
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                             plan.desired_graph_id)

        renewal = RenewExpiredExecutionClaim(
            older.request.identity.request_id, RunId(older.run.run_id), older.request.claim.fence,
            RecoveryAuthority("operator-a", "recovery", (RecoveryScope.RENEW_CLAIM,)),
            ExecutionLeaseDuration(600), IdempotencyKey("renew-after-publication"),
        )
        service = ExecutionLeaseRecoveryCommandService(self.unit_of_work,
            id_factory=lambda: uuid4().hex)
        with self.assertRaises(RunLifecycleConflict):
            service.execute(renewal)
