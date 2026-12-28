"""A fresh health observation owns its effect, command and returned verdict."""
import asyncio
from dataclasses import replace
import unittest

import control_plane_kit_operations as ops
from control_plane_kit_core.identity import AuthenticatedPrincipal
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.verification import HttpCheck
from control_plane_kit_operations.coordinator import ExecuteActivityRun, ExecuteManagedActivityRun
from tests import test_health_reobservation_approval as approval_tests
from tests.test_postgres_ordinary_handoff_continuation import _OrdinaryHandoffContinuationFixture, _DeclaredSampleAdapter


class _HealthReobservationFixture(_OrdinaryHandoffContinuationFixture):
    stopped = approval_tests.HealthReobservationApprovalTests.stopped
    new_preview = approval_tests.HealthReobservationApprovalTests.new_preview

    def approved_command(self):
        self.stopped()
        self.expire_claim()
        from control_plane_kit_operations.coordinator import health_reobservation_command_key
        from control_plane_kit_operations.health_reobservation import HealthReobservationApprovalService
        proposal = self.new_preview()
        receipt = HealthReobservationApprovalService(self.unit_of_work).approve(self.approver,
            run_id=self.run_id, activity_id=self.marker.activity_id, attempt=self.marker.attempt,
            dispatch_id=self.marker.invocation_id, next_worker=self.c, idempotency_key="new-observation",
            proposal_fingerprint=proposal["proposal_fingerprint"])
        key = health_reobservation_command_key(receipt["authorization_id"])
        trusted = self.resolver.resolve(AuthenticatedPrincipal(self.c), self.workspace)
        command = ExecuteManagedActivityRun(ExecuteActivityRun(self.run_id,
            replace(self.sample_start.authority, worker_id=self.c.subject_id),
            replace(self.sample_start.fence, worker_id=self.c.subject_id, generation=receipt["next_generation"]),
            ops.IdempotencyKey(key)), trusted)
        return command, receipt

class PostgresHealthReobservationTests(_HealthReobservationFixture, unittest.TestCase):
    def test_renewal_identifies_only_the_linked_first_attempt_after_the_new_success(self):
        from control_plane_kit_operations.advancement import _require_recorded_health_reobservations
        command, receipt = self.approved_command()
        previous = self.historical()[0]
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=True)
        asyncio.run(self.coordinator(adapter).reobserve_health(command, authorization_id=receipt["authorization_id"]))
        with self.unit_of_work() as uow:
            stores = uow.stores
            run = stores.execution.get_run(self.run_id)
            plan = stores.activity_history.get_plan(run.plan_id)
            events = stores.execution.events_for_run(self.run_id)
            proved = _require_recorded_health_reobservations(stores, plan, stores.execution.get_request(run.admission.request_id), run, events)
            self.assertEqual(proved, frozenset((previous.state.identity,)))
            from control_plane_kit_operations.health_reobservation import verified_observation_links
            request = stores.execution.get_request(run.admission.request_id)
            restart = stores.effect_attempts.get(replace(previous.state.identity, attempt=2)).original_start_event
            chain = verified_observation_links(stores, request, run, plan, events)[
                previous.state.identity.activity_id, restart.event_id]
            self.assertEqual([(f.worker_id, f.generation) for f in chain], [
                (previous.state.fence.worker_id, previous.state.fence.generation),
                (self.b.subject_id, receipt["original_generation"]),
                (self.c.subject_id, receipt["next_generation"]),
            ])
            self.assertEqual(stores.effect_attempts.get(previous.state.identity), previous)
            # This fixture seeds earlier successes without outcome rows. A valid
            # observation does not supply those other activities' missing proof.
            self.assertFalse(stores.execution.effects_settled_for_lease_renewal(
                self.run_id, covered=proved))
            from unittest.mock import patch
            from control_plane_kit_operations.records import CoordinatorStatus
            from control_plane_kit_operations.lifecycle import RunLifecycleConflict

            saved = stores.execution.command_receipt_for_idempotency(self.run_id, command.execution.idempotency_key.value)
            inconsistent = replace(saved, result=replace(saved.result, status=CoordinatorStatus.UNCERTAIN))
            real_read = type(stores.execution).command_receipt_for_idempotency
            def contradict_success(store, run_id, key, **kwargs):
                if (run_id, key) == (self.run_id, command.execution.idempotency_key.value):
                    return inconsistent
                return real_read(store, run_id, key, **kwargs)
            with patch.object(type(stores.execution), "command_receipt_for_idempotency", contradict_success):
                with self.assertRaisesRegex(RunLifecycleConflict, "unresolved execution work"):
                    verified_observation_links(stores, request, run, plan, events)

    def test_successor_observes_under_its_own_identity_without_rewriting_prior_history(self):
        command, receipt = self.approved_command()
        previous = self.historical()[0]
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=True)
        key = command.execution.idempotency_key.value
        def execute():
            return asyncio.run(self.coordinator(adapter).reobserve_health(command, authorization_id=receipt["authorization_id"]))
        result = execute()
        self.assertIn(result.status.value, ("completed", "progressed"))
        self.assertEqual(execute(), result)
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))
        with self.unit_of_work() as uow:
            store = uow.stores
            original = store.effect_attempts.get(previous.state.identity)
            self.assertEqual(original, previous)
            successor = store.effect_attempts.get(replace(original.state.identity, attempt=2))
            self.assertEqual(successor.state.status.value, "succeeded")
            self.assertEqual(successor.state.fence.worker_id, self.c.subject_id)
            self.assertNotEqual(successor.original_start_event.event_id, original.original_start_event.event_id)
            self.assertEqual(successor.original_start_event.kind.value, "step_observation_restarted")
            record = store.execution.command_receipt_for_idempotency(self.run_id, key)
            self.assertEqual(record.status.value, "completed")
            self.assertEqual(record.worker_id, self.c.subject_id)
            self.assertEqual(record.claim_generation, receipt["next_generation"])
        from control_plane_kit_operations.postgres.schema import install_schema
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadService
        from tests.draft_catalogue_fixture import principal
        with self.connect() as restarted:
            install_schema(restarted)
        reader = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context(self.workspace)
        graph = RunGraphReadService(self.unit_of_work).read(self.workspace, self.run_id,
            activity_id=self.marker.activity_id, context=reader).descriptor()
        self.assertEqual([(item["attempt"], item["status"]) for item in graph["attempts"]],
                         [(1, "started"), (2, "succeeded")])
        owners = {row["command_id"]: row["worker_id"] for row in graph["commands"]}
        fresh_calls = [row for row in graph["invocations"] if row["attempt"] == 2]
        self.assertEqual(len(fresh_calls), 4)
        self.assertTrue(all(owners[row["command_id"]] == self.c.subject_id for row in fresh_calls))

    def test_duplicate_during_send_is_uncertain_and_cannot_repeat_even_after_approval_replay(self):
        command, receipt = self.approved_command()
        def execute():
            return asyncio.run(self.coordinator(adapter).reobserve_health(command, authorization_id=receipt["authorization_id"]))
        # The event loop already running the first command must remain independent.
        def duplicate():
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as executor:
                self.assertEqual(executor.submit(execute).result(timeout=30).status.value, "uncertain")
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=True, before_send=duplicate)
        self.assertIn(execute().status.value, ("completed", "progressed"))
        self.assertEqual((len(adapter.calls), len(adapter.sends)), (1, 1))

    def test_revoking_worker_between_preparation_and_send_preserves_both_attempts(self):
        command, receipt = self.approved_command()
        def revoke():
            self.permissions.revoke(ops.RevokeWorkspacePermissions(self.admin_context, self.workspace, self.c,
                (PolicyScope.DELEGATION_KEY_USE,), 1, ops.IdempotencyKey("revoke-fresh-observation")))
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=True, before_send=revoke)
        with self.assertRaises((ops.ExecutionInvocationDenied, ops.ExecutionInvocationConflict)):
            asyncio.run(self.coordinator(adapter).reobserve_health(command, authorization_id=receipt["authorization_id"]))
        self.assertEqual(adapter.sends, [])
        with self.unit_of_work() as uow:
            prior = uow.stores.effect_attempts.get(self.old_port.started.attempt.state.identity)
            fresh = uow.stores.effect_attempts.get(replace(prior.state.identity, attempt=2))
            self.assertEqual((prior.state.status.value, fresh.state.status.value), ("started", "started"))

class PostgresHealthReobservationFailureTests(_HealthReobservationFixture, unittest.TestCase):
    sample_checks = (HttpCheck(check_id="live", provider_socket="http", path="/live"),
                     HttpCheck(check_id="ready", provider_socket="http", path="/ready"))

    def stopped(self):
        self.expire_claim()
        original = self.approval(self.b, self.preview(self.b))
        def interrupted():
            raise ops.ExecutionInvocationConflict()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], check_ids=("live","ready"),
                                         after_check_return=interrupted)
        with self.assertRaises(ops.ExecutionInvocationConflict):
            asyncio.run(self.coordinator(adapter).execute_handoff(self.handoff_command(original),
                original_dispatch_id=self.marker.invocation_id, handoff_id=original["handoff_id"]))
        self.assertEqual(len(adapter.sends), 2)

    def test_failed_first_check_settles_failure_without_requesting_the_second_check(self):
        command, receipt = self.approved_command()
        adapter = _DeclaredSampleAdapter(self.sample_support()[0], persist_verdict=True,
                                         check_ids=("live", "ready"), fail_check="live")
        result = asyncio.run(self.coordinator(adapter).reobserve_health(command, authorization_id=receipt["authorization_id"]))
        self.assertEqual(result.status.value, "failed")
        self.assertEqual(len(adapter.sends), 1)
        with self.unit_of_work() as uow:
            attempt = uow.stores.effect_attempts.get(replace(self.old_port.started.attempt.state.identity, attempt=2))
            self.assertEqual(attempt.state.status.value, "failed")
            recorded = uow.stores.effect_outcomes.get(attempt.state.identity, attempt.latest_transition_event.event_id)
            observation, = recorded.outcome.result.observations
            self.assertEqual((observation.identity.check_id, observation.evidence.status_code), ("live", 503))
            from control_plane_kit_core.operations.lifecycle import RecoveryDecisionKind
            from control_plane_kit_operations._execution_lease_recovery_support import require_recovery_eligible_journal
            from control_plane_kit_operations.advancement import (
                CurrentGraphAdvancementIncomplete, _require_recorded_health_reobservations,
            )
            from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
            from control_plane_kit_operations.health_reobservation import verified_observation_links

            stores = uow.stores
            run = stores.execution.get_run(self.run_id)
            request = stores.execution.get_request(run.admission.request_id)
            plan = stores.activity_history.get_plan(run.plan_id)
            events = stores.execution.events_for_run(self.run_id)
            # A real failure establishes the worker's identity without proving success.
            with self.assertRaises(CurrentGraphAdvancementIncomplete):
                _require_recorded_health_reobservations(stores, plan, stores.execution.get_request(run.admission.request_id), run, events)
            links = verified_observation_links(stores, request, run, plan, events)
            successor = ExecutionLeaseFence(self.c.subject_id, receipt["next_generation"])
            self.assertEqual(links[attempt.state.identity.activity_id, attempt.original_start_event.event_id][-1], successor)
            require_recovery_eligible_journal(RecoveryDecisionKind.RETRY_AS_NEW_RUN, successor, run, plan,
                                              events, observation_fences=links)
