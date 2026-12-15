"""Install standalone observation storage only on the explicitly authorized catalog."""
from dataclasses import dataclass
from importlib.resources import files

from ._receipt_schema_transition import (
    ReceiptSchemaTransition, ReceiptUpgradeError, ReceiptUpgradeInspection, ReceiptUpgradePlan,
    ReceiptUpgradePolicy, ReceiptUpgradeResult, apply_transition, inspect_transition, validate_receipt_rows,
)
from .current_schema_contract import (
    RECEIPT_SCOPE_CAPACITY_TARGET_CONTRACT as SOURCE, RECEIPT_SCOPE_CAPACITY_TARGET_SHA256 as SOURCE_SHA256,
    CURRENT_HEALTH_OBSERVATION_CONTRACT as TARGET, CURRENT_HEALTH_OBSERVATION_SHA256 as TARGET_SHA256,
)
from .receipt_scope_capacity_upgrade import validate_all_command_receipts


class CurrentHealthObservationUpgradeError(ReceiptUpgradeError):
    label = "current health observation upgrade"


class CurrentHealthObservationUpgradeUncertain(CurrentHealthObservationUpgradeError):
    """Transaction exit was not acknowledged. Inspect using a fresh connection."""


@dataclass(frozen=True)
class CurrentHealthObservationUpgradePlan(ReceiptUpgradePlan):
    source_contract_sha256: str = SOURCE_SHA256
    target_contract_sha256: str = TARGET_SHA256
    domain = "cpk.current-health-observation-upgrade.v1"
    error_type = CurrentHealthObservationUpgradeError


@dataclass(frozen=True)
class CurrentHealthObservationUpgradePolicy(ReceiptUpgradePolicy):
    plan_type = CurrentHealthObservationUpgradePlan
    error_type = CurrentHealthObservationUpgradeError


@dataclass(frozen=True)
class CurrentHealthObservationUpgradeResult(ReceiptUpgradeResult):
    """The verified schema transition and its transaction disposition."""


@dataclass(frozen=True)
class CurrentHealthObservationUpgradeInspection(ReceiptUpgradeInspection):
    """The observed catalog under one authorized plan."""


def _validate(connection, state, plan):
    installation = connection.execute("SELECT installation_id FROM cpk_workspace_permission_installation WHERE singleton").fetchone()
    if installation is not None and installation[0] != plan.installation_id:
        raise CurrentHealthObservationUpgradeError("target-mismatch")
    validate_receipt_rows(connection)
    validate_all_command_receipts(connection)
    if state == "target":
        from .current_health_observation_store import validate_current_health_observations
        validate_current_health_observations(connection)


_TRANSITION = ReceiptSchemaTransition(
    SOURCE, TARGET, files(__package__).joinpath("current_health_observation_schema.sql").read_text("utf-8"),
    _validate, CurrentHealthObservationUpgradePolicy, CurrentHealthObservationUpgradeError,
    CurrentHealthObservationUpgradeUncertain, CurrentHealthObservationUpgradeResult,
    CurrentHealthObservationUpgradeInspection,
)


def upgrade_current_health_observations(connection, plan, *, principal, administration_policy):
    return apply_transition(connection, plan, principal, administration_policy, _TRANSITION)


def inspect_current_health_observation_upgrade(connection, plan, *, principal, administration_policy):
    return inspect_transition(connection, plan, principal, administration_policy, _TRANSITION)
