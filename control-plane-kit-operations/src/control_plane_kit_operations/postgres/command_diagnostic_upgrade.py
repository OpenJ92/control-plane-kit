"""An explicit, independently authorized upgrade for one exact pair of catalogs."""
from dataclasses import dataclass

from ._receipt_schema_transition import (
    ReceiptSchemaTransition, ReceiptUpgradeError, ReceiptUpgradeInspection, ReceiptUpgradePlan,
    ReceiptUpgradePolicy, ReceiptUpgradeResult, apply_transition, inspect_transition, validate_receipt_rows,
)
from .current_schema_contract import (
    PRE_COMMAND_DIAGNOSTIC_SCHEMA_CONTRACT as SOURCE,
    COMMAND_DIAGNOSTIC_UPGRADE_TARGET_SCHEMA_CONTRACT as TARGET,
    PRE_COMMAND_DIAGNOSTIC_SCHEMA_CONTRACT_SHA256 as SOURCE_SHA256,
    COMMAND_DIAGNOSTIC_UPGRADE_TARGET_SCHEMA_CONTRACT_SHA256 as TARGET_SHA256,
    _COMMAND_DIAGNOSTIC_CONSTRAINT,
)


class CommandDiagnosticUpgradeError(ReceiptUpgradeError):
    label = "command diagnostic upgrade"


class CommandDiagnosticUpgradeUncertain(CommandDiagnosticUpgradeError):
    """Transaction exit was not acknowledged. Inspect using a fresh connection."""


@dataclass(frozen=True)
class CommandDiagnosticUpgradePlan(ReceiptUpgradePlan):
    source_contract_sha256: str = SOURCE_SHA256
    target_contract_sha256: str = TARGET_SHA256
    domain = "cpk.command-diagnostic-upgrade.v1"
    error_type = CommandDiagnosticUpgradeError


@dataclass(frozen=True)
class CommandDiagnosticUpgradePolicy(ReceiptUpgradePolicy):
    plan_type = CommandDiagnosticUpgradePlan
    error_type = CommandDiagnosticUpgradeError


@dataclass(frozen=True)
class CommandDiagnosticUpgradeResult(ReceiptUpgradeResult):
    """The verified schema transition and its transaction disposition."""


@dataclass(frozen=True)
class CommandDiagnosticUpgradeInspection(ReceiptUpgradeInspection):
    """The observed catalog under one authorized plan."""


def _validate(connection, state, plan):
    validate_receipt_rows(connection, before_diagnostics=state == "source")


_TRANSITION = ReceiptSchemaTransition(
    source=SOURCE,
    target=TARGET,
    sql=("ALTER TABLE cpk_execution_command_receipts ADD COLUMN diagnostic jsonb, "
         "ADD CONSTRAINT cpk_execution_command_receipts_diagnostic_check CHECK ("
         + _COMMAND_DIAGNOSTIC_CONSTRAINT.check_expression + ")"),
    validate=_validate,
    policy_type=CommandDiagnosticUpgradePolicy,
    error_type=CommandDiagnosticUpgradeError,
    uncertain_type=CommandDiagnosticUpgradeUncertain,
    result_type=CommandDiagnosticUpgradeResult,
    inspection_type=CommandDiagnosticUpgradeInspection,
)


def upgrade_command_diagnostics(connection, plan, *, principal, administration_policy):
    """Require the exact authorized target and apply one transaction."""
    return apply_transition(connection, plan, principal, administration_policy, _TRANSITION)


def inspect_command_diagnostic_upgrade(connection, plan, *, principal, administration_policy):
    """Identify the source or target on an idle connection without changing it."""
    return inspect_transition(connection, plan, principal, administration_policy, _TRANSITION)
