"""A worker handoff preserves one ordinary HTTP acquisition and fences its previous owner."""

from dataclasses import replace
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
from tests.test_postgres_http_sample_invocations import _HttpSampleFixture


class PostgresOrdinaryHealthHandoffTests(_HttpSampleFixture, unittest.TestCase):
    def setUp(self):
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

    def test_planned_health_handoff_transfers_the_original_slot(self):
        self.expire_claim()
        before = self.read()
        proposal = self.preview(self.b)
        self.assertEqual(proposal["status"], "approval-required")
        self.assertEqual(self.read(), before)
        receipt = self.approval(self.b, proposal)
        self.assertEqual(receipt["profile"], "prepared-ordinary-verification-handoff-v1")
        claim, durable, marker = self.read()
        self.assertEqual((claim.worker_id, claim.generation), (self.b.subject_id, before[0].generation + 1))
        self.assertEqual(durable, receipt)
        self.assertEqual(marker, self.marker)
        self.assertEqual(self.approval(self.b, proposal), receipt)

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
