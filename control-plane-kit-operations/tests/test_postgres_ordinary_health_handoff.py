"""A worker handoff preserves one ordinary HTTP acquisition and fences its previous owner."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import local
from time import monotonic, sleep
import unittest
from uuid import uuid4

import control_plane_kit_operations as operations
from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalKind
from control_plane_kit_operations._execution_lease_recovery_support import locked_recovery_approval
from control_plane_kit_operations.prepared_replacement_handoff import inspect_handoff, verify_handoff_target
from control_plane_kit_operations.prepared_replacement_handoff_approval import (
    PreparedReplacementHandoffApprovalService, load_handoff,
)
from tests.health_effect_start_fixture import HEALTH_SCOPES
from tests.ordinary_handoff_refusal_cases import OrdinaryHandoffRefusalCases
from tests.test_postgres_http_sample_invocations import _HttpSampleFixture


class _OrdinaryHealthHandoffFixture(_HttpSampleFixture):
    def setUp(self):
        self.connection_labels = local()
        super().setUp()
        self.invocations, self.old_port = self.sample_port(acquire=False)
        self.marker = self.old_port.marker
        self.run_id = self.marker.command.run_id
        self.workspace = self.marker.workspace_id
        self.b = replace(self.worker, subject_id="worker-b")
        self.c = replace(self.worker, subject_id="worker-c")
        approver = replace(self.worker, subject_id="supervisor", kind=PrincipalKind.OPERATOR)
        policy = replace(self.admin_policy, known_identities=(*self.admin_policy.known_identities, self.b, self.c, approver))
        self.permissions = operations.WorkspacePermissionCommandService(self.unit_of_work,
            administration_policy=policy, clock=self.clock, id_factory=lambda: uuid4().hex)
        with self.unit_of_work() as uow:
            request = uow.stores.execution.get_request("request-a")
            approval, _, _ = locked_recovery_approval(uow.stores, request)
            verify_handoff_target(uow.stores, self.workspace, self.run_id)
        for identity, scopes in ((self.b, (self.operate, *HEALTH_SCOPES)), (self.c, (self.operate, *HEALTH_SCOPES)),
                (approver, (approval.required_scope,))):
            self.permissions.grant(operations.GrantWorkspacePermissions(self.admin_context, self.workspace,
                identity, scopes, 0, operations.IdempotencyKey("grant-" + identity.subject_id)))
        self.resolver = operations.WorkspaceContextResolver(self.unit_of_work, installation_id="installation-a")
        self.approver = self.resolver.resolve(AuthenticatedPrincipal(approver), self.workspace)

    def connect(self):
        connection = super().connect()
        label = getattr(self.connection_labels, "label", None)
        if label:
            connection.execute("SELECT set_config('application_name', %s, true)", (label,))
        return connection

    def read(self):
        with self.unit_of_work() as uow:
            store = uow.stores.execution
            return (store.get_request("request-a").claim, load_handoff(uow.stores, self.marker.invocation_id),
                store.command_invocation(self.marker.command, self.marker.invocation_id))

    def preview(self, identity):
        with self.unit_of_work() as uow:
            return inspect_handoff(uow.stores, self.workspace, self.run_id, self.marker.activity_id,
                self.marker.attempt, self.marker.invocation_id, identity.subject_id)

    def approval(self, identity, proposal, *, factory=None):
        owner = PreparedReplacementHandoffApprovalService(factory or self.unit_of_work)
        return owner.approve(self.approver, run_id=self.run_id, activity_id=self.marker.activity_id,
            attempt=self.marker.attempt, dispatch_id=self.marker.invocation_id, next_worker=identity,
            proposal_fingerprint=proposal["proposal_fingerprint"], idempotency_key="transfer-" + identity.subject_id)

    def historical(self):
        with self.unit_of_work() as uow:
            stores = uow.stores
            attempt = self.old_port.started.attempt
            return (stores.effect_attempts.get(attempt.state.identity),
                stores.effect_attempt_intents.get(attempt.state.identity),
                stores.execution.command_receipt_for_idempotency(self.run_id, self.marker.command.idempotency_key),
                tuple(stores.execution.events_for_run(self.run_id)), stores.workspaces.get(self.workspace))


class PostgresOrdinaryHealthHandoffTests(OrdinaryHandoffRefusalCases, _OrdinaryHealthHandoffFixture, unittest.TestCase):
    def competing_workers(self, proposals):
        # Genuine service transactions queue on the same lock as the old process.
        # PostgreSQL exposes the actual wait chain; thread scheduling is immaterial.
        from tests.lifecycle_lock_fixture import LIFECYCLE_LOCK
        key = f"execution-command:{self.run_id}:{self.marker.command.idempotency_key}"

        def run_as(name, call):
            self.connection_labels.label = self.schema[-12:] + name
            return call()

        def queue(pool, name, call):
            future = pool.submit(run_as, name, call)
            deadline = monotonic() + 10
            while monotonic() < deadline:
                if future.done():
                    future.result()
                    self.fail("operation finished before reaching the original command lock")
                waiter = self.connection.execute(
                    "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE application_name=%s "
                    "AND wait_event='advisory' AND cardinality(pg_blocking_pids(pid))>0)",
                    (self.schema[-12:] + name,)).fetchone()[0]
                if waiter:
                    return future
                sleep(0.01)
            self.fail("operation did not contend for the original command lock: " + name)

        with ThreadPoolExecutor(max_workers=3) as pool:
            blocker = self.connect()
            try:
                blocker.execute(LIFECYCLE_LOCK, (key,))
                winner = queue(pool, "b", lambda: self.approval(self.b, proposals[0]))
                loser = queue(pool, "c", lambda: self.approval(self.c, proposals[1]))
                predecessor = queue(pool, "a", lambda: self.old_port.admit("ordinary-verification-acquisition"))
            finally:
                blocker.close()
        with self.assertRaises(ValueError):
            loser.result()
        with self.assertRaises(operations.ExecutionInvocationConflict):
            predecessor.result()
        return winner.result()

    def successor_port(self, identity, receipt):
        # C stops at admission. Seed only the independently authenticated successor
        # command receipt (the coordinator integration belongs to D).
        from control_plane_kit_operations import records
        from control_plane_kit_operations.prepared_runtime_invocations import handoff_dispatch_command_key
        trusted = self.resolver.resolve(AuthenticatedPrincipal(identity), self.workspace)
        provenance = records.ManagedExecutionCommandIntent.from_context(trusted)
        authority = replace(self.sample_start.authority, worker_id=identity.subject_id)
        fence = replace(self.sample_start.fence, worker_id=identity.subject_id, generation=receipt["next_generation"])
        key = handoff_dispatch_command_key(receipt["handoff_id"])
        fingerprint = records.execution_command_intent_fingerprint(run_id=self.run_id,
            worker_id=identity.subject_id, authority_scopes=authority.scopes, claim_generation=fence.generation,
            max_effects=1, managed_intent=provenance)
        with self.unit_of_work() as uow:
            run = uow.stores.execution.get_run(self.run_id)
            command = records.ExecutionCommandReceiptRecord(self.run_id, key, fingerprint, identity.subject_id,
                authority.scopes, fence.generation, 1, receipt["approved_at"], run, managed_intent=provenance)
            uow.stores.execution.add_command_receipt(command)
            uow.commit()
        context = operations.EffectCommandContext(trusted, operations.ExecutionCommandReference(self.run_id, key, fingerprint))
        return self.invocations.bind_ordinary_handoff(command_context=context,
            start=replace(self.sample_start, authority=authority, fence=fence), attempt=self.old_port.started.attempt,
            dispatch_id=self.marker.invocation_id, handoff_id=receipt["handoff_id"])

    def test_planned_health_handoff_transfers_the_original_slot(self):
        self.expire_claim()
        before = self.read()
        historical = self.historical()
        proposal = self.preview(self.b)
        competitor = self.preview(self.c)
        self.assertEqual(proposal["status"], "approval-required")
        self.assertEqual(self.read(), before)
        receipt = self.competing_workers((proposal, competitor))
        self.assertEqual(receipt["profile"], "prepared-ordinary-verification-handoff-v1")
        claim, durable, marker = self.read()
        self.assertEqual((claim.worker_id, claim.generation), (self.b.subject_id, before[0].generation + 1))
        self.assertEqual(durable, receipt)
        self.assertEqual(marker, self.marker)
        self.assertEqual(self.approval(self.b, proposal), receipt)
        self.assertEqual(self.historical(), historical)
        self.assertEqual(self.health_counts()[2], 0)
        port = self.successor_port(self.b, receipt)
        with self.assertRaises(operations.ExecutionInvocationConflict):
            port.admit("ordinary-verification-check")
        self.assertEqual(self.read()[2], self.marker)
        permit = port.admit("ordinary-verification-acquisition")
        self.assertEqual(permit.record.invocation_id, marker.invocation_id)
        self.assertEqual(permit.record.command, marker.command)
        with self.assertRaises(operations.ExecutionInvocationExisting):
            port.admit("ordinary-verification-acquisition")
        self.assertEqual(self.read()[2], permit.record)
        self.assertEqual(self.historical(), historical)
        self.assertEqual(self.health_counts()[2], 0)

    def test_permission_revoked_after_transfer_prevents_successor_permit(self):
        from control_plane_kit_core.policies import PolicyScope
        self.expire_claim()
        receipt = self.approval(self.b, self.preview(self.b))
        port = self.successor_port(self.b, receipt)
        self.permissions.revoke(operations.RevokeWorkspacePermissions(self.admin_context, self.workspace,
            self.b, (PolicyScope.DELEGATION_KEY_USE,), 1, operations.IdempotencyKey("revoke-worker")))
        with self.assertRaises(operations.ExecutionInvocationDenied):
            port.admit("ordinary-verification-acquisition")
        self.assertEqual(self.read()[2], self.marker)
        self.assertEqual(self.health_counts()[2], 0)

    def test_failed_commit_and_lost_ack_leave_distinguishable_approvals(self):
        from control_plane_kit_operations.postgres import PostgresUnitOfWork
        from tests.test_postgres_effect_attempt_fold_rollback import _CommitFailureConnection
        from tests.test_postgres_health_effect_start_rollback import _CommitThenRaiseConnection

        self.expire_claim()
        before = self.read()
        proposal = self.preview(self.b)
        def approve_with(connection_type):
            def factory():
                return PostgresUnitOfWork(lambda: connection_type(self.connect(), RuntimeError("commit fault")))
            with self.assertRaisesRegex(RuntimeError, "commit fault"):
                self.approval(self.b, proposal, factory=factory)

        approve_with(_CommitFailureConnection)
        self.assertEqual(self.read(), before)
        approve_with(_CommitThenRaiseConnection)
        claim, durable, marker = self.read()
        self.assertEqual(claim.generation, before[0].generation + 1)
        self.assertEqual(claim.worker_id, self.b.subject_id)
        self.assertEqual(marker, self.marker)
        self.assertEqual(durable, self.approval(self.b, proposal))
        self.assertEqual(self.read(), (claim, durable, marker))

    def test_predecessor_admitted_health_cannot_be_handed_off_even_without_a_reply(self):
        permit = self.old_port.admit("ordinary-verification-acquisition")
        self.assertEqual(permit.record.invocation_id, self.marker.invocation_id)
        self.assertEqual(permit.record.outcome.value, "pending")
        self.expire_claim()
        before = self.read()
        for successor in self.b, self.c:
            with self.assertRaises(ValueError):
                self.preview(successor)
        self.assertEqual(self.read(), before)
        self.assertIsNone(before[1])
        self.assertEqual(before[2], permit.record)
        self.old_port.record_outcome(permit, "returned")
        finished = self.read()
        with self.assertRaisesRegex(ValueError, "already admitted"):
            self.preview(self.b)
        self.assertEqual(self.read(), finished)

    def test_predecessor_denied_acquisition_requires_a_separate_review(self):
        from control_plane_kit_core.policies import PolicyScope
        self.permissions.revoke(operations.RevokeWorkspacePermissions(self.admin_context, self.workspace,
            self.worker, (PolicyScope.DELEGATION_KEY_USE,), 1, operations.IdempotencyKey("revoke-predecessor")))
        with self.assertRaises(operations.ExecutionInvocationDenied):
            self.old_port.admit("ordinary-verification-acquisition")
        self.expire_claim()
        before = self.read()
        self.assertEqual(before[2].disposition.value, "denied")
        with self.assertRaisesRegex(ValueError, "previously denied"):
            self.preview(self.b)
        self.assertEqual(self.read(), before)
