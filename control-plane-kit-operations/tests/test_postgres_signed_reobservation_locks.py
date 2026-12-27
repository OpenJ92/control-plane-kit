"""Signed recovery must not invert the runtime assignment writer's row locks."""
import asyncio
import threading
import time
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

    async def test_signed_chain_three_four_use_fresh_admissions_and_returning_worker(self):
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError
        from control_plane_kit_operations.execution_invocation_service import _BoundHealthInvocations
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationKind
        retained_root_permits = []
        record_outcome = _BoundHealthInvocations.record_outcome
        def retain_root_permit(port, permit, outcome):
            result = record_outcome(port, permit, outcome)
            if permit.record.attempt == 1 and permit.record.kind is ExecutionInvocationKind.SIGNED_HEALTH_TRANSPORT:
                retained_root_permits.append((port, permit))
            return result
        with mock.patch.object(_BoundHealthInvocations, "record_outcome", retain_root_permit):
            marker, _ = await self.unsent_signed_successor()
        (root_port, root_permit), = retained_root_permits
        old_port = self.health.invocations
        root, second = self.chain_marker(1), self.chain_marker(2)
        self.expire_successor_lease()
        owner = self.permission_coordinator()
        service, args = self.chain_approval(marker)
        receipt = service.approve(self.approver, **args)
        before = self.successor_preview_truth()
        self.assertEqual(service.approve(self.approver, **args), receipt)
        self.assertEqual(self.successor_preview_truth(), before)
        root_port.record_outcome(root_permit, "returned")
        self.assertEqual(self.successor_preview_truth(), before)
        with self.assertRaises(ExecutionInvocationControlError):
            root_port.record_outcome(root_permit, "unknown")
        self.assertEqual(self.successor_preview_truth(), before)
        with self.assertRaises(ExecutionInvocationControlError):
            old_port.admit("signed-health-transport")
        command = self.chain_command(receipt)
        from control_plane_kit_operations.coordinator import ExecutionCoordinatorDenied
        from control_plane_kit_operations.execution_read_measurement import current_evidence_reads
        before = self.successor_preview_truth()
        with self.assertRaises(ExecutionCoordinatorDenied):
            await owner.reobserve_health(replace(command, execution=replace(command.execution,
                fence=replace(command.execution.fence, generation=receipt["next_generation"] + 1))),
                authorization_id=receipt["authorization_id"])
        self.assertEqual(self.successor_preview_truth(), before)
        measurements = []
        premature = []
        port_type = type(old_port)
        admit = port_type.admit
        def measured_admit(port, kind, *, authorization_id=None):
            number = port.started.preparation.identity.attempt
            if number == 4 and kind == "secret-resolution":
                # Try to skip ahead before either lookup, then after only the
                # transit lookup. Neither request may change the planned slot.
                previous = self.chain_marker(number)[1]
                with self.assertRaises(ExecutionInvocationControlError):
                    admit(port, "signed-health-transport")
                self.assertEqual(self.chain_marker(number)[1], previous)
                premature.append(len(self.health.preparation_calls) - 6)
            started = time.monotonic()
            before_read = current_evidence_reads(partial=True)
            try:
                return admit(port, kind, authorization_id=authorization_id)
            finally:
                after_read = current_evidence_reads(partial=True)
                self.assertIsNotNone(before_read)
                self.assertIsNotNone(after_read)
                measurements.append((port.started.preparation.identity.attempt, kind,
                    time.monotonic() - started, after_read.fetched_rows - before_read.fetched_rows))
        with mock.patch.object(port_type, "admit", measured_admit), self.assertRaises(asyncio.CancelledError):
            await owner.reobserve_health(command, authorization_id=receipt["authorization_id"])
        third, marker3, prep3 = self.chain_marker(3)
        self.assertEqual(third.state.prior_attempt.attempt, 2)
        self.assertEqual(marker3.disposition.value, "planned")
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (6, 1))
        # A valid authorization for an ancestor cannot reload this attempt.
        from control_plane_kit_operations.health_signing_authority import (
            HealthSigningAuthorityUnavailable, _reload_for_start,
        )
        reload = _reload_for_start(self.health.invocations.start.start, third.state.identity, command.context)
        self.assertEqual(reload.authorization_id, receipt["authorization_id"])
        with self.assertRaises(HealthSigningAuthorityUnavailable):
            owner._health_signing_authority.execute(replace(
                reload, authorization_id="health-reobservation:" + root[1].invocation_id))
        before = self.successor_preview_truth()
        replay = await owner.reobserve_health(command, authorization_id=receipt["authorization_id"])
        self.assertEqual(replay.status.value, "uncertain")
        self.assertEqual(self.successor_preview_truth(), before)
        self.expire_successor_lease()
        service4, args4 = self.chain_approval(marker3, worker=self.member)
        receipt4 = service4.approve(self.approver, **args4)
        self.assertEqual(receipt4["next_generation"], receipt["next_generation"] + 1)
        self.assertEqual(receipt4["next_worker_id"], root[0].state.fence.worker_id)
        self.health.before_final = None
        def stop_after_admission():
            raise asyncio.CancelledError("fourth transport admitted, no outcome")
        self.health.after_final_admission = stop_after_admission
        with mock.patch.object(port_type, "admit", measured_admit), self.assertRaises(asyncio.CancelledError):
            await owner.reobserve_health(self.chain_command(receipt4, self.original),
                                         authorization_id=receipt4["authorization_id"])
        fourth, marker4, prep4 = self.chain_marker(4)
        self.assertEqual(fourth.state.prior_attempt.attempt, 3)
        self.assertEqual((marker4.disposition.value, marker4.outcome.value), ("admitted", "pending"))
        self.assertEqual(premature, [0, 1])
        self.assertIsNone(marker4.verification_verdict)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (8, 1))
        self.assertEqual(len(set(self.health.preparation_calls)), 8)
        self.assertEqual(len({second[1].invocation_id, marker3.invocation_id, marker4.invocation_id}), 3)
        self.assertEqual(len({second[2].transit_authorization_id, prep3.transit_authorization_id,
                              prep4.transit_authorization_id}), 3)
        self.assertEqual(self.chain_marker(1), root)
        self.assertEqual(self.chain_marker(2), second)
        self.assertTrue(all(count == 0 for count in self.health.dispatch_active_transactions))
        self.assertEqual([(attempt, kind) for attempt, kind, _, _ in measurements],
                         [(3, "secret-resolution"), (3, "secret-resolution"),
                          (4, "secret-resolution"), (4, "secret-resolution"), (4, "signed-health-transport")])
        self.assertTrue(all(elapsed >= 0 and rows > 0 for _, _, elapsed, rows in measurements))
        # Five bounded samples: actual elapsed admission time and fetched-row
        # deltas, not reservations, a deadline assertion, or complete run cost.
        print("signed-chain-admissions", measurements)

    async def test_signed_approval_wins_before_stale_transport_admission(self):
        from control_plane_kit_operations.postgres import PostgresExecutionStore
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError
        marker, _ = await self.unsent_signed_successor()
        old_port = self.health.invocations
        self.expire_successor_lease()
        service, args = self.chain_approval(marker)
        entered, old_pids, competitor_pids = Queue(), Queue(), Queue()
        competitor = HealthReobservationApprovalService(self._factory_with_pids(competitor_pids))
        competing_args = {**args, "idempotency_key": "simultaneous-competing-approval"}
        release = threading.Event()
        rotate = PostgresExecutionStore._rotate_request_claim
        def held_rotation(store, *positional, **keywords):
            result = rotate(store, *positional, **keywords)
            entered.put(store._connection.info.backend_pid)
            if not release.wait(15):
                raise AssertionError("approval rotation was not released")
            return result
        with ThreadPoolExecutor(max_workers=3) as pool, \
                mock.patch.object(PostgresExecutionStore, "_rotate_request_claim", held_rotation), \
                mock.patch.object(old_port.service, "_unit_of_work_factory", self._factory_with_pids(old_pids)):
            approval = pool.submit(service.approve, self.approver, **args)
            try:
                approval_pid = entered.get(timeout=10)
                admission = pool.submit(old_port.admit, "signed-health-transport")
                self._wait_until_blocked_by(old_pids.get(timeout=5), approval_pid)
                self.assertFalse(admission.done())
                competing = pool.submit(competitor.approve, self.approver, **competing_args)
                self._wait_until_blocked_by(competitor_pids.get(timeout=5), approval_pid)
                self.assertFalse(competing.done())
            finally:
                release.set()
            receipt = approval.result(timeout=15)
            with self.assertRaises(ExecutionInvocationControlError):
                admission.result(timeout=15)
            with self.assertRaises(ValueError):
                competing.result(timeout=15)
        with self.unit_of_work() as uow:
            request = uow.stores.execution.get_request(self.request_id)
            self.assertEqual(request.claim.generation, receipt["next_generation"])
            retained = uow.stores.activity_history.prepared_handoff_action(receipt["authorization_id"])
            self.assertEqual(retained.idempotency_key, args["idempotency_key"])
            self.assertIsNone(uow.stores.activity_history.action_for_idempotency(
                request.identity.session_id, competing_args["idempotency_key"]))
        self.assertEqual(receipt["next_generation"], self.unsent_signed_command.execution.fence.generation + 1)
        self.assertEqual(self.chain_marker(2)[1], marker)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (4, 1))

    async def test_signed_transport_wins_and_blocks_competing_approval(self):
        from control_plane_kit_operations.postgres import PostgresExecutionStore
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationDisposition
        marker, _ = await self.unsent_signed_successor()
        old_port = self.health.invocations
        entered, approval_pids = Queue(), Queue()
        release = threading.Event()
        replace_invocation = PostgresExecutionStore.replace_command_invocation
        def held_transport(store, expected, replacement):
            changed = replace_invocation(store, expected, replacement)
            if expected.invocation_id == marker.invocation_id and replacement.disposition is ExecutionInvocationDisposition.ADMITTED:
                entered.put(store._connection.info.backend_pid)
                if not release.wait(15):
                    raise AssertionError("transport admission was not released")
            return changed
        # No eligible expired-lease preview exists while old admission is valid.
        # This nonauthoritative request must fail against the admitted transport,
        # before fingerprint approval; we do not rewind expiry or forge a permit.
        service, args = self.chain_approval(marker, proposal={"proposal_fingerprint": "0" * 64},
                                           factory=self._factory_with_pids(approval_pids))
        with ThreadPoolExecutor(max_workers=2) as pool, \
                mock.patch.object(PostgresExecutionStore, "replace_command_invocation", held_transport):
            admission = pool.submit(old_port.admit, "signed-health-transport")
            try:
                admission_pid = entered.get(timeout=10)
                approval = pool.submit(service.approve, self.approver, **args)
                self._wait_until_blocked_by(approval_pids.get(timeout=5), admission_pid)
                self.assertFalse(approval.done())
            finally:
                release.set()
            admission.result(timeout=15)
            with self.assertRaisesRegex(ValueError, "signed transport was already admitted or denied"):
                approval.result(timeout=15)
        self.expire_successor_lease()
        before = self.successor_preview_truth()
        with self.assertRaisesRegex(ValueError, "signed transport was already admitted or denied"):
            self.chain_preview(marker)
        with self.unit_of_work() as uow:
            request = uow.stores.execution.get_request(self.request_id)
            self.assertEqual(request.claim.generation, self.unsent_signed_command.execution.fence.generation)
            self.assertIsNone(uow.stores.activity_history.prepared_handoff_action(
                "health-reobservation:" + marker.invocation_id))
        self.assertEqual(self.successor_preview_truth(), before)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (4, 1))

    async def test_signed_approval_rollback_lost_ack_and_conflicting_key(self):
        from control_plane_kit_operations.postgres import PostgresUnitOfWork
        marker, _ = await self.unsent_signed_successor()
        self.expire_successor_lease()
        service, args = self.chain_approval(marker)
        before = self.successor_preview_truth()
        with mock.patch.object(PostgresUnitOfWork, "commit", side_effect=InterruptedError("rollback")):
            with self.assertRaises(InterruptedError):
                service.approve(self.approver, **args)
        self.assertEqual(self.successor_preview_truth(), before)
        original_exit = PostgresUnitOfWork.__exit__
        fired = []
        def lost_ack(unit, kind, value, traceback):
            selected = unit.stores.activity_history.prepared_handoff_action(
                "health-reobservation:" + marker.invocation_id) is not None
            result = original_exit(unit, kind, value, traceback)
            if selected and kind is None and not fired:
                fired.append(True)
                raise InterruptedError("committed approval acknowledgement lost")
            return result
        with mock.patch.object(PostgresUnitOfWork, "__exit__", lost_ack):
            with self.assertRaises(InterruptedError):
                service.approve(self.approver, **args)
        self.assertEqual(fired, [True])
        committed = self.successor_preview_truth()
        receipt = service.approve(self.approver, **args)
        self.assertEqual(receipt["next_generation"], self.unsent_signed_command.execution.fence.generation + 1)
        self.assertEqual(self.successor_preview_truth(), committed)
        with self.assertRaises(ValueError):
            service.approve(self.approver, **{**args, "idempotency_key": "competing-chain-approval"})
        self.assertEqual(self.successor_preview_truth(), committed)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (4, 1))

    async def test_signed_regrant_invalidates_preview_and_cannot_revive_approval(self):
        from control_plane_kit_operations import GrantWorkspacePermissions
        from control_plane_kit_operations.execution_invocations import SIGNED_CHECK_SCOPES
        from control_plane_kit_operations.coordinator import ExecutionCoordinatorConflict, ExecutionCoordinatorDenied
        marker, _ = await self.unsent_signed_successor()
        self.expire_successor_lease()
        service, stale = self.chain_approval(marker)
        self.permissions.grant(GrantWorkspacePermissions(self.admin_context, "workspace-a",
            self.successor, SIGNED_CHECK_SCOPES, 1, IdempotencyKey("regrant-before-chain-approval")))
        before = self.successor_preview_truth()
        with self.assertRaises(ValueError):
            service.approve(self.approver, **stale)
        self.assertEqual(self.successor_preview_truth(), before)
        service, current = self.chain_approval(marker)
        self.assertNotEqual(current["proposal_fingerprint"], stale["proposal_fingerprint"])
        receipt = service.approve(self.approver, **current)
        self.permissions.grant(GrantWorkspacePermissions(self.admin_context, "workspace-a",
            self.successor, SIGNED_CHECK_SCOPES, 2, IdempotencyKey("regrant-after-chain-approval")))
        before = self.successor_preview_truth()
        owner = self.permission_coordinator()
        with self.assertRaises((ExecutionCoordinatorConflict, ExecutionCoordinatorDenied)):
            await owner.reobserve_health(self.chain_command(receipt), authorization_id=receipt["authorization_id"])
        self.assertEqual(self.successor_preview_truth(), before)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (4, 1))

    async def test_signed_approval_rechecks_current_signing_and_custody(self):
        marker, _ = await self.unsent_signed_successor()
        self.expire_successor_lease()
        _, args = self.chain_approval(marker)
        _, _, preparation = self.chain_marker(2)
        with self.unit_of_work() as uow:
            use = uow.stores.secret_use_authorizations.get("workspace-a", preparation.transit_authorization_id)
        before = self.successor_preview_truth()
        signing_before = self.rows("cpk_delegation_signing_keys")
        custody_before = self.rows("cpk_secret_references")
        for label, query, identity in (
                ("signing-registration", "UPDATE cpk_delegation_signing_keys SET status='revoked', "
                 "revoked_by='operator-test', revoked_at=clock_timestamp() WHERE registration_id=%s",
                 preparation.transit_key_registration_id),
                ("custody-reference", "UPDATE cpk_secret_references SET status='revoked', "
                 "revoked_by='operator-test', revoked_at=clock_timestamp() WHERE registration_id=%s",
                 use.reference_registration_id)):
            @contextmanager
            def changed_selection():
                with self.unit_of_work() as uow:
                    changed = uow.stores.connection.execute(query + " RETURNING registration_id", (identity,)).fetchall()
                    self.assertEqual(changed, [(identity,)])
                    yield uow
            with self.subTest(drift=label):
                owner = HealthReobservationApprovalService(changed_selection)
                with self.assertRaises(ValueError):
                    owner.approve(self.approver, **args)
            self.assertEqual(self.successor_preview_truth(), before)
            self.assertEqual(self.rows("cpk_delegation_signing_keys"), signing_before)
            self.assertEqual(self.rows("cpk_secret_references"), custody_before)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (4, 1))
