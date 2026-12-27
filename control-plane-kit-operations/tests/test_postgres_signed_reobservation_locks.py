"""Signed recovery must not invert the runtime assignment writer's row locks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from queue import Queue
from uuid import uuid4

from psycopg.errors import LockNotAvailable

from control_plane_kit_operations import GrantManagedRuntimeAccess, IdempotencyKey
from control_plane_kit_operations.health_reobservation import HealthReobservationApprovalService
from control_plane_kit_operations.prepared_replacement_handoff import HandoffIneligible
from tests import test_postgres_coordinator_permissions as signed
from tests import test_postgres_effect_attempt_start_concurrency as concurrency
from tests.test_managed_application_chain import now


class PostgresSignedReobservationLockTests(signed._CoordinatorManagementPermissionFixture):
    invocation_case = signed.PostgresCoordinatorHealthInvocationTests.invocation_case
    actual_final = signed.PostgresCoordinatorHealthInvocationTests.actual_final
    signed_return = signed.PostgresCoordinatorHealthInvocationTests.signed_return
    signed_preview = signed.PostgresCoordinatorHealthInvocationTests.signed_preview
    _factory_with_pids = concurrency.PostgresEffectAttemptStartConcurrencyTests._factory_with_pids
    _wait_until_blocked_by = concurrency.PostgresEffectAttemptStartConcurrencyTests._wait_until_blocked_by

    @contextmanager
    def blocked_approval(self, marker, proposal):
        pids = Queue()
        service = HealthReobservationApprovalService(self._factory_with_pids(pids))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.unit_of_work() as writer:
                # Hold the first row a concurrent assignment change locks.
                writer.stores.runtime_authorities.get_registration_for_update(
                    "workspace-a", self.graph.runtimes["docker"].authority_ref, proposal["runtime_registration_id"])
                connection = writer.stores.connection
                approval = pool.submit(service.approve, self.approver, run_id=self.run_id,
                    activity_id=marker.activity_id, attempt=1, dispatch_id=marker.invocation_id,
                    next_worker=self.successor, proposal_fingerprint=proposal["proposal_fingerprint"],
                    idempotency_key="approve-with-registration-held")
                self._wait_until_blocked_by(pids.get(timeout=5), connection.info.backend_pid)
                # Probe the writer's second lock without creating a deadlock.
                try:
                    row = connection.execute(
                        "SELECT revision FROM cpk_managed_runtime_assignments WHERE assignment_id=%s FOR UPDATE NOWAIT",
                        (marker.decision.assignment_id,)).fetchone()
                except LockNotAvailable:
                    self.fail("signed approval held the assignment while waiting for its runtime registration")
                self.assertEqual(row, (marker.decision.assignment_revision,))
                yield writer, approval

    async def test_signed_reobservation_approval_locks_registration_before_assignment(self):
        _, _, marker = await self.signed_return()
        with self.blocked_approval(marker, self.signed_preview(marker)) as (_, approval):
            self.assertFalse(approval.done())
        receipt = approval.result(timeout=15)
        self.assertEqual(receipt["next_generation"], self.generation + 1)
        self.assertEqual(self.signed_preview(marker), receipt)
        self.assertEqual(len(self.health.final_calls), 1)

    async def test_signed_reobservation_approval_rechecks_regrant_after_registration_wait(self):
        _, _, marker = await self.signed_return()
        proposal = self.signed_preview(marker)
        with self.blocked_approval(marker, proposal) as (writer, approval):
            # Same capability and registration, but a different authorization revision.
            grant = GrantManagedRuntimeAccess(self.admin_context, "workspace-a", "docker",
                self.graph.runtimes["docker"].authority_ref, proposal["runtime_registration_id"],
                "local-docker", marker.decision.assignment_revision, IdempotencyKey("regrant-while-waiting"))
            writer.stores.managed_runtime_assignments.change(grant, "grant",
                capability_policy=self.capabilities, clock=now, id_factory=lambda: uuid4().hex)
            writer.commit()
        with self.assertRaisesRegex(HandoffIneligible, "management assignment changed"):
            approval.result(timeout=15)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.get_request(self.request_id).claim.generation, self.generation)
            self.assertIsNone(uow.stores.activity_history.prepared_handoff_action(proposal["authorization_id"]))
        self.assertEqual(len(self.health.final_calls), 1)
