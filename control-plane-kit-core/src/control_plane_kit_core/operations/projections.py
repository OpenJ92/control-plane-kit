"""Pure operator read projection contracts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Mapping

from control_plane_kit_core.operations.http import HttpAuthScope, HttpOperationSafety
from control_plane_kit_core.operations.services import ControlPlaneServiceRole


class InvalidReadProjectionContract(ValueError):
    """Raised when read projection contract data is incoherent."""


class ReadProjectionKind(StrEnum):
    """Closed operator read projection identities."""

    WORKSPACE = "workspace"
    WORKSPACES = "workspaces"
    PROVIDER_POLICY_COMMAND = "provider-policy-command"
    PROVIDER_POLICY_GRANT = "provider-policy-grant"
    PROVIDER_POLICY_GRANTS = "provider-policy-grants"
    WORKSPACE_PERMISSIONS = "workspace-permissions"
    WORKSPACE_PERMISSION = "workspace-permission"
    WORKSPACE_PERMISSION_HISTORY = "workspace-permission-history"
    MANAGED_RUNTIME_ASSIGNMENTS = "managed-runtime-assignments"
    MANAGED_RUNTIME_ASSIGNMENT = "managed-runtime-assignment"
    MANAGED_RUNTIME_ASSIGNMENT_HISTORY = "managed-runtime-assignment-history"
    RECEIVER_AUTHORING_CONTEXT = "receiver-authoring-context"
    CURRENT_GRAPH = "current-graph"
    DESIRED_GRAPH = "desired-graph"
    OPERATOR_GRAPH = "operator-graph"
    DESIRED_TOPOLOGY_DRAFTS = "desired-topology-drafts"
    DESIRED_TOPOLOGY_DRAFT_REVISIONS = "desired-topology-draft-revisions"
    DESIRED_TOPOLOGY_DRAFT_REVISION_METADATA = "desired-topology-draft-revision-metadata"
    DESIRED_TOPOLOGY_DRAFT_REVISION = "desired-topology-draft-revision"
    DESIRED_TOPOLOGY_DRAFT_REVISION_PREPARATIONS = "desired-topology-draft-revision-preparations"
    DESIRED_TOPOLOGY_DRAFT_REVISION_ATTEMPTS = "desired-topology-draft-revision-attempts"
    OPERATOR_OVERVIEW = "operator-overview"
    ACTIVITY_TIMELINE = "activity-timeline"
    OPEN_SESSIONS = "open-sessions"
    SESSION_DETAIL = "session-detail"
    SESSION_ACTIONS = "session-actions"
    SESSION_PLANS = "session-plans"
    SESSION_APPROVALS = "session-approvals"
    RUN_EVENTS = "run-events"
    RUN_GRAPH = "run-graph"
    PLAN_RUNS = "plan-runs"
    PLAN_DETAIL = "plan-detail"
    APPROVAL_DETAIL = "approval-detail"
    PENDING_APPROVALS = "pending-approvals"
    OBSERVED_STATE = "observed-state"
    CONTROL_SURFACE = "control-surface"
    RUNTIME_AUTHORITIES = "runtime-authorities"
    RUNTIME_AUTHORITY_DETAIL = "runtime-authority-detail"
    RUNTIME_AUTHORITY_DELIVERIES = "runtime-authority-deliveries"
    RUNTIME_AUTHORITY_DELIVERY_DETAIL = "runtime-authority-delivery-detail"
    INGRESS_AUTHORITIES = "ingress-authorities"
    INGRESS_AUTHORITY_DETAIL = "ingress-authority-detail"
    REGISTERED_PRODUCTS = "registered-products"
    REGISTERED_PRODUCT_DETAIL = "registered-product-detail"
    EXECUTION_LEASE_RENEWAL = "execution-lease-renewal"
    CURRENT_HEALTH_OBSERVATION = "current-health-observation"
    EXECUTION_LEASE_RENEWAL_RECEIPT = "execution-lease-renewal-receipt"
    HEALTH_REOBSERVATION = "health-reobservation"
    PREPARED_REPLACEMENT_HANDOFF = "prepared-replacement-handoff"
    PRODUCT_TOPOLOGY_PREVIEW = "product-topology-preview"
    SECRET_PROVIDERS = "secret-providers"
    SECRET_PROVIDER_DETAIL = "secret-provider-detail"
    SECRET_REFERENCES = "secret-references"
    SECRET_REFERENCE_DETAIL = "secret-reference-detail"
    DELEGATION_KEYS = "delegation-keys"
    DELEGATION_KEY_GENERATION = "delegation-key-generation"
    SECRET_MATERIAL_PROVISION = "secret-material-provision"
    GATEWAY_VERIFIER_CONFIGURATION = "gateway-verifier-configuration"
    WORKLOAD_VERIFIER_CONFIGURATION = "workload-verifier-configuration"
    GATEWAY_PROBE_DETAIL = "gateway-probe-detail"
    GATEWAY_PROBE_TIMELINE = "gateway-probe-timeline"


class ReadProjectionPolicy(StrEnum):
    """Closed projection redaction and evidence policy."""

    REDACTED_PRODUCT_DIRECTORY = "redacted-product-directory"
    REDACTED_HANDOFF_PROPOSAL = "redacted-handoff-proposal"
    PUBLIC_PRODUCT_TOPOLOGY_PROPOSAL = "public-product-topology-proposal"
    REDACTED_WORKSPACE = "redacted-workspace"
    AUTHORIZED_WORKSPACE_INVENTORY = "authorized-workspace-inventory"
    AUTHORIZED_WORKSPACE_ADMINISTRATION = "authorized-workspace-administration"
    AUTHORIZED_PROVIDER_POLICY_ADMINISTRATION = (
        "authorized-provider-policy-administration"
    )
    CONFIGURATION_ARTIFACT_METADATA = "configuration-artifact-metadata"
    REDACTED_GRAPH_DESCRIPTOR = "redacted-graph-descriptor"
    REDACTED_OPERATOR_OVERVIEW = "redacted-operator-overview"
    REDACTED_CONTROL_SURFACE = "redacted-control-surface"
    REDACTED_PAGED_HISTORY = "redacted-paged-history"
    REDACTED_RUN_EVIDENCE = "redacted-run-evidence"
    PINNED_PLAN_AND_RECOVERY = "pinned-plan-and-recovery"
    OBSERVED_STATE_EVIDENCE = "observed-state-evidence"
    REDACTED_RUNTIME_AUTHORITY = "redacted-runtime-authority"
    REDACTED_RUNTIME_AUTHORITY_DELIVERY = "redacted-runtime-authority-delivery"
    REDACTED_INGRESS_AUTHORITY = "redacted-ingress-authority"
    REDACTED_SECRET_PROVIDER = "redacted-secret-provider"
    REDACTED_SECRET_REFERENCE = "redacted-secret-reference"
    REDACTED_DELEGATION_KEY = "redacted-delegation-key"
    REDACTED_CURRENT_HEALTH_RECEIPT = "redacted-current-health-receipt"
    AUTHORIZED_LEASE_RENEWAL_RECEIPT = "authorized-lease-renewal-receipt"
    AUTHORIZED_GENERATION_RECEIPT = "authorized-generation-receipt"
    AUTHORIZED_PROVISION_RECEIPT = "authorized-provision-receipt"
    PUBLIC_GATEWAY_VERIFIER_CONFIGURATION = "public-gateway-verifier-configuration"
    PUBLIC_WORKLOAD_VERIFIER_CONFIGURATION = "public-workload-verifier-configuration"
    PUBLIC_RECEIVER_AUTHORING_CONTEXT = "public-receiver-authoring-context"
    DELEGATED_GATEWAY_PROBE_EVIDENCE = "delegated-gateway-probe-evidence"


@dataclass(frozen=True)
class ReadProjectionContract:
    """One read projection boundary without a read-service callback."""

    operation_id: str
    kind: ReadProjectionKind
    service_role: ControlPlaneServiceRole
    response_schema: str
    policy: ReadProjectionPolicy
    auth_scope: HttpAuthScope
    safety: HttpOperationSafety
    # Scopes the target to a workspace; authority still follows auth_scope and
    # the owner policy. This flag alone does not require ordinary membership.
    requires_workspace_scope: bool
    paged: bool
    max_page_size: int | None = None

    def __post_init__(self) -> None:
        _validate_identity(self.operation_id, "operation_id")
        if not isinstance(self.kind, ReadProjectionKind):
            raise InvalidReadProjectionContract(
                "kind must be ReadProjectionKind"
            )
        if not isinstance(self.service_role, ControlPlaneServiceRole):
            raise InvalidReadProjectionContract(
                "service_role must be ControlPlaneServiceRole"
            )
        _validate_identity(self.response_schema, "response_schema")
        if not isinstance(self.policy, ReadProjectionPolicy):
            raise InvalidReadProjectionContract(
                "policy must be ReadProjectionPolicy"
            )
        if not isinstance(self.auth_scope, HttpAuthScope):
            raise InvalidReadProjectionContract("auth_scope must be HttpAuthScope")
        if (self.service_role, self.auth_scope) not in {
            (ControlPlaneServiceRole.READS, HttpAuthScope.READ),
            (ControlPlaneServiceRole.AUTHORIZATION, HttpAuthScope.ADMIN),
        }:
            raise InvalidReadProjectionContract(
                "read projections require reads/read or authorization/admin"
            )
        if self.safety is not HttpOperationSafety.READ_ONLY:
            raise InvalidReadProjectionContract("read projections must be read-only")
        _validate_bool(self.requires_workspace_scope, "requires_workspace_scope")
        _validate_bool(self.paged, "paged")
        if self.paged:
            if (
                not isinstance(self.max_page_size, int)
                or self.max_page_size < 1
                or self.max_page_size > 500
            ):
                raise InvalidReadProjectionContract(
                    "paged projections require bounded max_page_size"
                )
        elif self.max_page_size is not None:
            raise InvalidReadProjectionContract(
                "unpaged projections must not declare max_page_size"
            )

    def descriptor(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "kind": self.kind.value,
            "service_role": self.service_role.value,
            "response_schema": self.response_schema,
            "policy": self.policy.value,
            "auth_scope": self.auth_scope.value,
            "safety": self.safety.value,
            "requires_workspace_scope": self.requires_workspace_scope,
            "paged": self.paged,
            "max_page_size": self.max_page_size,
        }

    @classmethod
    def from_descriptor(
        cls,
        value: Mapping[str, object],
    ) -> "ReadProjectionContract":
        if set(value) != {
            "operation_id",
            "kind",
            "service_role",
            "response_schema",
            "policy",
            "auth_scope",
            "safety",
            "requires_workspace_scope",
            "paged",
            "max_page_size",
        }:
            raise InvalidReadProjectionContract(
                "read projection descriptor has unexpected keys"
            )
        try:
            return cls(
                operation_id=_text(value["operation_id"], "operation_id"),
                kind=ReadProjectionKind(_text(value["kind"], "kind")),
                service_role=ControlPlaneServiceRole(
                    _text(value["service_role"], "service_role")
                ),
                response_schema=_text(value["response_schema"], "response_schema"),
                policy=ReadProjectionPolicy(_text(value["policy"], "policy")),
                auth_scope=HttpAuthScope(_text(value["auth_scope"], "auth_scope")),
                safety=HttpOperationSafety(_text(value["safety"], "safety")),
                requires_workspace_scope=_bool(
                    value["requires_workspace_scope"],
                    "requires_workspace_scope",
                ),
                paged=_bool(value["paged"], "paged"),
                max_page_size=_optional_int(
                    value["max_page_size"],
                    "max_page_size",
                ),
            )
        except ValueError as error:
            raise InvalidReadProjectionContract(str(error)) from error


@dataclass(frozen=True)
class ReadProjectionSet:
    """Closed read projection vocabulary for operator-facing adapters."""

    projections: tuple[ReadProjectionContract, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.projections, tuple) or not all(
            isinstance(projection, ReadProjectionContract)
            for projection in self.projections
        ):
            raise InvalidReadProjectionContract(
                "projections must be ReadProjectionContract values"
            )
        _reject_duplicates(
            "operation_id",
            (projection.operation_id for projection in self.projections),
        )
        _reject_duplicates("kind", (projection.kind for projection in self.projections))
        expected = {
            definition.operation_id
            for definition in _CANONICAL_PROJECTIONS
        }
        if {projection.operation_id for projection in self.projections} != expected:
            raise InvalidReadProjectionContract(
                "read projection set must cover the canonical projections"
            )
        ordered = tuple(
            sorted(self.projections, key=lambda projection: projection.operation_id)
        )
        object.__setattr__(self, "projections", ordered)

    def projection(self, operation_id: str) -> ReadProjectionContract:
        _validate_identity(operation_id, "operation_id")
        for projection in self.projections:
            if projection.operation_id == operation_id:
                return projection
        raise InvalidReadProjectionContract(
            f"unknown operation_id {operation_id!r}"
        )

    def descriptor(self) -> dict[str, object]:
        return {
            "kind": "operator-read-projection-set",
            "projections": [
                projection.descriptor() for projection in self.projections
            ],
        }

    @classmethod
    def from_descriptor(
        cls,
        value: Mapping[str, object],
    ) -> "ReadProjectionSet":
        if set(value) != {"kind", "projections"}:
            raise InvalidReadProjectionContract(
                "read projection set descriptor has unexpected keys"
            )
        if value["kind"] != "operator-read-projection-set":
            raise InvalidReadProjectionContract(
                "read projection set descriptor has wrong kind"
            )
        projections = value["projections"]
        if not isinstance(projections, list):
            raise InvalidReadProjectionContract("projections must be a list")
        return cls(
            tuple(
                ReadProjectionContract.from_descriptor(
                    _mapping(projection, "projection")
                )
                for projection in projections
            )
        )


def canonical_operator_read_projection_set() -> ReadProjectionSet:
    """Return the pure operator read projection contract."""

    return ReadProjectionSet(
        tuple(
            ReadProjectionContract(
                operation_id=definition.operation_id,
                kind=definition.kind,
                service_role=definition.service_role,
                response_schema=definition.response_schema,
                policy=definition.policy,
                auth_scope=definition.auth_scope,
                safety=HttpOperationSafety.READ_ONLY,
                requires_workspace_scope=definition.requires_workspace_scope,
                paged=definition.paged,
                max_page_size=definition.max_page_size,
            )
            for definition in _CANONICAL_PROJECTIONS
        )
    )


@dataclass(frozen=True)
class _ProjectionDefinition:
    operation_id: str
    kind: ReadProjectionKind
    response_schema: str
    policy: ReadProjectionPolicy
    paged: bool = False
    max_page_size: int | None = None
    service_role: ControlPlaneServiceRole = ControlPlaneServiceRole.READS
    auth_scope: HttpAuthScope = HttpAuthScope.READ
    requires_workspace_scope: bool = True


_CANONICAL_PROJECTIONS = (
    _ProjectionDefinition("read.workspaces", ReadProjectionKind.WORKSPACES,
        "WorkspaceInventoryPage", ReadProjectionPolicy.AUTHORIZED_WORKSPACE_INVENTORY,
        paged=True, max_page_size=100, requires_workspace_scope=False),
    *tuple(
        _ProjectionDefinition(
            "read." + kind.value,
            kind,
            schema,
            ReadProjectionPolicy.AUTHORIZED_PROVIDER_POLICY_ADMINISTRATION,
            paged=paged,
            max_page_size=100 if paged else None,
            service_role=ControlPlaneServiceRole.AUTHORIZATION,
            auth_scope=HttpAuthScope.ADMIN,
            requires_workspace_scope=False,
        )
        for kind, schema, paged in (
            (
                ReadProjectionKind.PROVIDER_POLICY_COMMAND,
                "ProviderPolicyCommandRecordResponse",
                False,
            ),
            (
                ReadProjectionKind.PROVIDER_POLICY_GRANT,
                "ProviderPolicyGrantReadResponse",
                False,
            ),
            (
                ReadProjectionKind.PROVIDER_POLICY_GRANTS,
                "ProviderPolicyGrantPageResponse",
                True,
            ),
        )
    ),
    *tuple(_ProjectionDefinition(
        "read." + kind.value, kind, schema,
        ReadProjectionPolicy.AUTHORIZED_WORKSPACE_ADMINISTRATION,
        paged=paged, max_page_size=10 if paged else None,
        service_role=ControlPlaneServiceRole.AUTHORIZATION,
        auth_scope=HttpAuthScope.ADMIN,
    ) for kind, schema, paged in (
        (ReadProjectionKind.WORKSPACE_PERMISSIONS, "WorkspacePermissionPage", True),
        (ReadProjectionKind.WORKSPACE_PERMISSION, "WorkspacePermissionRecord", False),
        (ReadProjectionKind.WORKSPACE_PERMISSION_HISTORY, "WorkspacePermissionPage", True),
        (ReadProjectionKind.MANAGED_RUNTIME_ASSIGNMENTS, "ManagedRuntimeAssignmentPage", True),
        (ReadProjectionKind.MANAGED_RUNTIME_ASSIGNMENT, "ManagedRuntimeAssignment", False),
        (ReadProjectionKind.MANAGED_RUNTIME_ASSIGNMENT_HISTORY, "ManagedRuntimeAssignmentPage", True),
    )),
    _ProjectionDefinition(
        "read.secret-material-provision", ReadProjectionKind.SECRET_MATERIAL_PROVISION,
        "ProvisionedSecretMaterialReceipt", ReadProjectionPolicy.AUTHORIZED_PROVISION_RECEIPT,
    ),
    _ProjectionDefinition(
        "read.delegation-key-generation", ReadProjectionKind.DELEGATION_KEY_GENERATION,
        "GeneratedDelegationKeyReceipt", ReadProjectionPolicy.AUTHORIZED_GENERATION_RECEIPT,
    ),
    _ProjectionDefinition("read.products", ReadProjectionKind.REGISTERED_PRODUCTS, "RegisteredProductsReadResponse", ReadProjectionPolicy.REDACTED_PRODUCT_DIRECTORY, paged=True, max_page_size=100),
    _ProjectionDefinition("read.product-detail", ReadProjectionKind.REGISTERED_PRODUCT_DETAIL, "RegisteredProductDetailReadResponse", ReadProjectionPolicy.REDACTED_PRODUCT_DIRECTORY),
    _ProjectionDefinition(
        "read.execution-lease-renewal", ReadProjectionKind.EXECUTION_LEASE_RENEWAL,
        "ExecutionLeaseRenewalProposal", ReadProjectionPolicy.REDACTED_HANDOFF_PROPOSAL,
    ),
    _ProjectionDefinition(
        "read.execution-lease-renewal-receipt", ReadProjectionKind.EXECUTION_LEASE_RENEWAL_RECEIPT,
        "ExecutionLeaseRenewalReceipt", ReadProjectionPolicy.AUTHORIZED_LEASE_RENEWAL_RECEIPT,
    ),
    _ProjectionDefinition(
        "read.current-health-observation", ReadProjectionKind.CURRENT_HEALTH_OBSERVATION,
        "CurrentHealthObservationReceipt", ReadProjectionPolicy.REDACTED_CURRENT_HEALTH_RECEIPT,
    ),
    _ProjectionDefinition("read.health-reobservation", ReadProjectionKind.HEALTH_REOBSERVATION,
        "HealthReobservationProposal", ReadProjectionPolicy.REDACTED_HANDOFF_PROPOSAL),
    _ProjectionDefinition("read.prepared-replacement-handoff", ReadProjectionKind.PREPARED_REPLACEMENT_HANDOFF,
        "PreparedReplacementHandoffProposal", ReadProjectionPolicy.REDACTED_HANDOFF_PROPOSAL),
    _ProjectionDefinition("read.product-topology-preview", ReadProjectionKind.PRODUCT_TOPOLOGY_PREVIEW,
        "ProductTopologyPreviewResponse", ReadProjectionPolicy.PUBLIC_PRODUCT_TOPOLOGY_PROPOSAL),
    _ProjectionDefinition(
        "read.receiver-authoring-context",
        ReadProjectionKind.RECEIVER_AUTHORING_CONTEXT,
        "ReceiverAuthoringContextReadResponse",
        ReadProjectionPolicy.PUBLIC_RECEIVER_AUTHORING_CONTEXT,
    ),
    _ProjectionDefinition(
        "read.delegation-keys",
        ReadProjectionKind.DELEGATION_KEYS,
        "DelegationSigningKeyCollectionReadResponse",
        ReadProjectionPolicy.REDACTED_DELEGATION_KEY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.gateway-verifier-configuration",
        ReadProjectionKind.GATEWAY_VERIFIER_CONFIGURATION,
        "GatewayVerifierConfigurationReadResponse",
        ReadProjectionPolicy.PUBLIC_GATEWAY_VERIFIER_CONFIGURATION,
    ),
    _ProjectionDefinition(
        "read.workload-verifier-configuration",
        ReadProjectionKind.WORKLOAD_VERIFIER_CONFIGURATION,
        "WorkloadVerifierConfigurationReadResponse",
        ReadProjectionPolicy.PUBLIC_WORKLOAD_VERIFIER_CONFIGURATION,
    ),
    _ProjectionDefinition(
        "read.gateway-probe-detail",
        ReadProjectionKind.GATEWAY_PROBE_DETAIL,
        "GatewayProbeDetailReadResponse",
        ReadProjectionPolicy.DELEGATED_GATEWAY_PROBE_EVIDENCE,
    ),
    _ProjectionDefinition(
        "read.gateway-probe-timeline",
        ReadProjectionKind.GATEWAY_PROBE_TIMELINE,
        "GatewayProbeTimelineReadResponse",
        ReadProjectionPolicy.DELEGATED_GATEWAY_PROBE_EVIDENCE,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.approval-detail",
        ReadProjectionKind.APPROVAL_DETAIL,
        "ApprovalDetailReadResponse",
        ReadProjectionPolicy.PINNED_PLAN_AND_RECOVERY,
    ),
    _ProjectionDefinition(
        "read.activity-timeline",
        ReadProjectionKind.ACTIVITY_TIMELINE,
        "ActivityTimelineReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.control-surface",
        ReadProjectionKind.CONTROL_SURFACE,
        "ControlSurfaceReadResponse",
        ReadProjectionPolicy.REDACTED_CONTROL_SURFACE,
    ),
    _ProjectionDefinition(
        "read.current-graph",
        ReadProjectionKind.CURRENT_GRAPH,
        "GraphReadResponse",
        ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
    ),
    _ProjectionDefinition(
        "read.desired-graph",
        ReadProjectionKind.DESIRED_GRAPH,
        "GraphReadResponse",
        ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
    ),
    _ProjectionDefinition(
        "read.ingress-authorities",
        ReadProjectionKind.INGRESS_AUTHORITIES,
        "IngressAuthorityCollectionReadResponse",
        ReadProjectionPolicy.REDACTED_INGRESS_AUTHORITY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.ingress-authority-detail",
        ReadProjectionKind.INGRESS_AUTHORITY_DETAIL,
        "IngressAuthorityDetailReadResponse",
        ReadProjectionPolicy.REDACTED_INGRESS_AUTHORITY,
    ),
    _ProjectionDefinition(
        "read.observed-state",
        ReadProjectionKind.OBSERVED_STATE,
        "ObservedStateReadResponse",
        ReadProjectionPolicy.OBSERVED_STATE_EVIDENCE,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.run-graph",
        ReadProjectionKind.RUN_GRAPH,
        "RunGraphReadResponse",
        ReadProjectionPolicy.REDACTED_RUN_EVIDENCE,
    ),
    _ProjectionDefinition(
        "read.run-events",
        ReadProjectionKind.RUN_EVENTS,
        "RunEventsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.runtime-authorities",
        ReadProjectionKind.RUNTIME_AUTHORITIES,
        "RuntimeAuthorityCollectionReadResponse",
        ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.runtime-authority-detail",
        ReadProjectionKind.RUNTIME_AUTHORITY_DETAIL,
        "RuntimeAuthorityDetailReadResponse",
        ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY,
    ),
    _ProjectionDefinition(
        "read.runtime-authority-deliveries",
        ReadProjectionKind.RUNTIME_AUTHORITY_DELIVERIES,
        "RuntimeAuthorityDeliveryCollectionReadResponse",
        ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY_DELIVERY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.runtime-authority-delivery-detail",
        ReadProjectionKind.RUNTIME_AUTHORITY_DELIVERY_DETAIL,
        "RuntimeAuthorityDeliveryDetailReadResponse",
        ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY_DELIVERY,
    ),
    _ProjectionDefinition(
        "read.secret-providers",
        ReadProjectionKind.SECRET_PROVIDERS,
        "SecretProviderCollectionReadResponse",
        ReadProjectionPolicy.REDACTED_SECRET_PROVIDER,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.secret-provider-detail",
        ReadProjectionKind.SECRET_PROVIDER_DETAIL,
        "SecretProviderDetailReadResponse",
        ReadProjectionPolicy.REDACTED_SECRET_PROVIDER,
    ),
    _ProjectionDefinition(
        "read.secret-references",
        ReadProjectionKind.SECRET_REFERENCES,
        "SecretReferenceCollectionReadResponse",
        ReadProjectionPolicy.REDACTED_SECRET_REFERENCE,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.secret-reference-detail",
        ReadProjectionKind.SECRET_REFERENCE_DETAIL,
        "SecretReferenceDetailReadResponse",
        ReadProjectionPolicy.REDACTED_SECRET_REFERENCE,
    ),
    _ProjectionDefinition(
        "read.open-sessions",
        ReadProjectionKind.OPEN_SESSIONS,
        "OpenSessionsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.operator-graph",
        ReadProjectionKind.OPERATOR_GRAPH,
        "OperatorGraphReadResponse",
        ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
    ),
    _ProjectionDefinition(
        "read.desired-topology-drafts",
        ReadProjectionKind.DESIRED_TOPOLOGY_DRAFTS,
        "DesiredTopologyDraftsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.desired-topology-draft-revision-preparations",
        ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISION_PREPARATIONS,
        "DesiredTopologyDraftRevisionPreparationsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=10,
    ),
    _ProjectionDefinition(
        "read.desired-topology-draft-revision-attempts",
        ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISION_ATTEMPTS,
        "DesiredTopologyDraftRevisionAttemptsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=10,
    ),
    _ProjectionDefinition(
        "read.desired-topology-draft-revisions",
        ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISIONS,
        "DesiredTopologyDraftRevisionsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.desired-topology-draft-revision",
        ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISION,
        "DesiredTopologyDraftRevisionReadResponse",
        ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
        paged=False,
        max_page_size=None,
    ),
    _ProjectionDefinition(
        "read.desired-topology-draft-revision-metadata",
        ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISION_METADATA,
        "DesiredTopologyDraftRevisionMetadataReadResponse",
        ReadProjectionPolicy.CONFIGURATION_ARTIFACT_METADATA,
        paged=False,
        max_page_size=None,
    ),
    _ProjectionDefinition(
        "read.operator-overview",
        ReadProjectionKind.OPERATOR_OVERVIEW,
        "OperatorOverviewReadResponse",
        ReadProjectionPolicy.REDACTED_OPERATOR_OVERVIEW,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.pending-approvals",
        ReadProjectionKind.PENDING_APPROVALS,
        "PendingApprovalsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.plan-detail",
        ReadProjectionKind.PLAN_DETAIL,
        "PlanDetailReadResponse",
        ReadProjectionPolicy.PINNED_PLAN_AND_RECOVERY,
    ),
    _ProjectionDefinition(
        "read.session-actions",
        ReadProjectionKind.SESSION_ACTIONS,
        "SessionActionsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.session-approvals",
        ReadProjectionKind.SESSION_APPROVALS,
        "SessionApprovalsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.session-plans",
        ReadProjectionKind.SESSION_PLANS,
        "SessionPlansReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.plan-runs",
        ReadProjectionKind.PLAN_RUNS,
        "PlanRunsReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
        paged=True,
        max_page_size=100,
    ),
    _ProjectionDefinition(
        "read.session-detail",
        ReadProjectionKind.SESSION_DETAIL,
        "SessionDetailReadResponse",
        ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
    ),
    _ProjectionDefinition(
        "read.workspace",
        ReadProjectionKind.WORKSPACE,
        "WorkspaceReadResponse",
        ReadProjectionPolicy.REDACTED_WORKSPACE,
    ),
)


def _reject_duplicates(field: str, values: object) -> None:
    sequence = tuple(values)
    if len(sequence) != len(set(sequence)):
        raise InvalidReadProjectionContract(f"{field} values must be unique")


def _validate_identity(value: str, field: str) -> None:
    if not isinstance(value, str) or not value:
        raise InvalidReadProjectionContract(f"{field} must be non-empty text")
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    if any(character not in allowed for character in value):
        raise InvalidReadProjectionContract(
            f"{field} must contain only letters, numbers, dots, dashes, or underscores"
        )


def _validate_bool(value: object, field: str) -> None:
    if type(value) is not bool:
        raise InvalidReadProjectionContract(f"{field} must be bool")


def _text(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidReadProjectionContract(f"{field} must be text")
    return value


def _bool(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise InvalidReadProjectionContract(f"{field} must be bool")
    return value


def _optional_int(value: object, field: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int):
        raise InvalidReadProjectionContract(f"{field} must be int")
    return value


def _mapping(value: object, field: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise InvalidReadProjectionContract(f"{field} must be a descriptor")
    return value
