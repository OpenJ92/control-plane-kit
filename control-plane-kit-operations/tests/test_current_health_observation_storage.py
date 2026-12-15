"""The standalone observation owns one durable identity across retries and restarts."""
import unittest

from tests.test_current_schema_installation import current_schema_contract as schema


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
