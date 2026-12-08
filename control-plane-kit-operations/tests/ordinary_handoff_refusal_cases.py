"""Negative controls for the same disposable run used by the two ordering tests."""

import control_plane_kit_operations as operations
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations._configuration_preparation import _configuration_accounting
from control_plane_kit_operations.configuration_preparation import ConfigurationEvidenceFootprint
from control_plane_kit_operations.prepared_replacement_handoff import HandoffIneligible, inspect_handoff


class OrdinaryHandoffRefusalCases:
    def test_active_lease_wrong_worker_and_cross_workspace_are_refused(self):
        with self.assertRaisesRegex(HandoffIneligible, "lease is still current"):
            self.preview(self.b)
        self.expire_claim()
        before = self.read()
        with self.assertRaises(HandoffIneligible):
            self.preview(self.worker)
        with self.unit_of_work() as uow, self.assertRaises(KeyError):
            inspect_handoff(uow.stores, "unrelated-workspace", self.run_id, self.marker.activity_id,
                self.marker.attempt, self.marker.invocation_id, self.b.subject_id)
        self.assertEqual(self.read(), before)

    def test_authority_revoked_between_preview_and_approval_preserves_original(self):
        self.expire_claim()
        proposal = self.preview(self.b)
        before = self.read()
        self.permissions.revoke(operations.RevokeWorkspacePermissions(self.admin_context, self.workspace,
            self.b, (PolicyScope.NODE_CONTROL_EXECUTE,), 1, operations.IdempotencyKey("remove-control")))
        with self.assertRaises((HandoffIneligible, operations.WorkspacePermissionDenied)):
            self.approval(self.b, proposal)
        self.assertEqual(self.read(), before)

    def test_saturated_evidence_budget_cannot_authorize_transfer(self):
        self.expire_claim()
        proposal = self.preview(self.b)
        before = self.read()
        with _configuration_accounting(self.run_id) as accounting:
            accounting.used = ConfigurationEvidenceFootprint(0, 40 * 1024 * 1024, 0, 0)
            with self.assertRaises(ValueError):
                self.approval(self.b, proposal)
        self.assertEqual(self.read(), before)

    def test_new_desired_revision_invalidates_previously_valid_proposal(self):
        self.expire_claim()
        proposal = self.preview(self.b)
        before = self.read()
        with self.unit_of_work() as uow:
            # Introduce a changed revision at the storage boundary while preserving both graph IDs.
            uow.stores.connection.execute("UPDATE cpk_workspaces SET desired_graph_revision=desired_graph_revision+1 "
                "WHERE workspace_id=%s", (self.workspace,))
            uow.commit()
        with self.assertRaisesRegex(HandoffIneligible, "graph selection changed"):
            self.approval(self.b, proposal)
        self.assertEqual(self.read(), before)

    def test_fresh_workspace_reader_explains_committed_transfer(self):
        from control_plane_kit_operations.prepared_replacement_handoff import read_handoff
        self.expire_claim()
        receipt = self.approval(self.b, self.preview(self.b))
        with self.unit_of_work() as uow:
            uow.stores.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            result = read_handoff(uow.stores, self.workspace, self.run_id, self.marker.activity_id,
                self.marker.attempt, self.marker.invocation_id, self.b.subject_id)
        self.assertEqual((result["status"], result["handoff_id"]), ("approved", receipt["handoff_id"]))
        self.assertEqual((result["original_worker_id"], result["original_generation"]),
            (self.worker.subject_id, receipt["next_generation"] - 1))
        self.assertEqual((result["current_worker_id"], result["current_generation"]),
            (self.b.subject_id, receipt["next_generation"]))
        self.assertNotIn("original_command_key", result)

    def test_exclusion_uses_both_exact_attempt_and_exact_invocation(self):
        from types import SimpleNamespace
        from control_plane_kit_operations.postgres.configuration_evidence import _joined_read
        from control_plane_kit_operations.prepared_replacement_handoff import _ordinary_slot_is_exclusive
        # The database contains a real started attempt and its real planned call.
        # Ask the exclusion reader about a different candidate, varying each coordinate alone.
        target = dict(command=self.marker.command, activity_id=self.marker.activity_id,
                      attempt=self.marker.attempt, invocation_id=self.marker.invocation_id)
        for change in ({"invocation_id": "f" * 64}, {"activity_id": "another-activity"}):
            with self.subTest(change=change), self.unit_of_work() as uow, _joined_read(uow.stores.connection) as read:
                with self.assertRaisesRegex(HandoffIneligible, "another effect"):
                    _ordinary_slot_is_exclusive(read, SimpleNamespace(**(target | change)))
