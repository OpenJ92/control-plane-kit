"""Exact, explicit receipt-capacity transition for a populated database."""
from dataclasses import replace
import unittest

import psycopg
from psycopg.types.json import Jsonb
from control_plane_kit_core.identity import AuthenticatedPrincipal
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations import postgres
from tests.historical_schema_fixture import catalog_sha256, namespace_state, restore_scope_capacity_predecessor
from tests.test_postgres_prepared_runtime_invocations import _PreparedRuntimeInvocationFixture

PREDECESSOR = "47db4dbe188b09d0a60a0bdee0fc678a49d463335e631fd359ca35d7c6091415"
TABLE = "cpk_execution_command_receipts"


class PostgresReceiptScopeCapacityUpgradeTests(_PreparedRuntimeInvocationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.binding(generation=self.runtime_fence.generation)
        restore_scope_capacity_predecessor(self.connection)
        self.assertEqual(catalog_sha256(self.connection), PREDECESSOR)
        self.principal = AuthenticatedPrincipal(self.admin)
        database = self.connection.execute("SELECT current_database()").fetchone()[0]
        policy_type = getattr(postgres, "ReceiptScopeCapacityUpgradePolicy", None)
        self.assertIsNotNone(policy_type, "a separately authorized receipt-capacity transition is missing")
        self.policy = policy_type("installation-a", database, self.schema, (self.admin,))
        self.plan = self.policy.plan(self.principal)

    def apply(self, *, plan=None, principal=None):
        return postgres.upgrade_receipt_scope_capacity(self.connection, plan or self.plan,
            principal=principal or self.principal, administration_policy=self.policy)

    def inspect(self):
        return postgres.inspect_receipt_scope_capacity_upgrade(self.connection, self.plan,
            principal=self.principal, administration_policy=self.policy)

    def test_exact_upgrade_preserves_receipt_identity_and_is_idempotent(self):
        before_objects, before, _ = namespace_state(self.connection)
        self.assertTrue(before[TABLE])
        self.assertTrue(all(row["intent_fingerprint"] for row, in before[TABLE]))
        self.assertEqual(self.inspect().state, "source")
        with self.assertRaises(postgres.SchemaInstallationError):
            postgres.install_schema(self.connection)
        result = self.apply()
        self.assertEqual(result.plan_fingerprint, self.plan.fingerprint)
        self.assertFalse(result.replayed)
        self.assertFalse(result.provisional)
        self.assertEqual(self.inspect().state, "target")
        self.assertTrue(self.apply().replayed)
        objects, after, sha = namespace_state(self.connection)
        self.assertEqual((objects, after), (before_objects, before))
        self.assertEqual(sha, self.plan.target_contract_sha256)
        # This historic upgrade still ends at its frozen 39-scope catalog.
        with self.assertRaises(postgres.SchemaInstallationError):
            postgres.install_schema(self.connection)

    def test_39_distinct_scope_values_fit_and_40_are_rejected(self):
        scopes = sorted({s.value for s in PolicyScope} | {"recovery:renew-claim"})
        self.assertEqual(len(scopes), 39)
        def set_scopes(values):
            return self.connection.execute(f"UPDATE {TABLE} SET authority_scopes=%s", (Jsonb(values),))
        with self.assertRaises(psycopg.errors.CheckViolation):
            set_scopes(scopes)
        self.apply()
        with self.connection.transaction(force_rollback=True):
            self.assertGreaterEqual(set_scopes(scopes).rowcount, 1)
            with self.assertRaises(psycopg.errors.CheckViolation), self.connection.transaction():
                set_scopes(scopes + ["test:fortieth"])
        self.assertEqual(self.inspect().state, "target")

    def test_foreign_target_foreign_principal_and_drift_are_refused(self):
        error = postgres.ReceiptScopeCapacityUpgradeError
        before = namespace_state(self.connection)
        with self.assertRaises(error):
            self.apply(plan=replace(self.plan, schema_name="elsewhere"))
        with self.assertRaises(error):
            self.apply(principal=AuthenticatedPrincipal(self.worker))
        self.assertEqual(namespace_state(self.connection), before)
        self.connection.execute("CREATE TABLE unrelated(value text)")
        drift = namespace_state(self.connection)
        with self.assertRaises(error):
            self.apply()
        self.assertEqual(namespace_state(self.connection), drift)

    def test_session_local_table_cannot_shadow_authorized_schema(self):
        before = namespace_state(self.connection)
        table = "cpk_workspace_permission_installation"
        self.connection.execute(f"CREATE TEMPORARY TABLE {table} AS TABLE {table}")
        try:
            for operation in (self.inspect, self.apply):
                with self.subTest(operation=operation.__name__):
                    with self.assertRaises(postgres.ReceiptScopeCapacityUpgradeError) as caught:
                        operation()
                    self.assertEqual(caught.exception.category, "target-mismatch")
        finally:
            self.connection.execute(f"DROP TABLE pg_temp.{table}")
        self.assertEqual(namespace_state(self.connection), before)

    def test_receipt_without_invocations_or_diagnostic_must_have_valid_authority(self):
        self.connection.execute(
            f"INSERT INTO {TABLE} SELECT (jsonb_populate_record(r,%s)).* FROM {TABLE} r LIMIT 1",
            (Jsonb({"idempotency_key": "standalone", "authority_scopes": ["unknown:scope"], "diagnostic": None}),),
        )
        before = namespace_state(self.connection)
        with self.assertRaises(postgres.ReceiptScopeCapacityUpgradeError):
            self.apply()
        self.assertEqual(namespace_state(self.connection), before)

    def test_outer_rollback_restores_old_limit_and_history(self):
        before = namespace_state(self.connection)
        with self.connection.transaction(force_rollback=True):
            self.assertTrue(self.apply().provisional)
            self.assertEqual(catalog_sha256(self.connection), self.plan.target_contract_sha256)
        self.assertEqual(namespace_state(self.connection), before)
