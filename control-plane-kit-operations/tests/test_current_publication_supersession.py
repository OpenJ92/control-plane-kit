"""Publication and an obsolete worker competing over one outgoing Current."""
import unittest
from dataclasses import replace
from uuid import uuid4

import psycopg

import control_plane_kit_operations as operations
from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalIdentity, PrincipalKind
from control_plane_kit_core.operations import RunId
from control_plane_kit_core.operations.lifecycle import RecoveryScope
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.effect_attempt_start_interpreter import EffectAttemptStartService
from control_plane_kit_operations.records import ManagedExecutionCommandIntent
from control_plane_kit_operations.advancement import CurrentGraphAdvancementConflict
from control_plane_kit_operations.execution_lease_recovery import (
    RecoveryAuthority, RenewExpiredExecutionClaim,
)
from control_plane_kit_operations.execution_lease_recovery_interpreter import (
    ExecutionLeaseRecoveryCommandService,
)
from control_plane_kit_operations.lifecycle import ExecutionLeaseDuration, RunLifecycleConflict
from control_plane_kit_operations.workflows import IdempotencyKey
from tests.postgres_effect_attempt_coordinator_fixture import RecordingRuntimeAdapter
from tests.receiver_canonical_acceptance_fixture import ReceiverCanonicalAcceptanceFixture


class CurrentPublicationSupersessionTests(ReceiverCanonicalAcceptanceFixture, unittest.TestCase):
    def test_public_diagnostic_names_only_the_owned_competing_run(self):
        from control_plane_kit_core.operations import ControlPlaneServiceRole
        from control_plane_kit_operations.cpk_server import CpkServerApplicationError, CpkServerLifecycleService
        from tests.test_cpk_server_adapters import RouteRequest, worker_principal

        self.desired_receiver("selected", graph=self.canonical_receiver_graph)
        self.plan_and_admit("older")
        older = self.ready_run("older")
        completed, _, plan = self.retained_success("selected")
        service = operations.CurrentGraphAdvancementCommandService(
            self.unit_of_work, clock=self.now, id_factory=lambda: uuid4().hex)
        adapter = CpkServerLifecycleService(None, advancement=service)
        request = RouteRequest(surface="http", route_id="command.graph.advance-current",
            service_role=ControlPlaneServiceRole.LIFECYCLE, principal=worker_principal(),
            path_parameters={"workspace_id": "workspace-a", "run_id": completed.run.run_id},
            payload={"plan_id": plan.plan_id, "expected_current_graph_id": plan.base_graph_id,
                "expected_current_realized_projection_id": plan.base_realized_projection_id,
                "desired_graph_id": plan.desired_graph_id,
                "desired_realized_projection_id": plan.desired_realized_projection_id,
                "expected_desired_graph_revision": plan.desired_graph_revision,
                "claim_generation": completed.request.claim.generation, "idempotency_key":"inspect-blocker"})
        before = self.acceptance_truth()
        with self.assertRaises(CpkServerApplicationError) as caught:
            adapter.handle(request)
        error = caught.exception.descriptor()["error"]
        self.assertEqual(error["status"], 500)
        self.assertEqual(error["diagnostic"]["blocker"], {"request_id": older.request.identity.request_id,
            "run_id": older.run.run_id, "next_action": "inspect-run-history"})
        for withheld in (
            replace(request, principal=worker_principal(scopes=())),
            replace(request, principal=worker_principal(subject_id="another-worker")),
            replace(request, path_parameters={**request.path_parameters, "workspace_id":"workspace-other"}),
            replace(request, path_parameters={**request.path_parameters, "run_id":"unknown-run"}),
        ):
            with self.subTest(inputs=withheld.path_parameters), self.assertRaises(CpkServerApplicationError) as denied:
                adapter.handle(withheld)
            self.assertNotIn("blocker", denied.exception.descriptor()["error"].get("diagnostic", {}))
        self.assertEqual(self.acceptance_truth(), before)

    def test_expired_undispatched_run_is_closed_atomically_with_current(self):
        self.desired_receiver("selected", graph=self.canonical_receiver_graph)
        self.plan_and_admit("older")
        older = self.ready_run("older")
        late_start = self.native_start_command(older, "older")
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
        # Force failure at transaction commit, after both the pointer and closure
        # have been written. Inspect all affected tables using a fresh connection.
        self.connection.execute("""CREATE FUNCTION reject_closure() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'test rejects publication closure' USING ERRCODE='23514'; END $$""")
        self.connection.execute("""CREATE CONSTRAINT TRIGGER reject_closure
            AFTER INSERT ON cpk_operation_actions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN (NEW.payload->>'profile' = 'superseded-at-current-publication-v1')
            EXECUTE FUNCTION reject_closure()""")
        before = self.acceptance_truth()
        try:
            with self.assertRaises(psycopg.errors.CheckViolation):
                self.advance(completed, "publish")
            self.assertEqual(self.acceptance_truth(), before)
        finally:
            self.connection.execute("DROP TRIGGER reject_closure ON cpk_operation_actions")
            self.connection.execute("DROP FUNCTION reject_closure()")
        advanced = self.advance(completed, "publish")
        self.assertEqual(self.advance(completed, "publish"), replace(advanced, replayed=True))
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id,
                             plan.desired_graph_id)

        from control_plane_kit_operations.postgres.run_graph_read import RunGraphSnapshot
        with self.unit_of_work() as uow:
            closure = RunGraphSnapshot(uow.stores).read("workspace-a", older.run.run_id).publication_closure
            self.assertEqual((closure.reason, closure.superseding_run_id, closure.publication_action_id),
                             ("undispatched", completed.run.run_id, advanced.action.action_id))

        from control_plane_kit_operations.effect_attempt_start import EffectAttemptStartDenied
        with self.assertRaises(EffectAttemptStartDenied):
            EffectAttemptStartService(self.unit_of_work, id_factory=lambda: uuid4().hex).execute(late_start)

        renewal = RenewExpiredExecutionClaim(
            older.request.identity.request_id, RunId(older.run.run_id), older.request.claim.fence,
            RecoveryAuthority("operator-a", "recovery", (RecoveryScope.RENEW_CLAIM,)),
            ExecutionLeaseDuration(600), IdempotencyKey("renew-after-publication"),
        )
        service = ExecutionLeaseRecoveryCommandService(self.unit_of_work,
            id_factory=lambda: uuid4().hex)
        with self.assertRaises(RunLifecycleConflict):
            service.execute(renewal)

    def test_worker_receives_dispatch_permit_before_current(self):
        self.desired_receiver("selected", graph=self.canonical_receiver_graph)
        self.plan_and_admit("older")
        older = self.ready_run("older")
        completed, _, plan = self.retained_success("selected")

        admin = PrincipalIdentity("issuer", "admin", PrincipalKind.OPERATOR)
        worker = PrincipalIdentity("issuer", "worker-a", PrincipalKind.WORKER)
        admin_policy = operations.WorkspaceAdministrationPolicy("instance", (admin,), (admin, worker))
        admin_context = admin_policy.authorize(AuthenticatedPrincipal(admin))
        ids = lambda: uuid4().hex
        grants = operations.WorkspacePermissionCommandService(self.unit_of_work,
            administration_policy=admin_policy, clock=self.now, id_factory=ids)
        grants.initialize(admin_context, idempotency_key=IdempotencyKey("init"))
        grants.grant(operations.GrantWorkspacePermissions(admin_context, "workspace-a", worker,
            (PolicyScope.EXECUTION_OPERATE,), 0, IdempotencyKey("grant")))
        worker_context = operations.WorkspaceContextResolver(self.unit_of_work,
            installation_id="instance").resolve(AuthenticatedPrincipal(worker), "workspace-a")
        policy = operations.CurrentWorkspaceEffectPolicy("instance",
            operations.ManagedRuntimeCapabilityPolicy("instance", ()))
        # Exercise the same start and permit owners used by the coordinator.
        # No runtime adapter or provider outcome is needed for this ordering.
        coordinator = self.coordinator(self.unit_of_work, RecordingRuntimeAdapter(), "older")
        command = self.execution_command(older, "older")
        self.assertIsNone(coordinator._admit_command(command, ManagedExecutionCommandIntent.from_context(worker_context)))
        with self.unit_of_work() as uow:
            receipt = uow.stores.execution.command_receipt_for_idempotency(
                older.run.run_id, command.idempotency_key.value)
        binding = operations.EffectCommandContext(worker_context, operations.ExecutionCommandReference(
            older.run.run_id, receipt.idempotency_key, receipt.intent_fingerprint))
        start = self.native_start_command(older, "older")
        started = EffectAttemptStartService(self.unit_of_work, permission_policy=policy, id_factory=ids).execute(
            start, command_context=binding)
        invocations = operations.ExecutionInvocationService(self.unit_of_work, permission_policy=policy, clock=self.now)
        port = invocations.bind_runtime(command_context=binding, start=start, started=started)
        permit = port.admit("prepared-runtime-dispatch")
        with self.unit_of_work() as uow:
            marker = uow.stores.execution.command_invocation(binding.receipt, permit.record.invocation_id)
            self.assertEqual((marker.disposition.value, marker.outcome.value), ("admitted", "pending"))
        self.assertEqual(self.connection.execute(
            "UPDATE cpk_execution_requests SET lease_expires_at = clock_timestamp() WHERE request_id=%s",
            (older.request.identity.request_id,)).rowcount, 1)
        with self.assertRaises(CurrentGraphAdvancementConflict):
            self.advance(completed, "publication-after-dispatch")
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id, plan.base_graph_id)
            self.assertEqual(uow.stores.execution.get_request(older.request.identity.request_id).status.value,
                             "claimed")
            self.assertEqual(uow.stores.execution.command_invocation(binding.receipt, permit.record.invocation_id),
                             marker)

    def test_desired_admission_reads_the_existing_closure_without_retiring_a_worker(self):
        from psycopg.types.json import Jsonb
        from control_plane_kit_operations.planning import DesiredGraphCommandError
        from control_plane_kit_operations.workspace_permissions import permission_fingerprint

        graph = self.canonical_receiver_graph
        self.desired_receiver("selected", graph=graph)
        self.plan_and_admit("older")
        older = self.ready_run("older")
        completed, _, _ = self.retained_success("selected")
        next_graph = replace(graph, name="next-configuration")

        def require_refusal():
            before = self.acceptance_truth()
            with self.assertRaises(DesiredGraphCommandError):
                self.desired_receiver("next", graph=next_graph)
            self.assertEqual(self.acceptance_truth(), before)

        require_refusal()
        # Expiry alone cannot give a graph save the authority to fence a worker.
        self.connection.execute("UPDATE cpk_execution_requests SET lease_expires_at=clock_timestamp() WHERE request_id=%s",
            (older.request.identity.request_id,))
        require_refusal()
        advanced = self.advance(completed, "publish")
        closure_id, payload, fingerprint = self.connection.execute(
            "SELECT action_id,payload,intent_fingerprint FROM cpk_operation_actions "
            "WHERE payload->>'profile'='superseded-at-current-publication-v1'").fetchone()
        self.assertEqual(payload["publication_action_id"], advanced.action.action_id)
        for changed in (dict(payload, workspace_id="another-workspace"),
                dict(payload, later=dict(payload["later"], run_id="another-run")),
                dict(payload, original=dict(payload["original"], approval_request_id="different-approval")),
                dict(payload, reason="retired-observations"), dict(payload, publication_action_id="missing")):
            with self.subTest(changed=next(k for k in payload if changed[k] != payload[k])):
                self.connection.execute("UPDATE cpk_operation_actions SET payload=%s,intent_fingerprint=%s WHERE action_id=%s",
                    (Jsonb(changed), permission_fingerprint(changed), closure_id))
                try:
                    require_refusal()
                finally:
                    self.connection.execute("UPDATE cpk_operation_actions SET payload=%s,intent_fingerprint=%s WHERE action_id=%s",
                        (Jsonb(payload), fingerprint, closure_id))
        with self.unit_of_work() as uow:
            before = uow.stores.workspaces.get("workspace-a")
        saved = self.desired_receiver("next", graph=next_graph)
        with self.unit_of_work() as uow:
            after = uow.stores.workspaces.get("workspace-a")
            self.assertEqual(after.current_graph_id, before.current_graph_id)
            self.assertEqual(after.desired_graph_revision, before.desired_graph_revision + 1)
            self.assertEqual(after.desired_graph_id, saved.graph_version_id)
            self.assertEqual(uow.stores.execution.get_request(older.request.identity.request_id).status.value, "abandoned")
        self.assertEqual(self.connection.execute(
            "SELECT payload,intent_fingerprint FROM cpk_operation_actions WHERE action_id=%s", (closure_id,)).fetchone(),
            (payload, fingerprint))
        # The draft owner uses the same proof on both save and selection.
        from control_plane_kit_operations.desired_topology_drafts import (
            CreateDesiredTopologyDraft, DesiredTopologyDraftCommandService, SelectDesiredTopologyDraft,
        )
        from tests.draft_catalogue_fixture import principal
        drafts = DesiredTopologyDraftCommandService(self.unit_of_work, clock=self.now, id_factory=lambda: uuid4().hex)
        context = principal("workspace-a").command_context("workspace-a")
        pins = self.receiver_command().receiver_lifecycle
        draft = drafts.execute(CreateDesiredTopologyDraft(context, "session-a", "configuration",
            replace(graph, name="draft-configuration"), IdempotencyKey("next-draft"), receiver_lifecycle=pins))
        selected = drafts.execute(SelectDesiredTopologyDraft(context, "session-a", draft.draft_id, draft.revision,
            pins.desired_graph_id, pins.desired_realized_projection_id, pins.desired_graph_revision,
            IdempotencyKey("select-next-draft"), receiver_lifecycle=pins))
        with self.unit_of_work() as uow:
            workspace = uow.stores.workspaces.get("workspace-a")
            self.assertEqual(workspace.desired_graph_id, selected.graph_id)
            self.assertEqual(workspace.current_graph_id, before.current_graph_id)
