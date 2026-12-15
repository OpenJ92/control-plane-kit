"""An explicit, independently authorized upgrade for one exact pair of catalogs."""
from dataclasses import dataclass

from ._receipt_schema_transition import (
    ReceiptSchemaTransition, ReceiptUpgradeError, ReceiptUpgradeInspection, ReceiptUpgradePlan,
    ReceiptUpgradePolicy, ReceiptUpgradeResult, apply_transition, inspect_transition, validate_receipt_rows,
)
from .execution import _command_receipt, _RECEIPT_COLUMNS
from .current_schema_contract import (
    PRE_RECEIPT_SCOPE_CAPACITY_CONTRACT as SOURCE,
    RECEIPT_SCOPE_CAPACITY_TARGET_CONTRACT as TARGET,
    PRE_RECEIPT_SCOPE_CAPACITY_SHA256 as SOURCE_SHA256,
    RECEIPT_SCOPE_CAPACITY_TARGET_SHA256 as TARGET_SHA256,
    _RECEIPT_SCOPES_CONSTRAINT, _RECEIPT_SCOPES_EXPRESSION,
)


class ReceiptScopeCapacityUpgradeError(ReceiptUpgradeError):
    label = "receipt scope capacity upgrade"


class ReceiptScopeCapacityUpgradeUncertain(ReceiptScopeCapacityUpgradeError):
    """Transaction exit was not acknowledged. Inspect using a fresh connection."""


@dataclass(frozen=True)
class ReceiptScopeCapacityUpgradePlan(ReceiptUpgradePlan):
    source_contract_sha256: str = SOURCE_SHA256
    target_contract_sha256: str = TARGET_SHA256
    domain = "cpk.receipt-scope-capacity-upgrade.v1"
    error_type = ReceiptScopeCapacityUpgradeError


@dataclass(frozen=True)
class ReceiptScopeCapacityUpgradePolicy(ReceiptUpgradePolicy):
    plan_type = ReceiptScopeCapacityUpgradePlan
    error_type = ReceiptScopeCapacityUpgradeError


@dataclass(frozen=True)
class ReceiptScopeCapacityUpgradeResult(ReceiptUpgradeResult):
    """The verified schema transition and its transaction disposition."""


@dataclass(frozen=True)
class ReceiptScopeCapacityUpgradeInspection(ReceiptUpgradeInspection):
    """The observed catalog under one authorized plan."""


def _validate(connection, state, plan):
    row = connection.execute(
        "SELECT installation_id FROM cpk_workspace_permission_installation WHERE singleton"
    ).fetchone()
    if row is not None and row[0] != plan.installation_id:
        raise ReceiptScopeCapacityUpgradeError("target-mismatch")
    validate_receipt_rows(connection)
    validate_all_command_receipts(connection)


def validate_all_command_receipts(connection):
    # The predecessor permits commands with neither invocations nor diagnostics.
    # Decode every receipt itself to check the scope vocabulary and recorded intent fingerprint.
    after = ("", "")
    columns = ", ".join(_RECEIPT_COLUMNS)
    while True:
        rows = connection.execute(
            f"SELECT {columns} FROM cpk_execution_command_receipts "
            "WHERE (run_id,idempotency_key)>(%s,%s) ORDER BY run_id,idempotency_key LIMIT 32",
            after,
        ).fetchall()
        for row in rows:
            _command_receipt(row)
        if len(rows) < 32:
            break
        after = rows[-1][:2]


_TRANSITION = ReceiptSchemaTransition(
    source=SOURCE,
    target=TARGET,
    sql=("ALTER TABLE cpk_execution_command_receipts DROP CONSTRAINT "
         + _RECEIPT_SCOPES_CONSTRAINT + ", ADD CONSTRAINT " + _RECEIPT_SCOPES_CONSTRAINT
         + " CHECK (" + _RECEIPT_SCOPES_EXPRESSION + ")"),
    validate=_validate,
    policy_type=ReceiptScopeCapacityUpgradePolicy,
    error_type=ReceiptScopeCapacityUpgradeError,
    uncertain_type=ReceiptScopeCapacityUpgradeUncertain,
    result_type=ReceiptScopeCapacityUpgradeResult,
    inspection_type=ReceiptScopeCapacityUpgradeInspection,
)


def upgrade_receipt_scope_capacity(connection, plan, *, principal, administration_policy):
    """Require the exact authorized target and apply one transaction."""
    return apply_transition(connection, plan, principal, administration_policy, _TRANSITION)


def inspect_receipt_scope_capacity_upgrade(connection, plan, *, principal, administration_policy):
    """Identify the source or target on an idle connection without changing it."""
    return inspect_transition(connection, plan, principal, administration_policy, _TRANSITION)
