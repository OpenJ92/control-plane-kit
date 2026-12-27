"""Workspace-scoped lease recovery uses the current durable grant at decision time."""
import unittest
import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import control_plane_kit_operations as ops
from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalIdentity, PrincipalKind
from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.execution_lease_recovery_interpreter import ExecutionLeaseRecoveryCommandService
from control_plane_kit_operations.lifecycle import RunLifecycleConflict, RunLifecycleNotFound
from control_plane_kit_operations.workspace_permissions import WorkspacePermissionDenied
from tests.test_cpk_server_adapters import worker_principal
from tests.test_managed_application_chain import ManagedApplicationFixture, now
from tests.test_postgres_ordinary_health_handoff import _OrdinaryHealthHandoffFixture
from tests import test_postgres_coordinator_permissions as signed
from tests import test_postgres_signed_reobservation_locks as chain_tests


class PostgresSignedRenewalTests(signed._CoordinatorManagementPermissionFixture):
    actual_final = signed.PostgresCoordinatorHealthInvocationTests.actual_final
    signed_return = signed.PostgresCoordinatorHealthInvocationTests.signed_return
    signed_preview = signed.PostgresCoordinatorHealthInvocationTests.signed_preview
    approve_signed = signed.PostgresCoordinatorHealthInvocationTests.approve_signed
    unsent_signed_successor = signed.PostgresCoordinatorHealthInvocationTests.unsent_signed_successor
    successor_preview_truth = signed.PostgresCoordinatorHealthInvocationTests.successor_preview_truth
    expire_successor_lease = signed.PostgresCoordinatorHealthInvocationTests.expire_successor_lease
    chain_preview = chain_tests.PostgresSignedSuccessorChainTests.chain_preview
    chain_approval = chain_tests.PostgresSignedSuccessorChainTests.chain_approval
    chain_command = chain_tests.PostgresSignedSuccessorChainTests.chain_command
    chain_marker = chain_tests.PostgresSignedSuccessorChainTests.chain_marker

    async def prepare_health(self, *, stage):
        # Renewal requires actual predecessor outcomes, not the journal premise.
        from control_plane_kit_operations.ingress_invocation_service import IngressInvocationService
        from tests.ingress_invocation_fixture import StagedIngressPort
        await self.prepare_and_start()
        self.configure_permissions(self.worker.identity, installation="coordinator-permission")
        self.health.responses = [self.health.responses[-1]]  # connected on first read
        self.health_activity, = (a for a in self.plan.activities if getattr(a.operation, "stage", None) is stage)
        for _ in self.plan.activities:
            context, execution = self.execution_context()
            if context.schedule.ready[0].activity_id == self.health_activity.activity_id:
                return execution
            if isinstance(context.schedule.ready[0].operation, signed.AllocatePublicIngress):
                self.ingress = StagedIngressPort(self)
                owner = self.permission_coordinator(ingress_invocations=IngressInvocationService(
                    self.unit_of_work, permission_policy=self.policy, clock=now))
                execution = replace(execution, idempotency_key=ops.IdempotencyKey("allocate-managed"),
                    authority=replace(execution.authority, scopes=self.original.granted_scopes))
                result = await owner.execute_managed(signed.ExecuteManagedActivityRun(execution, self.original))
                self.assertEqual(result.status.value, "progressed")
                continue
            result = await self.execute_one()
            self.assertEqual(result["coordinator_status"], "progressed", result)
        self.fail("authenticated path never ready")

    def renew(self, key):
        self.connection.execute("UPDATE cpk_execution_requests SET lease_expires_at=clock_timestamp() "
                                "WHERE request_id=%s", (self.request_id,))
        owner = ExecutionLeaseRecoveryCommandService(self.unit_of_work, id_factory=lambda: uuid4().hex)
        preview = owner.preview(self.operator, run_id=self.run_id)
        self.assertTrue(preview["eligible"], preview)
        args = dict(run_id=self.run_id, proposal_fingerprint=preview["proposal_fingerprint"], idempotency_key=key)
        receipt = owner.confirm(self.operator, **args)
        self.assertEqual(owner.confirm(self.operator, **args), receipt)
        return receipt["generation"]

    async def invocation_case(self, *, stage):
        execution = await self.prepare_health(stage=stage)
        with self.unit_of_work() as uow:
            runtime = uow.stores.runtime_authorities.get_active_for_update(
                "workspace-a", self.graph.runtimes["docker"].authority_ref)
        assignments = ops.ManagedRuntimeAssignmentCommandService(self.unit_of_work,
            administration_policy=self.admin_policy, capability_policy=self.capabilities,
            clock=now, id_factory=lambda: uuid4().hex)
        assignments.grant(ops.GrantManagedRuntimeAccess(self.admin_context, "workspace-a", "docker",
            runtime.authority_ref, runtime.registration_id, "local-docker", 0, ops.IdempotencyKey("management")))
        self.health = signed._ControlledInvocationHealth(self, self.health)
        owner = self.permission_coordinator()
        command = signed.ExecuteManagedActivityRun(execution, self.original)
        operator = PrincipalIdentity("coordinator-test", "renew", PrincipalKind.OPERATOR)
        policy = replace(self.admin_policy, known_identities=(*self.admin_policy.known_identities, operator))
        permissions = ops.WorkspacePermissionCommandService(self.unit_of_work, administration_policy=policy,
            clock=now, id_factory=lambda: uuid4().hex)
        permissions.grant(ops.GrantWorkspacePermissions(self.admin_context, "workspace-a", operator,
            (PolicyScope.INSTANCE_WORKSPACE_READ, PolicyScope.RECOVERY_RENEW_CLAIM), 0, ops.IdempotencyKey("grant-renew")))
        self.operator = ops.WorkspaceContextResolver(self.unit_of_work, installation_id=self.installation).resolve(
            AuthenticatedPrincipal(operator), "workspace-a")
        self.generation = self.renew("before-observation")
        return owner, replace(command, execution=replace(command.execution,
            fence=replace(command.execution.fence, generation=self.generation)))

    async def allocation_checkpoint(self):
        await self.invocation_case(stage=signed.ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH)
        self.connection.execute("UPDATE cpk_execution_requests SET lease_expires_at=clock_timestamp() "
                                "WHERE request_id=%s", (self.request_id,))
        owner = ExecutionLeaseRecoveryCommandService(self.unit_of_work, id_factory=lambda: uuid4().hex)
        preview = owner.preview(self.operator, run_id=self.run_id)
        self.assertTrue(preview["eligible"], preview)
        with self.unit_of_work() as uow:
            claim = uow.stores.execution.get_request(self.request_id).claim
        # The next fixture validates the schema before clearing its test data.
        # Clear these deliberately corrupted histories even if an assertion fails.
        self.addCleanup(self.connection.execute,
            "TRUNCATE TABLE cpk_workspaces, cpk_workspace_permission_installation CASCADE")
        return owner, preview["proposal_fingerprint"], claim

    def assert_allocation_refused(self, owner, fingerprint, claim):
        with self.subTest(stage="preview"):
            self.assertEqual(owner.preview(self.operator, run_id=self.run_id),
                {"run_id": self.run_id, "eligible": False, "reason": "unsettled-effects"})
        with self.subTest(stage="confirm"), self.assertRaisesRegex(RunLifecycleConflict,
                "run still has unresolved execution work"):
            owner.confirm(self.operator, run_id=self.run_id, proposal_fingerprint=fingerprint,
                idempotency_key="refuse-invalid-allocation")
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.get_request(self.request_id).claim, claim)

    async def test_renew_allocation_refuses_substituted_custody_registration(self):
        from control_plane_kit_operations.secret_providers import RegisterSecretReferenceCommand
        checkpoint = await self.allocation_checkpoint()
        (registration,), = self.connection.execute(
            "SELECT metadata->>'reference_registration_id' FROM cpk_generated_ingress_secret_references "
            "WHERE source_run_id=%s", (self.run_id,)).fetchall()
        with self.unit_of_work() as uow:
            references = uow.stores.secret_references
            original = references.get_by_registration("workspace-a", registration)
            alternate = RegisterSecretReferenceCommand(workspace_id=original.workspace_id,
                reference=original.reference, provider_registration_id=original.provider_registration_id,
                allowed_intents=original.allowed_intents, admitted_by=original.admitted_by, admitted_at=now(),
                actor_scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,), supersedes_registration_id=registration,
                metadata={**original.metadata, "provider_version_number": original.metadata["provider_version_number"] + 1})
            replacement = references.register(alternate.candidate())
            self.assertNotEqual(replacement.registration_id, registration)
            uow.commit()
        # Same active reference and provider, but the generated record now points at another version.
        changed = self.connection.execute(
            "UPDATE cpk_generated_ingress_secret_references SET metadata=jsonb_set(metadata, "
            "'{reference_registration_id}', to_jsonb(%s::text)) WHERE source_run_id=%s",
            (replacement.registration_id, self.run_id))
        self.assertEqual(changed.rowcount, 1)
        self.assert_allocation_refused(*checkpoint)

    async def test_renew_allocation_refuses_invalid_custody_invocation(self):
        checkpoint = await self.allocation_checkpoint()
        changed = self.connection.execute(
            "UPDATE cpk_execution_command_invocations SET target_fingerprint=repeat('0',64) "
            "WHERE run_id=%s AND command_key='allocate-managed' AND kind='ingress-custody-write'",
            (self.run_id,))
        self.assertEqual(changed.rowcount, 1)
        self.assert_allocation_refused(*checkpoint)

    async def test_four_signed_attempts_settle_reopen_and_renew_without_redispatch(self):
        import psycopg
        from control_plane_kit_operations.postgres import PostgresUnitOfWork, install_schema
        from control_plane_kit_operations.activity_journal import activity_journal_events
        from control_plane_kit_core.planning import derive_schedule, project_activity_journal
        from control_plane_kit_operations.read_services.run_graph import RunGraphReadService
        from tests.draft_catalogue_fixture import principal
        marker2, _ = await self.unsent_signed_successor()
        ancestors = [self.chain_marker(number) for number in (1, 2)]
        self.expire_successor_lease()
        service3, args3 = self.chain_approval(marker2)
        receipt3 = service3._approve(self.approver, **args3)
        owner = self.permission_coordinator()
        with self.assertRaises(asyncio.CancelledError):
            await owner._reobserve_health(self.chain_command(receipt3),
                                         authorization_id=receipt3["authorization_id"])
        ancestors.append(self.chain_marker(3))
        self.expire_successor_lease()
        service4, args4 = self.chain_approval(ancestors[-1][1], worker=self.member)
        receipt4 = service4._approve(self.approver, **args4)
        command4 = self.chain_command(receipt4, self.original)
        before_journal = project_activity_journal(self.plan, activity_journal_events(self.history()))
        before_ready = {a.activity_id for a in derive_schedule(self.plan, before_journal.state).ready}
        workspaces = self.rows("cpk_workspaces")
        self.health.before_final = None
        started = time.monotonic()
        result = await owner._reobserve_health(command4, authorization_id=receipt4["authorization_id"])
        elapsed = time.monotonic() - started
        self.assertEqual(result.status.value, "progressed")
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (8, 2))
        self.assertEqual(self.rows("cpk_workspaces"), workspaces)
        for number, retained in enumerate(ancestors, 1):
            self.assertEqual(self.chain_marker(number), retained)
        fourth, marker4, _ = self.chain_marker(4)
        self.assertEqual((fourth.state.status.value, marker4.outcome.value), ("succeeded", "returned"))
        # Reopen real connections, validate retained data, then reconstruct using
        # newly composed readers; the recording coordinator supplies no cache.
        with psycopg.connect(self.database_url) as connection:
            install_schema(connection)
        fresh = lambda: PostgresUnitOfWork(lambda: psycopg.connect(self.database_url))
        with fresh() as uow:
            stores = uow.stores
            self.assertEqual(stores.effect_attempts.get(fourth.state.identity), fourth)
            outcome = stores.effect_outcomes.get(fourth.state.identity, fourth.latest_transition_event.event_id)
            self.assertEqual(outcome.outcome.status.value, "succeeded")
            events = stores.execution.events_for_run(self.run_id)
            journal = project_activity_journal(self.plan, activity_journal_events(events))
            schedule = derive_schedule(self.plan, journal.state)
            completed = [step.value for step in journal.state.completion_order]
            self.assertEqual(completed.count(marker4.activity_id), 1)
            self.assertFalse(journal.in_flight)
            self.assertFalse(journal.uncertain)
            self.assertTrue(before_ready <= {a.activity_id for a in schedule.ready})
            self.assertTrue(schedule.ready)
            self.assertFalse(schedule.successful)
            self.assertNotIn(self.health_activity.activity_id, {a.activity_id for a in schedule.ready})
            receipt = stores.execution.command_receipt_for_idempotency(
                self.run_id, command4.execution.idempotency_key.value)
            self.assertIsNotNone(receipt.result.evidence_reads)
            print("signed-fourth-recorded", dict(elapsed_seconds=elapsed,
                fetched_rows=receipt.result.evidence_reads.fetched_rows,
                measurement_state=receipt.result.evidence_reads.state))
        reader = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("workspace-a")
        graph = RunGraphReadService(fresh).read("workspace-a", self.run_id,
            activity_id=marker4.activity_id, context=reader).descriptor()
        self.assertEqual([(a["attempt"], a["status"]) for a in graph["attempts"]],
                         [(1, "started"), (2, "started"), (3, "started"), (4, "succeeded")])
        self.assertEqual(len(graph["invocations"]), 12)
        renewer = ExecutionLeaseRecoveryCommandService(fresh, id_factory=lambda: uuid4().hex)
        # Recover a lost acknowledgement through a fresh client while the
        # original generation still owns the claim.
        before_replay = self.successor_preview_truth()
        replay = await self.permission_coordinator(fresh)._reobserve_health(
            command4, authorization_id=receipt4["authorization_id"])
        self.assertEqual(replay, result)
        self.assertEqual(self.successor_preview_truth(), before_replay)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (8, 2))
        self.assertEqual(self.rows("cpk_workspaces"), workspaces)
        # One unrelated planned slot in this same activity must not be covered
        # by exemptions for the exact superseded signed transports.
        from contextlib import contextmanager
        from psycopg.types.json import Jsonb
        from control_plane_kit_operations.execution_invocations import (
            ExecutionInvocationKind, ExecutionInvocationDisposition,
        )
        self.expire_successor_lease()
        before_extra = self.successor_preview_truth()
        with fresh() as uow:
            stores = uow.stores
            runtime = stores.runtime_authorities.get_active_for_update(
                "workspace-a", self.graph.runtimes["docker"].authority_ref)
            extra = replace(marker4, kind=ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH,
                runtime_registration_id=runtime.registration_id,
                disposition=ExecutionInvocationDisposition.PLANNED, decision=None,
                decision_at=None, outcome=None, completed_at=None, completion_code=None,
                verification_verdict=None)
            inserted = stores.connection.execute(
                "INSERT INTO cpk_execution_command_invocations "
                "SELECT (jsonb_populate_record(NULL::cpk_execution_command_invocations, "
                "to_jsonb(t) || %s::jsonb)).* FROM cpk_execution_command_invocations t "
                "WHERE invocation_id=%s RETURNING invocation_id",
                (Jsonb(dict(invocation_id=extra.invocation_id, kind=extra.kind.value,
                    disposition="planned", decision_at=None, outcome=None, completed_at=None,
                    descriptor=extra.descriptor())), marker4.invocation_id)).fetchall()
            self.assertEqual(inserted, [(extra.invocation_id,)])
            claim = stores.execution.get_request(self.request_id).claim
            @contextmanager
            def same_transaction():
                yield uow
            blocked = ExecutionLeaseRecoveryCommandService(same_transaction, id_factory=lambda: uuid4().hex)
            self.assertEqual(blocked.preview(self.operator, run_id=self.run_id),
                             dict(run_id=self.run_id, eligible=False, reason="unsettled-effects"))
            self.assertEqual(stores.execution.get_request(self.request_id).claim, claim)
        self.assertEqual(self.successor_preview_truth(), before_extra)
        for offset in (1, 2):
            self.expire_successor_lease()
            preview = renewer.preview(self.operator, run_id=self.run_id)
            self.assertTrue(preview["eligible"], preview)
            args = dict(run_id=self.run_id, proposal_fingerprint=preview["proposal_fingerprint"],
                        idempotency_key=f"renew-after-four-{offset}")
            renewed = renewer.confirm(self.operator, **args)
            self.assertEqual(renewed["generation"], receipt4["next_generation"] + offset)
            self.assertEqual(renewer.confirm(self.operator, **args), renewed)
        # The old command cannot be replayed by a superseded generation.
        from control_plane_kit_operations.coordinator import ExecutionCoordinatorDenied
        before_stale = self.successor_preview_truth()
        with self.assertRaisesRegex(ExecutionCoordinatorDenied, "worker does not own"):
            await self.permission_coordinator(fresh)._reobserve_health(
                command4, authorization_id=receipt4["authorization_id"])
        self.assertEqual(self.successor_preview_truth(), before_stale)
        self.assertEqual((len(self.health.preparation_calls), len(self.health.final_calls)), (8, 2))
        # Renewal must still prove the chain after historical command replay.
        self.expire_successor_lease()
        preview = renewer.preview(self.operator, run_id=self.run_id)
        self.assertTrue(preview["eligible"], preview)
        last_renewal = renewer.confirm(self.operator, run_id=self.run_id,
            proposal_fingerprint=preview["proposal_fingerprint"], idempotency_key="renew-after-replay-four")
        self.assertEqual(last_renewal["generation"], receipt4["next_generation"] + 3)

        from control_plane_kit_operations.advancement import (
            AdvanceCurrentGraph, CurrentGraphAdvancementCommandService, CurrentGraphAdvancementIncomplete,
        )
        with fresh() as uow:
            plan = uow.stores.activity_history.get_plan(self.plan_id)
            fence = uow.stores.execution.get_request(self.request_id).claim.fence
        authority = replace(command4.execution.authority, scopes=self.original.granted_scopes)
        advance = AdvanceCurrentGraph("workspace-a", self.run_id, self.plan_id,
            plan.base_graph_id, plan.base_realized_projection_id,
            plan.desired_graph_id, plan.desired_realized_projection_id,
            plan.desired_graph_revision, authority, fence, ops.IdempotencyKey("advance-four-attempt-history"))
        publisher = CurrentGraphAdvancementCommandService(fresh, clock=now, id_factory=self.ids["advance"])
        with self.assertRaises(CurrentGraphAdvancementIncomplete):
            publisher.execute(advance)
        self.assertEqual(self.rows("cpk_workspaces"), workspaces)
        continuation = self.permission_coordinator(fresh)
        completed_before = set(completed)
        for number in range(len(self.plan.activities) + 1):
            with fresh() as uow:
                events = uow.stores.execution.events_for_run(self.run_id)
                schedule = derive_schedule(self.plan,
                    project_activity_journal(self.plan, activity_journal_events(events)).state)
            if schedule.successful:
                break
            self.assertTrue(schedule.ready)
            self.assertTrue(completed_before.isdisjoint(a.activity_id.value for a in schedule.ready))
            execution = replace(command4.execution, authority=authority, fence=fence,
                idempotency_key=ops.IdempotencyKey(f"continue-after-four-{number}"), max_effects=1)
            continued = await continuation.execute_managed(signed.ExecuteManagedActivityRun(execution, self.original))
            self.assertIn(continued.status.value, ("progressed", "completed"))
        else:
            self.fail("original plan did not complete within its activity count")
        self.assertTrue(schedule.successful)
        self.assertEqual(self.rows("cpk_workspaces"), workspaces)
        # A verdict can commit before its command finishes. Publication must
        # verify the same checkpoint as renewal on this already-live lease.
        from control_plane_kit_operations.advancement import _require_recorded_health_reobservations
        with fresh() as uow:
            stores = uow.stores
            run = stores.execution.get_run(self.run_id)
            changed = stores.connection.execute(
                "UPDATE cpk_execution_command_receipts SET receipt_status='incomplete', "
                "completed_at=NULL, result=NULL WHERE run_id=%s AND idempotency_key=%s",
                (self.run_id, command4.execution.idempotency_key.value))
            self.assertEqual(changed.rowcount, 1)
            with self.assertRaises(CurrentGraphAdvancementIncomplete):
                _require_recorded_health_reobservations(stores, stores.activity_history.get_plan(run.plan_id),
                    stores.execution.get_request(run.admission.request_id), run, events)
        published = publisher.execute(advance)
        self.assertEqual(published.to_authored_graph_id, plan.desired_graph_id)
        self.assertEqual(published.to_realized_projection_id, plan.desired_realized_projection_id)
        self.assertEqual(publisher.execute(advance), replace(published, replayed=True))
        with fresh() as uow:
            current = uow.stores.workspaces.get("workspace-a")
            self.assertEqual((current.current_graph_id, current.current_realized_projection_id),
                             (plan.desired_graph_id, plan.desired_realized_projection_id))
        for number, retained in enumerate(ancestors, 1):
            self.assertEqual(self.chain_marker(number), retained)
        self.assertEqual(self.chain_marker(4)[0], fourth)
        # Historical readback survives revocation of the original worker.
        self.permissions.revoke(ops.RevokeWorkspacePermissions(self.admin_context, "workspace-a",
            self.member, (PolicyScope.DELEGATION_KEY_USE,), 1, ops.IdempotencyKey("revoke-after-four-complete")))
        with psycopg.connect(self.database_url) as connection:
            install_schema(connection)
        retained_graph = RunGraphReadService(fresh).read("workspace-a", self.run_id,
            activity_id=marker4.activity_id, context=reader).descriptor()
        self.assertEqual([(a["attempt"], a["status"]) for a in retained_graph["attempts"]],
                         [(1, "started"), (2, "started"), (3, "started"), (4, "succeeded")])

    async def test_renew_across_approved_signed_observation(self):
        owner, original, marker = await self.signed_return()
        command, aid = self.approve_signed(original, marker)
        result = await owner.reobserve_health(command, authorization_id=aid)
        self.assertEqual(result.status.value, "progressed")
        self.assertEqual(self.renew("after-observation"), self.generation + 2)
        generation = self.renew("later-checkpoint")
        self.assertEqual(generation, self.generation + 3)
        self.assertEqual(len(self.health.final_calls), 2)

        # Even a verified predecessor exemption cannot discharge an open
        # invocation. Vary just that column pair inside a rolled-back unit.
        from control_plane_kit_operations.execution_lease_recovery_interpreter import _settled_allocations
        with self.unit_of_work() as uow:
            stores = uow.stores
            run = stores.execution.get_run(self.run_id)
            plan = stores.activity_history.get_plan(run.plan_id)
            events = stores.execution.events_for_run(self.run_id)
            proof = dict(allocations=_settled_allocations(stores, "workspace-a", plan, events),
                         covered=frozenset((EffectAttemptIdentity(RunId(self.run_id), marker.activity_id, 1),)))
            self.assertTrue(stores.execution.effects_settled_for_lease_renewal(self.run_id, **proof))
            changed = stores.connection.execute(
                "UPDATE cpk_execution_command_invocations SET outcome='pending', completed_at=NULL "
                "WHERE invocation_id=%s AND outcome='returned'", (marker.invocation_id,))
            self.assertEqual(changed.rowcount, 1)
            self.assertFalse(stores.execution.effects_settled_for_lease_renewal(self.run_id, **proof))

        # Cancellation retains the dispatched work across both renewals and the signed worker change.
        from control_plane_kit_operations.receiver_execution_scopes import (
            ExecutionReceiverScope, classify_receiver_scope_evidence,
        )
        lifecycle = ops.RunLifecycleCommandService(self.unit_of_work, clock=now, id_factory=self.ids["lifecycle"])
        fence = replace(command.execution.fence, generation=generation)
        lifecycle.execute(ops.PauseActivityRun(self.run_id, command.execution.authority, fence,
            ops.IdempotencyKey("pause-after-renewal")))
        lifecycle.execute(ops.CancelActivityRun(self.run_id, command.execution.authority, fence,
            ops.IdempotencyKey("cancel-after-renewal")))
        with self.unit_of_work() as uow:
            guard = uow.stores.graphs.lock_receiver_lifecycle("workspace-a")
            evidence = uow.stores.execution.receiver_scope_evidence("workspace-a",
                (ExecutionReceiverScope("docker"),), guard)
        classification = classify_receiver_scope_evidence(evidence)
        self.assertEqual(classification.disposition, "conflict")
        self.assertEqual(classification.request_ids, (self.request_id,))
        self.assertEqual(classification.run_ids, (self.run_id,))

        # Spend all but 4 KiB of the standalone receiver's allowance just
        # before it checks cancellation. The two remaining action reads fit
        # on their own. Reconstructing the worker receipts must also count.
        from unittest.mock import patch
        from control_plane_kit_operations.postgres.receiver_execution_scopes import _ExecutionScopeStorage

        original_read = _ExecutionScopeStorage.compensations
        def limited(storage, *args, **kwargs):
            result = original_read(storage, *args, **kwargs)
            storage.transport.reserve(storage.transport.remaining - 4096)
            return result

        with self.unit_of_work() as uow, patch.object(_ExecutionScopeStorage, "compensations", limited):
            guard = uow.stores.graphs.lock_receiver_lifecycle("workspace-a")
            limited_result = uow.stores.execution.receiver_scope_evidence("workspace-a",
                (ExecutionReceiverScope("docker"),), guard)
            self.assertEqual(limited_result.state, "capacity")
            self.assertEqual(limited_result.requests, ())

        # A receipt's length probe fits. Its payload must be refused before
        # a second fetch, and leaving the nested scope restores the parent.
        from control_plane_kit_operations.postgres.configuration_evidence import _joined_read, _ValueLimitExceeded
        with self.unit_of_work() as uow, _joined_read(uow.stores.connection) as read:
            key = command.execution.idempotency_key.value
            lookup = uow.stores.execution.command_receipt_for_idempotency
            before = read.used
            with self.assertRaises(_ValueLimitExceeded), read.limit_returned_values(512):
                lookup(self.run_id, key)
            self.assertEqual(read.used.statements, before.statements + 1)
            self.assertLessEqual(read.used.value_octets - before.value_octets, 512)
            self.assertEqual(lookup(self.run_id, key).result.status.value, "progressed")


class PostgresWorkspaceLeaseRenewalTests(_OrdinaryHealthHandoffFixture, unittest.TestCase):
    def test_started_activity_is_ineligible_and_execution_scope_cannot_renew(self):
        owner = ExecutionLeaseRecoveryCommandService(self.unit_of_work, id_factory=lambda: uuid4().hex)
        identity = self.approver.principal.identity
        self.permissions.grant(ops.GrantWorkspacePermissions(
            self.admin_context, self.workspace, identity,
            (PolicyScope.INSTANCE_WORKSPACE_READ, PolicyScope.EXECUTION_OPERATE), 1,
            ops.IdempotencyKey("grant-renewal-reader")))
        context = self.resolver.resolve(AuthenticatedPrincipal(identity), self.workspace)
        self.expire_claim()
        before = self.read()
        proposal = owner.preview(context, run_id=self.run_id)
        self.assertFalse(proposal["eligible"])
        self.assertTrue(proposal["reason"])
        self.assertNotIn("proposal_fingerprint", proposal)
        with self.assertRaises(WorkspacePermissionDenied):
            owner.confirm(context, run_id=self.run_id, proposal_fingerprint="a" * 64,
                          idempotency_key="denied-renewal")
        self.assertEqual(self.read(), before)


async def prepare_expired_managed_run(fixture):
    fixture.worker = worker_principal(scopes=(
        PolicyScope.EXECUTION_OPERATE, PolicyScope.RUNTIME_AUTHORITY_USE,
        PolicyScope.INGRESS_AUTHORITY_USE, PolicyScope.SECRET_PROVIDER_USE,
        PolicyScope.DELEGATION_KEY_USE, PolicyScope.NODE_CONTROL_READ, PolicyScope.NODE_CONTROL_EXECUTE,
    ))
    await fixture.prepare_and_start()
    first_result = await fixture.execute_one()
    fixture.assertEqual(first_result["coordinator_status"], "progressed")
    fixture.connection.execute("UPDATE cpk_execution_requests SET claimed_at='2000-01-01', "
                            "lease_expires_at='2000-01-02' WHERE request_id=%s", (fixture.request_id,))


class PostgresWorkspaceLeaseRenewalDecisionTests(ManagedApplicationFixture):
    async def test_exact_checkpoint_revocation_historical_receipt_and_identity(self):
        await prepare_expired_managed_run(self)
        workspace = "workspace-a"
        admin = PrincipalIdentity("issuer-a", "admin", PrincipalKind.OPERATOR)
        operator = replace(admin, subject_id="operator")
        other = replace(operator, issuer="issuer-b")
        policy = ops.WorkspaceAdministrationPolicy("installation-test", (admin,), (admin, operator, other))
        admin_context = policy.authorize(AuthenticatedPrincipal(admin))
        permissions = ops.WorkspacePermissionCommandService(self.unit_of_work,
            administration_policy=policy, clock=now, id_factory=lambda: uuid4().hex)
        permissions.initialize(admin_context, idempotency_key=ops.IdempotencyKey("init-renewal"))
        read = PolicyScope.INSTANCE_WORKSPACE_READ
        renew = PolicyScope.RECOVERY_RENEW_CLAIM
        for identity in (operator, other):
            permissions.grant(ops.GrantWorkspacePermissions(admin_context, workspace, identity, (read, renew), 0,
                              ops.IdempotencyKey("initial-" + identity.issuer)))
        resolver = ops.WorkspaceContextResolver(self.unit_of_work, installation_id="installation-test")
        actor = resolver.resolve(AuthenticatedPrincipal(operator), workspace)
        owner = ExecutionLeaseRecoveryCommandService(self.unit_of_work, id_factory=lambda: uuid4().hex)
        preview = owner.preview(actor, run_id=self.run_id)
        self.assertTrue(preview["eligible"], preview)
        self.assertEqual(preview["completed_count"], 1)
        self.assertGreaterEqual(preview["ready_count"], 1)
        self.assertEqual(preview["generation"], self.generation)
        args = {"run_id": self.run_id, "proposal_fingerprint": preview["proposal_fingerprint"],
                "idempotency_key": "confirm-run"}
        original = self.history()
        permissions.revoke(ops.RevokeWorkspacePermissions(admin_context, workspace, operator, (renew,), 1,
                           ops.IdempotencyKey("revoke-renewal")))
        with self.assertRaises(WorkspacePermissionDenied):
            owner.confirm(actor, **args)
        self.assertEqual(self.history(), original)
        permissions.grant(ops.GrantWorkspacePermissions(admin_context, workspace, operator, (renew,), 2,
                          ops.IdempotencyKey("restore-renewal")))
        with self.assertRaises(RunLifecycleConflict):
            owner.confirm(actor, **{**args, "proposal_fingerprint": "f" * 64})
        self.assertEqual(self.history(), original)
        start = Barrier(2)
        def confirm_once():
            start.wait(timeout=30)
            return owner.confirm(actor, **args)

        with ThreadPoolExecutor(max_workers=2) as clients:
            first, second = [clients.submit(confirm_once) for _ in range(2)]
            receipt = first.result(timeout=60)
            self.assertEqual(second.result(timeout=60), receipt)
        self.assertEqual(receipt["generation"], self.generation + 1)
        self.assertEqual(owner.confirm(actor, **args), receipt)
        fresh = ExecutionLeaseRecoveryCommandService(self.unit_of_work, id_factory=lambda: uuid4().hex)
        locator = {"run_id": self.run_id, "action_id": receipt["action_id"]}
        self.assertEqual(fresh.receipt(actor, **locator), receipt)
        history = self.history()
        self.assertEqual(history[:len(original)], original)
        self.assertEqual(len(history), len(original) + 2)
        self.assertFalse(fresh.preview(actor, run_id=self.run_id)["eligible"])
        other_actor = resolver.resolve(AuthenticatedPrincipal(other), workspace)
        with self.assertRaises(RunLifecycleNotFound):
            fresh.receipt(other_actor, **locator)
        with self.assertRaises(RunLifecycleConflict):
            fresh.confirm(other_actor, **args)
        self.assertEqual(self.history(), history)
        self.connection.execute("UPDATE cpk_execution_requests SET claimed_at='2000-01-01', "
                                "lease_expires_at='2000-01-02' WHERE request_id=%s", (self.request_id,))
        later = fresh.preview(actor, run_id=self.run_id)
        self.assertTrue(later["eligible"], later)
        fresh.confirm(actor, run_id=self.run_id, proposal_fingerprint=later["proposal_fingerprint"],
                      idempotency_key="second-renewal")
        self.assertEqual(fresh.confirm(actor, **args), receipt)
        self.assertEqual(fresh.receipt(actor, **locator), receipt)
        self.assertEqual(len(self.history()), len(original) + 4)
        self.connection.execute("UPDATE cpk_execution_requests SET claimed_at='2000-01-01', "
                                "lease_expires_at='2000-01-02' WHERE request_id=%s", (self.request_id,))
        before_change = fresh.preview(actor, run_id=self.run_id)
        self.assertTrue(before_change["eligible"])
        changed_revision, = self.connection.execute("UPDATE cpk_workspaces SET desired_graph_revision = "
            "desired_graph_revision + 1 WHERE workspace_id=%s RETURNING desired_graph_revision", (workspace,)).fetchone()
        self.addCleanup(self.connection.execute, "UPDATE cpk_workspaces SET desired_graph_revision=%s "
                        "WHERE workspace_id=%s", (changed_revision - 1, workspace))
        with self.assertRaises(RunLifecycleConflict):
            fresh.confirm(actor, run_id=self.run_id, proposal_fingerprint=before_change["proposal_fingerprint"],
                          idempotency_key="stale-desired-selection")
        self.assertEqual(len(self.history()), len(original) + 4)
        self.assertEqual(fresh.receipt(actor, **locator), receipt)
        # A foreign oversized action must be indistinguishable from an unknown
        # action even when issuer A and issuer B share the same subject ID.
        self.connection.execute("UPDATE cpk_operation_actions SET payload=payload || %s::jsonb WHERE action_id=%s",
                                ('{"padding":"' + "x" * 17000 + '"}', receipt["action_id"]))
        self.addCleanup(self.connection.execute, "UPDATE cpk_operation_actions SET payload=payload-'padding' "
                        "WHERE action_id=%s", (receipt["action_id"],))
        with self.assertRaises(RunLifecycleNotFound) as foreign:
            fresh.receipt(other_actor, **locator)
        with self.assertRaises(RunLifecycleNotFound) as unknown:
            fresh.receipt(other_actor, run_id=self.run_id, action_id="missing")
        self.assertEqual(str(foreign.exception), str(unknown.exception))
