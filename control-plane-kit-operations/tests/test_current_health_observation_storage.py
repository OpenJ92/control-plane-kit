"""The standalone observation owns one durable identity across retries and restarts."""
import unittest

from control_plane_kit_operations.postgres import current_schema_contract as schema


TABLE = 'cpk_current_health_observations'


class CurrentHealthObservationCatalogTests(unittest.TestCase):
    def test_actor_and_workspace_request_is_unique_and_predecessor_is_unchanged(self):
        old = schema.RECEIPT_SCOPE_CAPACITY_TARGET_CONTRACT
        current = schema.CURRENT_POSTGRES_SCHEMA_CONTRACT
        self.assertEqual(schema.RECEIPT_SCOPE_CAPACITY_TARGET_SHA256,
                         '1167ec9aa458f205b3eec2397bab1a1fccfceb1173a5836c4dc61c8677bc9031')
        self.assertEqual({r.name for r in current.relations} - {r.name for r in old.relations}, {TABLE})
        self.assertEqual(tuple(r for r in current.relations if r.name != TABLE), old.relations)
        self.assertIn(('workspace_id', 'actor_issuer', 'actor_kind', 'actor_subject', 'idempotency_key'),
                      [c.local_columns for c in current.constraints if c.relation == TABLE and c.kind == 'u'])
        self.assertIn(('observation_id',),
                      [c.local_columns for c in current.constraints if c.relation == TABLE and c.kind == 'p'])


from control_plane_kit_core.identity import AuthenticatedPrincipal
from control_plane_kit_operations import postgres
from tests.historical_schema_fixture import catalog_sha256, namespace_state
from tests.test_postgres_prepared_runtime_invocations import _PreparedRuntimeInvocationFixture


class PostgresCurrentHealthObservationUpgradeTests(_PreparedRuntimeInvocationFixture, unittest.TestCase):
    def test_precise_upgrade_of_populated_predecessor_preserves_every_existing_row(self):
        self.binding(generation=self.runtime_fence.generation)
        # Remove only the new empty relation to reconstruct the exact prior catalog.
        self.connection.execute('DROP TABLE IF EXISTS cpk_current_health_observations')
        self.assertEqual(catalog_sha256(self.connection), schema.RECEIPT_SCOPE_CAPACITY_TARGET_SHA256)
        _, rows_before, _ = namespace_state(self.connection)
        self.assertTrue(rows_before['cpk_execution_command_receipts'])
        policy_type = getattr(postgres, 'CurrentHealthObservationUpgradePolicy', None)
        self.assertIsNotNone(policy_type, 'missing explicit standalone observation transition')
        database = self.connection.execute('SELECT current_database()').fetchone()[0]
        policy = policy_type('installation-a', database, self.schema, (self.admin,))
        actor = AuthenticatedPrincipal(self.admin)
        plan = policy.plan(actor)
        upgrade = postgres.upgrade_current_health_observations
        with self.assertRaises(postgres.SchemaInstallationError):
            postgres.install_schema(self.connection)
        with self.assertRaises(postgres.CurrentHealthObservationUpgradeError):
            upgrade(self.connection, plan, principal=AuthenticatedPrincipal(self.worker), administration_policy=policy)
        with self.connection.transaction(force_rollback=True):
            self.assertTrue(upgrade(self.connection, plan, principal=actor, administration_policy=policy).provisional)
        self.assertEqual(catalog_sha256(self.connection), plan.source_contract_sha256)
        result = upgrade(self.connection, plan, principal=actor, administration_policy=policy)
        self.assertFalse(result.replayed)
        self.assertTrue(upgrade(self.connection, plan, principal=actor, administration_policy=policy).replayed)
        _, rows_after, fingerprint = namespace_state(self.connection)
        self.assertEqual(rows_after.pop(TABLE), [])
        self.assertEqual(rows_after, rows_before)
        self.assertEqual(fingerprint, plan.target_contract_sha256)
        postgres.install_schema(self.connection)
