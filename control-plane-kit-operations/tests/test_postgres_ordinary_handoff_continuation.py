"""An approved health handoff executes one declared HTTP check on the original attempt."""

import asyncio
from dataclasses import replace
import unittest
from uuid import uuid4

import control_plane_kit_operations as operations
from control_plane_kit_core.identity import AuthenticatedPrincipal
from control_plane_kit_core.runtime_effects import RuntimeEffectResult
from control_plane_kit_core.verification import (
    HttpVerificationEvidence, VerificationCapability, VerificationCompleted, VerificationIdentity, VerificationOutcome,
)
from control_plane_kit_operations.coordinator import ExecutionCoordinator, ExecuteActivityRun, ExecuteManagedActivityRun, RuntimeInterpreterDispatcher
from control_plane_kit_operations.effect_attempt_fold_interpreter import EffectAttemptFoldService
from control_plane_kit_operations.prepared_runtime_invocations import handoff_dispatch_command_key
from tests.test_managed_application_chain import now
from tests.test_postgres_ordinary_health_handoff import _OrdinaryHealthHandoffFixture


class _DeclaredSampleAdapter:
    """Observe calls at the registered adapter boundary; transport qualification belongs to Servers."""
    def __init__(self, support):
        self.http_sample_support = support
        self.calls = []

    def execute(self, request):
        raise AssertionError("unregistered execution arm")

    def execute_with_authority(self, request, authority, *, invocations):
        self.calls.append(request.activity_id.value)
        permit = invocations.admit("ordinary-verification-acquisition")
        invocations.acquire_http_sample_route()
        invocations.record_outcome(permit, "returned")
        check = invocations.for_check("ready")
        prepared = check.prepare_http_sample().sender_input
        for grant in (prepared.transit_grant, prepared.workload_grant):
            resolution = check.admit("secret-resolution", authorization_id=grant.authorization_id)
            check.record_outcome(resolution, "returned")
        transport = check.admit("ordinary-verification-check")
        check.record_outcome(transport, "returned")
        observation = VerificationCompleted(VerificationIdentity(request.operation.target.node_id,
            request.source.desired_graph_id, prepared.check.check_id), VerificationCapability.HTTP,
            VerificationOutcome.PASSED, 1, HttpVerificationEvidence(200, 0))
        return RuntimeEffectResult.succeeded(request.effect_id, observations=(observation,))


class PostgresOrdinaryHandoffContinuationTests(_OrdinaryHealthHandoffFixture, unittest.TestCase):
    def coordinator(self, adapter):
        support, registration = self.sample_support()
        registration = replace(registration, adapter=adapter)
        service = operations.ExecutionInvocationService(self.unit_of_work, permission_policy=self.policy,
            clock=now, http_sample_support=support, http_sample_registration=registration)
        return ExecutionCoordinator(self.unit_of_work, lifecycle=None,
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

    def test_successor_executes_and_folds_exact_http_sample_once(self):
        self.expire_claim()
        receipt = self.approval(self.b, self.preview(self.b))
        command = self.handoff_command(receipt)
        locator = dict(original_dispatch_id=self.marker.invocation_id, handoff_id=receipt["handoff_id"])
        history = self.historical()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0])
        result = asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator))
        self.assertEqual(adapter.calls, [self.marker.activity_id])
        self.assertEqual(asyncio.run(self.coordinator(adapter).execute_handoff(command, **locator)), result)
        self.assertEqual(adapter.calls, [self.marker.activity_id])
        with self.unit_of_work() as uow:
            state = uow.stores.effect_attempts.get(self.old_port.started.attempt.state.identity)
            self.assertEqual(state.state.status.value, "succeeded")
            self.assertEqual(state.original_start_event, history[0].original_start_event)
            self.assertEqual(state.state.fence, history[0].state.fence)
            self.assertEqual(uow.stores.execution.events_for_run(self.run_id)[:len(history[3])], history[3])
