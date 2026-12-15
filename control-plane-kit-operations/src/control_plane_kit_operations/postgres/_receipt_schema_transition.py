"""Shared transaction boundary for explicit upgrades of execution receipts."""
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json

from psycopg.pq import TransactionStatus
from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalIdentity
from .current_schema_contract import CurrentSchemaContract
from .current_schema_verification import current_schema_contract_is_exact, current_namespace_adjuncts_are_exact
from .schema import _ADVISORY_LOCK_SQL


class ReceiptUpgradeError(RuntimeError):
    """Closed cause; an error is never an installation or repair instruction."""
    def __init__(self, category="transition-failed"):
        if category not in ("invalid-plan", "authorization-denied", "target-mismatch",
                "schema-mismatch", "transition-failed", "transaction-unavailable"):
            raise ValueError("invalid upgrade failure category")
        self.category = category
        super().__init__(self.label + ": " + category)


def _text(value, error_type):
    if (type(value) is not str or not 1 <= len(value) <= 200
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise error_type("invalid-plan")


@dataclass(frozen=True)
class ReceiptUpgradePlan:
    installation_id: str
    database_name: str
    schema_name: str
    actor: PrincipalIdentity
    source_contract_sha256: str
    target_contract_sha256: str

    def __post_init__(self):
        for value in (self.installation_id, self.database_name, self.schema_name):
            _text(value, self.error_type)
        if (type(self.actor) is not PrincipalIdentity or self.source_contract_sha256 != type(self).source_contract_sha256
                or self.target_contract_sha256 != type(self).target_contract_sha256):
            raise self.error_type("invalid-plan")
        self.actor.__post_init__()

    def descriptor(self):
        return {"installation_id": self.installation_id, "database_name": self.database_name,
            "schema_name": self.schema_name, "actor": self.actor.descriptor(),
            "source_contract_sha256": self.source_contract_sha256,
            "target_contract_sha256": self.target_contract_sha256}

    @property
    def fingerprint(self):
        return sha256(json.dumps({"domain": self.domain, "plan": self.descriptor()},
            sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class ReceiptUpgradePolicy:
    """Trusted composition authorizes one transition for one installation target."""
    installation_id: str
    database_name: str
    schema_name: str
    administrators: tuple[PrincipalIdentity, ...]

    def __post_init__(self):
        for value in (self.installation_id, self.database_name, self.schema_name):
            _text(value, self.error_type)
        if (type(self.administrators) is not tuple or not 1 <= len(self.administrators) <= 1024
                or any(type(value) is not PrincipalIdentity for value in self.administrators)
                or len(set(self.administrators)) != len(self.administrators)):
            raise self.error_type("invalid-plan")
        for identity in self.administrators:
            identity.__post_init__()

    def plan(self, principal):
        self.__post_init__()
        if type(principal) is not AuthenticatedPrincipal or principal.identity not in self.administrators:
            raise self.error_type("authorization-denied")
        principal.__post_init__()
        return self.plan_type(self.installation_id, self.database_name, self.schema_name,
            principal.identity)


@dataclass(frozen=True)
class ReceiptUpgradeResult:
    plan_fingerprint: str
    source_contract_sha256: str
    target_contract_sha256: str
    replayed: bool
    provisional: bool


@dataclass(frozen=True)
class ReceiptUpgradeInspection:
    plan_fingerprint: str
    state: str
    contract_sha256: str


@dataclass(frozen=True)
class ReceiptSchemaTransition:
    source: CurrentSchemaContract
    target: CurrentSchemaContract
    sql: str
    validate: Callable
    policy_type: type
    error_type: type
    uncertain_type: type
    result_type: type
    inspection_type: type


def _require(plan, principal, policy, recipe):
    if type(policy) is not recipe.policy_type or type(plan) is not recipe.policy_type.plan_type:
        raise recipe.error_type("invalid-plan")
    plan.__post_init__()
    if plan != policy.plan(principal):
        raise recipe.error_type("authorization-denied")


def _target(connection, plan, recipe):
    # PostgreSQL searches a session's temporary namespace for relations even
    # when current_schema() still identifies the approved persistent schema.
    # Reject shadows before the unqualified catalog, lock and validator reads.
    database, schema, shadowed = connection.execute(
        "SELECT pg_catalog.current_database(), pg_catalog.current_schema(), EXISTS ("
        "SELECT 1 FROM pg_catalog.pg_class t WHERE t.relnamespace=pg_catalog.pg_my_temp_schema() "
        "AND (t.relname=ANY(%s) OR EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
        "WHERE c.relnamespace='pg_catalog'::pg_catalog.regnamespace AND c.relname=t.relname)))",
        (sorted({r.name for r in (*recipe.source.relations, *recipe.target.relations)}),),
    ).fetchone()
    if shadowed or (database, schema) != (plan.database_name, plan.schema_name):
        raise recipe.error_type("target-mismatch")


def _timeouts(connection):
    previous = dict(connection.execute("SELECT name,setting FROM pg_settings "
        "WHERE name IN ('lock_timeout','statement_timeout')").fetchall())
    for name, maximum in (("lock_timeout", 5000), ("statement_timeout", 30000)):
        original = int(previous[name])
        value = maximum if original == 0 else min(original, maximum)
        connection.execute("SELECT set_config(%s,%s,true)", (name, str(value) + "ms"))
    return previous


def _restore_timeouts(connection, previous):
    for name, value in previous.items():
        connection.execute("SELECT set_config(%s,%s,true)", (name, value + "ms"))


def _recognized(connection, recipe):
    if not current_namespace_adjuncts_are_exact(connection):
        raise recipe.error_type("schema-mismatch")
    for state, contract in (("source", recipe.source), ("target", recipe.target)):
        if current_schema_contract_is_exact(connection, contract=contract):
            return state
    raise recipe.error_type("schema-mismatch")


def validate_receipt_rows(connection, *, before_diagnostics=False):
    from .current_data_validation import validate_current_rows
    from .workspace_permission_store import validate_workspace_permission_rows
    from .managed_runtime_assignment_store import validate_managed_runtime_assignment_rows
    from .execution import (validate_execution_invocation_rows, validate_command_diagnostic_rows,
        historical_command_receipt_identity)
    from .ingress_invocation_store import validate_ingress_invocation_rows
    from .runtime_effect_origin_store import validate_runtime_effect_origin_rows
    from .provider_policy_command_store import validate_provider_policy_command_rows
    reader = historical_command_receipt_identity if before_diagnostics else None
    validate_current_rows(connection)
    validate_workspace_permission_rows(connection)
    validate_managed_runtime_assignment_rows(connection)
    validate_execution_invocation_rows(connection, receipt_identity_reader=reader)
    validate_ingress_invocation_rows(connection, receipt_identity_reader=reader)
    validate_runtime_effect_origin_rows(connection, receipt_identity_reader=reader)
    validate_provider_policy_command_rows(connection)
    if not before_diagnostics:
        validate_command_diagnostic_rows(connection)


def apply_transition(connection, plan, principal, administration_policy, recipe):
    """IDLE owns commit; INTRANS owns a savepoint and returns provisional."""
    _require(plan, principal, administration_policy, recipe)
    status = connection.info.transaction_status
    if status not in (TransactionStatus.IDLE, TransactionStatus.INTRANS):
        raise recipe.error_type("transaction-unavailable")
    provisional = status == TransactionStatus.INTRANS
    failure = None
    exit_error = None
    try:
        with connection.transaction():
            try:
                _target(connection, plan, recipe)
                previous = _timeouts(connection)
                if connection.execute("SHOW transaction_isolation").fetchone()[0] != "read committed":
                    raise recipe.error_type("transaction-unavailable")
                connection.execute(_ADVISORY_LOCK_SQL)
                state = _recognized(connection, recipe)
                for relation in (recipe.source if state == "source" else recipe.target).relations:
                    mode = "ACCESS EXCLUSIVE" if relation.name == "cpk_execution_command_receipts" else "SHARE"
                    connection.execute(f'LOCK TABLE ONLY "{relation.name}" IN {mode} MODE')
                # Recognition is repeated under all locks; the earlier read confers no authority.
                if _recognized(connection, recipe) != state:
                    raise recipe.error_type("schema-mismatch")
                recipe.validate(connection, state, plan)
                if state == "source":
                    connection.execute(recipe.sql)
                    if _recognized(connection, recipe) != "target":
                        raise recipe.error_type("schema-mismatch")
                    recipe.validate(connection, "target", plan)
                _restore_timeouts(connection, previous)
                result = recipe.result_type(plan.fingerprint, plan.source_contract_sha256, plan.target_contract_sha256,
                    state == "target", provisional)
            except Exception as error:
                failure = recipe.error_type(error.category if isinstance(error,
                    recipe.error_type) else "transition-failed")
                raise failure from None
    except Exception as error:
        exit_error = error
    if exit_error is not None:
        if failure is not None and exit_error is failure:
            raise recipe.error_type(failure.category)
        raise recipe.uncertain_type("transition-failed" if failure is None else failure.category)
    return result


def inspect_transition(connection, plan, principal, administration_policy, recipe):
    """Fresh read-only snapshot; no mutation, repair, retry or acknowledgement inference."""
    _require(plan, principal, administration_policy, recipe)
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise recipe.error_type("transaction-unavailable")
    failure = None
    try:
        with connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            _target(connection, plan, recipe)
            _timeouts(connection)
            connection.execute(_ADVISORY_LOCK_SQL)
            state = _recognized(connection, recipe)
            recipe.validate(connection, state, plan)
            result = recipe.inspection_type(plan.fingerprint, state,
                plan.source_contract_sha256 if state == "source" else plan.target_contract_sha256)
    except Exception as error:
        failure = error.category if isinstance(error, recipe.error_type) else "transition-failed"
    if failure is not None:
        raise recipe.error_type(failure)
    return result
