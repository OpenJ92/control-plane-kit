"""#2038 separate management grants through their real durable owners."""

from dataclasses import replace
import unittest
from uuid import uuid4

import psycopg

import control_plane_kit_operations as operations
from control_plane_kit_core.identity import AuthenticatedPrincipal
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.runtime_authority import RuntimeAuthorityReference
from control_plane_kit_core.types import RuntimeKind
from control_plane_kit_operations.postgres import PostgresUnitOfWork
from control_plane_kit_operations.runtime_authorities import (
    LocalDockerSocketAuthority, RegisterRuntimeAuthorityCommand,
    RegisteredRuntimeAuthorityStatus, RevokeRuntimeAuthorityCommand,
    RuntimeAuthorityRegistrationService,
)
from control_plane_kit_operations.workflows import IdempotencyKey
from tests.lifecycle_lock_fixture import LifecycleLockFixture
from tests import test_postgres_workspace_permissions as permission_fixtures


class PostgresManagedRuntimeAssignmentTests(LifecycleLockFixture, unittest.TestCase):
    def setUp(self):
        # Reuse established isolated schema/workspace setup, without inheriting
        # its TestCase and accidentally collecting another copy of its laws.
        permission_fixtures.PostgresWorkspacePermissionTests.setUp(self)
        self.admin_policy = operations.WorkspaceAdministrationPolicy(
            "installation-a", (self.admin,), (self.admin, self.member))
        self.context = self.admin_policy.authorize(AuthenticatedPrincipal(self.admin))
        operations.WorkspacePermissionCommandService(self.unit_of_work,
            administration_policy=self.admin_policy, clock=self.clock,
            id_factory=lambda: uuid4().hex).initialize(
                self.context, idempotency_key=IdempotencyKey("bind-installation"))
        self.reference = RuntimeAuthorityReference("local-docker")
        self.authorities = {}
        for workspace in ("workspace-a", "workspace-b"):
            self.authorities[workspace] = self.register(workspace)

    @staticmethod
    def clock():
        return "2026-10-25T20:00:00Z"

    def connect(self):
        return psycopg.connect(self.database_url, options=f"-c search_path={self.schema}")

    def unit_of_work(self):
        return PostgresUnitOfWork(self.connect)

    def public(self, name):
        value = getattr(operations, name, None)
        self.assertIsNotNone(value, "durable managed-runtime assignment is unavailable: " + name)
        return value

    def register(self, workspace):
        return RuntimeAuthorityRegistrationService(self.unit_of_work).register(
            RegisterRuntimeAuthorityCommand(workspace_id=workspace, authority_ref=self.reference,
                runtime_kind=RuntimeKind.DOCKER, authority=LocalDockerSocketAuthority(),
                admitted_by=self.admin.subject_id, admitted_at=self.clock(),
                actor_scopes=(PolicyScope.RUNTIME_AUTHORITY_REGISTER,)))

    def capability_policy(self, *, empty=False):
        capability = self.public("ManagedRuntimeCapability")("installer-local-docker")
        return self.public("ManagedRuntimeCapabilityPolicy")(
            "installation-a", () if empty else (capability,))

    def service(self, factory=None, *, empty=False):
        return self.public("ManagedRuntimeAssignmentCommandService")(
            factory or self.unit_of_work, administration_policy=self.admin_policy,
            capability_policy=self.capability_policy(empty=empty),
            clock=self.clock, id_factory=lambda: uuid4().hex)

    def reads(self):
        return self.public("ManagedRuntimeAssignmentReadService")(
            self.unit_of_work, administration_policy=self.admin_policy)

    def selector(self, *, empty=False):
        return self.public("ManagedRuntimeSelectionService")(
            self.unit_of_work, capability_policy=self.capability_policy(empty=empty))

    def grant(self, *, workspace="workspace-a", runtime="docker", revision=0, key="grant-a"):
        return self.public("GrantManagedRuntimeAccess")(
            context=self.context, workspace_id=workspace, runtime_id=runtime, authority_ref=self.reference,
            registration_id=self.authorities[workspace].registration_id,
            capability_id="installer-local-docker", expected_revision=revision,
            idempotency_key=IdempotencyKey(key))

    def revoke(self, *, revision=1, key="revoke-a"):
        return self.public("RevokeManagedRuntimeAccess")(
            context=self.context, workspace_id="workspace-a", runtime_id="docker",
            authority_ref=self.reference, expected_revision=revision, idempotency_key=IdempotencyKey(key))

    def inspect(self):
        return self.reads().inspect(self.context, workspace_id="workspace-a", runtime_id="docker",
                                    authority_ref=self.reference)

    def history(self):
        return self.reads().history(self.context, workspace_id="workspace-a", runtime_id="docker",
                                    authority_ref=self.reference, limit=10).items

    def select(self, *, workspace="workspace-a", runtime="docker", empty=False):
        return self.selector(empty=empty).select(workspace_id=workspace, runtime_id=runtime,
                                                 authority=self.authorities[workspace])

    @staticmethod
    def authority_lock(query, parameters):
        return "FROM cpk_runtime_authorities" in query and "FOR UPDATE" in query

    def revoke_authority(self, factory=None):
        return RuntimeAuthorityRegistrationService(factory or self.unit_of_work).revoke(
            RevokeRuntimeAuthorityCommand("workspace-a", self.reference,
                                          (PolicyScope.RUNTIME_AUTHORITY_REVOKE,)))

    def test_registered_authority_needs_exact_separate_assignment_and_installer_capability(self):
        service = self.service()
        self.assertIsNone(self.select())
        service.grant(self.grant())
        selected = self.select()
        self.assertEqual(selected.capability_id, "installer-local-docker")
        self.assertEqual(selected.registration_id, self.authorities["workspace-a"].registration_id)
        self.assertEqual(selected.revision, 1)
        self.assertIsNone(self.select(workspace="workspace-b"))
        self.assertIsNone(self.select(runtime="other-runtime"))
        self.assertIsNone(self.select(empty=True))
        self.assertEqual(self.connection.execute("SELECT count(*) FROM cpk_runtime_authority_deliveries")
                         .fetchone()[0], 0)
        rendered = selected.descriptor()
        self.assertNotIn("socket_path", rendered)
        self.assertNotIn("endpoint", rendered)
        self.assertNotIn("credential", rendered)

    def test_old_grant_replay_does_not_restore_revoked_assignment_or_require_removed_capability(self):
        service = self.service()
        command = self.grant()
        original = service.grant(command)
        service.revoke(self.revoke())
        replay = self.service(empty=True).grant(command)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.receipt, original.receipt)
        current = self.inspect()
        self.assertEqual((current.status, current.revision), ("revoked", 2))
        self.assertIsNone(self.select())
        self.assertEqual(len(self.history()), 2)

    def test_current_admin_capability_registration_and_revision_are_required(self):
        service = self.service()
        command = self.grant()
        error = self.public("ManagedRuntimeAssignmentError")
        with self.assertRaises(error):
            service.grant(replace(command, capability_id="unadmitted"))
        with self.assertRaises(error):
            service.grant(replace(command, registration_id=self.authorities["workspace-b"].registration_id))
        ordinary = operations.WorkspaceAdministrationContext(self.member, "installation-a")
        with self.assertRaises(operations.WorkspacePermissionDenied):
            service.grant(replace(command, context=ordinary))
        service.grant(command)
        with self.assertRaises(error):
            service.grant(replace(command, idempotency_key=IdempotencyKey("stale")))
        with self.assertRaises(error):
            service.grant(replace(command, capability_id="unadmitted"))
        with self.assertRaises(operations.WorkspacePermissionDenied):
            service.grant(replace(command, context=ordinary))
        self.assertEqual(self.inspect().revision, 1)
        self.assertEqual(len(self.history()), 1)

    def test_authority_revoke_preserves_tombstone_and_truthful_cause_without_lifecycle_repair(self):
        service = self.service()
        command = self.grant()
        original = service.grant(command)
        self.revoke_authority()
        current = self.inspect()
        self.assertEqual((current.status, current.revision), ("revoked", 2))
        causal = self.history()[-1]
        self.assertEqual(causal.operation, "authority-revoked")
        self.assertIsNone(causal.actor)
        self.assertEqual(causal.registration_id, self.authorities["workspace-a"].registration_id)
        self.assertTrue(service.grant(command).replayed)
        self.assertEqual(service.grant(command).receipt, original.receipt)
        self.assertIsNone(self.select())
        # Existing owner INSERT cannot reactivate its retained deterministic PK.
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.register("workspace-a")
        self.assertEqual(self.inspect(), current)
        # Pure selection law, not a manufactured DB reactivation or live claim:
        # even this same-ID active value cannot erase the durable tombstone.
        self.assertIsNone(self.public("select_managed_runtime_assignment")(
            installation_id="installation-a", workspace_id="workspace-a", runtime_id="docker",
            authority=self.authorities["workspace-a"], assignment=current,
            capability_policy=self.capability_policy()))
        self.revoke_authority()
        self.assertEqual(self.inspect(), current)
        self.assertEqual(len(self.history()), 2)

    def test_grant_before_authority_revoke_is_then_invalidated_in_observable_order(self):
        command = self.grant()
        first, second = self.opposing_commands(
            lambda factory: self.service(factory).grant(command),
            lambda factory: self.revoke_authority(factory), self.authority_lock)
        first.result()
        second.result()
        self.assertEqual((self.inspect().status, self.inspect().revision), ("revoked", 2))
        self.assertIsNone(self.select())
        self.assertEqual(len(self.history()), 2)

    def test_authority_revoke_before_new_grant_denies_without_resurrection(self):
        self.service().grant(self.grant())
        # The leader commits invalidation revision2 before releasing its lock.
        # Matching that revision makes revoked authority, not stale revision,
        # the required reason this otherwise-valid later grant is refused.
        later = self.grant(revision=2, key="later-grant")
        first, second = self.opposing_commands(
            lambda factory: self.revoke_authority(factory),
            lambda factory: self.service(factory).grant(later), self.authority_lock)
        first.result()
        with self.assertRaises(self.public("ManagedRuntimeAssignmentError")):
            second.result()
        self.assertEqual((self.inspect().status, self.inspect().revision), ("revoked", 2))
        self.assertIsNone(self.select())
        self.assertEqual(len(self.history()), 2)

    def test_failed_invalidation_receipt_rolls_back_authority_and_assignment_together(self):
        self.service().grant(self.grant())
        before, history = self.inspect(), self.history()
        self.connection.execute("ALTER TABLE cpk_managed_runtime_assignment_receipts "
                                "ADD CONSTRAINT reject_new_receipt CHECK (false) NOT VALID")
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.revoke_authority()
        with self.unit_of_work() as uow:
            authority = uow.stores.runtime_authorities.get("workspace-a", self.reference)
        self.assertIs(authority.status, RegisteredRuntimeAuthorityStatus.ACTIVE)
        self.assertEqual(self.inspect(), before)
        self.assertEqual(self.history(), history)
        self.assertIsNotNone(self.select())

    def test_competing_revision_has_one_winner_and_ordinary_revoke_survives_capability_removal(self):
        self.service().grant(self.grant())
        first, second = self.opposing_commands(
            lambda factory: self.service(factory).grant(self.grant(revision=1, key="first")),
            lambda factory: self.service(factory).grant(self.grant(revision=1, key="second")),
            self.authority_lock)
        first.result()
        with self.assertRaises(self.public("ManagedRuntimeAssignmentError")):
            second.result()
        self.assertEqual(self.inspect().revision, 2)
        self.service(empty=True).revoke(self.revoke(revision=2))
        self.assertEqual((self.inspect().status, self.inspect().revision), ("revoked", 3))
        self.assertIsNone(self.select())


    def test_administrative_pages_are_bounded_scoped_and_distinguish_current_from_history(self):
        service = self.service()
        for runtime in ("docker-a", "docker-b", "docker-c"):
            service.grant(self.grant(runtime=runtime, key="grant-" + runtime))
        reads = self.reads()
        first = reads.list(self.context, workspace_id="workspace-a", limit=1)
        second = reads.list(self.context, workspace_id="workspace-a", limit=1, cursor=first.next_cursor)
        third = reads.list(self.context, workspace_id="workspace-a", limit=1, cursor=second.next_cursor)
        self.assertEqual(tuple(len(page.items) for page in (first, second, third)), (1, 1, 1))
        self.assertEqual(tuple(page.items[0].runtime_id for page in (first, second, third)),
                         ("docker-a", "docker-b", "docker-c"))
        self.assertIsNone(third.next_cursor)
        error = self.public("ManagedRuntimeAssignmentError")
        with self.assertRaises(error):
            reads.list(self.context, workspace_id="workspace-b", cursor=first.next_cursor)
        with self.assertRaises(error):
            reads.list(self.context, workspace_id="workspace-a", limit=True)
        ordinary = operations.WorkspaceAdministrationContext(self.member, "installation-a")
        with self.assertRaises(operations.WorkspacePermissionDenied):
            reads.list(ordinary, workspace_id="workspace-a")
        service.grant(self.grant())
        service.revoke(self.revoke())
        history = reads.history(self.context, workspace_id="workspace-a", runtime_id="docker",
                                authority_ref=self.reference, limit=1)
        self.assertEqual(len(history.items), 1)
        self.assertEqual(history.items[0].resulting_assignment.status, "active")
        following = reads.history(self.context, workspace_id="workspace-a", runtime_id="docker",
                                  authority_ref=self.reference, limit=1, cursor=history.next_cursor)
        self.assertEqual(len(following.items), 1)
        self.assertEqual((following.items[0].resulting_assignment.status,
                          following.items[0].resulting_assignment.revision), ("revoked", 2))
        self.assertIsNone(following.next_cursor)
        self.assertEqual(self.inspect().status, "revoked")
        with self.assertRaises(error):
            reads.history(self.context, workspace_id="workspace-a", runtime_id="docker-a",
                          authority_ref=self.reference, cursor=history.next_cursor)
        with self.assertRaises(operations.WorkspacePermissionDenied):
            reads.history(ordinary, workspace_id="workspace-a", runtime_id="docker", authority_ref=self.reference)
        with self.assertRaises(operations.WorkspacePermissionDenied):
            reads.inspect(ordinary, workspace_id="workspace-a", runtime_id="docker", authority_ref=self.reference)

    def test_joined_selection_charges_every_binding_and_stops_before_exhausted_read(self):
        from control_plane_kit_operations.postgres.configuration_evidence import _joined_read, _Capacity
        from control_plane_kit_operations.postgres.managed_runtime_assignment_store import ManagedRuntimeAssignmentStore
        from tests.test_postgres_configuration_evidence import _ObservedConnection

        service = self.service()
        for runtime in ("docker", "second"):
            service.grant(self.grant(runtime=runtime, key=f"grant-{runtime}"))
        observed = dict(bytes=0, rows=0, statements=0, largest_cell=0)
        with self.unit_of_work() as uow:
            connection = _ObservedConnection(uow.stores.connection, observed)
            store = ManagedRuntimeAssignmentStore(connection)
            inputs = dict(workspace_id="workspace-a", authority=self.authorities["workspace-a"],
                capability_policy=self.capability_policy())
            with _joined_read(connection) as read:
                first = store.select(runtime_id="docker", **inputs)
                after_first = read.used
                second = store.select(runtime_id="second", **inputs)
                self.assertEqual((first.runtime_id, second.runtime_id), ("docker", "second"))
                self.assertEqual(first.capability_id, second.capability_id)
                self.assertNotEqual(first.assignment_id, second.assignment_id)
                self.assertEqual(read.used.statements, observed["statements"])
                self.assertGreaterEqual(read.used.accounted_bytes, observed["bytes"])
                self.assertLessEqual(read.used.statements, 2 * after_first.statements)

            with _joined_read(connection) as read:
                store.select(runtime_id="docker", **inputs)
                read.used = replace(read.used, value_octets=read.used.value_octets + read.used.remaining_bytes)
                before = observed.copy()
                with self.assertRaises(_Capacity):
                    store.select(runtime_id="second", **inputs)
                self.assertEqual(observed, before)

    def test_guarded_selection_reads_current_revision_in_callers_existing_transaction(self):
        service = self.service()
        service.grant(self.grant())
        earlier = self.select()
        service.revoke(self.revoke())
        service.grant(self.grant(revision=2, key="explicit-regrant"))
        fresh = self.select()
        self.assertEqual((earlier.revision, fresh.revision), (1, 3))
        with self.unit_of_work() as uow:
            store = uow.stores.managed_runtime_assignments
            inputs = dict(workspace_id="workspace-a", runtime_id="docker",
                          authority=self.authorities["workspace-a"], capability_policy=self.capability_policy())
            self.assertIsNone(store.select(**inputs, expected=earlier))
            self.assertEqual(store.select(**inputs, expected=fresh), fresh)


if __name__ == "__main__":
    unittest.main()
