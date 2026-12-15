"""Postgres schema foundation for durable control-plane operations."""

from .command_diagnostic_upgrade import (
    CommandDiagnosticUpgradePolicy, CommandDiagnosticUpgradePlan, CommandDiagnosticUpgradeResult,
    CommandDiagnosticUpgradeInspection, CommandDiagnosticUpgradeError, CommandDiagnosticUpgradeUncertain,
    upgrade_command_diagnostics, inspect_command_diagnostic_upgrade,
)
from .current_health_observation_upgrade import (
    CurrentHealthObservationUpgradePolicy, CurrentHealthObservationUpgradePlan, CurrentHealthObservationUpgradeResult,
    CurrentHealthObservationUpgradeInspection, CurrentHealthObservationUpgradeError, CurrentHealthObservationUpgradeUncertain,
    upgrade_current_health_observations, inspect_current_health_observation_upgrade,
)
from .receipt_scope_capacity_upgrade import (
    ReceiptScopeCapacityUpgradePolicy, ReceiptScopeCapacityUpgradePlan, ReceiptScopeCapacityUpgradeResult,
    ReceiptScopeCapacityUpgradeInspection, ReceiptScopeCapacityUpgradeError, ReceiptScopeCapacityUpgradeUncertain,
    upgrade_receipt_scope_capacity, inspect_receipt_scope_capacity_upgrade,
)
from .workspace_permission_upgrade import (
    WorkspacePermissionUpgradePlan, WorkspacePermissionUpgradeResult,
    WorkspacePermissionUpgradeInspection, WorkspacePermissionUpgradeError,
    WorkspacePermissionUpgradeUncertain, upgrade_workspace_permissions,
    inspect_workspace_permission_upgrade,
)
from .provider_policy_command_upgrade import (
    ProviderPolicyCommandUpgradeError,
    ProviderPolicyCommandUpgradeResult,
    ProviderPolicyCommandUpgradeUncertain,
    upgrade_provider_policy_commands,
)
from control_plane_kit_operations.postgres.schema import (
    PostgresConnection,
    SchemaInstallationError,
    install_schema,
)
from control_plane_kit_operations.postgres.activity_history import (
    PostgresActivityHistoryStore,
)
from control_plane_kit_operations.postgres.execution import PostgresExecutionStore
from control_plane_kit_operations.postgres.failed_run_compensation_store import (
    FailedRunCompensationStore,
)
from control_plane_kit_operations.postgres.failed_run_compensation_attempt_store import (
    FailedRunCompensationAttemptStore,
)
from control_plane_kit_operations.postgres.delegation_signing_key_store import (
    DelegationSigningKeyStore,
)
from control_plane_kit_operations.postgres.graph_store import (
    PostgresGraphTopologyStore,
    PostgresRealizedGraphProjectionStore,
    PostgresWorkspaceStore,
    RealizedGraphProjectionConflict,
)
from control_plane_kit_operations.postgres.gateway_probe_store import GatewayProbeStore
from control_plane_kit_operations.postgres.node_control_attempt_store import (
    NodeControlAttemptStore,
)
from control_plane_kit_operations.postgres.gateway_key_rotation_store import (
    GatewayKeyRotationStore,
)
from control_plane_kit_operations.postgres.image_pull_authority_store import (
    ImagePullAuthorityStore,
)
from control_plane_kit_operations.postgres.ingress_authority_store import (
    GeneratedIngressSecretReferenceStore,
    IngressAuthorityStore,
    IngressResourceStore,
)
from control_plane_kit_operations.postgres.observed_state import (
    PostgresObservedStateStore,
)
from control_plane_kit_operations.postgres.product_store import RegisteredProductStore
from control_plane_kit_operations.postgres.runtime_authority_store import (
    RuntimeAuthorityDeliveryStore,
    RuntimeAuthorityStore,
)
from control_plane_kit_operations.postgres.secret_provider_store import (
    SecretProviderStore,
    SecretReferenceStore,
    SecretUseAuthorizationStore,
)
from control_plane_kit_operations.postgres.stores import PostgresStoreBundle
from control_plane_kit_operations.postgres.provider_policy_command_store import ProviderPolicyCommandStore
from control_plane_kit_operations.postgres.unit_of_work import (
    PostgresConnectionFactory,
    PostgresUnitOfWork,
    TransactionalPostgresConnection,
    UnitOfWorkStateError,
)

__all__ = [
    "CurrentHealthObservationUpgradePolicy", "CurrentHealthObservationUpgradePlan", "CurrentHealthObservationUpgradeResult",
    "CurrentHealthObservationUpgradeInspection", "CurrentHealthObservationUpgradeError", "CurrentHealthObservationUpgradeUncertain",
    "upgrade_current_health_observations", "inspect_current_health_observation_upgrade",
    "CommandDiagnosticUpgradePolicy", "CommandDiagnosticUpgradePlan", "CommandDiagnosticUpgradeResult",
    "CommandDiagnosticUpgradeInspection", "CommandDiagnosticUpgradeError", "CommandDiagnosticUpgradeUncertain",
    "ReceiptScopeCapacityUpgradePolicy", "ReceiptScopeCapacityUpgradePlan", "ReceiptScopeCapacityUpgradeResult",
    "ReceiptScopeCapacityUpgradeInspection", "ReceiptScopeCapacityUpgradeError", "ReceiptScopeCapacityUpgradeUncertain",
    "upgrade_receipt_scope_capacity", "inspect_receipt_scope_capacity_upgrade",
    "upgrade_command_diagnostics", "inspect_command_diagnostic_upgrade",
    "WorkspacePermissionUpgradePlan", "WorkspacePermissionUpgradeResult",
    "WorkspacePermissionUpgradeInspection", "WorkspacePermissionUpgradeError",
    "WorkspacePermissionUpgradeUncertain", "upgrade_workspace_permissions",
    "inspect_workspace_permission_upgrade",
    "ProviderPolicyCommandUpgradeError",
    "ProviderPolicyCommandUpgradeResult",
    "ProviderPolicyCommandUpgradeUncertain",
    "upgrade_provider_policy_commands",
    "PostgresActivityHistoryStore",
    "PostgresExecutionStore",
    "FailedRunCompensationStore",
    "FailedRunCompensationAttemptStore",
    "DelegationSigningKeyStore",
    "ProviderPolicyCommandStore",
    "PostgresGraphTopologyStore",
    "PostgresRealizedGraphProjectionStore",
    "RealizedGraphProjectionConflict",
    "GatewayProbeStore",
    "NodeControlAttemptStore",
    "GatewayKeyRotationStore",
    "ImagePullAuthorityStore",
    "GeneratedIngressSecretReferenceStore",
    "IngressAuthorityStore",
    "IngressResourceStore",
    "PostgresObservedStateStore",
    "PostgresConnection",
    "PostgresConnectionFactory",
    "PostgresStoreBundle",
    "PostgresUnitOfWork",
    "PostgresWorkspaceStore",
    "RegisteredProductStore",
    "RuntimeAuthorityStore",
    "RuntimeAuthorityDeliveryStore",
    "SecretProviderStore",
    "SecretReferenceStore",
    "SecretUseAuthorizationStore",
    "SchemaInstallationError",
    "TransactionalPostgresConnection",
    "UnitOfWorkStateError",
    "install_schema",
]
