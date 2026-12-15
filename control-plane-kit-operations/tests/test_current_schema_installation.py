from __future__ import annotations

import ast
from contextlib import contextmanager
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import unittest
import uuid

import psycopg

from control_plane_kit_core.policies import PolicyScope

import control_plane_kit_operations.postgres as postgres


_EXPECTED_RELATIONS = (
    "cpk_activity_events",
    "cpk_activity_plans",
    "cpk_activity_runs",
    "cpk_approval_decisions",
    "cpk_approval_requests",
    "cpk_cloudflare_ingress_resources",
    "cpk_configuration_acceptances",
    "cpk_configuration_accepted_slots",
    "cpk_configuration_claim_closures",
    "cpk_configuration_claim_transfers",
    "cpk_configuration_claims",
    "cpk_configuration_cleanup_member_outcomes",
    "cpk_configuration_cleanup_members",
    "cpk_configuration_cleanup_reservations",
    "cpk_configuration_invocation_closures",
    "cpk_configuration_invocation_completions",
    "cpk_current_health_observations",
    "cpk_delegation_key_generation_attempts",
    "cpk_delegation_signing_keys",
    "cpk_desired_topology_draft_revisions",
    "cpk_desired_topology_drafts",
    "cpk_effect_attempt_intents",
    "cpk_effect_attempt_outcome_observations",
    "cpk_effect_attempt_outcomes",
    "cpk_effect_attempts",
    "cpk_effect_configuration_refs",
    "cpk_execution_command_invocations",
    "cpk_execution_command_receipts",
    "cpk_execution_receiver_scopes",
    "cpk_execution_requests",
    "cpk_failed_run_compensation_attempt_bindings",
    "cpk_failed_run_compensation_steps",
    "cpk_failed_run_compensations",
    "cpk_gateway_key_rotation_deployments",
    "cpk_gateway_key_rotation_revocations",
    "cpk_gateway_key_rotation_transitions",
    "cpk_gateway_key_rotations",
    "cpk_gateway_probe_attempts",
    "cpk_generated_ingress_secret_references",
    "cpk_graph_receiver_bindings",
    "cpk_graph_receiver_introductions",
    "cpk_graph_versions",
    "cpk_health_effect_preparations",
    "cpk_image_pull_authorities",
    "cpk_ingress_authorities",
    "cpk_ingress_invocation_contexts",
    "cpk_ingress_invocation_results",
    "cpk_managed_runtime_assignment_receipts",
    "cpk_managed_runtime_assignments",
    "cpk_node_control_attempts",
    "cpk_observations",
    "cpk_operation_actions",
    "cpk_operation_sessions",
    "cpk_provider_policy_commands",
    "cpk_provider_policy_outcome_observations",
    "cpk_realized_graph_projections",
    "cpk_registered_products",
    "cpk_runtime_authorities",
    "cpk_runtime_authority_deliveries",
    "cpk_runtime_effect_origins",
    "cpk_saved_preparation_sources",
    "cpk_secret_material_provision_attempts",
    "cpk_secret_providers",
    "cpk_secret_references",
    "cpk_secret_use_authorizations",
    "cpk_workspace_administration_receipts",
    "cpk_workspace_initializations",
    "cpk_workspace_permission_installation",
    "cpk_workspace_permission_receipts",
    "cpk_workspace_permissions",
    "cpk_workspaces",
)

_FORBIDDEN_MODULES = (
    "graph_lineage_backfill.py",
    "migration_inspection.py",
    "migration_runner.py",
    "migrations.py",
    "product_descriptor_backfill.py",
)

_FORBIDDEN_EXPORTS = (
    "POSTGRES_SCHEMA",
    "POSTGRES_SCHEMA_MIGRATIONS",
    "POSTGRES_SCHEMA_MIGRATION_LEDGER_COLUMNS",
    "POSTGRES_SCHEMA_MIGRATION_LEDGER_TABLE",
    "POSTGRES_SCHEMA_V1_SHA256",
    "POSTGRES_SCHEMA_V1_TABLE_COLUMNS",
    "AppliedSchemaMigration",
    "DeterministicBackfillStep",
    "MigrationPostgresConnection",
    "ObservedSchemaKind",
    "ObservedSchemaState",
    "SchemaBackfillKind",
    "SchemaMigration",
    "SchemaMigrationAction",
    "SchemaMigrationActionKind",
    "SchemaMigrationError",
    "SchemaMigrationPlan",
    "SchemaMigrationRegistry",
    "SqlMigrationStep",
    "inspect_postgres_schema",
    "install_postgres_schema",
    "plan_postgres_schema_install",
    "verify_postgres_schema",
)

_FORBIDDEN_SCHEMA_NAMES = frozenset(
    {
        "AppliedSchemaMigration",
        "DeterministicBackfillStep",
        "MigrationIdentity",
        "ObservedSchemaKind",
        "ObservedSchemaState",
        "SchemaBackfillKind",
        "SchemaLockPlan",
        "SchemaMigration",
        "SchemaMigrationAction",
        "SchemaMigrationActionKind",
        "SchemaMigrationPlan",
        "SchemaMigrationRegistry",
        "SqlMigrationStep",
        "backfill_graph_lineage_v1",
        "backfill_product_descriptor_content_v1",
        "inspect_postgres_schema",
        "install_postgres_schema",
        "plan_postgres_schema_install",
        "verify_graph_lineage_v1",
        "verify_postgres_schema",
    }
)
_CURRENT_CONTRACT_SHA256 = (
    "c2a91ad283d9795845e35ac5ab08b36c9a24d6f7ff5d379278aebed2d10da36a"
)
_CURRENT_SCHEMA_SQL_SHA256 = (
    "fbfa769d84907fdb75570ece7d6ef58e0d3eb8186a8dea6df546164fa9edff8c"
)
_CONTRACT_DOMAIN = "control-plane-kit.operations.postgres.current-schema"
_CONTRACT_FORMAT_VERSION = 1
_PURPOSE_VALUES = (
    "gateway-probe",
    "workload-node-control",
    "workload-node-control-surface-read",
    "gateway-node-control-transit",
)
_NEW_PURPOSE = "gateway-node-control-transit"
_OLD_PURPOSE_EXPRESSION = (
    "(purpose = ANY (ARRAY['gateway-probe'::text, "
    "'workload-node-control'::text, "
    "'workload-node-control-surface-read'::text]))"
)
_PURPOSE_EXPRESSION = (
    "(purpose = ANY (ARRAY['gateway-probe'::text, "
    "'workload-node-control'::text, "
    "'workload-node-control-surface-read'::text, "
    "'gateway-node-control-transit'::text]))"
)
_PRE_SAMPLE_SIGNING_PURPOSE_EXPRESSION = (
    "(purpose = ANY (ARRAY['gateway-probe'::text, "
    "'workload-node-control'::text, "
    "'workload-node-control-surface-read'::text, "
    "'gateway-node-control-transit'::text, "
    "'workload-node-health-read'::text, "
    "'gateway-node-health-read-transit'::text]))"
)
_SIGNING_PURPOSE_EXPRESSION = _PRE_SAMPLE_SIGNING_PURPOSE_EXPRESSION[:-3] + (
    ", 'workload-http-verification-sample'::text, "
    "'gateway-http-verification-sample-transit'::text]))"
)
_INTENT_VALUES = (
    "application.control-token",
    "cloudflare.api-token",
    "cloudflare.tunnel-token",
    "docker.local-socket-access-marker",
    "docker.remote-tls.ca-certificate",
    "docker.remote-tls.client-certificate",
    "docker.remote-tls.client-key",
    "gateway.probe-signing-key",
    "oci.pull-credential",
    "postgres.password",
    "gateway.node-control-transit-signing-key",
    "workload.node-control-signing-key",
)
_NEW_INTENTS = (
    "gateway.node-control-transit-signing-key",
    "workload.node-control-signing-key",
)
_OLD_INTENT_EXPRESSION = (
    "(use_intent = ANY (ARRAY['application.control-token'::text, "
    "'cloudflare.api-token'::text, 'cloudflare.tunnel-token'::text, "
    "'docker.local-socket-access-marker'::text, "
    "'docker.remote-tls.ca-certificate'::text, "
    "'docker.remote-tls.client-certificate'::text, "
    "'docker.remote-tls.client-key'::text, "
    "'gateway.probe-signing-key'::text, 'oci.pull-credential'::text, "
    "'postgres.password'::text]))"
)
_PRE_SECRETS_INTENT_EXPRESSION = (
    "(use_intent = ANY (ARRAY['application.control-token'::text, "
    "'cloudflare.api-token'::text, 'cloudflare.tunnel-token'::text, "
    "'docker.local-socket-access-marker'::text, "
    "'docker.remote-tls.ca-certificate'::text, "
    "'docker.remote-tls.client-certificate'::text, "
    "'docker.remote-tls.client-key'::text, "
    "'gateway.probe-signing-key'::text, 'oci.pull-credential'::text, "
    "'postgres.password'::text, "
    "'gateway.node-control-transit-signing-key'::text, "
    "'workload.node-control-signing-key'::text]))"
)
_PRE_HEALTH_INTENT_EXPRESSION = (
    "(use_intent = ANY (ARRAY['application.control-token'::text, "
    "'cloudflare.api-token'::text, 'cloudflare.tunnel-token'::text, "
    "'docker.local-socket-access-marker'::text, "
    "'docker.remote-tls.ca-certificate'::text, "
    "'docker.remote-tls.client-certificate'::text, "
    "'docker.remote-tls.client-key'::text, "
    "'gateway.probe-signing-key'::text, 'oci.pull-credential'::text, "
    "'postgres.password'::text, "
    "'gateway.node-control-transit-signing-key'::text, "
    "'workload.node-control-signing-key'::text, "
    "'secrets.custody-root-key'::text, "
    "'secrets.provider-credentials-document'::text]))"
)
_PRE_SAMPLE_INTENT_EXPRESSION = _PRE_HEALTH_INTENT_EXPRESSION[:-3] + (
    ", 'workload.node-health-read-signing-key'::text, "
    "'gateway.node-health-read-transit-signing-key'::text]))"
)
_INTENT_EXPRESSION = _PRE_SAMPLE_INTENT_EXPRESSION[:-3] + (
    ", 'workload.http-verification-sample-signing-key'::text, "
    "'gateway.http-verification-sample-transit-signing-key'::text]))"
)
_TARGET_CONSTRAINTS = {
    "cpk_delegation_signing_keys_purpose_check": (
        "cpk_delegation_signing_keys",
        "purpose",
        _SIGNING_PURPOSE_EXPRESSION,
        _OLD_PURPOSE_EXPRESSION,
    ),
    "cpk_gateway_key_rotations_purpose_check": (
        "cpk_gateway_key_rotations",
        "purpose",
        _PURPOSE_EXPRESSION,
        _OLD_PURPOSE_EXPRESSION,
    ),
    "cpk_secret_use_authorizations_intent_check": (
        "cpk_secret_use_authorizations",
        "use_intent",
        _INTENT_EXPRESSION,
        _OLD_INTENT_EXPRESSION,
    ),
}
_APPROVAL_SCOPE_VALUES = (
    "hub:instance:create",
    "hub:instance:read",
    "instance:workspace:read",
    "instance:workspace:edit",
    "plan:request",
    "plan:approve",
    "plan:approve-destructive",
    "plan:execute",
    "execution:operate",
    "runtime-authority:register",
    "runtime-authority:read",
    "runtime-authority:revoke",
    "runtime-authority:use",
    "runtime-authority-delivery:register",
    "runtime-authority-delivery:read",
    "runtime-authority-delivery:revoke",
    "ingress-authority:register",
    "ingress-authority:read",
    "ingress-authority:revoke",
    "ingress-authority:use",
    "secret-provider:register",
    "secret-provider:read",
    "secret-provider:use",
    "secret-provider:revoke",
    "delegation-key:generate",
    "delegation-key:register",
    "delegation-key:read",
    "delegation-key:activate",
    "delegation-key:retire",
    "delegation-key:revoke",
    "delegation-key:use",
    "delegation-key:rotate",
    "delegation-key:rotate-approve",
    "gateway-probe:use",
)


def _approval_scope_expression(column: str) -> str:
    values = ", ".join(f"'{value}'::text" for value in _APPROVAL_SCOPE_VALUES)
    return f"({column} = ANY (ARRAY[{values}]))"


_APPROVAL_CONSTRAINTS = {
    "cpk_approval_decisions_scope_check": _approval_scope_expression("scope"),
    "cpk_approval_requests_scope_check": _approval_scope_expression(
        "required_scope"
    ),
}
_NODE_CONTROL_SCOPES = (
    "node-control:read",
    "node-control:apply",
    "node-control:execute",
)


class _RecordingConnection:
    def __init__(self, delegate) -> None:
        self.delegate = delegate
        self.calls: list[str] = []

    @property
    def autocommit(self):
        return self.delegate.autocommit

    def transaction(self):
        return self.delegate.transaction()

    def execute(self, query, params=()):
        text = query if isinstance(query, str) else str(query)
        self.calls.append(text)
        if params == ():
            return self.delegate.execute(query)
        return self.delegate.execute(query, params)


class _FailingConnection(_RecordingConnection):
    def __init__(self, delegate, *, fail_on: int) -> None:
        super().__init__(delegate)
        self.fail_on = fail_on

    def execute(self, query, params=()):
        if len(self.calls) + 1 == self.fail_on:
            self.calls.append(str(query))
            raise RuntimeError(
                "postgresql://operator:secret@internal.example:5432/private"
            )
        return super().execute(query, params)


class _AlwaysFailingConnection:
    autocommit = True

    @contextmanager
    def transaction(self):
        yield

    def execute(self, query, params=()):
        raise RuntimeError(
            "postgresql://operator:secret@internal.example:5432/private"
        )


def _captured_install_error(connection, **options) -> BaseException:
    try:
        postgres.install_schema(connection, **options)
    except BaseException as error:
        return error
    raise AssertionError("schema installation unexpectedly succeeded")


class CurrentSchemaStaticLawTests(unittest.TestCase):
    def test_fresh_only_option_requires_exact_bool_before_connection_access(self):
        class UnusedConnection:
            @property
            def autocommit(self):
                raise AssertionError("invalid option accessed the connection")

        for value in (None, 0, 1, "true", [], {}):
            with self.subTest(value=value):
                error = _captured_install_error(UnusedConnection(), require_empty=value)
                self.assertIs(type(error), postgres.SchemaInstallationError)
                self.assertEqual(str(error), "operations schema installation option is invalid")
                self.assertIsNone(error.__context__)
                self.assertIsNone(error.__cause__)

    def test_http_sample_contract_fingerprint_pins_exact_constraint_changes(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract, schema

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        targets = {
            "cpk_delegation_signing_keys_purpose_check": _SIGNING_PURPOSE_EXPRESSION,
            "cpk_secret_use_authorizations_intent_check": _INTENT_EXPRESSION,
        }
        constraints = tuple(
            dataclasses.replace(value, check_expression=targets[value.name])
            if value.name in targets else value
            for value in contract.constraints
        )
        expected_contract = dataclasses.replace(contract, constraints=constraints)
        payload = json.dumps(
            {"domain": _CONTRACT_DOMAIN, "format_version": _CONTRACT_FORMAT_VERSION,
             "contract": dataclasses.asdict(expected_contract)},
            ensure_ascii=True, sort_keys=True, separators=(",", ":"),
        ).encode("ascii")
        expected_sql = schema._CURRENT_SCHEMA_SQL
        for value in contract.constraints:
            if value.name in targets:
                original = f"CONSTRAINT {value.name} CHECK ({value.check_expression})"
                self.assertEqual(expected_sql.count(original), 1)
                expected_sql = expected_sql.replace(
                    original, f"CONSTRAINT {value.name} CHECK ({targets[value.name]})",
                )
        self.assertEqual(
            (_CURRENT_CONTRACT_SHA256, _CURRENT_SCHEMA_SQL_SHA256),
            (hashlib.sha256(payload).hexdigest(), hashlib.sha256(expected_sql.encode("utf-8")).hexdigest()),
        )

    def test_public_postgres_connection_is_execute_only(self) -> None:
        connection_members = set(postgres.PostgresConnection.__dict__)

        self.assertIn("execute", connection_members)
        self.assertNotIn("autocommit", connection_members)
        self.assertNotIn("transaction", connection_members)

    def test_public_and_source_residue_is_exactly_removed(self) -> None:
        self.assertTrue(hasattr(postgres, "SchemaInstallationError"))
        for name in _FORBIDDEN_EXPORTS:
            with self.subTest(export=name):
                self.assertFalse(hasattr(postgres, name))

        package = Path(postgres.__file__).resolve().parent
        for name in _FORBIDDEN_MODULES:
            with self.subTest(module=name):
                self.assertFalse((package / name).exists())

        observed_names: set[str] = set()
        for source in package.glob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    observed_names.add(node.name)
        self.assertEqual(observed_names & _FORBIDDEN_SCHEMA_NAMES, set())

        scoped_text = "\n".join(
            source.read_text(encoding="utf-8") for source in package.glob("*.py")
        )
        for value in (
            "cpk_schema_migrations",
            "operations-baseline",
            "schema-migration-program",
        ):
            with self.subTest(value=value):
                self.assertNotIn(value, scoped_text)

    def test_current_contract_has_only_exact_functional_truth(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        self.assertEqual(len(contract.relations), 71)
        self.assertEqual(len(contract.columns), 869)
        self.assertEqual(len(contract.constraints), 788)
        self.assertEqual(len(contract.indexes), 223)
        self.assertFalse(hasattr(contract, "history"))
        self.assertEqual(
            tuple(relation.name for relation in contract.relations),
            _EXPECTED_RELATIONS,
        )
        self.assertNotIn("cpk_schema_migrations", repr(contract))
        self.assertFalse(hasattr(current_schema_contract, "SchemaLockPlan"))
        self.assertFalse(hasattr(current_schema_contract, "PENDING_SCHEMA_LOCK_PLAN"))
        self.assertEqual(
            current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT_SHA256,
            _CURRENT_CONTRACT_SHA256,
        )

        source = Path(current_schema_contract.__file__).read_text(encoding="utf-8")
        imports = {
            node.module
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.ImportFrom)
        }
        self.assertLessEqual(imports, {"__future__", "dataclasses"})

    def test_current_contract_owns_bounded_execution_command_receipts(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        receipt_columns = tuple(
            value
            for value in contract.columns
            if value.relation == "cpk_execution_command_receipts"
        )
        self.assertEqual(
            tuple(value.name for value in receipt_columns),
            (
                "run_id",
                "idempotency_key",
                "intent_fingerprint",
                "worker_id",
                "authority_scopes",
                "claim_generation",
                "max_effects",
                "admitted_at",
                "initial_run",
                "receipt_status",
                "completed_at",
                "result",
                "managed_intent",
                "diagnostic",
            ),
        )
        columns = {value.name: value for value in receipt_columns}
        self.assertEqual(columns["max_effects"].formatted_type, "text")
        self.assertEqual(columns["max_effects"].collation_name, "default")
        constraints = {
            value.name: value
            for value in contract.constraints
            if value.relation == "cpk_execution_command_receipts"
        }
        self.assertEqual(
            frozenset(constraints),
            frozenset(
                {
                    "cpk_execution_command_receipts_authority_scopes_check",
                    "cpk_execution_command_receipts_claim_generation_check",
                    "cpk_execution_command_receipts_diagnostic_check",
                    "cpk_execution_command_receipts_idempotency_key_check",
                    "cpk_execution_command_receipts_initial_run_check",
                    "cpk_execution_command_receipts_intent_fingerprint_check",
                    "cpk_execution_command_receipts_managed_intent_check",
                    "cpk_execution_command_receipts_max_effects_check",
                    "cpk_execution_command_receipts_pkey",
                    "cpk_execution_command_receipts_result_check",
                    "cpk_execution_command_receipts_run_id_fkey",
                    "cpk_execution_command_receipts_shape_check",
                    "cpk_execution_command_receipts_status_check",
                    "cpk_execution_command_receipts_worker_id_check",
                }
            ),
        )
        self.assertEqual(
            constraints["cpk_execution_command_receipts_pkey"].local_columns,
            ("run_id", "idempotency_key"),
        )
        self.assertEqual(
            constraints["cpk_execution_command_receipts_run_id_fkey"].referenced_relation,
            "cpk_activity_runs",
        )
        self.assertIn(
            "receipt_status = 'incomplete'",
            constraints["cpk_execution_command_receipts_shape_check"].check_expression,
        )
        self.assertIn(
            "jsonb_array_length(authority_scopes) <= 39)",
            constraints[
                "cpk_execution_command_receipts_authority_scopes_check"
            ].check_expression,
        )
        self.assertLessEqual(len(PolicyScope), 39)
        self.assertNotIn(
            "jsonb_array_length(authority_scopes) <= 16",
            constraints[
                "cpk_execution_command_receipts_authority_scopes_check"
            ].check_expression,
        )
        self.assertEqual(
            constraints[
                "cpk_execution_command_receipts_max_effects_check"
            ].check_expression,
            '((max_effects COLLATE "C") ~ \'^[1-9][0-9]*$\'::text)',
        )

    def test_historical_upgrade_sources_keep_their_original_semantic_fingerprints(self):
        from control_plane_kit_operations.postgres import current_schema_contract
        from tests.historical_schema_fixture import (
            contract_sha256, WORKSPACE_SOURCE_SHA256, PROVIDER_SOURCE_SHA256, HISTORICAL_TARGET_SHA256,
        )
        self.assertEqual(contract_sha256(current_schema_contract.PRE_WORKSPACE_PERMISSION_SCHEMA_CONTRACT),
                         WORKSPACE_SOURCE_SHA256)
        self.assertEqual(contract_sha256(current_schema_contract.PRE_PROVIDER_POLICY_COMMAND_SCHEMA_CONTRACT),
                         PROVIDER_SOURCE_SHA256)
        self.assertEqual(contract_sha256(current_schema_contract.HISTORICAL_POLICY_UPGRADE_TARGET_SCHEMA_CONTRACT),
                         HISTORICAL_TARGET_SHA256)
        self.assertEqual(current_schema_contract.HISTORICAL_POLICY_UPGRADE_TARGET_SCHEMA_CONTRACT_SHA256,
                         HISTORICAL_TARGET_SHA256)

    def test_current_contract_identifies_exact_node_control_vocabulary(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        from control_plane_kit_operations.postgres import schema

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        constraints = {value.name: value for value in contract.constraints}
        for name, (relation, column, expression, _) in _TARGET_CONSTRAINTS.items():
            with self.subTest(constraint=name):
                value = constraints[name]
                self.assertEqual(value.relation, relation)
                self.assertEqual(value.local_columns, (column,))
                self.assertTrue(value.validated)
                self.assertEqual(value.check_expression, expression)
                self.assertEqual(
                    schema._CURRENT_SCHEMA_SQL.count(
                        f"CONSTRAINT {name} CHECK ({expression})"
                    ),
                    1,
                )

        for name, expected_expression in _APPROVAL_CONSTRAINTS.items():
            with self.subTest(approval_constraint=name):
                expression = constraints[name].check_expression
                self.assertEqual(expression, expected_expression)
                self.assertEqual(
                    schema._CURRENT_SCHEMA_SQL.count(
                        f"CONSTRAINT {name} CHECK ({expected_expression})"
                    ),
                    1,
                )

        payload = json.dumps(
            {
                "domain": _CONTRACT_DOMAIN,
                "format_version": _CONTRACT_FORMAT_VERSION,
                "contract": dataclasses.asdict(contract),
            },
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
        self.assertEqual(
            current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT_SHA256,
            hashlib.sha256(payload).hexdigest(),
        )

    def test_current_contract_contains_exact_uncertainty_abandonment_events(
        self,
    ) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        from control_plane_kit_operations.postgres import schema

        constraints = {
            value.name: value.check_expression
            for value in current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT.constraints
        }
        for event_type in (
            "step_uncertainty_abandoned",
            "step_compensation_uncertainty_abandoned",
        ):
            with self.subTest(event_type=event_type):
                self.assertIn(
                    event_type,
                    constraints["cpk_activity_events_kind_check"],
                )
                self.assertIn(
                    event_type,
                    constraints["cpk_activity_events_shape_check"],
                )
                self.assertEqual(schema._CURRENT_SCHEMA_SQL.count(event_type), 2)

    def test_direct_schema_program_is_unconditional_and_nonhistorical(self) -> None:
        from control_plane_kit_operations.postgres import schema

        self.assertTrue(hasattr(schema, "_CURRENT_SCHEMA_SQL"))
        sql = getattr(schema, "_CURRENT_SCHEMA_SQL", "")
        self.assertIsInstance(sql, str)
        normalized = " ".join(sql.lower().split())
        self.assertNotIn("if exists", normalized)
        self.assertNotIn("if not exists", normalized)
        self.assertNotIn("cpk_schema_migrations", normalized)
        for forbidden in (" drop ", " truncate ", " insert ", " update ", " delete "):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, f" {normalized} ")
        statements = tuple(
            statement.strip()
            for statement in sql.split(";")
            if statement.strip()
        )
        self.assertTrue(statements)
        for statement in statements:
            with self.subTest(statement=statement[:80]):
                self.assertRegex(
                    " ".join(statement.lower().split()),
                    r"^(create table|create index|create unique index|alter table) ",
                )
        self.assertEqual(
            sum(statement.lower().startswith("create table ") for statement in statements),
            71,
        )
        self.assertEqual(
            hashlib.sha256(sql.encode("utf-8")).hexdigest(),
            _CURRENT_SCHEMA_SQL_SHA256,
        )


class RestoredCurrentSchemaTests(unittest.TestCase):
    def test_backup_restore_preserves_current_schema_and_rejects_constraint_drift(self):
        database_url = os.environ["CPK_OPERATIONS_TEST_DATABASE_URL"]
        with psycopg.connect(database_url, dbname="cpk_backup_restored") as connection:
            postgres.install_schema(connection)
            self.assertEqual(connection.execute(
                "SELECT name FROM cpk_workspaces WHERE workspace_id = 'backup-test'"
            ).fetchone(), ("Retained workspace",))

            constraint = "cpk_gateway_key_rotations_generation_provider_check"
            (original,) = connection.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'cpk_gateway_key_rotations'::regclass AND conname = %s",
                (constraint,),
            ).fetchone()
            for before, after in (("<= 200", "<= 201"), ("0-9._:-", "0-9._:@-")):
                with self.subTest(change=after):
                    self.assertEqual(original.count(before), 1)
                    with connection.transaction(force_rollback=True):
                        connection.execute(f"ALTER TABLE cpk_gateway_key_rotations DROP CONSTRAINT {constraint}")
                        connection.execute(f"ALTER TABLE cpk_gateway_key_rotations ADD CONSTRAINT {constraint} "
                                           + original.replace(before, after))
                        with self.assertRaisesRegex(postgres.SchemaInstallationError,
                                                    "^operations schema reset is required$"):
                            postgres.install_schema(connection)


class CurrentSchemaInstallationTests(unittest.TestCase):
    def test_ingress_invocation_catalog_matches_declared_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        self._assert_extension_catalog(current_schema_contract.INGRESS_INVOCATION_SCHEMA_CONTRACT)

    def test_runtime_effect_origin_catalog_matches_declared_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        self._assert_extension_catalog(current_schema_contract.RUNTIME_EFFECT_ORIGIN_SCHEMA_CONTRACT)

    def test_execution_invocation_catalog_matches_declared_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        self._assert_extension_catalog(current_schema_contract.EXECUTION_INVOCATION_SCHEMA_CONTRACT)

    def test_workspace_permission_catalog_matches_declared_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        self._assert_extension_catalog(current_schema_contract.WORKSPACE_PERMISSION_SCHEMA_CONTRACT)

    def test_managed_runtime_assignment_catalog_matches_declared_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        self._assert_extension_catalog(current_schema_contract.MANAGED_RUNTIME_ASSIGNMENT_SCHEMA_CONTRACT)

    def _assert_extension_catalog(self, extension) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract, current_schema_verification, schema

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        names = [relation.name for relation in extension.relations]
        self.connection.execute(schema._CURRENT_SCHEMA_SQL)
        query, separator, _ = current_schema_verification._CURRENT_SCHEMA_CONTRACT_QUERY.partition(
            "\nSELECT\n  COALESCE(")
        self.assertTrue(separator, "semantic verifier query boundary changed")
        bounds = (len(contract.relations) + 1, len(contract.columns) + 1,
                  len(contract.constraints) + 1, len(contract.indexes) + 1)
        for collection in ("relations", "columns", "constraints", "indexes"):
            expected = [json.loads(json.dumps(dataclasses.asdict(item)))
                        for item in getattr(extension, collection)]
            rows = self.connection.execute(
                query + "\nSELECT value FROM semantic_" + collection
                + " WHERE relname = ANY(%s) LIMIT %s",
                bounds + (names, len(expected) + 1),
            ).fetchall()
            def identity(value):
                return (value.get("relation", ""), value["name"])
            observed = {identity(row[0]): row[0] for row in rows}
            wanted = {identity(value): value for value in expected}
            self.assertEqual(set(observed), set(wanted), collection)
            self.assertEqual(len(rows), len(expected), collection)
            for key, value in wanted.items():
                for field in value:
                    with self.subTest(collection=collection, identity=key, field=field):
                        self.assertEqual(observed[key][field], value[field])
        self.assertTrue(current_schema_verification.current_schema_contract_is_exact(self.connection))

    def setUp(self) -> None:
        database_url = os.environ.get("CPK_OPERATIONS_TEST_DATABASE_URL")
        if not database_url:
            raise RuntimeError(
                "CPK_OPERATIONS_TEST_DATABASE_URL is required through the "
                "disposable operations Docker test environment"
            )
        self.database_url = database_url
        self.schema = f"schema_cutover_{uuid.uuid4().hex}"
        self.connection = psycopg.connect(database_url, autocommit=True)
        self.connection.execute(f'CREATE SCHEMA "{self.schema}"')
        self.connection.execute(f'SET search_path TO "{self.schema}"')

    def tearDown(self) -> None:
        self.connection.execute("SET search_path TO public")
        self.connection.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        self.connection.close()

    def test_object_free_install_creates_only_exact_current_truth(self) -> None:
        postgres.install_schema(self.connection)

        self.assertEqual(self._relations(), _EXPECTED_RELATIONS)
        self.assertEqual(self._catalog_counts(), (71, 869, 788, 223))
        self.assertEqual(
            self.connection.execute(
                "SELECT to_regclass('cpk_schema_migrations') IS NULL"
            ).fetchone(),
            (True,),
        )

    def test_fresh_only_creates_empty_and_refuses_populated_current_without_changes(self):
        postgres.install_schema(self.connection, require_empty=True)
        self.assertEqual(self._relations(), _EXPECTED_RELATIONS)
        self.connection.execute("INSERT INTO cpk_workspaces (workspace_id, name, lifecycle) "
            "VALUES ('workspace-a', 'Workspace A', 'created')")
        before = self._object_identities()
        recorder = _RecordingConnection(self.connection)
        error = _captured_install_error(recorder, require_empty=True)
        self._assert_install_error(error, "operations schema requires an empty namespace")
        self._assert_calls_are_read_only(recorder.calls)
        self.assertEqual(self._object_identities(), before)
        self.assertEqual(self.connection.execute(
            "SELECT workspace_id, name, lifecycle FROM cpk_workspaces").fetchall(),
            [("workspace-a", "Workspace A", "created")])
        postgres.install_schema(self.connection, require_empty=False)
        postgres.install_schema(self.connection)
        self.assertEqual(self._object_identities(), before)
        self._reset_owned_schema()
        postgres.install_schema(self.connection, require_empty=False)
        self.assertEqual(self._relations(), _EXPECTED_RELATIONS)

    def test_fresh_only_refuses_noncurrent_occupied_namespaces_without_mutation(self):
        for statement, read, expected in (
            ("CREATE TABLE occupied (value text); INSERT INTO occupied VALUES ('retained')",
             "SELECT value FROM occupied", [("retained",)]),
            ("CREATE SEQUENCE occupied START 17", "SELECT last_value FROM occupied", [(17,)]),
            ("CREATE VIEW occupied AS SELECT 'retained'::text AS value",
             "SELECT value FROM occupied", [("retained",)]),
            ("CREATE FUNCTION occupied() RETURNS text LANGUAGE SQL AS $$ SELECT 'retained'::text $$",
             "SELECT occupied()", [("retained",)]),
        ):
            with self.subTest(statement=statement):
                try:
                    self.connection.execute(statement)
                    before = self._object_identities()
                    recorder = _RecordingConnection(self.connection)
                    error = _captured_install_error(recorder, require_empty=True)
                    self._assert_install_error(error, "operations schema requires an empty namespace")
                    self._assert_calls_are_read_only(recorder.calls)
                    self.assertEqual(self._object_identities(), before)
                    self.assertEqual(self.connection.execute(read).fetchall(), expected)
                finally:
                    self._reset_owned_schema()

    def test_fresh_only_contenders_wait_for_owner_commit_then_refuse_occupied(self):
        first = psycopg.connect(self.database_url, autocommit=False)
        second = psycopg.connect(self.database_url, autocommit=True)
        finished = threading.Event()
        errors = []
        thread = None
        try:
            first.execute(f'SET search_path TO "{self.schema}"')
            second.execute(f'SET search_path TO "{self.schema}"')
            second.execute("SET lock_timeout = '10s'")
            second.execute("SET statement_timeout = '15s'")
            # The first return is a savepoint release, not the caller's commit.
            postgres.install_schema(first, require_empty=True)

            def contend():
                try:
                    postgres.install_schema(second, require_empty=True)
                except BaseException as error:
                    errors.append(error)
                finally:
                    finished.set()

            thread = threading.Thread(target=contend)
            thread.start()
            deadline = time.monotonic() + 5
            while True:
                blockers = self.connection.execute("SELECT pg_blocking_pids(%s)",
                    (second.info.backend_pid,)).fetchone()[0]
                if first.info.backend_pid in blockers:
                    break
                if finished.is_set() or time.monotonic() >= deadline:
                    self.fail("fresh contender did not wait for the owner transaction")
                finished.wait(0.01)
            first.commit()
            self.assertTrue(finished.wait(15), "fresh contender did not finish after commit")
            thread.join(timeout=1)
            self.assertEqual(len(errors), 1)
            self._assert_install_error(errors[0], "operations schema requires an empty namespace")
            self.assertEqual(self._relations(), _EXPECTED_RELATIONS)
        finally:
            first.rollback()
            first.close()
            if thread is not None:
                thread.join(timeout=15)
                if thread.is_alive():
                    second.cancel()
                    thread.join(timeout=5)
            second.close()
            if thread is not None:
                thread.join(timeout=1)
                self.assertFalse(thread.is_alive(), "fresh contender survived cleanup")

    def test_fresh_only_schema_program_failure_rolls_back_all_effects(self):
        error = _captured_install_error(_FailingConnection(self.connection, fail_on=5), require_empty=True)
        self._assert_install_error(error, "operations schema installation failed")
        self.assertEqual(self._namespace_objects(), ())

    def test_fresh_only_success_remains_owned_by_outer_transaction(self):
        self.connection.autocommit = False
        try:
            self.connection.execute("SELECT 1")
            postgres.install_schema(self.connection, require_empty=True)
            self.assertEqual(self._relations(), _EXPECTED_RELATIONS)
            self.connection.rollback()
        finally:
            self.connection.rollback()
            self.connection.autocommit = True
        self.assertEqual(self._namespace_objects(), ())

    def test_fresh_only_refusal_preserves_caller_savepoint_and_prior_work(self):
        postgres.install_schema(self.connection)
        before = self._object_identities()
        self.connection.autocommit = False
        try:
            self.connection.execute("INSERT INTO cpk_workspaces (workspace_id, name, lifecycle) "
                "VALUES ('workspace-a', 'Workspace A', 'created')")
            error = _captured_install_error(self.connection, require_empty=True)
            self._assert_install_error(error, "operations schema requires an empty namespace")
            self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
            self.assertEqual(self.connection.execute("SELECT workspace_id FROM cpk_workspaces").fetchall(),
                [("workspace-a",)])
            self.connection.rollback()
        finally:
            self.connection.rollback()
            self.connection.autocommit = True
        self.assertEqual(self.connection.execute("SELECT workspace_id FROM cpk_workspaces").fetchall(), [])
        self.assertEqual(self._object_identities(), before)

    def test_current_sql_revision_history_indexes_match_semantic_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        from control_plane_kit_operations.postgres import current_schema_verification
        from control_plane_kit_operations.postgres import schema

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        names = (
            "cpk_activity_events_current_graph_advancement",
            "cpk_operation_actions_current_graph_advancement",
        )
        self.connection.execute(schema._CURRENT_SCHEMA_SQL)
        # Reuse the verifier's semantic observation, preserving its four bounded
        # catalog candidate sets; expose only the two issue-owned descriptors.
        query, separator, _ = (
            current_schema_verification._CURRENT_SCHEMA_CONTRACT_QUERY.partition(
                "\nSELECT\n  COALESCE("
            )
        )
        self.assertTrue(separator, "semantic verifier query boundary changed")
        rows = self.connection.execute(
            query + "\nSELECT value FROM semantic_indexes "
            "WHERE index_name = ANY(%s) ORDER BY relname, index_name LIMIT 2",
            (
                len(contract.relations) + 1,
                len(contract.columns) + 1,
                len(contract.constraints) + 1,
                len(contract.indexes) + 1,
                list(names),
            ),
        ).fetchall()
        expected = [
            json.loads(json.dumps(dataclasses.asdict(index)))
            for index in contract.indexes
            if index.name in names
        ]
        self.assertEqual(len(expected), 2)
        self.assertEqual(len(rows), 2)
        self.assertEqual([row[0]["name"] for row in rows], list(names))
        self.assertEqual([index["name"] for index in expected], list(names))
        observed_by_name = {row[0]["name"]: row[0] for row in rows}
        expected_by_name = {index["name"]: index for index in expected}
        self.assertEqual(set(observed_by_name), set(names))
        self.assertEqual(set(expected_by_name), set(names))
        for name in names:
            observed_index = observed_by_name[name]
            expected_index = expected_by_name[name]
            self.assertEqual(set(observed_index), set(expected_index))
            for field in sorted(expected_index):
                with self.subTest(index=name, field=field):
                    self.assertEqual(observed_index[field], expected_index[field])
        postgres.install_schema(self.connection)

    def test_generation_attempt_schema_matches_frozen_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        from control_plane_kit_operations.postgres import current_schema_verification, schema

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        # This test owns a fresh namespace. Observe the current SQL before the
        # installer rolls a mismatched schema back; never repair existing truth.
        self.connection.execute(schema._CURRENT_SCHEMA_SQL)
        query, separator, _ = current_schema_verification._CURRENT_SCHEMA_CONTRACT_QUERY.partition(
            "\nSELECT\n  COALESCE(")
        self.assertTrue(separator, "semantic verifier query boundary changed")
        sections = ("relations", "columns", "constraints", "indexes")
        limits = tuple(len(getattr(contract, section)) + 1 for section in sections)
        relation = "cpk_delegation_key_generation_attempts"
        for section, order in zip(sections, ("relname", "attnum", "conname", "index_name")):
            expected = [json.loads(json.dumps(dataclasses.asdict(item)))
                for item in getattr(contract, section)
                if (item.name if section == "relations" else item.relation) == relation]
            rows = self.connection.execute(
                query + f"\nSELECT value FROM semantic_{section} "
                f"WHERE relname=%s ORDER BY {order} LIMIT %s",
                (*limits, relation, len(expected) + 1),
            ).fetchall()
            self.assertEqual(len(rows), len(expected), section)
            for row, declared in zip(rows, expected):
                observed = row[0]
                self.assertEqual(set(observed), set(declared), section)
                for field in sorted(declared):
                    self.assertEqual(observed[field], declared[field],
                        f"{section}/{declared['name']}/{field}: "
                        f"expected={declared[field]!r}; actual={observed[field]!r}")
        self.assertTrue(current_schema_verification.current_schema_contract_is_exact(self.connection))
        postgres.install_schema(self.connection)

    def test_version_authorization_schema_matches_frozen_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        from control_plane_kit_operations.postgres import current_schema_verification, schema

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        self.connection.execute(schema._CURRENT_SCHEMA_SQL)
        query, separator, _ = current_schema_verification._CURRENT_SCHEMA_CONTRACT_QUERY.partition(
            "\nSELECT\n  COALESCE(")
        self.assertTrue(separator)
        limits = tuple(len(getattr(contract, section)) + 1
            for section in ("relations", "columns", "constraints", "indexes"))
        relation = "cpk_secret_use_authorizations"
        expected_names = [item.name for item in contract.constraints if item.relation == relation]
        observed_names = [row[0] for row in self.connection.execute(
            query + "\nSELECT conname FROM semantic_constraints WHERE relname=%s "
            "ORDER BY conname LIMIT %s", (*limits, relation, len(expected_names) + 1)).fetchall()]
        with self.subTest(boundary="ordered authorization constraints"):
            self.assertEqual(observed_names, expected_names)

        names = ("cpk_secret_use_authorizations_kind_check",
            "cpk_secret_use_authorizations_role_shape_check")
        rows = self.connection.execute(query + "\nSELECT value FROM semantic_constraints "
            "WHERE relname=%s AND conname=ANY(%s) ORDER BY conname LIMIT 3",
            (*limits, relation, list(names))).fetchall()
        observed = {row[0]["name"]: row[0] for row in rows}
        expected = {item.name: json.loads(json.dumps(dataclasses.asdict(item)))
            for item in contract.constraints if item.relation == relation and item.name in names}
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(observed), set(names))
        self.assertEqual(set(expected), set(names))
        for name in names:
            self.assertEqual(set(observed[name]), set(expected[name]))
            for field, value in expected[name].items():
                with self.subTest(constraint=name, field=field):
                    self.assertEqual(observed[name][field], value)
        column_names = ("authorization_kind", "selected_version_id",
            "request_fingerprint", "selection_fingerprint")
        rows = self.connection.execute(query + "\nSELECT value FROM semantic_columns "
            "WHERE relname=%s AND value->>'name'=ANY(%s) ORDER BY attnum LIMIT 5",
            (*limits, relation, list(column_names))).fetchall()
        observed_columns = {row[0]["name"]: row[0] for row in rows}
        expected_columns = {item.name: json.loads(json.dumps(dataclasses.asdict(item)))
            for item in contract.columns if item.relation == relation and item.name in column_names}
        self.assertEqual(len(rows), 4)
        self.assertEqual(set(observed_columns), set(column_names))
        self.assertEqual(set(expected_columns), set(column_names))
        for name in column_names:
            self.assertEqual(set(observed_columns[name]), set(expected_columns[name]))
            for field, value in expected_columns[name].items():
                with self.subTest(column=name, field=field):
                    self.assertEqual(observed_columns[name][field], value)
        with self.subTest(boundary="complete schema contract"):
            self.assertTrue(current_schema_verification.current_schema_contract_is_exact(self.connection))
        with self.subTest(boundary="namespace adjuncts"):
            self.assertTrue(current_schema_verification.current_namespace_adjuncts_are_exact(self.connection))
        from control_plane_kit_operations.postgres.current_data_validation import validate_current_rows
        with self.subTest(boundary="current rows"):
            validate_current_rows(self.connection)
        with self.subTest(boundary="ordinary installation verification"):
            postgres.install_schema(self.connection)

    def test_configuration_protection_schema_matches_frozen_contract(self) -> None:
        from control_plane_kit_operations.postgres import current_schema_contract
        from control_plane_kit_operations.postgres import current_schema_verification, schema

        contract = current_schema_contract.CURRENT_POSTGRES_SCHEMA_CONTRACT
        self.connection.execute(schema._CURRENT_SCHEMA_SQL)
        query, separator, _ = current_schema_verification._CURRENT_SCHEMA_CONTRACT_QUERY.partition(
            "\nSELECT\n  COALESCE(")
        self.assertTrue(separator)
        relations = ("cpk_configuration_claims", "cpk_effect_configuration_refs",
            "cpk_configuration_claim_transfers", "cpk_configuration_acceptances", "cpk_configuration_accepted_slots",
            "cpk_configuration_cleanup_reservations", "cpk_configuration_cleanup_members",
            "cpk_configuration_invocation_closures", "cpk_configuration_claim_closures",
            "cpk_configuration_cleanup_member_outcomes")
        limits = tuple(len(getattr(contract, section)) + 1
            for section in ("relations", "columns", "constraints", "indexes"))
        for section in ("columns", "constraints", "indexes"):
            rows = self.connection.execute(query + f"\nSELECT value FROM semantic_{section} "
                "WHERE relname = ANY(%s)", (*limits, list(relations))).fetchall()
            observed = {(row[0]["relation"], row[0]["name"]): row[0] for row in rows}
            expected = {(item.relation, item.name): json.loads(json.dumps(dataclasses.asdict(item)))
                for item in getattr(contract, section) if item.relation in relations}
            self.assertEqual(set(observed), set(expected))
            for key, value in expected.items():
                for field in value:
                    with self.subTest(section=section, identity=key, field=field):
                        self.assertEqual(observed[key][field], value[field])
        self.assertTrue(current_schema_verification.current_schema_contract_is_exact(self.connection))
        self.assertTrue(current_schema_verification.current_namespace_adjuncts_are_exact(self.connection))
        from control_plane_kit_operations.postgres.current_data_validation import validate_current_rows
        validate_current_rows(self.connection)
        postgres.install_schema(self.connection)

    def test_fresh_schema_persists_new_authority_purpose_and_intents(self) -> None:
        postgres.install_schema(self.connection)
        self._assert_target_constraints()
        self._seed_authority_vocabulary_rows()

        self.assertEqual(
            self.connection.execute(
                "SELECT purpose FROM cpk_delegation_signing_keys"
            ).fetchall(),
            [(_NEW_PURPOSE,)],
        )
        self.assertEqual(
            self.connection.execute(
                "SELECT purpose FROM cpk_gateway_key_rotations"
            ).fetchall(),
            [(_NEW_PURPOSE,)],
        )
        self.assertEqual(
            tuple(
                row[0]
                for row in self.connection.execute(
                    "SELECT use_intent FROM cpk_secret_use_authorizations "
                    "ORDER BY use_intent"
                ).fetchall()
            ),
            tuple(sorted(_NEW_INTENTS)),
        )

    def test_fresh_signing_rows_survive_exact_query_only_reentry(self) -> None:
        postgres.install_schema(self.connection)
        self._seed_authority_vocabulary_rows()
        for index, (purpose, intent) in enumerate((
            ("workload-node-health-read", "workload.node-health-read-signing-key"),
            ("gateway-node-health-read-transit", "gateway.node-health-read-transit-signing-key"),
            ("workload-http-verification-sample", "workload.http-verification-sample-signing-key"),
            ("gateway-http-verification-sample-transit", "gateway.http-verification-sample-transit-signing-key"),
        ), start=40):
            self.connection.execute(
                "INSERT INTO cpk_delegation_signing_keys "
                "SELECT %s, workspace_id, %s, issuer, %s, algorithm, public_key_pem, "
                "public_fingerprint_sha256, private_key_reference, admitted_by, admitted_at, "
                "status, activated_by, activated_at, retired_by, retired_at, revoked_by, revoked_at "
                "FROM cpk_delegation_signing_keys WHERE key_id = 'key-a'",
                (f"dkey_{index:064x}", purpose, f"health-key-{index}"),
            )
            self.connection.execute(
                "INSERT INTO cpk_secret_use_authorizations "
                "(authorization_id, workspace_id, reference_registration_id, "
                "provider_registration_id, secret_reference, use_intent, actor_subject, "
                "correlation_id, requested_at, intent_fingerprint, authorization_kind) "
                "VALUES (%s, 'workspace-a', 'reference-registration-a', "
                "'provider-registration-a', 'secret://provider-a/signing/key', %s, "
                "'operator-a', %s, '2026-08-11T00:00:00Z', %s, 'operational')",
                (f"suse_{index:064x}", intent, f"health-use-{index}", f"{index:064x}"),
            )
        before_objects, before_rows = self._object_identities(), self._authority_rows()
        self.assertEqual(self.connection.execute(
            "SELECT purpose FROM cpk_delegation_signing_keys WHERE key_id LIKE 'health-key-%' ORDER BY purpose"
        ).fetchall(), [("gateway-http-verification-sample-transit",),
                      ("gateway-node-health-read-transit",),
                      ("workload-http-verification-sample",), ("workload-node-health-read",)])
        recorder = _RecordingConnection(self.connection)
        postgres.install_schema(recorder)
        self.assertEqual(self._object_identities(), before_objects)
        self.assertEqual(self._authority_rows(), before_rows)
        self._assert_calls_are_read_only(recorder.calls)

    def test_prior_signing_domains_refuse_without_repair_or_row_loss(self) -> None:
        for name, expression in (
            ("cpk_delegation_signing_keys_purpose_check", _PURPOSE_EXPRESSION),
            ("cpk_secret_use_authorizations_intent_check", _PRE_HEALTH_INTENT_EXPRESSION),
            ("cpk_delegation_signing_keys_purpose_check", _PRE_SAMPLE_SIGNING_PURPOSE_EXPRESSION),
            ("cpk_secret_use_authorizations_intent_check", _PRE_SAMPLE_INTENT_EXPRESSION),
        ):
            with self.subTest(constraint=name):
                self._reset_owned_schema()
                postgres.install_schema(self.connection)
                self._seed_authority_vocabulary_rows()
                relation = _TARGET_CONSTRAINTS[name][0]
                self.connection.execute(f"ALTER TABLE {relation} DROP CONSTRAINT {name}")
                self.connection.execute(f"ALTER TABLE {relation} ADD CONSTRAINT {name} CHECK ({expression})")
                before_objects, before_rows = self._object_identities(), self._authority_rows()
                before_constraints = self._constraint_snapshot()
                recorder = _RecordingConnection(self.connection)
                error = _captured_install_error(recorder)
                self._assert_install_error(error, "operations schema reset is required")
                self.assertEqual(self._object_identities(), before_objects)
                self.assertEqual(self._authority_rows(), before_rows)
                self.assertEqual(self._constraint_snapshot(), before_constraints)
                self._assert_calls_are_read_only(recorder.calls)

    def test_health_storage_does_not_broaden_rotation_or_unknown_vocabulary(self) -> None:
        postgres.install_schema(self.connection)
        self._seed_authority_vocabulary_rows()
        for relation, column, value, constraint in (
            ("cpk_delegation_signing_keys", "purpose", "unknown-health-purpose", "cpk_delegation_signing_keys_purpose_check"),
            ("cpk_secret_use_authorizations", "use_intent", "unknown-health-intent", "cpk_secret_use_authorizations_intent_check"),
            ("cpk_gateway_key_rotations", "purpose", "workload-node-health-read", "cpk_gateway_key_rotations_purpose_check"),
            ("cpk_gateway_key_rotations", "purpose", "gateway-node-health-read-transit", "cpk_gateway_key_rotations_purpose_check"),
            ("cpk_gateway_key_rotations", "purpose", "workload-http-verification-sample", "cpk_gateway_key_rotations_purpose_check"),
            ("cpk_gateway_key_rotations", "purpose", "gateway-http-verification-sample-transit", "cpk_gateway_key_rotations_purpose_check"),
        ):
            with self.subTest(relation=relation, value=value):
                before = self._authority_rows()
                with self.assertRaises(psycopg.errors.CheckViolation) as raised:
                    self.connection.execute(f"UPDATE {relation} SET {column} = %s", (value,))
                self.assertEqual(raised.exception.diag.constraint_name, constraint)
                self.assertEqual(self._authority_rows(), before)

    def test_authority_rows_and_approval_identity_survive_current_reentry(
        self,
    ) -> None:
        postgres.install_schema(self.connection)
        self._assert_target_constraints()
        self._seed_authority_vocabulary_rows()
        before_objects = self._object_identities()
        before_rows = self._authority_rows()
        recorder = _RecordingConnection(self.connection)

        postgres.install_schema(recorder)

        self.assertEqual(self._object_identities(), before_objects)
        self.assertEqual(self._authority_rows(), before_rows)
        self._assert_calls_are_read_only(recorder.calls)
        self._seed_approval_subject()
        self._assert_node_control_scopes_are_not_approval_scopes()

    def test_authority_constraint_drift_is_reset_required_without_repair(
        self,
    ) -> None:
        names = tuple(_TARGET_CONSTRAINTS)
        cases = (
            ("pre-change", names[0]),
            ("missing", names[1]),
            ("wrong", names[2]),
            ("extra", names[0]),
            ("unvalidated", names[1]),
        )
        for variant, name in cases:
            with self.subTest(constraint=name, variant=variant):
                self._reset_owned_schema()
                postgres.install_schema(self.connection)
                self._assert_target_constraints()
                relation, column, expression, old_expression = _TARGET_CONSTRAINTS[name]
                self.connection.execute(
                    "INSERT INTO cpk_workspaces "
                    "(workspace_id, name, lifecycle) "
                    "VALUES ('workspace-a', 'Workspace A', 'created')"
                )
                if variant == "extra":
                    self.connection.execute(
                        f"ALTER TABLE {relation} ADD CONSTRAINT {name}_extra "
                        f"CHECK (({column} <> ''::text))"
                    )
                else:
                    self.connection.execute(
                        f"ALTER TABLE {relation} DROP CONSTRAINT {name}"
                    )
                    if variant != "missing":
                        replacement = {
                            "pre-change": old_expression,
                            "wrong": f"({column} <> ''::text)",
                            "unvalidated": expression,
                        }[variant]
                        validation = " NOT VALID" if variant == "unvalidated" else ""
                        self.connection.execute(
                            f"ALTER TABLE {relation} ADD CONSTRAINT {name} "
                            f"CHECK ({replacement}){validation}"
                        )
                before = self._constraint_snapshot()
                recorder = _RecordingConnection(self.connection)

                error = _captured_install_error(recorder)

                self._assert_install_error(error, "operations schema reset is required")
                self.assertEqual(self._constraint_snapshot(), before)
                self.assertEqual(
                    self.connection.execute(
                        "SELECT workspace_id, name, lifecycle FROM cpk_workspaces"
                    ).fetchall(),
                    [("workspace-a", "Workspace A", "created")],
                )
                self._assert_calls_are_read_only(recorder.calls)

    def test_pre_secrets_intent_constraint_is_reset_required_without_repair(self) -> None:
        postgres.install_schema(self.connection)
        self._seed_authority_vocabulary_rows()
        self.connection.execute(
            "ALTER TABLE cpk_secret_use_authorizations "
            "DROP CONSTRAINT cpk_secret_use_authorizations_intent_check"
        )
        self.connection.execute(
            "ALTER TABLE cpk_secret_use_authorizations "
            "ADD CONSTRAINT cpk_secret_use_authorizations_intent_check "
            f"CHECK ({_PRE_SECRETS_INTENT_EXPRESSION})"
        )
        before_constraints = self._constraint_snapshot()
        before_objects = self._object_identities()
        before_rows = self._authority_rows()
        recorder = _RecordingConnection(self.connection)

        error = _captured_install_error(recorder)

        self._assert_install_error(error, "operations schema reset is required")
        self.assertEqual(self._constraint_snapshot(), before_constraints)
        self.assertEqual(self._object_identities(), before_objects)
        self.assertEqual(self._authority_rows(), before_rows)
        self._assert_calls_are_read_only(recorder.calls)

    def test_current_reinstall_is_query_only_and_identity_stable(self) -> None:
        postgres.install_schema(self.connection)
        self.connection.execute(
            "INSERT INTO cpk_workspaces (workspace_id, name, lifecycle) "
            "VALUES ('workspace-a', 'Workspace A', 'created')"
        )
        before = self._object_identities()
        recorder = _RecordingConnection(self.connection)

        postgres.install_schema(recorder)

        self.assertEqual(self._object_identities(), before)
        self.assertEqual(
            self.connection.execute(
                "SELECT workspace_id, name, lifecycle FROM cpk_workspaces"
            ).fetchall(),
            [("workspace-a", "Workspace A", "created")],
        )
        self.assertNotIn("cpk_schema_migrations", "\n".join(recorder.calls))
        for call in recorder.calls:
            normalized = " ".join(call.lower().split())
            self.assertNotRegex(
                normalized,
                r"\b(create|alter|drop|truncate|insert|update|delete)\b",
            )

    def test_pre_version_authorization_schema_is_refused_without_relabeling_or_repair(self):
        postgres.install_schema(self.connection)
        columns = {row[0] for row in self.connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=%s "
            "AND table_name='cpk_secret_use_authorizations'", (self.schema,)).fetchall()}
        required = {"authorization_kind", "selected_version_id", "request_fingerprint", "selection_fingerprint"}
        self.assertTrue(required <= columns, "missing current version-authorization schema")
        self._seed_authority_vocabulary_rows()
        # This isolated test namespace represents the previous shape; installation must not upgrade it.
        self.connection.execute("ALTER TABLE cpk_secret_use_authorizations "
            "DROP COLUMN authorization_kind, DROP COLUMN selected_version_id, "
            "DROP COLUMN request_fingerprint, DROP COLUMN selection_fingerprint")
        before_rows = self._authority_rows()
        before_objects = self._object_identities()
        before_constraints = self._constraint_snapshot()
        recorder = _RecordingConnection(self.connection)
        error = _captured_install_error(recorder)
        self._assert_install_error(error, "operations schema reset is required")
        self.assertEqual(self._authority_rows(), before_rows)
        self.assertEqual(self._object_identities(), before_objects)
        self.assertEqual(self._constraint_snapshot(), before_constraints)
        self._assert_calls_are_read_only(recorder.calls)
        after_columns = {row[0] for row in self.connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=%s "
            "AND table_name='cpk_secret_use_authorizations'", (self.schema,)).fetchall()}
        self.assertEqual(after_columns, columns - required)

    def test_nonempty_owned_object_families_require_reset_before_effect(self) -> None:
        fixtures = (
            "CREATE TABLE stray_table (value integer)",
            "CREATE VIEW stray_view AS SELECT 1 AS value",
            "CREATE MATERIALIZED VIEW stray_materialized AS SELECT 1 AS value",
            "CREATE SEQUENCE stray_sequence",
            "CREATE TYPE stray_enum AS ENUM ('value')",
            "CREATE DOMAIN stray_domain AS text",
            "CREATE FUNCTION stray_function() RETURNS integer LANGUAGE SQL "
            "IMMUTABLE AS 'SELECT 1'",
        )
        for ddl in fixtures:
            with self.subTest(ddl=ddl):
                self._reset_owned_schema()
                self.connection.execute(ddl)
                before = self._namespace_objects()

                error = _captured_install_error(self.connection)

                self._assert_install_error(error, "operations schema reset is required")
                self.assertEqual(self._namespace_objects(), before)
                self.assertEqual(set(self._relations()) & set(_EXPECTED_RELATIONS), set())

    def test_cross_schema_objects_are_preserved_and_ignored(self) -> None:
        other = f"other_{uuid.uuid4().hex}"
        self.connection.execute(f'CREATE SCHEMA "{other}"')
        try:
            self.connection.execute(f'CREATE TABLE "{other}".cpk_workspaces (x int)')
            self.connection.execute(f'CREATE TYPE "{other}".stray_enum AS ENUM (\'x\')')
            self.connection.execute(
                f'CREATE TABLE "{other}".cpk_delegation_signing_keys '
                "(purpose text)"
            )
            self.connection.execute(
                f'ALTER TABLE "{other}".cpk_delegation_signing_keys '
                "ADD CONSTRAINT cpk_delegation_signing_keys_purpose_check "
                f"CHECK ({_OLD_PURPOSE_EXPRESSION})"
            )
            lookalike = self._constraint_snapshot(other)

            postgres.install_schema(self.connection)

            self._assert_target_constraints()
            self.assertEqual(self._relations(), _EXPECTED_RELATIONS)
            self.assertEqual(self._constraint_snapshot(other), lookalike)
            self.assertEqual(
                self.connection.execute(
                    "SELECT to_regclass(%s) IS NOT NULL",
                    (f'"{other}".cpk_workspaces',),
                ).fetchone(),
                (True,),
            )
        finally:
            self.connection.execute(f'DROP SCHEMA "{other}" CASCADE')

    def test_current_drift_rejects_without_repair_or_row_loss(self) -> None:
        postgres.install_schema(self.connection)
        self.connection.execute(
            "INSERT INTO cpk_workspaces (workspace_id, name, lifecycle) "
            "VALUES ('workspace-a', 'Workspace A', 'created')"
        )
        self.connection.execute("ALTER TABLE cpk_workspaces ADD COLUMN stray text")
        before = self._object_identities()

        error = _captured_install_error(self.connection)

        self._assert_install_error(error, "operations schema reset is required")
        self.assertEqual(self._object_identities(), before)
        self.assertEqual(
            self.connection.execute(
                "SELECT workspace_id, name, lifecycle, stray FROM cpk_workspaces"
            ).fetchall(),
            [("workspace-a", "Workspace A", "created", None)],
        )

    def test_query_path_index_drift_is_reset_required_without_repair(self) -> None:
        for drift in ("missing", "wrong-keys"):
            with self.subTest(drift=drift):
                self._reset_owned_schema()
                postgres.install_schema(self.connection)
                self.connection.execute(
                    "INSERT INTO cpk_workspaces "
                    "(workspace_id, name, lifecycle) "
                    "VALUES ('workspace-a', 'Workspace A', 'created')"
                )
                self.connection.execute(
                    "DROP INDEX cpk_operation_sessions_workspace_timeline"
                )
                if drift == "wrong-keys":
                    self.connection.execute(
                        "CREATE INDEX cpk_operation_sessions_workspace_timeline "
                        "ON cpk_operation_sessions (workspace_id, session_id)"
                    )
                before = self._object_identities()

                error = _captured_install_error(self.connection)

                self._assert_install_error(
                    error,
                    "operations schema reset is required",
                )
                self.assertEqual(self._object_identities(), before)
                self.assertEqual(
                    self.connection.execute(
                        "SELECT workspace_id FROM cpk_workspaces"
                    ).fetchall(),
                    [("workspace-a",)],
                )

    def test_configuration_query_index_drift_refuses_without_repair_and_rolls_back(self) -> None:
        postgres.install_schema(self.connection)
        self.connection.execute("INSERT INTO cpk_workspaces (workspace_id,name,lifecycle) "
            "VALUES ('workspace-a','Workspace A','created')")
        original = self._object_identities()
        targets = (
            ("cpk_configuration_refs_active_slot", "cpk_effect_configuration_refs", True),
            ("cpk_configuration_claims_active_slot", "cpk_configuration_claims", True),
            ("cpk_configuration_refs_allocation", "cpk_effect_configuration_refs", False),
            ("cpk_configuration_claims_protecting", "cpk_configuration_claims", False),
        )

        class RollBackDrift(Exception):
            pass

        for index, table, partial in targets:
            drifts = ("missing", "wrong-prefix", "wrong-predicate") if partial else ("missing", "wrong-prefix")
            for drift in drifts:
                with self.subTest(index=index, drift=drift):
                    definition = self.connection.execute(
                        "SELECT pg_get_indexdef(%s::regclass)", (index,)).fetchone()[0]
                    with self.assertRaises(RollBackDrift):
                        with self.connection.transaction():
                            # Fixed names in this test's unique owned schema;
                            # no constraint-owned index or production DDL.
                            self.connection.execute("DROP INDEX " + index)
                            if drift == "wrong-prefix":
                                self.connection.execute("CREATE INDEX " + index + " ON " + table
                                    + " (workspace_id)" + (" WHERE protective" if partial else ""))
                            elif drift == "wrong-predicate":
                                self.assertIn("WHERE protective", definition)
                                self.connection.execute(definition.replace("WHERE protective", "WHERE NOT protective"))
                            drifted = self._object_identities()
                            recorder = _RecordingConnection(self.connection)
                            error = _captured_install_error(recorder)
                            self._assert_install_error(error, "operations schema reset is required")
                            self._assert_calls_are_read_only(recorder.calls)
                            self.assertEqual(self._object_identities(), drifted)
                            self.assertEqual(self.connection.execute("SELECT workspace_id,name,lifecycle "
                                "FROM cpk_workspaces").fetchall(), [("workspace-a", "Workspace A", "created")])
                            raise RollBackDrift
                    self.assertEqual(self._object_identities(), original)
                    recorder = _RecordingConnection(self.connection)
                    postgres.install_schema(recorder)
                    self._assert_calls_are_read_only(recorder.calls)

    def test_expected_relation_replaced_by_view_rejects_before_relation_lock(self) -> None:
        postgres.install_schema(self.connection)
        self.connection.execute("DROP TABLE cpk_observations CASCADE")
        self.connection.execute(
            "CREATE VIEW cpk_observations AS SELECT NULL::text AS workspace_id "
            "WHERE false"
        )
        before = self._object_identities()
        recorder = _RecordingConnection(self.connection)

        error = _captured_install_error(recorder)

        self._assert_install_error(error, "operations schema reset is required")
        self.assertEqual(self._object_identities(), before)
        self.assertEqual(
            self.connection.execute(
                "SELECT relkind FROM pg_class AS relation "
                "JOIN pg_namespace AS namespace "
                "ON namespace.oid=relation.relnamespace "
                "WHERE namespace.nspname=current_schema() "
                "AND relation.relname='cpk_observations'"
            ).fetchone(),
            ("v",),
        )
        self.assertFalse(
            any("LOCK TABLE ONLY" in call for call in recorder.calls),
            recorder.calls,
        )

    def test_empty_install_failure_rolls_back_every_schema_effect(self) -> None:
        failing = _FailingConnection(self.connection, fail_on=5)

        error = _captured_install_error(failing)

        self._assert_install_error(error, "operations schema installation failed")
        self.assertEqual(self._namespace_objects(), ())

    def test_caller_owned_outer_transaction_retains_authority(self) -> None:
        marker = f"cpk_cutover_marker_{uuid.uuid4().hex}"
        self.connection.execute(
            f'CREATE TABLE public."{marker}" (value text)'
        )
        self.connection.autocommit = False
        try:
            self.connection.execute(
                f'INSERT INTO public."{marker}" VALUES (\'outer\')'
            )
            postgres.install_schema(self.connection)
            self.assertEqual(self._relations(), _EXPECTED_RELATIONS)
            self.connection.rollback()
        finally:
            if self.connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                self.connection.rollback()
            self.connection.autocommit = True
            self.connection.execute(f'DROP TABLE public."{marker}"')

        self.assertEqual(self._namespace_objects(), ())

    def test_concurrent_empty_installers_serialize_to_one_current_schema(self) -> None:
        barrier = threading.Barrier(2)
        failures: list[BaseException] = []

        def install() -> None:
            connection = psycopg.connect(self.database_url, autocommit=True)
            try:
                connection.execute(f'SET search_path TO "{self.schema}"')
                barrier.wait(timeout=5)
                postgres.install_schema(connection)
            except BaseException as error:
                failures.append(error)
            finally:
                connection.close()

        threads = (threading.Thread(target=install), threading.Thread(target=install))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(failures, [])
        self.assertEqual(self._relations(), _EXPECTED_RELATIONS)
        self.assertEqual(self._catalog_counts(), (71, 869, 788, 223))

    def test_relation_lock_timeout_is_generic_and_retryable_after_release(self) -> None:
        postgres.install_schema(self.connection)
        self.connection.execute(
            "INSERT INTO cpk_workspaces (workspace_id, name, lifecycle) "
            "VALUES ('workspace-a', 'Workspace A', 'created')"
        )
        before = self._object_identities()
        blocker = psycopg.connect(self.database_url, autocommit=False)
        contender = psycopg.connect(self.database_url, autocommit=True)
        try:
            blocker.execute(f'SET search_path TO "{self.schema}"')
            contender.execute(f'SET search_path TO "{self.schema}"')
            contender.execute("SET lock_timeout = '500ms'")
            blocker.execute(
                "LOCK TABLE ONLY cpk_activity_events IN ACCESS EXCLUSIVE MODE"
            )
            recorder = _RecordingConnection(contender)

            error = _captured_install_error(recorder)

            self._assert_install_error(
                error,
                "operations schema installation failed",
            )
            self.assertNotIn("reset", str(error).lower())
            for call in recorder.calls:
                self.assertNotRegex(
                    " ".join(call.lower().split()),
                    r"\b(create|alter|drop|truncate|insert|update|delete)\b",
                )

            blocker.rollback()
            postgres.install_schema(contender)

            self.assertEqual(self._object_identities(), before)
            self.assertEqual(
                self.connection.execute(
                    "SELECT workspace_id, name, lifecycle FROM cpk_workspaces"
                ).fetchall(),
                [("workspace-a", "Workspace A", "created")],
            )
        finally:
            if blocker.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                blocker.rollback()
            blocker.close()
            contender.close()

    def test_driver_failure_is_not_reset_advice_and_is_redacted(self) -> None:
        error = _captured_install_error(_AlwaysFailingConnection())

        self._assert_install_error(error, "operations schema installation failed")
        rendered = repr(error)
        for forbidden in ("operator", "secret", "internal.example", "5432", "private"):
            self.assertNotIn(forbidden, rendered)

    def _assert_target_constraints(self) -> None:
        observed = {
            row[1]: (row[0], row[2], row[3])
            for row in self.connection.execute(
                "SELECT relation.relname, owned.conname, owned.convalidated, "
                "pg_get_expr(owned.conbin, owned.conrelid) "
                "FROM pg_constraint AS owned "
                "JOIN pg_class AS relation ON relation.oid=owned.conrelid "
                "JOIN pg_namespace AS namespace "
                "ON namespace.oid=relation.relnamespace "
                "WHERE namespace.nspname=current_schema() "
                "AND owned.conname = ANY(%s) "
                "ORDER BY owned.conname",
                (list(_TARGET_CONSTRAINTS),),
            ).fetchall()
        }
        expected = {
            name: (relation, True, expression)
            for name, (relation, _, expression, _) in _TARGET_CONSTRAINTS.items()
        }
        self.assertEqual(observed, expected)

    def _seed_authority_vocabulary_rows(self) -> None:
        self.connection.execute(
            "INSERT INTO cpk_workspaces (workspace_id, name, lifecycle) "
            "VALUES ('workspace-a', 'Workspace A', 'created')"
        )
        self.connection.execute(
            "INSERT INTO cpk_delegation_signing_keys ("
            "registration_id, workspace_id, purpose, issuer, key_id, algorithm, "
            "public_key_pem, public_fingerprint_sha256, private_key_reference, "
            "admitted_by, admitted_at, status"
            ") VALUES (%s, 'workspace-a', %s, 'issuer-a', 'key-a', 'ed25519', "
            "'public-key-a', %s, 'secret://provider-a/signing/key-a', "
            "'operator-a', '2026-08-11T00:00:00Z', 'verify-only')",
            ("dkey_" + "1" * 64, _NEW_PURPOSE, "1" * 64),
        )
        self.connection.execute(
            "INSERT INTO cpk_gateway_key_rotations ("
            "rotation_id, workspace_id, gateway_node_id, purpose, issuer, "
            "old_key_id, new_secret_reference, key_generation_correlation, "
            "maximum_grant_lifetime_seconds, clock_skew_seconds, correlation_id, "
            "requested_by, requested_at, intent_fingerprint, status, version"
            ") VALUES ('rotation-1', 'workspace-a', 'gateway-a', %s, 'issuer-a', "
            "'key-a', 'secret://provider-a/signing/key-b', 'generate-key-b', "
            "120, 10, 'rotate-key-a', 'operator-a', '2026-08-11T00:00:00Z', "
            "%s, 'requested', 1)",
            (_NEW_PURPOSE, "2" * 64),
        )

        allowed_intents = json.dumps(_INTENT_VALUES, separators=(",", ":"))
        self.connection.execute(
            "INSERT INTO cpk_secret_providers ("
            "registration_id, workspace_id, provider_id, provider_kind, "
            "display_name, endpoint_reference, credential_reference, "
            "allowed_reference_prefixes, allowed_intents, admitted_by, "
            "admitted_at, status"
            ") VALUES ('provider-registration-a', 'workspace-a', 'provider-a', "
            "'control-plane-kit-secrets', 'Provider A', 'provider-a', "
            "'secret://bootstrap/provider-token', %s, %s, 'operator-a', "
            "'2026-08-11T00:00:00Z', 'active')",
            ('["secret://provider-a/"]', allowed_intents),
        )
        self.connection.execute(
            "INSERT INTO cpk_secret_references ("
            "registration_id, workspace_id, secret_reference, "
            "provider_registration_id, allowed_intents, admitted_by, "
            "admitted_at, status"
            ") VALUES ('reference-registration-a', 'workspace-a', "
            "'secret://provider-a/signing/key', 'provider-registration-a', %s, "
            "'operator-a', '2026-08-11T00:00:00Z', 'active')",
            (allowed_intents,),
        )
        for index, intent in enumerate(_NEW_INTENTS, start=1):
            self.connection.execute(
                "INSERT INTO cpk_secret_use_authorizations ("
                "authorization_id, workspace_id, reference_registration_id, "
                "provider_registration_id, secret_reference, use_intent, "
                "actor_subject, correlation_id, requested_at, intent_fingerprint, authorization_kind"
                ") VALUES (%s, 'workspace-a', 'reference-registration-a', "
                "'provider-registration-a', 'secret://provider-a/signing/key', "
                "%s, 'operator-a', %s, '2026-08-11T00:00:00Z', %s, 'operational')",
                (
                    f"suse_{index:064x}",
                    intent,
                    f"authority-use-{index}",
                    f"{index + 20:064x}",
                ),
            )

    def _seed_approval_subject(self) -> None:
        self.connection.execute(
            "INSERT INTO cpk_operation_sessions ("
            "session_id, workspace_id, actor_id, title, status, created_at"
            ") VALUES ('session-a', 'workspace-a', 'operator-a', "
            "'Node control approval boundary', 'open', '2026-08-11T00:00:00Z')"
        )
        self.connection.execute(
            "INSERT INTO cpk_gateway_key_rotations ("
            "rotation_id, workspace_id, gateway_node_id, purpose, issuer, "
            "old_key_id, new_secret_reference, key_generation_correlation, "
            "maximum_grant_lifetime_seconds, clock_skew_seconds, correlation_id, "
            "requested_by, requested_at, intent_fingerprint, status, version"
            ") VALUES ('rotation-approval', 'workspace-a', 'gateway-a', "
            "'gateway-probe', 'issuer-a', 'key-a', "
            "'secret://provider-a/signing/key-c', 'generate-key-c', 120, 10, "
            "'rotate-key-approval', 'operator-a', '2026-08-11T00:00:00Z', "
            "%s, 'requested', 1)",
            ("3" * 64,),
        )
        self.connection.execute(
            "INSERT INTO cpk_approval_requests ("
            "request_id, session_id, rotation_id, subject_kind, subject_payload, "
            "review_digest, requested_by, requested_at, required_scope, "
            "max_risk, destructive"
            ") VALUES ('approval-valid', 'session-a', 'rotation-approval', "
            "'gateway-key-rotation', '{}', %s, 'operator-a', "
            "'2026-08-11T00:00:00Z', 'delegation-key:rotate-approve', "
            "'medium', false)",
            ("f" * 64,),
        )

    def _assert_node_control_scopes_are_not_approval_scopes(self) -> None:
        for index, scope in enumerate(_NODE_CONTROL_SCOPES, start=1):
            with self.subTest(request_scope=scope):
                with self.assertRaises(psycopg.errors.CheckViolation) as raised:
                    self.connection.execute(
                        "INSERT INTO cpk_approval_requests ("
                        "request_id, session_id, rotation_id, subject_kind, "
                        "subject_payload, review_digest, requested_by, requested_at, "
                        "required_scope, max_risk, destructive"
                        ") VALUES (%s, 'session-a', 'rotation-approval', "
                        "'gateway-key-rotation', '{}', %s, 'operator-a', "
                        "'2026-08-11T00:00:00Z', %s, 'medium', false)",
                        (f"approval-invalid-{index}", "e" * 64, scope),
                    )
                self.assertEqual(
                    raised.exception.diag.constraint_name,
                    "cpk_approval_requests_scope_check",
                )
            with self.subTest(decision_scope=scope):
                with self.assertRaises(psycopg.errors.CheckViolation) as raised:
                    self.connection.execute(
                        "INSERT INTO cpk_approval_decisions ("
                        "decision_id, request_id, actor_id, decision, scope, decided_at"
                        ") VALUES (%s, 'approval-valid', 'reviewer-a', 'approved', "
                        "%s, '2026-08-11T00:00:00Z')",
                        (f"decision-invalid-{index}", scope),
                    )
                self.assertEqual(
                    raised.exception.diag.constraint_name,
                    "cpk_approval_decisions_scope_check",
                )

    def _authority_rows(self) -> tuple[tuple[object, ...], ...]:
        return tuple(
            self.connection.execute(
                "SELECT 'key', registration_id, purpose "
                "FROM cpk_delegation_signing_keys UNION ALL "
                "SELECT 'rotation', rotation_id, purpose "
                "FROM cpk_gateway_key_rotations UNION ALL "
                "SELECT 'authorization', authorization_id, use_intent "
                "FROM cpk_secret_use_authorizations ORDER BY 1, 2, 3"
            ).fetchall()
        )

    def _constraint_snapshot(
        self,
        schema: str | None = None,
    ) -> tuple[tuple[object, ...], ...]:
        return tuple(
            self.connection.execute(
                "SELECT relation.relname, owned.conname, owned.oid::bigint, "
                "owned.convalidated, pg_get_expr(owned.conbin, owned.conrelid) "
                "FROM pg_constraint AS owned "
                "JOIN pg_class AS relation ON relation.oid=owned.conrelid "
                "JOIN pg_namespace AS namespace "
                "ON namespace.oid=relation.relnamespace "
                "WHERE namespace.nspname=%s ORDER BY 1, 2, 3",
                (self.schema if schema is None else schema,),
            ).fetchall()
        )

    def _assert_calls_are_read_only(self, calls: list[str]) -> None:
        for call in calls:
            self.assertNotRegex(
                " ".join(call.lower().split()),
                r"\b(create|alter|drop|truncate|insert|update|delete)\b",
            )

    def _assert_install_error(self, error: BaseException, message: str) -> None:
        error_type = getattr(postgres, "SchemaInstallationError", None)
        self.assertIsNotNone(error_type)
        self.assertIs(type(error), error_type)
        self.assertEqual(str(error), message)
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)

    def _reset_owned_schema(self) -> None:
        self.connection.execute("SET search_path TO public")
        self.connection.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        self.connection.execute(f'CREATE SCHEMA "{self.schema}"')
        self.connection.execute(f'SET search_path TO "{self.schema}"')

    def _relations(self) -> tuple[str, ...]:
        return tuple(
            row[0]
            for row in self.connection.execute(
                "SELECT relation.relname FROM pg_class AS relation "
                "JOIN pg_namespace AS namespace ON namespace.oid=relation.relnamespace "
                "WHERE namespace.nspname=current_schema() AND relation.relkind='r' "
                "ORDER BY relation.relname"
            ).fetchall()
        )

    def _catalog_counts(self) -> tuple[int, int, int, int]:
        relation_count = self.connection.execute(
            "SELECT count(*) FROM pg_class AS relation "
            "JOIN pg_namespace AS namespace ON namespace.oid=relation.relnamespace "
            "WHERE namespace.nspname=current_schema() AND relation.relkind='r'"
        ).fetchone()[0]
        column_count = self.connection.execute(
            "SELECT count(*) FROM pg_attribute AS attribute "
            "JOIN pg_class AS relation ON relation.oid=attribute.attrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid=relation.relnamespace "
            "WHERE namespace.nspname=current_schema() AND relation.relkind='r' "
            "AND attribute.attnum > 0 AND NOT attribute.attisdropped"
        ).fetchone()[0]
        constraint_count = self.connection.execute(
            "SELECT count(*) FROM pg_constraint AS owned "
            "JOIN pg_class AS relation ON relation.oid=owned.conrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid=relation.relnamespace "
            "WHERE namespace.nspname=current_schema()"
        ).fetchone()[0]
        index_count = self.connection.execute(
            "SELECT count(*) FROM pg_class AS indexed "
            "JOIN pg_namespace AS namespace ON namespace.oid=indexed.relnamespace "
            "WHERE namespace.nspname=current_schema() AND indexed.relkind='i'"
        ).fetchone()[0]
        return relation_count, column_count, constraint_count, index_count

    def _namespace_objects(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            self.connection.execute(
                "SELECT 'relation', relation.relname FROM pg_class AS relation "
                "JOIN pg_namespace AS namespace ON namespace.oid=relation.relnamespace "
                "WHERE namespace.nspname=current_schema() "
                "UNION ALL "
                "SELECT 'routine', routine.proname FROM pg_proc AS routine "
                "JOIN pg_namespace AS namespace ON namespace.oid=routine.pronamespace "
                "WHERE namespace.nspname=current_schema() "
                "UNION ALL "
                "SELECT 'type', owned_type.typname FROM pg_type AS owned_type "
                "JOIN pg_namespace AS namespace ON namespace.oid=owned_type.typnamespace "
                "WHERE namespace.nspname=current_schema() "
                "ORDER BY 1, 2"
            ).fetchall()
        )

    def _object_identities(self) -> tuple[tuple[object, ...], ...]:
        return tuple(
            self.connection.execute(
                "SELECT 'relation', relation.relname, relation.oid::bigint "
                "FROM pg_class AS relation "
                "JOIN pg_namespace AS namespace ON namespace.oid=relation.relnamespace "
                "WHERE namespace.nspname=current_schema() "
                "UNION ALL "
                "SELECT 'constraint', owned.conname, owned.oid::bigint "
                "FROM pg_constraint AS owned "
                "JOIN pg_class AS relation ON relation.oid=owned.conrelid "
                "JOIN pg_namespace AS namespace ON namespace.oid=relation.relnamespace "
                "WHERE namespace.nspname=current_schema() "
                "ORDER BY 1, 2, 3"
            ).fetchall()
        )


if __name__ == "__main__":
    unittest.main()
