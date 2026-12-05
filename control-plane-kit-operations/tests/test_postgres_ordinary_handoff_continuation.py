"""An approved health handoff executes one declared HTTP check on the original attempt."""

import asyncio
from dataclasses import replace
import unittest
from uuid import uuid4

import control_plane_kit_operations as operations
from control_plane_kit_core.identity import AuthenticatedPrincipal
from control_plane_kit_core.runtime_effects import RuntimeEffectFailure, RuntimeEffectResult
from control_plane_kit_core.verification import (
    HttpVerificationEvidence, VerificationCapability, VerificationCompleted, VerificationIdentity, VerificationOutcome,
)
from control_plane_kit_operations.coordinator import ExecutionCoordinator, ExecuteActivityRun, ExecuteManagedActivityRun, RuntimeInterpreterDispatcher
from control_plane_kit_operations.effect_attempt_fold_interpreter import EffectAttemptFoldService
from control_plane_kit_operations.prepared_runtime_invocations import handoff_dispatch_command_key
from control_plane_kit_operations.runtime_adapter_registration import RuntimeAdapterRegistration
from tests.test_managed_application_chain import now
from tests.test_postgres_ordinary_health_handoff import _OrdinaryHealthHandoffFixture


class _DeclaredSampleAdapter:
    """Observe calls at the registered adapter boundary; transport qualification belongs to Servers."""
    def __init__(self, support, *, before_send=None, after_send=None, observation_node=None,
                 persist_verdict=False, after_check_return=None, check_ids=("ready",), fail_check=None):
        self.http_sample_support = support
        self.check_ids, self.fail_check = check_ids, fail_check
        self.calls = []
        self.sends = []
        self.before_send = before_send
        self.after_send = after_send
        self.persist_verdict = persist_verdict
        self.after_check_return = after_check_return
        self.observation_node = observation_node

    def execute(self, request):
        raise AssertionError("unregistered execution arm")

    def execute_with_authority(self, request, authority, *, invocations):
        self.calls.append(request.activity_id.value)
        permit = invocations.admit("ordinary-verification-acquisition")
        invocations.acquire_http_sample_route()
        invocations.record_outcome(permit, "returned")
        observations = []
        for check_id in self.check_ids:
            check = invocations.for_check(check_id)
            prepared = check.prepare_http_sample().sender_input
            for grant in (prepared.transit_grant, prepared.workload_grant):
                resolution = check.admit("secret-resolution", authorization_id=grant.authorization_id)
                check.record_outcome(resolution, "returned")
            if self.before_send:
                self.before_send()
            transport = check.admit("ordinary-verification-check")
            self.sends.append(transport.record.invocation_id)
            if self.after_send:
                self.after_send()
            observation = VerificationCompleted(VerificationIdentity(self.observation_node or request.operation.target.node_id,
                request.source.desired_graph_id, prepared.check.check_id), VerificationCapability.HTTP,
                VerificationOutcome.FAILED if self.fail_check == check_id else VerificationOutcome.PASSED,
                1, HttpVerificationEvidence(503 if self.fail_check == check_id else 200, 0))
            if self.persist_verdict:
                check.record_outcome(transport, "returned", verification_verdict=observation)
            else:
                check.record_outcome(transport, "returned")
            observations.append(observation)
            if self.fail_check == check_id:
                return RuntimeEffectResult.failed(request.effect_id, RuntimeEffectFailure("verification-failed",
                    "verification failed"), observations=tuple(observations))
        if self.after_check_return:
            self.after_check_return()
        return RuntimeEffectResult.succeeded(request.effect_id,
            evidence={"action": "verified-healthy", "node_id": request.operation.target.node_id},
            observations=tuple(observations))


class _OrdinaryHandoffContinuationFixture(_OrdinaryHealthHandoffFixture):
    def history_events(self, history):
        # The recovery fixture seeds run-a with this creation time. Its opening
        # event must agree for the public Run Graph to validate the journal.
        opened, *later = super().history_events(history)
        return (replace(opened, occurred_at="2026-08-15T03:59:10Z"), *later)

    def coordinator(self, adapter, *, unit_of_work=None):
        unit_of_work = unit_of_work or self.unit_of_work
        support, registration = self.sample_support()
        registration = adapter if type(adapter) is RuntimeAdapterRegistration else replace(registration, adapter=adapter)
        support = registration.http_sample_support
        service = operations.ExecutionInvocationService(self.unit_of_work, permission_policy=self.policy,
            clock=now, http_sample_support=support, http_sample_registration=registration)
        lifecycle = operations.RunLifecycleCommandService(unit_of_work, clock=now, id_factory=lambda: uuid4().hex)
        return ExecutionCoordinator(unit_of_work, lifecycle=lifecycle,
            adapter=RuntimeInterpreterDispatcher({self.sample_start.intent.runtime_kind: registration}),
            start_service=self.service(), fold_service=EffectAttemptFoldService(self.unit_of_work, id_factory=lambda: uuid4().hex),
            reconciliation_service=None, clock=now, id_factory=lambda: uuid4().hex,
            permission_policy=self.policy, invocation_service=service)

    def handoff_command(self, receipt):
        trusted = self.resolver.resolve(AuthenticatedPrincipal(self.b), self.workspace)
        return ExecuteManagedActivityRun(ExecuteActivityRun(self.run_id,
            replace(self.sample_start.authority, worker_id=self.b.subject_id),
            replace(self.sample_start.fence, worker_id=self.b.subject_id, generation=receipt["next_generation"]),
            operations.IdempotencyKey(handoff_dispatch_command_key(receipt["handoff_id"]))), trusted)


class PostgresOrdinaryHandoffContinuationTests(_OrdinaryHandoffContinuationFixture, unittest.TestCase):
    def prepared_command(self):
        self.expire_claim()
        receipt = self.approval(self.b, self.preview(self.b))
        command = self.handoff_command(receipt)
        locator = dict(original_dispatch_id=self.marker.invocation_id, handoff_id=receipt["handoff_id"])
        return command, locator

    def test_successor_executes_and_folds_exact_http_sample_once(self):
        command, locator = self.prepared_command()
        history = self.historical()
        def delayed_original():
            with self.assertRaises((operations.ExecutionInvocationExisting, operations.ExecutionInvocationConflict)):
                self.old_port.admit("ordinary-verification-acquisition")
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], before_send=delayed_original)
        result = asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(adapter.calls, [self.marker.activity_id])
        self.assertEqual(asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator)), result)
        self.assertEqual(adapter.calls, [self.marker.activity_id])
        self.assertEqual(len(adapter.sends), 1)
        with self.unit_of_work() as uow:
            rows = uow.stores.execution.ordinary_verification_invocations(self.marker, self.old_port.profile)
            self.assertEqual(sorted(row.kind.value for row in rows), [
                "ordinary-verification-acquisition", "ordinary-verification-check", "secret-resolution", "secret-resolution"])
            for row in rows:
                expected_key = self.marker.command.idempotency_key if row.invocation_id == self.marker.invocation_id else command.execution.idempotency_key.value
                self.assertEqual(row.command.idempotency_key, expected_key)
                self.assertEqual(row.outcome.value, "returned")
                if row.kind.value == "secret-resolution":
                    grant = uow.stores.secret_use_authorizations.get(self.workspace, row.authorization_id)
                    self.assertEqual(grant.actor_subject, self.b.subject_id)
                    self.assertNotEqual(grant.requested_at, self.marker.created_at)
            state = uow.stores.effect_attempts.get(self.old_port.started.attempt.state.identity)
            self.assertEqual(state.state.status.value, "succeeded")
            self.assertEqual(state.original_start_event, history[0].original_start_event)
            self.assertEqual(state.state.fence, history[0].state.fence)
            self.assertEqual(uow.stores.execution.events_for_run(self.run_id)[:len(history[3])], history[3])
        from tests.ordinary_handoff_store_controls import assert_handoff_store_ownership
        assert_handoff_store_ownership(self, command, locator)

    def test_revoked_successor_never_sends_after_both_resolutions(self):
        from control_plane_kit_core.policies import PolicyScope
        command, locator = self.prepared_command()
        def revoke():
            self.permissions.revoke(operations.RevokeWorkspacePermissions(self.admin_context, self.workspace, self.b,
                (PolicyScope.DELEGATION_KEY_USE,), 1, operations.IdempotencyKey("remove-use-before-send")))
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], before_send=revoke)
        with self.assertRaises(operations.ExecutionInvocationDenied):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(adapter.sends, [])
        self.assertEqual(self.historical()[0].state.status.value, "started")

    def test_lost_reply_after_send_cannot_redispatch(self):
        command, locator = self.prepared_command()
        def lose_reply():
            raise RuntimeError("disposable transport lost its reply")
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], after_send=lose_reply)
        with self.assertRaises(operations.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        replay = asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(replay.status.value, "uncertain")
        self.assertEqual(len(adapter.sends), 1)
        self.assertEqual(self.historical()[0].state.status.value, "started")

    def test_wrong_receiver_success_cannot_fold(self):
        command, locator = self.prepared_command()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], observation_node="foreign")
        with self.assertRaises(operations.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(self.historical()[0].state.status.value, "started")

    def test_superseding_desired_revision_after_resolution_prevents_send(self):
        command, locator = self.prepared_command()

        def select_new_revision():
            with self.unit_of_work() as uow:
                uow.stores.connection.execute(
                    "UPDATE cpk_workspaces SET desired_graph_revision=desired_graph_revision+1 "
                    "WHERE workspace_id=%s", (self.workspace,))
                uow.commit()

        adapter = _DeclaredSampleAdapter(self.sample_support()[0], before_send=select_new_revision)
        with self.assertRaises(operations.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(adapter.sends, [])
        self.assertEqual(self.historical()[0].state.status.value, "started")

    def test_lost_commit_reply_replays_completed_command_without_a_send(self):
        from control_plane_kit_operations.postgres import PostgresUnitOfWork
        command, locator = self.prepared_command()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0])

        class LoseCompletedReceiptAck:
            def __init__(self, connection):
                self.connection = connection
                self.completed = False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def execute(self, sql, params=None):
                cursor = self.connection.execute(sql, params)
                if ("UPDATE cpk_execution_command_receipts" in str(sql)
                        and "receipt_status='completed'" in str(sql)):
                    self.completed = True
                return cursor

            def commit(self):
                self.connection.commit()
                if self.completed:
                    raise RuntimeError("completion committed before acknowledgement")

        def factory():
            return PostgresUnitOfWork(lambda: LoseCompletedReceiptAck(self.connect()))
        with self.assertRaisesRegex(RuntimeError, "completion committed before acknowledgement"):
            asyncio.run(self.coordinator(adapter, unit_of_work=factory).execute_handoff(command, **locator))
        self.assertEqual(len(adapter.sends), 1)
        with self.unit_of_work() as uow:
            row = uow.stores.execution.command_receipt_for_idempotency(self.run_id, command.execution.idempotency_key.value)
            self.assertEqual(row.status.value, "completed")
        result = asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(result.status.value, row.result.status.value)
        self.assertEqual(len(adapter.sends), 1)

    def test_revoked_signing_key_after_resolution_prevents_send(self):
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_operations.delegation_signing_keys import (
            DelegationSigningKeyRegistrationService, RevokeDelegationSigningKeyCommand,
        )

        command, locator = self.prepared_command()
        key = self.sample_keys["transit"]

        def revoke_key():
            DelegationSigningKeyRegistrationService(self.unit_of_work).revoke(RevokeDelegationSigningKeyCommand(
                self.workspace, key.purpose, key.issuer, key.key_id, "supervisor", now(),
                (PolicyScope.DELEGATION_KEY_REVOKE,)))

        adapter = _DeclaredSampleAdapter(self.sample_support()[0], before_send=revoke_key)
        with self.assertRaises(operations.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(adapter.sends, [])
        self.assertEqual(self.historical()[0].state.status.value, "started")
        with self.unit_of_work() as uow:
            stored_key = uow.stores.delegation_signing_keys.get_by_registration(
                self.workspace, key.purpose, key.registration_id)
            self.assertEqual(stored_key.status.value, "revoked")
            receipt = uow.stores.execution.command_receipt_for_idempotency(
                self.run_id, command.execution.idempotency_key.value)
            self.assertEqual(receipt.status.value, "incomplete")
            family = uow.stores.execution.ordinary_verification_invocations(self.marker, self.old_port.profile)
            self.assertEqual(sorted(row.kind.value for row in family), [
                "ordinary-verification-acquisition", "secret-resolution", "secret-resolution"])
            self.assertTrue(all(row.outcome.value == "returned" for row in family))
