"""Workspace-scoped lease recovery uses the current durable grant at decision time."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import control_plane_kit_operations as ops
from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalIdentity, PrincipalKind
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.execution_lease_recovery_interpreter import ExecutionLeaseRecoveryCommandService
from control_plane_kit_operations.lifecycle import RunLifecycleConflict, RunLifecycleNotFound
from control_plane_kit_operations.workspace_permissions import WorkspacePermissionDenied
from tests.test_cpk_server_adapters import worker_principal
from tests.test_managed_application_chain import ManagedApplicationFixture, now
from tests.test_postgres_ordinary_health_handoff import _OrdinaryHealthHandoffFixture
from tests import test_postgres_coordinator_permissions as signed


class PostgresSignedRenewalTests(signed._CoordinatorManagementPermissionFixture):
    actual_final = signed.PostgresCoordinatorHealthInvocationTests.actual_final
    signed_return = signed.PostgresCoordinatorHealthInvocationTests.signed_return
    signed_preview = signed.PostgresCoordinatorHealthInvocationTests.signed_preview
    approve_signed = signed.PostgresCoordinatorHealthInvocationTests.approve_signed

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

    async def test_renew_across_approved_signed_observation(self):
        owner, original, marker = await self.signed_return()
        command, aid = self.approve_signed(original, marker)
        result = await owner.reobserve_health(command, authorization_id=aid)
        self.assertEqual(result.status.value, "progressed")
        self.assertEqual(self.renew("after-observation"), self.generation + 2)
        self.assertEqual(self.renew("later-checkpoint"), self.generation + 3)
        self.assertEqual(len(self.health.final_calls), 2)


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
