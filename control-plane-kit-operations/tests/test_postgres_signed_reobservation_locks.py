"""Signed recovery must not invert the runtime assignment writer's row locks."""
import asyncio
from dataclasses import replace
from unittest import mock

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


class PostgresSignedSuccessorChainTests(signed._CoordinatorManagementPermissionFixture):
    invocation_case = signed.PostgresCoordinatorHealthInvocationTests.invocation_case
    actual_final = signed.PostgresCoordinatorHealthInvocationTests.actual_final
    signed_return = signed.PostgresCoordinatorHealthInvocationTests.signed_return
    signed_preview = signed.PostgresCoordinatorHealthInvocationTests.signed_preview
    approve_signed = signed.PostgresCoordinatorHealthInvocationTests.approve_signed
    unsent_signed_successor = signed.PostgresCoordinatorHealthInvocationTests.unsent_signed_successor
    successor_preview_truth = signed.PostgresCoordinatorHealthInvocationTests.successor_preview_truth
    expire_successor_lease = signed.PostgresCoordinatorHealthInvocationTests.expire_successor_lease
    _factory_with_pids = concurrency.PostgresEffectAttemptStartConcurrencyTests._factory_with_pids
    _wait_until_blocked_by = concurrency.PostgresEffectAttemptStartConcurrencyTests._wait_until_blocked_by

    def chain_preview(self, marker, worker=None):
        from control_plane_kit_operations.health_reobservation import read_health_reobservation
        with self.unit_of_work() as uow:
            return read_health_reobservation(uow.stores, "workspace-a", self.run_id,
                marker.activity_id, marker.attempt, marker.invocation_id,
                (worker or self.successor).subject_id)

    def chain_approval(self, marker, *, worker=None, proposal=None, key=None, factory=None):
        worker = worker or self.successor
        proposal = proposal or self.chain_preview(marker, worker)
        service = HealthReobservationApprovalService(factory or self.unit_of_work)
        args = dict(run_id=self.run_id, activity_id=marker.activity_id, attempt=marker.attempt,
            dispatch_id=marker.invocation_id, next_worker=worker,
            proposal_fingerprint=proposal["proposal_fingerprint"],
            idempotency_key=key or f"approve-chain-{marker.attempt}")
        return service, args

    def chain_command(self, receipt, context=None):
        from control_plane_kit_operations.coordinator import health_reobservation_command_key
        command = self.unsent_signed_command
        execution = replace(command.execution,
            authority=replace(command.execution.authority, worker_id=receipt["next_worker_id"]),
            fence=replace(command.execution.fence, worker_id=receipt["next_worker_id"],
                          generation=receipt["next_generation"]),
            idempotency_key=IdempotencyKey(health_reobservation_command_key(receipt["authorization_id"])))
        return replace(command, execution=execution, context=context or self.successor_context)

    def chain_marker(self, number):
        from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationKind
        with self.unit_of_work() as uow:
            attempt = uow.stores.effect_attempts.get(EffectAttemptIdentity(
                RunId(self.run_id), self.health_activity.activity_id.value, number))
            marker = uow.stores.execution.original_final_invocation(attempt.state.identity,
                original_event_id=attempt.original_start_event.event_id,
                request_fingerprint=attempt.state.request_fingerprint,
                kind=ExecutionInvocationKind.SIGNED_HEALTH_TRANSPORT)
            preparation = uow.stores.health_effect_preparations.get(attempt.state.identity)
        return attempt, marker, preparation

    async def test_internal_signed_chain_three_four_use_fresh_admissions_and_returning_worker(self):
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError
        marker, _ = await self.unsent_signed_successor()
        old_port = self.health.invocations
        root, second = self.chain_marker(1), self.chain_marker(2)
        self.expire_successor_lease()
        owner = self.permission_coordinator()
        service, args = self.chain_approval(marker)
        receipt = service._approve(self.approver, **args)
        before = self.successor_preview_truth()
        self.assertEqual(service._approve(self.approver, **args), receipt)
        self.assertEqual(self.successor_preview_truth(), before)
        with self.assertRaises(ExecutionInvocationControlError):
            old_port.admit("signed-health-transport")
        command = self.chain_command(receipt)
        with self.assertRaises(asyncio.CancelledError):
            await owner._reobserve_health(command, authorization_id=receipt["authorization_id"])
        third, marker3, prep3 = self.chain_marker(3)
        self.assertEqual(third.state.prior_attempt.attempt, 2)
        self.assertEqual(marker3.disposition.value, "planned")
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (6, 1))
        before = self.successor_preview_truth()
        replay = await owner._reobserve_health(command, authorization_id=receipt["authorization_id"])
        self.assertEqual(replay.status.value, "uncertain")
        self.assertEqual(self.successor_preview_truth(), before)
        self.expire_successor_lease()
        service4, args4 = self.chain_approval(marker3, worker=self.member)
        receipt4 = service4._approve(self.approver, **args4)
        self.assertEqual(receipt4["next_generation"], receipt["next_generation"] + 1)
        self.assertEqual(receipt4["next_worker_id"], root[0].state.fence.worker_id)
        self.health.before_final = None
        def stop_after_admission():
            raise asyncio.CancelledError("fourth transport admitted, no outcome")
        self.health.after_final_admission = stop_after_admission
        with self.assertRaises(asyncio.CancelledError):
            await owner._reobserve_health(self.chain_command(receipt4, self.original),
                                         authorization_id=receipt4["authorization_id"])
        fourth, marker4, prep4 = self.chain_marker(4)
        self.assertEqual(fourth.state.prior_attempt.attempt, 3)
        self.assertEqual((marker4.disposition.value, marker4.outcome.value), ("admitted", "pending"))
        self.assertIsNone(marker4.verification_verdict)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (8, 1))
        self.assertEqual(len(set(self.health.preparation_calls)), 8)
        self.assertEqual(len({second[1].invocation_id, marker3.invocation_id, marker4.invocation_id}), 3)
        self.assertEqual(len({second[2].transit_authorization_id, prep3.transit_authorization_id,
                              prep4.transit_authorization_id}), 3)
        self.assertEqual(self.chain_marker(1), root)
        self.assertEqual(self.chain_marker(2), second)
        self.assertTrue(all(count == 0 for count in self.health.dispatch_active_transactions))
