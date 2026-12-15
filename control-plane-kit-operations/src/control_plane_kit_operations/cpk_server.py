"""Operations-backed application services for the cpk-server wrapper."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
import json
import re
from uuid import uuid4
from typing import Any, Callable, Mapping, Protocol

from control_plane_kit_core.identity import (
    AuthenticatedPrincipal,
    IdentityContractError,
    PrincipalIdentity,
    PrincipalKind,
    TrustedCommandContext,
)
from control_plane_kit_core.gateway_delegation import (
    GatewayProbeAccessPath,
    GatewayProbeCommandKind,
    GatewayProbeRequest,
)
from control_plane_kit_core.delegation_keys import (
    DelegationKeyAlgorithm,
    DelegationKeyPurpose,
    DelegationPublicKey,
)
from control_plane_kit_core.runtime_effects import GatewayTargetId
from control_plane_kit_core.operations import (
    ControlPlaneServiceRole, operator_command_http_routes, operator_read_http_routes,
)
from control_plane_kit_core.operations.commands import OperatorCommandKind
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.provider_policy import (
    ProviderPolicyCommandResult,
    ProviderPolicyCoordinate,
    ProviderPolicyErrorCode,
    ProviderPolicyFailure,
    ProviderPolicyGrantPage,
    ProviderPolicyGrantRead,
    ProviderPolicyGrantRecord,
    ProviderPolicyIntentMode,
    ProviderPolicyListRequest,
    ProviderPolicyReadRequest,
)
from control_plane_kit_core.secret_selections import (
    SecretVersionSelection, secret_selections_from_descriptor,
)
from control_plane_kit_core.public_ingress import IngressAuthorityReference
from control_plane_kit_core.runtime_authority import (
    RuntimeAuthorityAccessDeliveryCodec,
    RuntimeAuthorityReference,
)
from control_plane_kit_core.runtime_effects import ImagePullAuthority
from control_plane_kit_core.products import ProductDescriptorCodec, ProductDescriptorError
from control_plane_kit_core.secrets import (
    SecretProviderEndpointReference,
    SecretProviderId,
    SecretReference,
    SecretUseIntent,
)
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC, GraphDescriptorError
from control_plane_kit_core.types import RuntimeKind

from control_plane_kit_operations.admission import (
    ExecutionAdmissionCommandService,
    ExternalReadinessAttestation,
    RequestPlanExecution,
)
from control_plane_kit_operations.product_topology_authoring import (
    ProductTopologyAuthoringError, ProductTopologyAuthoringService, public_json_bytes,
)
from control_plane_kit_operations.advancement import (
    AdvanceCurrentGraph,
    CurrentGraphAdvancementCommandService,
    CurrentGraphAdvancementFailure,
    CurrentGraphAdvancementResult,
)
from control_plane_kit_operations.approvals import (
    ApprovalCommandService,
    DecideApproval,
    RequestApproval,
)
from control_plane_kit_operations.provider_policy_commands import (
    GrantProviderPolicy,
    ProviderPolicyAdministrationDenied,
    ProviderPolicyAdministrationPolicy,
    ProviderPolicyCommandConflict,
    ProviderPolicyCommandError,
    ProviderPolicyCommandNotFound,
    ProviderPolicyCommandRecord,
    ProviderPolicyCommandService,
    ProviderPolicyCommandUnavailable,
    ProviderPolicyInvocationContext,
    ProviderPolicyOutcomeObservation,
    ReconcileProviderPolicy,
    RevokeProviderPolicy,
)
from control_plane_kit_operations.provider_policy_reads import (
    ProviderPolicyCurrentReadService,
)
from control_plane_kit_operations.coordinator import (
    ExecuteActivityRun, ExecuteManagedActivityRun, ExecutionCommandPreparationFailure,
    ExecutionCoordinator, ReobserveConnectorConnection,
)
from control_plane_kit_operations.secret_material_provision_commands import (
    SecretMaterialProvisionCommandService, ProvisionCommandUnavailable, ProvisionRequestConflict,
)
from control_plane_kit_operations.secret_material_provision_attempts import (
    ProvisionAttemptAuthorizationDenied, ProvisionAttemptConflict, ProvisionAttemptError,
)
from control_plane_kit_operations.delegation_key_generation_commands import (
    DelegationKeyGenerationCommandService, GenerateDelegationKeyCommand,
    ReconcileDelegationKeyGenerationCommand, GenerationCommandUnavailable,
)
from control_plane_kit_operations.delegation_key_generation_attempts import (
    GenerationAttemptAuthorizationDenied, GenerationAttemptConflict,
    GenerationAttemptError, GenerationAttemptNotFound,
)
from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.ingress_authorities import (
    CloudflareZoneIngressAuthority,
    IngressAuthorityAuthorizationDenied,
    IngressAuthorityRegistrationError,
    IngressAuthorityRegistrationService,
    RegisterIngressAuthorityCommand,
    RegisteredIngressAuthority,
    RevokeIngressAuthorityCommand,
)
from control_plane_kit_operations.gateway_probes import (
    GatewayProbeAuthorizationDenied,
    GatewayProbeCommandService,
    GatewayProbeConflict,
    GatewayProbeError,
    GatewayProbeNotFound,
    RequestGatewayProbe,
)
from control_plane_kit_operations.delegation_signing_keys import (
    ActivateDelegationSigningKeyCommand,
    DelegationSigningKeyAuthorizationDenied,
    DelegationSigningKeyConflict,
    DelegationSigningKeyError,
    DelegationSigningKeyNotFound,
    DelegationSigningKeyRegistrationService,
    RegisterDelegationSigningKeyCommand,
    RetireDelegationSigningKeyCommand,
    RevokeDelegationSigningKeyCommand,
)
from control_plane_kit_operations.deployment_program import (
    InvalidDeploymentProgramContract,
    PrepareDeploymentProgram,
    SavedDesiredTopologyRevision,
)
from control_plane_kit_operations.saved_deployment_preparation import SavedDeploymentPreparationService
from control_plane_kit_operations.deployment_program_interpreter import (
    DeploymentProgram,
    DeploymentProgramAuthorizationDenied,
    DeploymentProgramStateConflict,
)
from control_plane_kit_operations.deployment_program_projections import (
    DeploymentApprovalRequired,
    DeploymentNoChanges,
    DeploymentReviewBlocked,
)
from control_plane_kit_operations.lifecycle import (
    ClaimAndOpenActivityRun,
    ExecutionLeaseDuration,
    ExecutionWorkerAuthority,
    RunLifecycleCommandService,
    StartActivityRun,
)
from control_plane_kit_operations.planning import (
    HttpVerificationPlanningIntent,
    ManagedVerificationPlanningIntent,
    ActivityPlanningCommandService,
    RequestActivityPlan,
    DesiredGraphCommandService,
    SetDesiredGraph,
)
from control_plane_kit_operations.products import (
    DescriptorSourceCodec,
    ImagePullAuthorityRegistrationService,
    ImportProductDescriptorCommand,
    InlineDescriptorSource,
    ProductRegistrationService,
    RegisterImagePullAuthorityCommand,
)
from control_plane_kit_operations.read_services import (
    InstanceReadService, ReadModelError, RunGraphReadError, RunGraphReadService,
)
from control_plane_kit_operations.workspace_inventory import WorkspaceInventoryError, WorkspaceInventoryReadService
from control_plane_kit_operations.read_services.receiver_authoring_context import (
    ReceiverAuthoringContextError, ReceiverAuthoringContextQuery, ReceiverAuthoringContextReadService,
)
from control_plane_kit_operations.desired_topology_drafts import (
    CreateDesiredTopologyDraft, ReviseDesiredTopologyDraft, ReviseDesiredTopologyDraftFromPreview, DesiredTopologyDraftCommandService,
    DesiredTopologyDraftError, DesiredTopologyDraftConflict,
    SelectDesiredTopologyDraft, DeleteDesiredTopologyDraft,
)
from control_plane_kit_operations.read_pages import (
    DraftReadScope,
    RevisionReadScope,
    read_collection_spec,
    PlanReadScope,
    ReadCollection,
    ReadPageError,
    ReadPageRequest,
    ReadScope,
    RunReadScope,
    SessionReadScope,
    WorkspaceReadScope,
    read_cursor_from_mapping,
)
from control_plane_kit_operations.records import (
    WorkspaceRecord,
    ApprovalDecisionKind,
    GraphProjectionLineage,
)
from control_plane_kit_operations.runtime_authorities import (
    LocalDockerSocketAuthority,
    RegisterRuntimeAuthorityCommand,
    RegisterRuntimeAuthorityDeliveryCommand,
    RegisteredRuntimeAuthority,
    RegisteredRuntimeAuthorityDelivery,
    RemoteDockerTlsAuthority,
    RevokeRuntimeAuthorityCommand,
    RevokeRuntimeAuthorityDeliveryCommand,
    RuntimeAuthorityAuthorizationDenied,
    RuntimeAuthorityRegistrationError,
    RuntimeAuthorityRegistrationService,
)
from control_plane_kit_operations.secret_providers import (
    RegisterSecretProviderCommand,
    RegisterSecretReferenceCommand,
    RevokeSecretProviderCommand,
    RevokeSecretReferenceCommand,
    SecretProviderAuthorizationDenied,
    SecretProviderKind,
    SecretProviderNotFound,
    SecretProviderRegistrationConflict,
    SecretProviderRegistrationError,
    SecretProviderRegistrationService,
)
from control_plane_kit_operations.workflows import (
    CancelOperationSession,
    CloseOperationSession,
    IdempotencyKey,
    InvalidOperationCommand,
    OperationCommandService,
    RecordOperationAction,
    StartOperationSession,
)
from control_plane_kit_operations.workspaces import (
    CreateWorkspace, WorkspaceCommandService, _prepare_administration_command,
)
from control_plane_kit_operations.workspace_permissions import (
    WorkspaceContextResolver, WorkspaceAdministrationPolicy, GrantWorkspacePermissions,
    RevokeWorkspacePermissions, WorkspacePermissionCommandService, WorkspacePermissionReadService,
    WorkspacePermissionListCursor, WorkspacePermissionHistoryCursor,
    WorkspacePermissionDenied, WorkspacePermissionConflict, WorkspacePermissionNotFound,
    _text as _permission_text, _identity as _permission_identity,
)
from control_plane_kit_operations.managed_runtime_assignments import (
    GrantManagedRuntimeAccess, RevokeManagedRuntimeAccess, ManagedRuntimeAssignmentCommandService,
    ManagedRuntimeAssignmentReadService, ManagedRuntimeAssignmentListCursor,
    ManagedRuntimeAssignmentHistoryCursor, ManagedRuntimeAssignmentNotFound,
    ManagedRuntimeAssignmentConflict, _reference as _management_reference,
)


class CpkServerRouteRequest(Protocol):
    """Route-shaped request supplied by the cpk-server HTTP/MCP wrapper."""

    surface: str
    route_id: str
    service_role: ControlPlaneServiceRole
    path_parameters: Mapping[str, str]
    payload: Mapping[str, object]
    principal: AuthenticatedPrincipal


class CpkServerApplicationService(Protocol):
    """One operation service exposed to a process adapter."""

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        ...


class CpkServerApplicationError(RuntimeError):
    """Bounded process-adapter error raised by operations services."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        if type(status) is not int or not 400 <= status <= 599:
            raise ValueError("application error status must be a 4xx or 5xx integer")
        if not isinstance(message, str) or not message:
            raise ValueError("application error message must be non-empty text")
        self.status = status
        self.message = message

    def descriptor(self) -> dict[str, object]:
        return {
            "error": {
                "status": self.status,
                "message": self.message,
            }
        }


class CpkServerHandoffConflict(CpkServerApplicationError):
    def __init__(self, refusal):
        super().__init__(409, str(refusal))
        self._competitor = refusal.competing_kind, refusal.competing_id

    def descriptor(self):
        result = super().descriptor()
        kind, identity = self._competitor
        if kind is not None:
            result["error"]["competing_record"] = {"kind": kind, "id": identity}
        return result


class CpkServerExecutionCommandFailure(CpkServerApplicationError):
    """Expose the coordinator's bounded cause and point to the original command."""

    def __init__(self, command: ExecuteActivityRun, failure: ExecutionCommandPreparationFailure):
        from control_plane_kit_operations.records import execution_command_public_id

        # Revalidate the closed fields. Never forward the original exception text.
        cause = ExecutionCommandPreparationFailure(failure.category,
            phase=failure.phase, diagnostic_status=failure.diagnostic_status)
        super().__init__(500, f"Execution stopped during {cause.phase.replace('-', ' ')} "
            f"({cause.category}). Inspect this command in the Run Graph for its last recorded activity and dispatch.")
        self._diagnostic = {
            "phase": cause.phase,
            "category": cause.category,
            "receipt_status": cause.diagnostic_status,
            "run_id": command.run_id,
            "command_id": execution_command_public_id(command.run_id, command.idempotency_key.value),
        }

    def descriptor(self):
        result = super().descriptor()
        result["error"]["diagnostic"] = dict(self._diagnostic)
        return result


class CpkServerAdvancementFailure(CpkServerApplicationError):
    """A closed owner diagnostic within the existing authenticated error boundary."""

    def __init__(self, diagnostic: CurrentGraphAdvancementFailure):
        super().__init__(500, "application service failed")
        if type(diagnostic) is not CurrentGraphAdvancementFailure:
            raise TypeError("advancement diagnostic must be an exact owner value")
        diagnostic.__post_init__()
        self.diagnostic = diagnostic

    def descriptor(self):
        result = super().descriptor()
        result["error"]["diagnostic"] = self.diagnostic.descriptor()
        if len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 8192:
            return super().descriptor()
        return result


class CpkServerProvisionConflict(CpkServerApplicationError):
    """Safe navigation only, never the prior attempt or confidential request."""

    def __init__(self, workspace_id, request_id):
        super().__init__(409, "provision request already exists")
        self.workspace_id = workspace_id
        self.request_id = request_id

    def descriptor(self):
        result = super().descriptor()
        result["error"]["status_reference"] = {
            "route_id": "read.secret-material-provision",
            "workspace_id": self.workspace_id, "request_id": self.request_id,
        }
        return result


@dataclass(frozen=True)
class RouteAuthorizationPolicy:
    """Closed public-route permission and principal-kind requirements."""

    required_scopes: tuple[PolicyScope, ...] = ()
    any_scopes: tuple[PolicyScope, ...] = ()
    principal_kinds: tuple[PrincipalKind, ...] = (PrincipalKind.OPERATOR,)

    def authorize(self, context: TrustedCommandContext) -> None:
        if context.principal.identity.kind not in self.principal_kinds:
            raise CpkServerApplicationError(403, "principal kind is not authorized")
        missing = tuple(
            scope for scope in self.required_scopes if scope not in context.granted_scopes
        )
        if missing:
            raise CpkServerApplicationError(
                403,
                f"missing required scope {missing[0].value!r}",
            )
        if self.any_scopes and not any(
            scope in context.granted_scopes for scope in self.any_scopes
        ):
            names = ", ".join(scope.value for scope in self.any_scopes)
            raise CpkServerApplicationError(
                403,
                f"missing one required scope from {names}",
            )


_WORKSPACE_READ = RouteAuthorizationPolicy(
    required_scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)
)
_WORKSPACE_EDIT = RouteAuthorizationPolicy(
    required_scopes=(PolicyScope.INSTANCE_WORKSPACE_EDIT,)
)
_WORKER_OPERATION = RouteAuthorizationPolicy(
    required_scopes=(PolicyScope.EXECUTION_OPERATE,),
    principal_kinds=(PrincipalKind.WORKER, PrincipalKind.SERVICE),
)

_ROUTE_AUTHORIZATION_POLICIES: dict[str, RouteAuthorizationPolicy] = {
    "command.secret-material.provision": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_MATERIAL_PROVISION, PolicyScope.SECRET_PROVIDER_REGISTER)),
    "read.secret-material-provision": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.INSTANCE_WORKSPACE_READ, PolicyScope.SECRET_PROVIDER_READ)),
    "command.delegation-key.generate": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_GENERATE, PolicyScope.DELEGATION_KEY_REGISTER)),
    "command.delegation-key-generation.reconcile": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_GENERATE, PolicyScope.DELEGATION_KEY_REGISTER)),
    "read.delegation-key-generation": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.INSTANCE_WORKSPACE_READ, PolicyScope.DELEGATION_KEY_READ)),
    "read.receiver-authoring-context": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.INSTANCE_WORKSPACE_READ, PolicyScope.DELEGATION_KEY_READ)),
    "read.desired-topology-drafts": _WORKSPACE_READ,
    "read.desired-topology-draft-revisions": _WORKSPACE_READ,
    "read.desired-topology-draft-revision": _WORKSPACE_READ,
    "read.desired-topology-draft-revision-metadata": _WORKSPACE_READ,
    "read.desired-topology-draft-revision-preparations": _WORKSPACE_READ,
    "read.desired-topology-draft-revision-attempts": _WORKSPACE_READ,
    "command.desired-topology-draft.create": _WORKSPACE_EDIT,
    "command.desired-topology-draft.revise": _WORKSPACE_EDIT,
    "command.desired-topology-draft.select": _WORKSPACE_EDIT,
    "command.desired-topology-draft.delete": _WORKSPACE_EDIT,
    "read.workspace": _WORKSPACE_READ,
    "read.current-graph": _WORKSPACE_READ,
    "read.desired-graph": _WORKSPACE_READ,
    "read.operator-graph": _WORKSPACE_READ,
    "read.operator-overview": _WORKSPACE_READ,
    "read.activity": _WORKSPACE_READ,
    "read.sessions": _WORKSPACE_READ,
    "read.session-detail": _WORKSPACE_READ,
    "read.session-actions": _WORKSPACE_READ,
    "read.session-plans": _WORKSPACE_READ,
    "read.session-approvals": _WORKSPACE_READ,
    "read.run-events": _WORKSPACE_READ,
    "read.run-graph": _WORKSPACE_READ,
    "read.plan-runs": _WORKSPACE_READ,
    "read.plan-detail": _WORKSPACE_READ,
    "read.approval-detail": _WORKSPACE_READ,
    "read.pending-approvals": _WORKSPACE_READ,
    "read.observed-state": _WORKSPACE_READ,
    "read.control-surface": _WORKSPACE_READ,
    "read.runtime-authorities": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_READ,)
    ),
    "read.runtime-authority-detail": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_READ,)
    ),
    "read.runtime-authority-deliveries": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_DELIVERY_READ,)
    ),
    "read.runtime-authority-delivery-detail": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_DELIVERY_READ,)
    ),
    "read.ingress-authorities": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.INGRESS_AUTHORITY_READ,)
    ),
    "read.ingress-authority-detail": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.INGRESS_AUTHORITY_READ,)
    ),
    "read.execution-lease-renewal": _WORKSPACE_READ,
    "read.execution-lease-renewal-receipt": _WORKSPACE_READ,
    "command.execution-lease-renewal.confirm": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RECOVERY_RENEW_CLAIM,),
    ),
    "read.health-reobservation": _WORKSPACE_READ,
    "read.prepared-replacement-handoff": _WORKSPACE_READ,
    "read.products": _WORKSPACE_READ,
    "read.product-detail": _WORKSPACE_READ,
    "read.product-topology-preview": _WORKSPACE_READ,
    "read.secret-providers": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_READ,)
    ),
    "read.secret-provider-detail": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_READ,)
    ),
    "read.secret-references": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_READ,)
    ),
    "read.secret-reference-detail": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_READ,)
    ),
    "read.current-health-observation": _WORKSPACE_READ,
    "read.gateway-probe-timeline": _WORKSPACE_READ,
    "read.gateway-probe-detail": _WORKSPACE_READ,
    "read.delegation-keys": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_READ,)
    ),
    "read.gateway-verifier-configuration": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_READ,)
    ),
    "read.workload-verifier-configuration": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_READ,)
    ),
    "command.workspace.create": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.HUB_INSTANCE_CREATE,)
    ),
    "command.product.import": _WORKSPACE_EDIT,
    "command.image-pull-authority.register": _WORKSPACE_EDIT,
    "command.runtime-authority.register": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_REGISTER,)
    ),
    "command.runtime-authority.revoke": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_REVOKE,)
    ),
    "command.runtime-authority-delivery.register": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_DELIVERY_REGISTER,)
    ),
    "command.runtime-authority-delivery.revoke": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.RUNTIME_AUTHORITY_DELIVERY_REVOKE,)
    ),
    "command.ingress-authority.register": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.INGRESS_AUTHORITY_REGISTER,)
    ),
    "command.ingress-authority.revoke": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.INGRESS_AUTHORITY_REVOKE,)
    ),
    "command.secret-provider.register": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,)
    ),
    "command.secret-provider.revoke": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_REVOKE,)
    ),
    "command.secret-reference.register": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,)
    ),
    "command.secret-reference.revoke": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.SECRET_PROVIDER_REVOKE,)
    ),
    "command.current-health.observe": RouteAuthorizationPolicy(required_scopes=(
        PolicyScope.NODE_CONTROL_EXECUTE, PolicyScope.NODE_CONTROL_READ,
        PolicyScope.DELEGATION_KEY_USE, PolicyScope.SECRET_PROVIDER_USE,
    )),
    "command.gateway-probe.request": RouteAuthorizationPolicy(
        required_scopes=(
            PolicyScope.GATEWAY_PROBE_USE,
            PolicyScope.DELEGATION_KEY_USE,
            PolicyScope.SECRET_PROVIDER_USE,
        )
    ),
    "command.delegation-key.register": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_REGISTER,)
    ),
    "command.delegation-key.activate": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_ACTIVATE,)
    ),
    "command.delegation-key.retire": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_RETIRE,)
    ),
    "command.delegation-key.revoke": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.DELEGATION_KEY_REVOKE,)
    ),
    "command.operation-session.start": _WORKSPACE_EDIT,
    "command.operation-session.close": _WORKSPACE_EDIT,
    "command.operation-session.cancel": _WORKSPACE_EDIT,
    "command.operation-session.record-action": _WORKSPACE_EDIT,
    "command.desired-graph.set": _WORKSPACE_EDIT,
    "command.deployment.plan": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.PLAN_REQUEST,)
    ),
    "command.deployment.prepare": RouteAuthorizationPolicy(
        required_scopes=(
            PolicyScope.INSTANCE_WORKSPACE_EDIT,
            PolicyScope.PLAN_REQUEST,
        )
    ),
    "command.approval.request": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.PLAN_REQUEST,)
    ),
    "command.health-reobservation.approve": RouteAuthorizationPolicy(
        any_scopes=(PolicyScope.PLAN_APPROVE, PolicyScope.PLAN_APPROVE_DESTRUCTIVE),
        principal_kinds=(PrincipalKind.OPERATOR,),
    ),
    "command.prepared-replacement-handoff.approve": RouteAuthorizationPolicy(
        any_scopes=(PolicyScope.PLAN_APPROVE, PolicyScope.PLAN_APPROVE_DESTRUCTIVE),
        principal_kinds=(PrincipalKind.OPERATOR,),
    ),
    "command.prepared-replacement-handoff.retire-competitor": RouteAuthorizationPolicy(
        any_scopes=(PolicyScope.PLAN_APPROVE, PolicyScope.PLAN_APPROVE_DESTRUCTIVE),
        principal_kinds=(PrincipalKind.OPERATOR,),
    ),
    "command.approval.decide": RouteAuthorizationPolicy(
        any_scopes=(
            PolicyScope.PLAN_APPROVE,
            PolicyScope.PLAN_APPROVE_DESTRUCTIVE,
        )
    ),
    "command.deployment.admit": RouteAuthorizationPolicy(
        required_scopes=(PolicyScope.PLAN_EXECUTE,)
    ),
    "command.run.claim": _WORKER_OPERATION,
    "command.run.start": _WORKER_OPERATION,
    "command.prepared-replacement-handoff.execute": _WORKER_OPERATION,
    "command.deployment.execute": _WORKER_OPERATION,
    "command.deployment.reobserve-connector": _WORKER_OPERATION,
    "command.deployment.reobserve-health": _WORKER_OPERATION,
    "command.graph.advance-current": _WORKER_OPERATION,
    "command.recovery.decide": _WORKER_OPERATION,
}


_APPLICATION_ROUTE_ROLES = {
    route.route_id: route.service_role
    for route in (*operator_read_http_routes(), *operator_command_http_routes())
}


@dataclass(frozen=True)
class _AdmittedRouteRequest:
    """One invocation's snapshot; never a public reusable admission token."""

    surface: str
    route_id: str
    service_role: ControlPlaneServiceRole
    path_parameters: dict[str, str]
    _payload: dict[str, object] = field(repr=False)
    principal: AuthenticatedPrincipal
    context: TrustedCommandContext | None = field(repr=False)
    dynamic_admission: bool = True
    confidential_source: CpkServerRouteRequest | None = field(default=None, repr=False)
    workspace_inventory: WorkspaceInventoryReadService | None = field(default=None, repr=False)

    @property
    def payload(self) -> Mapping[str, object]:
        # Only the existing provision adapter may request the confidential body,
        # after its surface, authority and configured-service checks.
        if self.confidential_source is not None:
            return self.confidential_source.payload
        return self._payload


@dataclass(frozen=True)
class CpkServerOperationsApplication:
    """Service map consumed by cpk-server's shared HTTP/MCP boundary."""

    services: Mapping[ControlPlaneServiceRole, CpkServerApplicationService]
    authority_mode: str = "static"
    workspace_context_resolver: WorkspaceContextResolver | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        missing = tuple(role for role in ControlPlaneServiceRole if role not in self.services)
        if missing:
            names = ", ".join(role.value for role in missing)
            raise ValueError(f"missing cpk-server services: {names}")
        if type(self.authority_mode) is not str or self.authority_mode not in {"static", "dynamic"}:
            raise ValueError("authority_mode must be static or dynamic")
        if self.authority_mode == "dynamic":
            if not isinstance(self.workspace_context_resolver, WorkspaceContextResolver):
                raise ValueError("dynamic authority requires WorkspaceContextResolver")
        elif self.workspace_context_resolver is not None:
            raise ValueError("static authority must not configure a workspace resolver")

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        return self._dispatch(self._prepare(request))

    def _dispatch(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        try:
            service = self.services[request.service_role]
        except KeyError as error:
            raise CpkServerApplicationError(
                404,
                f"unknown service role {request.service_role.value!r}",
            ) from error
        return service.handle(request)

    async def handle_async(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        request = self._prepare(request)
        if request.route_id == "command.current-health.observe" and request.service_role is ControlPlaneServiceRole.OBSERVATION:
            service = self.services[request.service_role]
            if isinstance(service, CpkServerObservationService):
                return await service.observe(request)
        if request.service_role is ControlPlaneServiceRole.EXECUTION:
            service = self.services[request.service_role]
            if isinstance(service, CpkServerExecutionService):
                return await service.handle_async(request)
        return self._dispatch(request)

    def _prepare(self, request: CpkServerRouteRequest) -> CpkServerRouteRequest:
        if request.route_id == "read.workspaces":
            if request.service_role is not ControlPlaneServiceRole.READS:
                raise CpkServerApplicationError(404, "unknown application route")
            _inventory_operator(request.principal)
            if (self.authority_mode != "dynamic"
                    or type(self.workspace_context_resolver) is not WorkspaceContextResolver):
                raise CpkServerApplicationError(503, "Workspace list unavailable")
            arguments = _inventory_arguments(request)
            return _AdmittedRouteRequest(request.surface, request.route_id, request.service_role,
                {}, arguments, request.principal, None,
                workspace_inventory=self.workspace_context_resolver.workspace_inventory_reader())
        if self.authority_mode == "static":
            # A carrier resubmitted through any public entrance cannot retain
            # authority from a previous invocation or another application.
            return (replace(request, context=None, dynamic_admission=False, workspace_inventory=None)
                if type(request) is _AdmittedRouteRequest else request)
        role = _APPLICATION_ROUTE_ROLES.get(request.route_id)
        if role is None or request.service_role is not role:
            raise CpkServerApplicationError(404, "unknown application route")
        if type(request.principal) is not AuthenticatedPrincipal:
            raise CpkServerApplicationError(403, "authenticated principal is required")
        if request.route_id == "command.workspace.create":
            raise CpkServerApplicationError(403, "dynamic workspace creation requires administration")
        confidential = request.route_id == "command.secret-material.provision"
        if confidential:
            if request.surface != "http":
                raise CpkServerApplicationError(400, "provision requires the confidential HTTP surface")
            if type(request.path_parameters) is not dict or set(request.path_parameters) != {"workspace_id"}:
                raise CpkServerApplicationError(400, "provision path is malformed")
            path, payload = dict(request.path_parameters), {}
        else:
            if (request.surface not in {"http", "mcp"}
                    or not isinstance(request.path_parameters, Mapping)
                    or not isinstance(request.payload, Mapping)):
                raise CpkServerApplicationError(400, "request arguments are malformed")
            path, payload = deepcopy(dict(request.path_parameters)), deepcopy(dict(request.payload))
            if "workspace_id" in path and "workspace_id" in payload and path["workspace_id"] != payload["workspace_id"]:
                raise CpkServerApplicationError(400, "workspace target is ambiguous")
        snapshot = _AdmittedRouteRequest(request.surface, request.route_id, role,
            path, payload, request.principal, None,
            confidential_source=request if confidential else None)
        # This bypass is limited to exact canonical route/role pairs above.
        # The selected closed family service must independently apply its own
        # workspace or provider-policy administration policy.
        if role is ControlPlaneServiceRole.AUTHORIZATION:
            return snapshot
        workspace_id = path.get("workspace_id", payload.get("workspace_id"))
        try:
            valid = (type(workspace_id) is str and bool(workspace_id.strip())
                and len(workspace_id.encode("utf-8")) <= 512)
        except UnicodeError:
            valid = False
        if not valid:
            raise CpkServerApplicationError(400, "workspace target is malformed")
        failure = None
        try:
            context = self.workspace_context_resolver.resolve(request.principal, workspace_id)
        except IdentityContractError:
            failure = (403, "workspace access is denied")
        except Exception:
            failure = (503, "workspace authority is unavailable")
        if failure is not None:
            raise CpkServerApplicationError(*failure)
        if (type(context) is not TrustedCommandContext or context.workspace_id != workspace_id
                or context.principal.identity != request.principal.identity):
            raise CpkServerApplicationError(503, "workspace authority is unavailable")
        return replace(snapshot, context=context)


class CpkServerReadService:
    """Read route interpreter over ``InstanceReadService`` and one request UoW."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], Any],
        *,
        lease_renewal=None,
        current_health_observations=None,
        clock: Callable[[], object] | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock
        self._renewal = lease_renewal
        self._current_health = current_health_observations

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if request.route_id == "read.current-health-observation":
            args = _current_health_arguments(request, receipt=True)
            context = _trusted_context(request, values=args)
            if self._current_health is None:
                raise _service_not_configured(request)
            with _current_health_errors():
                return self._current_health.receipt(context, observation_id=_text(args, "observation_id"))
        if request.route_id in {"read.execution-lease-renewal", "read.execution-lease-renewal-receipt"}:
            return _handle_lease_renewal(request, self._renewal)
        if request.route_id in ("read.prepared-replacement-handoff", "read.health-reobservation"):
            from control_plane_kit_operations.prepared_replacement_handoff import HandoffIneligible, read_handoff
            from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError
            from control_plane_kit_operations.lifecycle import RunLifecycleError

            from control_plane_kit_operations.workspace_permissions import WorkspacePermissionDenied

            read_proposal = read_handoff
            subject = "replacement"
            if request.route_id == "read.health-reobservation":
                from control_plane_kit_operations.health_reobservation import read_health_reobservation
                read_proposal = read_health_reobservation
                subject = "health re-observation"
            context = _trusted_context(request)
            values = _arguments(request)
            fields = {"run_id", "activity_id", "attempt", "dispatch_id", "next_worker_id"}
            http_frame = request.surface == "http" and set(request.path_parameters) == {"workspace_id"}
            mcp_frame = request.surface == "mcp" and not request.path_parameters
            if (not (http_frame or mcp_frame) or set(values) != fields | {"workspace_id"}
                    or context.workspace_id != values["workspace_id"]
                    or type(values["attempt"]) is not int or not 1 <= values["attempt"] <= 2147483647
                    or any(type(values[key]) is not str or not 1 <= len(values[key]) <= 200
                           for key in fields - {"attempt"})
                    or set(request.path_parameters) & set(request.payload)):
                raise CpkServerApplicationError(400, "invalid handoff query")
            try:
                with self._unit_of_work_factory() as uow:
                    uow.stores.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    result = read_proposal(uow.stores, **values)
                return {key: value for key, value in result.items() if key != "original_command_key"}
            except WorkspacePermissionDenied:
                raise CpkServerApplicationError(403, "workspace permission required for proposal") from None
            except HandoffIneligible as error:
                raise CpkServerHandoffConflict(error) from None
            except KeyError:
                raise CpkServerApplicationError(404, f"{subject} not found") from None
            except (ValueError, RunLifecycleError, ExecutionInvocationControlError):
                raise CpkServerApplicationError(409, f"{subject} proposal unavailable" if subject != "replacement"
                                                else "replacement handoff unavailable") from None
        if request.route_id == "read.workspaces":
            _inventory_operator(request.principal)
            if (type(request) is not _AdmittedRouteRequest or not request.dynamic_admission
                    or type(request.workspace_inventory) is not WorkspaceInventoryReadService):
                raise CpkServerApplicationError(503, "Workspace list unavailable")
            arguments = _inventory_arguments(request)
            failure = None
            try:
                return request.workspace_inventory.read(request.principal, **arguments).descriptor()
            except WorkspaceInventoryError as error:
                failure = (error.status, str(error))
            raise CpkServerApplicationError(*failure)
        if request.route_id == "read.product-topology-preview":
            context = _trusted_context(request)
            values = _arguments(request)
            try:
                public_json_bytes(values)
                framed = (request.surface == "http" and set(request.path_parameters) == {"workspace_id"}
                    and set(request.payload) == {"recipe"}) or (request.surface == "mcp"
                    and not request.path_parameters and set(request.payload) == {"workspace_id", "recipe"})
                if not framed:
                    raise ProductTopologyAuthoringError()
                return ProductTopologyAuthoringService(self._unit_of_work_factory).preview(context, values["recipe"])
            except ProductTopologyAuthoringError as error:
                raise CpkServerApplicationError(error.status, str(error)) from None
        if request.route_id == "read.receiver-authoring-context":
            context = _trusted_context(request)
            arguments = _closed_read_arguments(request)
            failure = None
            try:
                query = ReceiverAuthoringContextQuery.from_mapping(arguments)
                return ReceiverAuthoringContextReadService(self._unit_of_work_factory).read(
                    query, context=context).descriptor()
            except ReceiverAuthoringContextError as error:
                failure = (error.status, str(error))
            raise CpkServerApplicationError(*failure)
        if request.route_id in {"read.products", "read.product-detail"}:
            _trusted_context(request)
        if request.route_id.startswith("read.desired-topology-draft"):
            _trusted_context(request)
        read_arguments = (
            _closed_read_arguments(request)
            if request.route_id in _CLOSED_READ_ARGUMENTS
            else None
        )
        context = _trusted_context(request, values=read_arguments)
        if request.route_id == "read.run-graph":
            activity_id = _text(read_arguments, "activity_id") if "activity_id" in read_arguments else None
            try:
                return RunGraphReadService(self._unit_of_work_factory).read(
                    context.workspace_id, _text(read_arguments, "run_id"), context=context,
                    activity_id=activity_id,
                ).descriptor()
            except RunGraphReadError as error:
                raise CpkServerApplicationError(error.status, str(error)) from None
        page_request = None
        if request.route_id in _PAGED_READ_COLLECTIONS:
            page_failure = False
            try:
                page_request = _read_page_request_for_route(
                    request.route_id,
                    read_arguments or {},
                )
            except ReadPageError:
                page_failure = True
            if page_failure:
                raise CpkServerApplicationError(400, "read page request is malformed")
        if request.route_id in {"read.desired-topology-draft-revision", "read.desired-topology-draft-revision-metadata"}:
            try:
                DraftReadScope(_workspace_id(read_arguments), _text(read_arguments, "draft_id"))
            except ReadPageError:
                raise CpkServerApplicationError(400, "draft read identity is malformed") from None
            _draft_revision(read_arguments)
        if request.route_id == "read.run-events":
            try:
                with self._unit_of_work_factory().run_events_snapshot() as snapshot:
                    return snapshot.run_events(page_request).descriptor()
            except (ReadModelError, ReadPageError) as error:
                status = 400 if isinstance(error, ReadPageError) else _read_error_status(error)
                raise CpkServerApplicationError(status, str(error)) from None
        if request.route_id == "read.product-detail":
            from control_plane_kit_core.products import ProductDescriptorDigest
            try:
                ProductDescriptorDigest(read_arguments["descriptor_sha256"])
            except (ValueError, TypeError):
                raise CpkServerApplicationError(400, "product digest is malformed") from None
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            kwargs: dict[str, object] = {
                "workspace_store": stores.workspaces,
                "graph_topology_store": stores.graphs,
                "activity_history_store": stores.activity_history,
                "execution_store": stores.execution,
                "observed_state_store": stores.observed_state,
                "runtime_authority_store": stores.runtime_authorities,
                "runtime_authority_delivery_store": (
                    stores.runtime_authority_deliveries
                ),
                "ingress_authority_store": stores.ingress_authorities,
                "secret_provider_store": stores.secret_providers,
                "secret_reference_store": stores.secret_references,
                "gateway_probe_store": stores.gateway_probes,
                "delegation_signing_key_store": stores.delegation_signing_keys,
            }
            if request.route_id.startswith("read.desired-topology-draft") or request.route_id == "read.operator-overview":
                kwargs["desired_topology_draft_store"] = stores.desired_topology_drafts
            if request.route_id.startswith("read.desired-topology-draft-revision"):
                kwargs["revision_history_store"] = stores.revision_history
            if request.route_id == "read.operator-overview":
                kwargs["saved_preparation_source_store"] = stores.saved_preparation_sources
            if request.route_id == "read.delegation-key-generation":
                kwargs["generation_attempt_store"] = stores.delegation_key_generation_attempts
            if request.route_id == "read.secret-material-provision":
                kwargs["provision_attempt_store"] = stores.secret_material_provision_attempts
            if request.route_id in {"read.products", "read.product-detail"}:
                kwargs["registered_product_store"] = stores.registered_products
            if self._clock is not None:
                kwargs["clock"] = self._clock
            service = InstanceReadService(**kwargs)
            failure: tuple[int, str] | None = None
            try:
                model = _read_model(
                    service,
                    request,
                    arguments=read_arguments,
                    page_request=page_request,
                )
            except (ReadModelError, ReadPageError) as error:
                status = 400 if isinstance(error, ReadPageError) else _read_error_status(error)
                failure = (status, str(error))
            if failure is not None:
                raise CpkServerApplicationError(*failure)
            if request.route_id not in {"read.products", "read.product-detail"}:
                unit_of_work.commit()
            return model.descriptor()


class CpkServerPlanningService:
    def __init__(
        self,
        service: ActivityPlanningCommandService,
        *,
        workspaces: WorkspaceCommandService | None = None,
        products: ProductRegistrationService | None = None,
        image_pull_authorities: ImagePullAuthorityRegistrationService | None = None,
        runtime_authorities: RuntimeAuthorityRegistrationService | None = None,
        ingress_authorities: IngressAuthorityRegistrationService | None = None,
        secret_providers: SecretProviderRegistrationService | None = None,
        delegation_signing_keys: DelegationSigningKeyRegistrationService | None = None,
        desired_topology_drafts: DesiredTopologyDraftCommandService | None = None,
        product_topologies: ProductTopologyAuthoringService | None = None,
        desired_graphs: DesiredGraphCommandService | None = None,
        deployment_program: DeploymentProgram | None = None,
    ) -> None:
        self._service = service
        self._workspaces = workspaces
        self._products = products
        self._image_pull_authorities = image_pull_authorities
        self._runtime_authorities = runtime_authorities
        self._ingress_authorities = ingress_authorities
        self._secret_providers = secret_providers
        self._delegation_signing_keys = delegation_signing_keys
        self._desired_topology_drafts = desired_topology_drafts
        self._product_topologies = product_topologies
        self._desired_graphs = desired_graphs
        self._deployment_program = deployment_program

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        context = _trusted_context(request)
        if request.route_id in {"command.desired-topology-draft.select", "command.desired-topology-draft.delete"}:
            if self._desired_topology_drafts is None:
                raise _service_not_configured(request)
            values = _arguments(request)
            arguments = dict(context=context, session_id=_text(values, "session_id"),
                             draft_id=_text(values, "draft_id"), idempotency_key=_draft_idempotency_key(values))
            if request.route_id.endswith(".select"):
                for name in ("expected_desired_graph_id", "expected_desired_realized_projection_id"):
                    if name not in values:
                        raise CpkServerApplicationError(400, "expected desired lineage is required")
                command = SelectDesiredTopologyDraft(**arguments, revision=_draft_revision(values),
                    expected_desired_graph_id=_optional_text(values, "expected_desired_graph_id"),
                    expected_desired_realized_projection_id=_optional_text(values, "expected_desired_realized_projection_id"),
                    expected_desired_graph_revision=_nonnegative_integer(values, "expected_desired_graph_revision"),
                    receiver_lifecycle=_receiver_expectation(values))
            else:
                command = DeleteDesiredTopologyDraft(**arguments,
                    expected_head_revision=_positive_int(values, "expected_head_revision", default=0))
            try:
                return self._desired_topology_drafts.execute(command).descriptor()
            except DesiredTopologyDraftConflict:
                raise CpkServerApplicationError(409, "draft intent conflicts with current truth") from None
            except DesiredTopologyDraftError:
                raise CpkServerApplicationError(400, "draft command was not admitted") from None
        if request.route_id in {"command.desired-topology-draft.create", "command.desired-topology-draft.revise"}:
            if self._desired_topology_drafts is None:
                raise _service_not_configured(request)
            values = _arguments(request)
            try:
                if "product_recipe" in values and request.route_id.endswith(".revise"):
                    required = {"workspace_id", "draft_id", "expected_head_revision", "session_id", "idempotency_key",
                        "product_recipe", "expected_proposal_commitment", "receiver_lifecycle"}
                    path = {"workspace_id", "draft_id"}
                    if (set(values) != required or request.surface not in {"http", "mcp"}
                            or (request.surface == "http" and (set(request.path_parameters) != path or path & request.payload.keys()))
                            or (request.surface == "mcp" and request.path_parameters)):
                        raise ProductTopologyAuthoringError()
                    public_json_bytes(values)
                    recipe = _mapping(values, "product_recipe")
                    commitment = _mapping(values, "expected_proposal_commitment")
                    if self._product_topologies is None:
                        raise _service_not_configured(request)
                    command = ReviseDesiredTopologyDraftFromPreview(context, _text(values, "session_id"),
                        _text(values, "draft_id"), _positive_int(values, "expected_head_revision", default=0),
                        recipe, commitment, _draft_idempotency_key(values), _receiver_expectation(values))
                    try:
                        return self._desired_topology_drafts.append_preview(command, self._product_topologies).descriptor()
                    except DesiredTopologyDraftConflict:
                        raise CpkServerApplicationError(409, "draft intent conflicts with current truth") from None
                    except DesiredTopologyDraftError:
                        raise CpkServerApplicationError(400, "draft command was not admitted") from None
                if "product_recipe" in values:
                    if (not request.route_id.endswith(".create") or "graph" in values
                            or (request.surface == "http" and (set(request.path_parameters) != {"workspace_id"}
                                or "workspace_id" in request.payload))
                            or (request.surface == "mcp" and request.path_parameters)
                            or request.surface not in {"http", "mcp"}
                            or set(values) - {"workspace_id", "session_id", "title", "idempotency_key",
                                "receiver_lifecycle", "product_recipe", "expected_proposal_commitment"}):
                        raise ProductTopologyAuthoringError()
                    public_json_bytes(values)
                    if self._product_topologies is None:
                        raise _service_not_configured(request)
                    graph = self._product_topologies.prepare_saved_graph(context, values["product_recipe"],
                        values.get("expected_proposal_commitment"))
                else:
                    if "expected_proposal_commitment" in values:
                        raise ProductTopologyAuthoringError()
                    graph = DEFAULT_GRAPH_CODEC.decode(_mapping(values, "graph"))
            except ProductTopologyAuthoringError as error:
                raise CpkServerApplicationError(error.status, str(error)) from None
            except (ValueError, TypeError, KeyError):
                raise CpkServerApplicationError(400, "draft graph is malformed") from None
            arguments = dict(context=context, session_id=_text(values, "session_id"), graph=graph,
                             idempotency_key=_draft_idempotency_key(values),
                             receiver_lifecycle=_receiver_expectation(values))
            if request.route_id.endswith(".create"):
                command = CreateDesiredTopologyDraft(**arguments, title=values.get("title"))
            else:
                command = ReviseDesiredTopologyDraft(**arguments, draft_id=_text(values, "draft_id"),
                    expected_head_revision=_positive_int(values, "expected_head_revision", default=0))
            try:
                return self._desired_topology_drafts.execute(command).descriptor()
            except DesiredTopologyDraftConflict:
                raise CpkServerApplicationError(409, "draft intent conflicts with current truth") from None
            except DesiredTopologyDraftError:
                raise CpkServerApplicationError(400, "draft command was not admitted") from None
        if request.route_id == "command.deployment.prepare":
            if self._deployment_program is None:
                raise _service_not_configured(request)
            return _prepare_deployment(
                self._deployment_program,
                request,
                context,
            )
        if request.route_id == "command.workspace.create":
            if self._workspaces is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            result = self._workspaces.create(
                CreateWorkspace(
                    workspace_id=_text(payload, "workspace_id"),
                    name=_text(payload, "name"),
                    actor_id=context.actor_id,
                    idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                    metadata=_string_mapping(payload, "metadata", default={}),
                )
            )
            return result.descriptor()
        if request.route_id == "command.product.import":
            if self._products is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                document = ProductDescriptorCodec().decode_document(
                    _mapping(payload, "descriptor_document")
                )
                raw_source = payload.get("source")
                source = (
                    InlineDescriptorSource()
                    if raw_source is None
                    else DescriptorSourceCodec().decode(_mapping(payload, "source"))
                )
            except (ProductDescriptorError, ValueError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            result = self._products.import_descriptor(
                ImportProductDescriptorCommand(
                    workspace_id=_workspace_id(payload),
                    descriptor_document=document,
                    source=source,
                    imported_by=context.actor_id,
                    imported_at=_text(payload, "imported_at"),
                )
            )
            return _registered_product_descriptor(result)
        if request.route_id == "command.image-pull-authority.register":
            if self._image_pull_authorities is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                authority = ImagePullAuthority(
                    registry=_text(payload, "registry"),
                    repository=_optional_text(payload, "repository"),
                    credential_reference=_text(payload, "credential_reference"),
                )
            except (TypeError, ValueError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            result = self._image_pull_authorities.register(
                RegisterImagePullAuthorityCommand(
                    workspace_id=_workspace_id(payload),
                    authority=authority,
                    admitted_by=context.actor_id,
                    admitted_at=_text(payload, "admitted_at"),
                )
            )
            return _registered_image_pull_authority_descriptor(result)
        if request.route_id == "command.runtime-authority.register":
            if self._runtime_authorities is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                result = self._runtime_authorities.register(
                    RegisterRuntimeAuthorityCommand(
                        workspace_id=_workspace_id(payload),
                        authority_ref=RuntimeAuthorityReference(
                            _text(payload, "authority_ref")
                        ),
                        runtime_kind=RuntimeKind(_text(payload, "runtime_kind")),
                        authority=_runtime_authority(payload),
                        admitted_by=context.actor_id,
                        admitted_at=_text(payload, "admitted_at"),
                        actor_scopes=context.granted_scopes,
                    )
                )
            except RuntimeAuthorityAuthorizationDenied as error:
                raise CpkServerApplicationError(403, str(error)) from error
            except (ValueError, RuntimeAuthorityRegistrationError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            return _registered_runtime_authority_descriptor(result)
        if request.route_id == "command.runtime-authority.revoke":
            if self._runtime_authorities is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                result = self._runtime_authorities.revoke(
                    RevokeRuntimeAuthorityCommand(
                        workspace_id=_workspace_id(payload),
                        authority_ref=RuntimeAuthorityReference(
                            _path_or_payload(payload, "authority_ref", "authority_ref")
                        ),
                        actor_scopes=context.granted_scopes,
                    )
                )
            except RuntimeAuthorityAuthorizationDenied as error:
                raise CpkServerApplicationError(403, str(error)) from error
            except (ValueError, RuntimeAuthorityRegistrationError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            return _registered_runtime_authority_descriptor(result)
        if request.route_id == "command.runtime-authority-delivery.register":
            if self._runtime_authorities is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                result = self._runtime_authorities.register_delivery(
                    RegisterRuntimeAuthorityDeliveryCommand(
                        workspace_id=_workspace_id(payload),
                        delivery=RuntimeAuthorityAccessDeliveryCodec().decode(
                            _mapping(payload, "delivery")
                        ),
                        admitted_by=context.actor_id,
                        admitted_at=_text(payload, "admitted_at"),
                        actor_scopes=context.granted_scopes,
                    )
                )
            except RuntimeAuthorityAuthorizationDenied as error:
                raise CpkServerApplicationError(403, str(error)) from error
            except (ValueError, RuntimeAuthorityRegistrationError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            return _registered_runtime_authority_delivery_descriptor(result)
        if request.route_id == "command.runtime-authority-delivery.revoke":
            if self._runtime_authorities is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                result = self._runtime_authorities.revoke_delivery(
                    RevokeRuntimeAuthorityDeliveryCommand(
                        workspace_id=_workspace_id(payload),
                        authority_ref=RuntimeAuthorityReference(
                            _path_or_payload(payload, "authority_ref", "authority_ref")
                        ),
                        actor_scopes=context.granted_scopes,
                    )
                )
            except RuntimeAuthorityAuthorizationDenied as error:
                raise CpkServerApplicationError(403, str(error)) from error
            except (ValueError, RuntimeAuthorityRegistrationError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            return _registered_runtime_authority_delivery_descriptor(result)
        if request.route_id == "command.ingress-authority.register":
            if self._ingress_authorities is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                result = self._ingress_authorities.register(
                    RegisterIngressAuthorityCommand(
                        workspace_id=_workspace_id(payload),
                        authority_ref=IngressAuthorityReference(
                            _text(payload, "authority_ref")
                        ),
                        authority=_ingress_authority(payload),
                        admitted_by=context.actor_id,
                        admitted_at=_text(payload, "admitted_at"),
                        actor_scopes=context.granted_scopes,
                    )
                )
            except IngressAuthorityAuthorizationDenied as error:
                raise CpkServerApplicationError(403, str(error)) from error
            except (ValueError, IngressAuthorityRegistrationError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            return _registered_ingress_authority_descriptor(result)
        if request.route_id == "command.ingress-authority.revoke":
            if self._ingress_authorities is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            _text(payload, "idempotency_key")
            try:
                result = self._ingress_authorities.revoke(
                    RevokeIngressAuthorityCommand(
                        workspace_id=_workspace_id(payload),
                        authority_ref=IngressAuthorityReference(
                            _path_or_payload(payload, "authority_ref", "authority_ref")
                        ),
                        actor_scopes=context.granted_scopes,
                    )
                )
            except IngressAuthorityAuthorizationDenied as error:
                raise CpkServerApplicationError(403, str(error)) from error
            except (ValueError, IngressAuthorityRegistrationError) as error:
                raise CpkServerApplicationError(400, str(error)) from error
            return _registered_ingress_authority_descriptor(result)
        if request.route_id.startswith(
            (
                "command.secret-provider.",
                "command.secret-reference.",
            )
        ):
            if self._secret_providers is None:
                raise _service_not_configured(request)
            return _handle_secret_provider_command(
                self._secret_providers,
                request,
                context,
            )
        if request.route_id.startswith("command.delegation-key."):
            if self._delegation_signing_keys is None:
                raise _service_not_configured(request)
            return _handle_delegation_signing_key_command(
                self._delegation_signing_keys,
                request,
                context,
            )
        if request.route_id == "command.desired-graph.set":
            if self._desired_graphs is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            try:
                graph = DEFAULT_GRAPH_CODEC.decode(_mapping(payload, "graph"))
            except GraphDescriptorError as error:
                raise CpkServerApplicationError(400, str(error)) from error
            result = self._desired_graphs.execute(
                SetDesiredGraph(
                    session_id=_text(payload, "session_id"),
                    workspace_id=_workspace_id(payload),
                    actor_id=context.actor_id,
                    graph=graph,
                    actor_scopes=tuple(sorted(context.granted_scopes, key=lambda scope: scope.value)),
                    explicit_secret_choices=_explicit_secret_choices(payload, graph),
                    proposed_graph_id=_optional_text(payload, "proposed_graph_id"),
                    receiver_lifecycle=_receiver_expectation(payload),
                    expected_desired_graph_id=_optional_text(
                        payload,
                        "expected_desired_graph_id",
                    ),
                    idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                    expected_desired_realized_projection_id=_optional_text(
                        payload,
                        "expected_desired_realized_projection_id",
                    ),
                    expected_desired_graph_revision=(
                        _optional_nonnegative_integer(
                            payload,
                            "expected_desired_graph_revision",
                        )
                        or 0
                    ),
                )
            )
            return result.descriptor()
        if request.route_id != "command.deployment.plan":
            raise _unsupported_route(request)
        payload = _arguments(request)
        result = self._service.execute(
            RequestActivityPlan(
                session_id=_text(payload, "session_id"),
                workspace_id=_workspace_id(payload),
                actor_id=context.actor_id,
                expected_current_graph_id=_text(payload, "expected_current_graph_id"),
                expected_desired_graph_id=_text(payload, "expected_desired_graph_id"),
                idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                http_verification_intent=_http_verification_planning_intent(payload),
                managed_verification=_managed_verification_planning_intent(payload),
                expected_current_realized_projection_id=_optional_text(
                    payload,
                    "expected_current_realized_projection_id",
                ),
                expected_desired_realized_projection_id=_optional_text(
                    payload,
                    "expected_desired_realized_projection_id",
                ),
                expected_desired_graph_revision=_optional_nonnegative_integer(
                    payload,
                    "expected_desired_graph_revision",
                ),
            )
        )
        return result.descriptor()


def _prepare_deployment(
    program: DeploymentProgram,
    request: CpkServerRouteRequest,
    context: TrustedCommandContext,
) -> Mapping[str, object]:
    payload = _arguments(request)
    try:
        inline = "desired_graph" in payload
        saved = "draft_id" in payload or "revision" in payload
        if inline == saved:
            raise ValueError("preparation requires one input mode")
        desired = (DEFAULT_GRAPH_CODEC.decode(_mapping(payload, "desired_graph")) if inline
                   else SavedDesiredTopologyRevision(_text(payload, "draft_id"), _draft_revision(payload)))
        result = program.prepare(
            PrepareDeploymentProgram(
                context=context,
                desired=desired,
                expected_current=_graph_lineage(payload, "expected_current"),
                expected_desired=_optional_graph_lineage(
                    payload,
                    "expected_desired",
                ),
                expected_desired_graph_revision=_nonnegative_integer(
                    payload,
                    "expected_desired_graph_revision",
                ),
                title=_text(payload, "title"),
                idempotency_key=IdempotencyKey(
                    _text(payload, "idempotency_key")
                ),
                approval_comment=_optional_text(payload, "approval_comment"),
                proposed_graph_id=_optional_text(payload, "proposed_graph_id"),
                http_verification_intent=_http_verification_planning_intent(payload),
                managed_verification=_managed_verification_planning_intent(payload),
            )
        )
    except DeploymentProgramAuthorizationDenied:
        raise CpkServerApplicationError(
            403,
            "deployment preparation is not authorized",
        ) from None
    except DeploymentProgramStateConflict:
        raise CpkServerApplicationError(
            409,
            "deployment preparation state is unavailable",
        ) from None
    except (
        GraphDescriptorError,
        InvalidDeploymentProgramContract,
        InvalidOperationCommand,
        TypeError,
        ValueError,
    ):
        raise CpkServerApplicationError(
            400,
            "deployment preparation request is malformed",
        ) from None
    return _deployment_preparation_response(result)


def _managed_verification_planning_intent(payload):
    if "managed_verification" not in payload:
        return None
    if ("http_verification_intent" in payload or type(payload["managed_verification"]) is not str
            or payload["managed_verification"] != ManagedVerificationPlanningIntent.AUTHENTICATED_LOCAL_POSTGRES_AND_HTTP.value):
        raise CpkServerApplicationError(400, "managed verification planning intent is invalid")
    return ManagedVerificationPlanningIntent.AUTHENTICATED_LOCAL_POSTGRES_AND_HTTP


def _http_verification_planning_intent(payload):
    if "derivation_profile" in payload:
        raise CpkServerApplicationError(400, "derivation profile override is unavailable")
    if "http_verification_intent" not in payload:
        return None
    value = payload["http_verification_intent"]
    if type(value) is not str or value != HttpVerificationPlanningIntent.AUTHENTICATED_SAMPLES.value:
        raise CpkServerApplicationError(400, "HTTP verification planning intent is invalid")
    return HttpVerificationPlanningIntent.AUTHENTICATED_SAMPLES


def _deployment_preparation_response(result: object) -> Mapping[str, object]:
    if type(result) is DeploymentNoChanges:
        status = "no-changes"
    elif type(result) is DeploymentReviewBlocked:
        status = "review-blocked"
    elif type(result) is DeploymentApprovalRequired:
        status = "approval-required"
    else:
        raise CpkServerApplicationError(
            500,
            "deployment preparation result is unsupported",
        )
    response: dict[str, object] = {
        "status": status,
        "workspace_id": result.reference.workspace_id,
        "plan_id": result.reference.plan_id,
    }
    if type(result) is DeploymentApprovalRequired:
        response["approval_request_id"] = result.approval_request_id
    return response


def _handle_secret_provider_command(
    service: SecretProviderRegistrationService,
    request: CpkServerRouteRequest,
    context: TrustedCommandContext,
) -> Mapping[str, object]:
    """Decode secret-free lifecycle metadata into operations commands."""

    payload = _arguments(request)
    _text(payload, "idempotency_key")
    try:
        if request.route_id == "command.secret-provider.register":
            result = service.register_provider(
                RegisterSecretProviderCommand(
                    workspace_id=_workspace_id(payload),
                    provider_id=SecretProviderId(_text(payload, "provider_id")),
                    provider_kind=SecretProviderKind(
                        _text(payload, "provider_kind")
                    ),
                    display_name=_text(payload, "display_name"),
                    endpoint_reference=SecretProviderEndpointReference(
                        _text(payload, "endpoint_reference")
                    ),
                    credential_reference=SecretReference(
                        _text(payload, "credential_reference")
                    ),
                    allowed_reference_prefixes=tuple(
                        SecretReference(value)
                        for value in _text_tuple(
                            payload,
                            "allowed_reference_prefixes",
                        )
                    ),
                    allowed_intents=tuple(
                        SecretUseIntent(value)
                        for value in _text_tuple(payload, "allowed_intents")
                    ),
                    admitted_by=context.actor_id,
                    admitted_at=_text(payload, "admitted_at"),
                    actor_scopes=context.granted_scopes,
                    supersedes_registration_id=_optional_text(
                        payload,
                        "supersedes_registration_id",
                    ),
                    metadata=_mapping(payload, "metadata", default={}),
                )
            )
        elif request.route_id == "command.secret-provider.revoke":
            result = service.revoke_provider(
                RevokeSecretProviderCommand(
                    workspace_id=_workspace_id(payload),
                    provider_id=SecretProviderId(
                        _path_or_payload(
                            payload,
                            "provider_id",
                            "provider_id",
                        )
                    ),
                    revoked_by=context.actor_id,
                    revoked_at=_text(payload, "revoked_at"),
                    actor_scopes=context.granted_scopes,
                )
            )
        elif request.route_id == "command.secret-reference.register":
            result = service.register_reference(
                RegisterSecretReferenceCommand(
                    workspace_id=_workspace_id(payload),
                    reference=SecretReference(_text(payload, "reference")),
                    provider_registration_id=_text(
                        payload,
                        "provider_registration_id",
                    ),
                    allowed_intents=tuple(
                        SecretUseIntent(value)
                        for value in _text_tuple(payload, "allowed_intents")
                    ),
                    admitted_by=context.actor_id,
                    admitted_at=_text(payload, "admitted_at"),
                    actor_scopes=context.granted_scopes,
                    supersedes_registration_id=_optional_text(
                        payload,
                        "supersedes_registration_id",
                    ),
                    metadata=_mapping(payload, "metadata", default={}),
                )
            )
        elif request.route_id == "command.secret-reference.revoke":
            result = service.revoke_reference(
                RevokeSecretReferenceCommand(
                    workspace_id=_workspace_id(payload),
                    registration_id=_path_or_payload(
                        payload,
                        "registration_id",
                        "registration_id",
                    ),
                    revoked_by=context.actor_id,
                    revoked_at=_text(payload, "revoked_at"),
                    actor_scopes=context.granted_scopes,
                )
            )
        else:
            raise _unsupported_route(request)
    except SecretProviderAuthorizationDenied as error:
        raise CpkServerApplicationError(403, str(error)) from error
    except SecretProviderNotFound as error:
        raise CpkServerApplicationError(
            404,
            "secret provider metadata was not found",
        ) from error
    except SecretProviderRegistrationConflict as error:
        raise CpkServerApplicationError(409, str(error)) from error
    except (SecretProviderRegistrationError, TypeError, ValueError) as error:
        raise CpkServerApplicationError(400, str(error)) from error
    return result.descriptor()


def _handle_delegation_signing_key_command(
    service: DelegationSigningKeyRegistrationService,
    request: CpkServerRouteRequest,
    context: TrustedCommandContext,
) -> Mapping[str, object]:
    """Decode public key metadata and secret references into lifecycle commands."""

    payload = _arguments(request)
    _text(payload, "idempotency_key")
    try:
        purpose = DelegationKeyPurpose(
            _optional_text(payload, "purpose")
            or DelegationKeyPurpose.GATEWAY_PROBE.value
        )
        issuer = _path_or_payload(payload, "issuer", "issuer")
        key_id = _path_or_payload(payload, "key_id", "key_id")
        if request.route_id == "command.delegation-key.register":
            result = service.register(
                RegisterDelegationSigningKeyCommand(
                    workspace_id=_workspace_id(payload),
                    purpose=purpose,
                    issuer=issuer,
                    public_key=DelegationPublicKey(
                        key_id=key_id,
                        algorithm=DelegationKeyAlgorithm(
                            _optional_text(payload, "algorithm")
                            or DelegationKeyAlgorithm.ED25519.value
                        ),
                        public_key_pem=_text(payload, "public_key_pem"),
                    ),
                    private_key_reference=SecretReference(
                        _text(payload, "private_key_reference")
                    ),
                    admitted_by=context.actor_id,
                    admitted_at=_text(payload, "admitted_at"),
                    actor_scopes=context.granted_scopes,
                )
            )
        elif request.route_id == "command.delegation-key.activate":
            result = service.activate(
                ActivateDelegationSigningKeyCommand(
                    workspace_id=_workspace_id(payload),
                    purpose=purpose,
                    issuer=issuer,
                    key_id=key_id,
                    activated_by=context.actor_id,
                    activated_at=_text(payload, "activated_at"),
                    actor_scopes=context.granted_scopes,
                )
            )
        elif request.route_id == "command.delegation-key.retire":
            result = service.retire(
                RetireDelegationSigningKeyCommand(
                    workspace_id=_workspace_id(payload),
                    purpose=purpose,
                    issuer=issuer,
                    key_id=key_id,
                    retired_by=context.actor_id,
                    retired_at=_text(payload, "retired_at"),
                    actor_scopes=context.granted_scopes,
                )
            )
        elif request.route_id == "command.delegation-key.revoke":
            result = service.revoke(
                RevokeDelegationSigningKeyCommand(
                    workspace_id=_workspace_id(payload),
                    purpose=purpose,
                    issuer=issuer,
                    key_id=key_id,
                    revoked_by=context.actor_id,
                    revoked_at=_text(payload, "revoked_at"),
                    actor_scopes=context.granted_scopes,
                )
            )
        else:
            raise _unsupported_route(request)
    except DelegationSigningKeyAuthorizationDenied as error:
        raise CpkServerApplicationError(403, str(error)) from error
    except DelegationSigningKeyNotFound as error:
        raise CpkServerApplicationError(404, "delegation signing key was not found") from error
    except DelegationSigningKeyConflict as error:
        raise CpkServerApplicationError(409, str(error)) from error
    except (DelegationSigningKeyError, TypeError, ValueError) as error:
        raise CpkServerApplicationError(400, str(error)) from error
    return result.descriptor()


class CpkServerApprovalService:
    def __init__(self, service: ApprovalCommandService, *, handoff=None, retirement=None, health_reobservation=None) -> None:
        self._service = service
        self._handoff = handoff
        self._health_reobservation = health_reobservation
        self._retirement = retirement

    def _retire_competitor(
        self, request: CpkServerRouteRequest, context: TrustedCommandContext
    ) -> Mapping[str, object]:
        from control_plane_kit_operations.lifecycle import RunLifecycleError
        from control_plane_kit_operations.workspace_permissions import WorkspacePermissionDenied

        if self._retirement is None:
            raise _service_not_configured(request)
        if (set(request.path_parameters) != {"workspace_id"}
                or set(request.payload) != {"original", "later", "idempotency_key"}):
            raise CpkServerApplicationError(400, "expected original and later execution bindings and a retirement key")
        bindings = {}
        for name in ("original", "later"):
            binding = request.payload[name]
            if not isinstance(binding, Mapping) or set(binding) != {"request_id", "run_id", "plan_id", "approval_request_id"}:
                raise CpkServerApplicationError(400, "invalid competing execution binding")
            bindings[name] = {field: _text(binding, field) for field in binding}
        key = _text(request.payload, "idempotency_key")
        try:
            return self._retirement.retire(context, **bindings, idempotency_key=key)
        except WorkspacePermissionDenied:
            failure = (403, "workspace approval permission required")
        except KeyError:
            failure = (404, "competing execution not found")
        except (ValueError, RunLifecycleError):
            failure = (409, "competing execution retirement refused")
        except Exception:
            failure = (503, "retirement outcome unavailable; check with the same retirement key")
        raise CpkServerApplicationError(*failure)

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        context = _trusted_context(request)
        if request.route_id == "command.prepared-replacement-handoff.retire-competitor":
            return self._retire_competitor(request, context)
        if request.route_id in ("command.prepared-replacement-handoff.approve", "command.health-reobservation.approve"):
            from control_plane_kit_operations.workspace_permissions import WorkspacePermissionDenied
            from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError
            from control_plane_kit_operations.lifecycle import RunLifecycleError

            approval = self._handoff
            name = "replacement handoff"
            if request.route_id == "command.health-reobservation.approve":
                approval = self._health_reobservation
                name = "health re-observation"
            if approval is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            required = {"workspace_id", "run_id", "activity_id", "attempt", "dispatch_id",
                        "proposal_fingerprint", "idempotency_key", "next_worker_identity"}
            if set(payload) != required or set(request.path_parameters) & set(request.payload):
                raise CpkServerApplicationError(400, f"invalid {name} approval")
            try:
                successor = _administration_identity(payload["next_worker_identity"])
                prepared = dict(run_id=_text(payload, "run_id"),
                    activity_id=_text(payload, "activity_id"), attempt=_positive_int(payload, "attempt", default=0),
                    dispatch_id=_text(payload, "dispatch_id"), next_worker=successor,
                    proposal_fingerprint=_text(payload, "proposal_fingerprint"),
                    idempotency_key=_text(payload, "idempotency_key"))
            except ValueError:
                raise CpkServerApplicationError(400, f"invalid {name} approval") from None
            try:
                result = approval.approve(context, **prepared)
                return {key: value for key, value in result.items()
                        if key not in ("original_command_key", "idempotency_key")}
            except WorkspacePermissionDenied:
                failure = (403, "workspace approval permission required")
            except KeyError:
                failure = (404, "replacement not found" if approval is self._handoff else "health re-observation not found")
            except (ValueError, RunLifecycleError, ExecutionInvocationControlError):
                failure = (409, f"{name} approval refused")
            except Exception:
                subject = "handoff" if approval is self._handoff else "health re-observation"
                failure = (503, f"{subject} approval outcome unavailable; check with the same approval key")
            raise CpkServerApplicationError(*failure)
        if request.route_id == "command.approval.request":
            payload = _arguments(request)
            result = self._service.execute(
                RequestApproval(
                    session_id=_text(payload, "session_id"),
                    plan_id=_path_or_payload(payload, "plan_id", "plan_id"),
                    actor_id=context.actor_id,
                    actor_scopes=context.granted_scopes,
                    idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                    comment=_optional_text(payload, "comment"),
                )
            )
            return result.descriptor()
        if request.route_id != "command.approval.decide":
            raise _unsupported_route(request)
        payload = _arguments(request)
        result = self._service.execute(
            DecideApproval(
                session_id=_text(payload, "session_id"),
                request_id=_path_or_payload(payload, "approval_id", "request_id"),
                actor_id=context.actor_id,
                actor_scopes=context.granted_scopes,
                decision=ApprovalDecisionKind(_text(payload, "decision")),
                idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                comment=_optional_text(payload, "comment"),
            )
        )
        return result.descriptor()


class CpkServerAdmissionService:
    def __init__(self, service: ExecutionAdmissionCommandService) -> None:
        self._service = service

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        context = _trusted_context(request)
        if request.route_id != "command.deployment.admit":
            raise _unsupported_route(request)
        payload = _arguments(request)
        result = self._service.execute(
            RequestPlanExecution(
                workspace_id=_workspace_id(payload),
                session_id=_text(payload, "session_id"),
                plan_id=_path_or_payload(payload, "plan_id", "plan_id"),
                approval_request_id=_text(payload, "approval_request_id"),
                actor_id=context.actor_id,
                actor_scopes=context.granted_scopes,
                idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                readiness=_readiness(payload),
            )
        )
        return result.descriptor()


class CpkServerLifecycleService:
    def __init__(
        self,
        service: RunLifecycleCommandService,
        *,
        operations: OperationCommandService | None = None,
        advancement: CurrentGraphAdvancementCommandService | None = None,
    ) -> None:
        self._service = service
        self._operations = operations
        self._advancement = advancement

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        context = _trusted_context(request)
        if request.route_id.startswith("command.operation-session."):
            if self._operations is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            if request.route_id == "command.operation-session.start":
                result = self._operations.execute(
                    StartOperationSession(
                        workspace_id=_workspace_id(payload),
                        actor_id=context.actor_id,
                        title=_text(payload, "title"),
                        idempotency_key=IdempotencyKey(
                            _text(payload, "idempotency_key")
                        ),
                        metadata=_string_mapping(payload, "metadata", default={}),
                    )
                )
                return result.descriptor()
            if request.route_id == "command.operation-session.close":
                result = self._operations.execute(
                    CloseOperationSession(
                        session_id=_path_or_payload(payload, "session_id", "session_id"),
                        actor_id=context.actor_id,
                        idempotency_key=IdempotencyKey(
                            _text(payload, "idempotency_key")
                        ),
                    )
                )
                return result.descriptor()
            if request.route_id == "command.operation-session.cancel":
                result = self._operations.execute(
                    CancelOperationSession(
                        session_id=_path_or_payload(payload, "session_id", "session_id"),
                        actor_id=context.actor_id,
                        idempotency_key=IdempotencyKey(
                            _text(payload, "idempotency_key")
                        ),
                    )
                )
                return result.descriptor()
            if request.route_id == "command.operation-session.record-action":
                try:
                    action_type = OperatorCommandKind(_text(payload, "action_type"))
                except ValueError as error:
                    raise CpkServerApplicationError(400, "unknown action_type") from error
                result = self._operations.execute(
                    RecordOperationAction(
                        session_id=_path_or_payload(payload, "session_id", "session_id"),
                        actor_id=context.actor_id,
                        action_type=action_type,
                        idempotency_key=IdempotencyKey(
                            _text(payload, "idempotency_key")
                        ),
                        payload=_mapping(payload, "payload", default={}),
                    )
                )
                return result.descriptor()
        if request.route_id == "command.graph.advance-current":
            if self._advancement is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            command = AdvanceCurrentGraph(
                    workspace_id=_workspace_id(payload),
                    run_id=_path_or_payload(payload, "run_id", "run_id"),
                    plan_id=_text(payload, "plan_id"),
                    expected_current_graph_id=_text(
                        payload,
                        "expected_current_graph_id",
                    ),
                    expected_current_realized_projection_id=_text(
                        payload,
                        "expected_current_realized_projection_id",
                    ),
                    desired_graph_id=_text(payload, "desired_graph_id"),
                    desired_realized_projection_id=_text(
                        payload,
                        "desired_realized_projection_id",
                    ),
                    expected_desired_graph_revision=_nonnegative_integer(
                        payload,
                        "expected_desired_graph_revision",
                    ),
                    authority=_worker_authority(context),
                    fence=ExecutionLeaseFence(
                        context.actor_id,
                        _claim_generation(payload),
                    ),
                    idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
            )
            result = self._advancement.execute_with_diagnostic(command)
            if type(result) is CurrentGraphAdvancementFailure:
                if (result.workspace_id, result.run_id, result.plan_id, result.idempotency_key) != (
                        command.workspace_id, command.run_id, command.plan_id, command.idempotency_key.value):
                    raise CpkServerApplicationError(500, "application service failed")
                raise CpkServerAdvancementFailure(result)
            if type(result) is not CurrentGraphAdvancementResult:
                raise CpkServerApplicationError(500, "application service failed")
            return result.descriptor()
        if request.route_id != "command.run.claim":
            raise _unsupported_route(request)
        payload = _arguments(request)
        result = self._service.execute(
            ClaimAndOpenActivityRun(
                request_id=_path_or_payload(payload, "run_id", "request_id"),
                authority=_worker_authority(context),
                lease_duration=_lease_duration(payload),
                idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
            )
        )
        return result.descriptor()


class CpkServerExecutionService:
    def __init__(
        self,
        service: ExecutionCoordinator,
        *,
        lifecycle: RunLifecycleCommandService | None = None,
        delegation_key_generation: DelegationKeyGenerationCommandService | None = None,
        secret_material_provision: SecretMaterialProvisionCommandService | None = None,
    ) -> None:
        self._service = service
        self._lifecycle = lifecycle
        self._delegation_key_generation = delegation_key_generation
        self._secret_material_provision = secret_material_provision

    async def handle_async(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if request.route_id == "command.deployment.reobserve-health":
            from control_plane_kit_operations.coordinator import (
                ExecutionCoordinatorConflict, ExecutionCoordinatorDenied, health_reobservation_command_key,
            )
            from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError, ExecutionInvocationDenied
            from control_plane_kit_operations.effect_attempt_fold import EffectAttemptFoldConflict, EffectAttemptFoldDenied
            from control_plane_kit_operations.lifecycle import RunLifecycleDenied, RunLifecycleError
            from control_plane_kit_operations.workspace_permissions import WorkspacePermissionDenied

            payload = _arguments(request)
            if (set(payload) != {"workspace_id", "run_id", "claim_generation", "authorization_id"}
                    or set(request.path_parameters) & set(request.payload)):
                raise CpkServerApplicationError(400, "invalid health re-observation command")
            context = _trusted_context(request)
            authorization = _text(payload, "authorization_id")
            try:
                key = health_reobservation_command_key(authorization)
            except ExecutionCoordinatorConflict:
                raise CpkServerApplicationError(400, "invalid health re-observation authorization") from None
            command = ExecuteActivityRun(run_id=_text(payload, "run_id"), authority=_worker_authority(context),
                fence=ExecutionLeaseFence(context.actor_id, _claim_generation(payload)),
                idempotency_key=IdempotencyKey(key), max_effects=1)
            try:
                result = await self._service.reobserve_health(ExecuteManagedActivityRun(command, context),
                    authorization_id=authorization)
            except (ExecutionCoordinatorDenied, ExecutionInvocationDenied, EffectAttemptFoldDenied,
                    WorkspacePermissionDenied, RunLifecycleDenied):
                failure = (403, "worker permission denied for health re-observation")
            except (ExecutionCoordinatorConflict, ExecutionInvocationControlError, EffectAttemptFoldConflict,
                    RunLifecycleError, ValueError):
                failure = (409, "health re-observation could not proceed")
            except Exception:
                failure = (503, "health re-observation outcome unavailable; inspect the run before continuing")
            else:
                return result.descriptor()
            raise CpkServerApplicationError(*failure)
        if request.route_id == "command.prepared-replacement-handoff.execute":
            from control_plane_kit_operations.prepared_runtime_invocations import handoff_dispatch_command_key

            context = _trusted_context(request)
            payload = _arguments(request)
            if (set(payload) != {"workspace_id", "run_id", "claim_generation", "dispatch_id", "handoff_id"}
                    or set(request.path_parameters) & set(request.payload)):
                raise CpkServerApplicationError(400, "invalid handoff command")
            handoff_id = _text(payload, "handoff_id")
            dispatch_id = _text(payload, "dispatch_id")
            if (len(dispatch_id) != 64 or any(ch not in "0123456789abcdef" for ch in dispatch_id)
                    or handoff_id != "prepared-handoff:" + dispatch_id):
                raise CpkServerApplicationError(400, "invalid handoff identity")
            command = ExecuteActivityRun(run_id=_text(payload, "run_id"), authority=_worker_authority(context),
                fence=ExecutionLeaseFence(context.actor_id, _claim_generation(payload)),
                idempotency_key=IdempotencyKey(handoff_dispatch_command_key(handoff_id)), max_effects=1)
            from control_plane_kit_operations.coordinator import ExecutionCoordinatorConflict, ExecutionCoordinatorDenied
            from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError, ExecutionInvocationDenied
            from control_plane_kit_operations.effect_attempt_fold import EffectAttemptFoldDenied, EffectAttemptFoldConflict
            try:
                result = await self._service.execute_handoff(ExecuteManagedActivityRun(command, context),
                    original_dispatch_id=dispatch_id, handoff_id=handoff_id)
            except (ExecutionCoordinatorDenied, ExecutionInvocationDenied, EffectAttemptFoldDenied):
                raise CpkServerApplicationError(403, "worker permission denied for handoff") from None
            except (ExecutionCoordinatorConflict, ExecutionInvocationControlError, EffectAttemptFoldConflict, ValueError):
                raise CpkServerApplicationError(409, "handoff could not proceed") from None
            return result.descriptor()
        if request.route_id not in ("command.deployment.execute", "command.deployment.reobserve-connector"):
            return self.handle(request)
        context = _trusted_context(request)
        payload = _arguments(request)
        command = ExecuteActivityRun(
            run_id=_path_or_payload(payload, "run_id", "run_id"),
            authority=_worker_authority(context),
            fence=ExecutionLeaseFence(context.actor_id, _claim_generation(payload)),
            idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
            max_effects=(1 if request.route_id == "command.deployment.reobserve-connector"
                else _positive_int(payload, "max_effects", default=1)),
        )
        if request.route_id == "command.deployment.reobserve-connector":
            predecessor = EffectAttemptIdentity(RunId(command.run_id), _text(payload, "activity_id"),
                _positive_int(payload, "prior_attempt", default=0))
            result = await self._service.reobserve(ReobserveConnectorConnection(command, context, predecessor))
        else:
            try:
                result = await self._service.execute_managed(ExecuteManagedActivityRun(command, context))
            except ExecutionCommandPreparationFailure as failure:
                raise CpkServerExecutionCommandFailure(command, failure) from None
        return result.descriptor()

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if request.route_id in ("command.delegation-key.generate", "command.delegation-key-generation.reconcile"):
            return self._generation_command(request)
        if request.route_id == "command.secret-material.provision":
            return self._provision_command(request)
        context = _trusted_context(request)
        if request.route_id == "command.run.start":
            if self._lifecycle is None:
                raise _service_not_configured(request)
            payload = _arguments(request)
            result = self._lifecycle.execute(
                StartActivityRun(
                    run_id=_path_or_payload(payload, "run_id", "run_id"),
                    authority=_worker_authority(context),
                    fence=ExecutionLeaseFence(
                        context.actor_id,
                        _claim_generation(payload),
                    ),
                    idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                )
            )
            return result.descriptor()
        if request.route_id != "command.deployment.execute":
            raise _unsupported_route(request)
        payload = _arguments(request)
        result = self._service.execute(
            ExecuteActivityRun(
                run_id=_path_or_payload(payload, "run_id", "run_id"),
                authority=_worker_authority(context),
                fence=ExecutionLeaseFence(
                    context.actor_id,
                    _claim_generation(payload),
                ),
                idempotency_key=IdempotencyKey(_text(payload, "idempotency_key")),
                max_effects=_positive_int(payload, "max_effects", default=1),
            )
        )
        return result.descriptor()

    def _provision_command(self, request):
        # No payload access/copy is permitted before these surface/service checks.
        if request.surface != "http":
            raise CpkServerApplicationError(400, "provision requires the confidential HTTP surface")
        if type(request.path_parameters) is not dict or set(request.path_parameters) != {"workspace_id"}:
            raise CpkServerApplicationError(400, "provision path is malformed")
        context = _trusted_context(request, values=request.path_parameters)
        if self._secret_material_provision is None:
            raise _service_not_configured(request)
        navigation = None
        try:
            return self._secret_material_provision.provision_encoded(context, request.payload).descriptor()
        except ProvisionAttemptAuthorizationDenied:
            failure = (403, "current provision authority is unavailable or denied")
        except ProvisionRequestConflict as error:
            navigation = (error.workspace_id, error.request_id)
            failure = (409, "provision request already exists")
        except ProvisionAttemptConflict:
            failure = (409, "provision conflicts with current or recorded truth")
        except ProvisionCommandUnavailable:
            failure = (503, "provision outcome could not be durably completed")
        except ProvisionAttemptError:
            failure = (400, "provision request is malformed")
        if navigation is not None:
            raise CpkServerProvisionConflict(*navigation)
        raise CpkServerApplicationError(*failure)

    def _generation_command(self, request):
        payload = _closed_generation_arguments(request)
        context = _trusted_context(request, values=payload)
        if self._delegation_key_generation is None:
            raise _service_not_configured(request)
        try:
            if request.route_id == "command.delegation-key.generate":
                result = self._delegation_key_generation.generate(GenerateDelegationKeyCommand(
                    context=context, request_id=_text(payload, "request_id"),
                    provider_registration_id=_text(payload, "provider_registration_id"),
                    secret_reference=SecretReference(_text(payload, "secret_reference")),
                    purpose=DelegationKeyPurpose(_text(payload, "purpose")),
                    issuer=_text(payload, "issuer"),
                ))
            else:
                result = self._delegation_key_generation.reconcile(ReconcileDelegationKeyGenerationCommand(
                    context=context, request_id=_text(payload, "request_id"),
                ))
            return result.descriptor()
        except GenerationAttemptAuthorizationDenied:
            failure = (403, "current generation authority is unavailable or denied")
        except GenerationAttemptNotFound:
            failure = (404, "generation request is unavailable")
        except GenerationAttemptConflict:
            failure = (409, "generation request conflicts with current or recorded truth")
        except GenerationCommandUnavailable:
            failure = (503, "generation outcome could not be durably completed")
        except (GenerationAttemptError, ValueError, TypeError):
            failure = (400, "generation request is malformed")
        raise CpkServerApplicationError(*failure)


def _current_health_arguments(request: CpkServerRouteRequest, *, receipt: bool) -> dict[str, object]:
    path_keys = {"workspace_id", "observation_id"} if receipt else {"workspace_id"}
    body_keys = set() if receipt else {"node_id", "provider_socket_name", "health_kind", "idempotency_key"}
    path, body = request.path_parameters, request.payload
    if request.surface == "http" and set(path) == path_keys and set(body) == body_keys:
        return {**path, **body}
    if request.surface == "mcp" and not path and set(body) == path_keys | body_keys:
        return dict(body)
    raise CpkServerApplicationError(400, "health observation arguments are malformed")


@contextmanager
def _current_health_errors():
    from control_plane_kit_operations.current_health_observations import (
        CurrentHealthObservationConflict, CurrentHealthObservationDenied, CurrentHealthObservationInvalid,
        CurrentHealthObservationNotFound, CurrentHealthObservationUnavailable,
    )
    try:
        yield
        return
    except CurrentHealthObservationDenied:
        failure = (403, "current health observation authority is denied")
    except CurrentHealthObservationNotFound:
        failure = (404, "health observation was not found")
    except CurrentHealthObservationConflict:
        failure = (409, "health observation conflicts with current or recorded state")
    except CurrentHealthObservationInvalid:
        failure = (400, "health observation arguments are malformed")
    except CurrentHealthObservationUnavailable:
        failure = (503, "current health observation is unavailable")
    raise CpkServerApplicationError(*failure)


class CpkServerObservationService:
    def __init__(self, gateway_probes, current_health_observations):
        self._probes = gateway_probes
        self._current_health = current_health_observations

    def handle(self, request):
        if request.route_id == "command.current-health.observe":
            _trusted_context(request)
            raise CpkServerApplicationError(503, "health observation requires asynchronous dispatch")
        return self._probes.handle(request)

    async def observe(self, request):
        args = _current_health_arguments(request, receipt=False)
        context = _trusted_context(request, values=args)
        if self._current_health is None:
            raise _service_not_configured(request)
        with _current_health_errors():
            return await self._current_health.observe(
                context,
                node_id=_text(args, "node_id"),
                provider_socket_name=_text(args, "provider_socket_name"),
                health_kind=_text(args, "health_kind"),
                idempotency_key=_text(args, "idempotency_key"),
            )


class CpkServerGatewayProbeService:
    """Public route adapter for operations-owned delegated gateway probes."""

    def __init__(self, service: GatewayProbeCommandService) -> None:
        self._service = service

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if request.route_id != "command.gateway-probe.request":
            raise _unsupported_route(request)
        context = _trusted_context(request)
        payload = _arguments(request)
        raw_kind = _text(payload, "kind")
        try:
            kind = GatewayProbeCommandKind(raw_kind)
            result = self._service.execute(
                RequestGatewayProbe(
                    context=context,
                    request_id=_text(payload, "request_id"),
                    expected_current_graph_id=_text(
                        payload,
                        "expected_current_graph_id",
                    ),
                    gateway_node_id=_path_or_payload(
                        payload,
                        "gateway_node_id",
                        "gateway_node_id",
                    ),
                    request=GatewayProbeRequest(
                        kind=kind,
                        target_id=GatewayTargetId(_text(payload, "target_id")),
                        path=_optional_text(payload, "path"),
                    ),
                    access_path=GatewayProbeAccessPath(
                        _optional_text(payload, "access_path")
                        or GatewayProbeAccessPath.RUNTIME_PRIVATE.value
                    ),
                )
            )
        except GatewayProbeAuthorizationDenied as error:
            raise CpkServerApplicationError(403, str(error)) from error
        except GatewayProbeNotFound as error:
            raise CpkServerApplicationError(404, str(error)) from error
        except GatewayProbeConflict as error:
            raise CpkServerApplicationError(409, str(error)) from error
        except (GatewayProbeError, TypeError, ValueError) as error:
            raise CpkServerApplicationError(400, str(error)) from error
        return result.descriptor()


_ADMINISTRATION_ARGUMENTS = {
    "command.workspace-administration.create": ({"name", "idempotency_key"}, {"metadata"}),
    "command.workspace-permission.grant": ({"target", "scopes", "expected_revision", "idempotency_key"}, set()),
    "command.workspace-permission.revoke": ({"target", "scopes", "expected_revision", "idempotency_key"}, set()),
    "command.managed-runtime-access.grant": (
        {"runtime_id", "authority_ref", "registration_id", "capability_id", "expected_revision", "idempotency_key"}, set()),
    "command.managed-runtime-access.revoke": (
        {"runtime_id", "authority_ref", "expected_revision", "idempotency_key"}, set()),
    "read.workspace-permissions": (set(), {"limit", "after"}),
    "read.workspace-permission": ({"target"}, set()),
    "read.workspace-permission-history": ({"target"}, {"limit", "after"}),
    "read.managed-runtime-assignments": (set(), {"limit", "after"}),
    "read.managed-runtime-assignment": ({"runtime_id", "authority_ref"}, set()),
    "read.managed-runtime-assignment-history": ({"runtime_id", "authority_ref"}, {"limit", "after"}),
}


def _administration_identity(value):
    if type(value) is not dict or set(value) != {"issuer", "subject_id", "kind"}:
        raise ValueError("identity shape")
    return _permission_identity(PrincipalIdentity(value["issuer"], value["subject_id"], PrincipalKind(value["kind"])))


def _administration_cursor(route_id, value, context, workspace_id, target=None, runtime=None, authority=None):
    if type(value) is not dict:
        raise ValueError("cursor shape")
    if route_id == "read.workspace-permissions":
        if set(value) != {"kind", "installation_id", "workspace_id", "after"} or value["kind"] != "workspace-permissions":
            raise ValueError("cursor shape")
        cursor = WorkspacePermissionListCursor(value["installation_id"], value["workspace_id"],
            _administration_identity(value["after"]))
    elif route_id == "read.workspace-permission-history":
        if (set(value) != {"kind", "installation_id", "workspace_id", "target", "after_revision"}
                or value["kind"] != "workspace-permission-history"):
            raise ValueError("cursor shape")
        cursor = WorkspacePermissionHistoryCursor(value["installation_id"], value["workspace_id"],
            _administration_identity(value["target"]), value["after_revision"])
        if cursor.target != target:
            raise ValueError("cursor target")
    elif route_id == "read.managed-runtime-assignments":
        if set(value) != {"installation_id", "workspace_id", "after_runtime_id", "after_authority_ref"}:
            raise ValueError("cursor shape")
        cursor = ManagedRuntimeAssignmentListCursor(value["installation_id"], value["workspace_id"],
            value["after_runtime_id"], RuntimeAuthorityReference(value["after_authority_ref"]))
    elif route_id == "read.managed-runtime-assignment-history":
        if set(value) != {"installation_id", "workspace_id", "runtime_id", "authority_ref", "after_revision"}:
            raise ValueError("cursor shape")
        cursor = ManagedRuntimeAssignmentHistoryCursor(value["installation_id"], value["workspace_id"],
            value["runtime_id"], RuntimeAuthorityReference(value["authority_ref"]), value["after_revision"])
        if (cursor.runtime_id, cursor.authority_ref) != (runtime, authority):
            raise ValueError("cursor target")
    else:
        raise ValueError("cursor route")
    if (cursor.installation_id, cursor.workspace_id) != (context.installation_id, workspace_id):
        raise ValueError("cursor scope")
    return cursor


def _decode_administration_request(request, context):
    """Pure closed argument preparation; owner calls never occur in this function."""
    if type(request.path_parameters) is not dict or type(request.payload) is not dict:
        raise ValueError("argument mappings")
    required, optional = _ADMINISTRATION_ARGUMENTS[request.route_id]
    path, payload = request.path_parameters, request.payload
    create = request.route_id == "command.workspace-administration.create"
    if request.surface == "http" and not create:
        valid = set(path) == {"workspace_id"} and required <= set(payload) <= required | optional
    elif request.surface == "mcp" or (request.surface == "http" and create):
        fields = required | {"workspace_id"}
        valid = not path and fields <= set(payload) <= fields | optional
    else:
        valid = False
    if not valid or set(path) & set(payload):
        raise ValueError("argument fields")
    values = {**path, **payload}
    workspace = _permission_text(values["workspace_id"])
    if create:
        if "metadata" in values and type(values["metadata"]) is not dict:
            raise ValueError("metadata shape")
        command, _ = _prepare_administration_command(context, workspace_id=workspace,
            name=values["name"], idempotency_key=IdempotencyKey(values["idempotency_key"]),
            metadata=values.get("metadata"))
        WorkspaceRecord(command.workspace_id, command.name, metadata=command.metadata)
        return dict(workspace_id=command.workspace_id, name=command.name,
            idempotency_key=command.idempotency_key, metadata=command.metadata)
    args = {"workspace_id": workspace}
    if "target" in required:
        args["target"] = _administration_identity(values["target"])
    if "runtime_id" in required:
        args["runtime_id"] = _permission_text(values["runtime_id"])
        args["authority_ref"] = _management_reference(RuntimeAuthorityReference(values["authority_ref"]))
    if request.route_id.startswith("command."):
        args.update(context=context, expected_revision=values["expected_revision"],
            idempotency_key=IdempotencyKey(values["idempotency_key"]))
        if "scopes" in required:
            if type(values["scopes"]) is not list or not 1 <= len(values["scopes"]) <= len(PolicyScope):
                raise ValueError("scopes shape")
            args["scopes"] = tuple(PolicyScope(value) for value in values["scopes"])
            constructor = (GrantWorkspacePermissions if request.route_id == "command.workspace-permission.grant"
                else RevokeWorkspacePermissions)
        elif request.route_id == "command.managed-runtime-access.grant":
            args.update(registration_id=values["registration_id"], capability_id=values["capability_id"])
            constructor = GrantManagedRuntimeAccess
        else:
            constructor = RevokeManagedRuntimeAccess
        return constructor(**args)
    if "limit" in optional:
        limit = values.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError("page limit")
        args["limit"] = limit
        args["cursor"] = (_administration_cursor(request.route_id, values["after"], context, workspace,
            args.get("target"), args.get("runtime_id"), args.get("authority_ref")) if "after" in values else None)
    return args


class CpkServerWorkspaceAdministrationService:
    """Closed public projection of existing installation-administration owners."""

    def __init__(self, *, administration_policy: WorkspaceAdministrationPolicy,
            workspaces: WorkspaceCommandService, permission_commands: WorkspacePermissionCommandService,
            permission_reads: WorkspacePermissionReadService,
            management_commands: ManagedRuntimeAssignmentCommandService,
            management_reads: ManagedRuntimeAssignmentReadService):
        if type(administration_policy) is not WorkspaceAdministrationPolicy:
            raise ValueError("workspace administration policy is required")
        self._policy = administration_policy
        self._workspaces = workspaces
        self._permission_commands, self._permission_reads = permission_commands, permission_reads
        self._management_commands, self._management_reads = management_commands, management_reads

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if (request.service_role is not ControlPlaneServiceRole.AUTHORIZATION
                or request.route_id not in _ADMINISTRATION_ARGUMENTS):
            raise CpkServerApplicationError(404, "unknown administration route")
        denied = False
        try:
            context = self._policy.authorize(request.principal)
        except WorkspacePermissionDenied:
            denied = True
        if denied:
            raise CpkServerApplicationError(403, "workspace administration is denied")
        malformed = False
        try:
            prepared = _decode_administration_request(request, context)
        except (ValueError, TypeError, KeyError, OverflowError, InvalidOperationCommand):
            malformed = True
        if malformed:
            raise CpkServerApplicationError(400, "administration arguments are malformed")
        try:
            route = request.route_id
            if route == "command.workspace-administration.create":
                result = self._workspaces.create_as_administrator(context, **prepared)
            elif route == "command.workspace-permission.grant":
                result = self._permission_commands.grant(prepared)
            elif route == "command.workspace-permission.revoke":
                result = self._permission_commands.revoke(prepared)
            elif route == "command.managed-runtime-access.grant":
                result = self._management_commands.grant(prepared)
            elif route == "command.managed-runtime-access.revoke":
                result = self._management_commands.revoke(prepared)
            elif route == "read.workspace-permissions":
                result = self._permission_reads.list(context, **prepared)
            elif route == "read.workspace-permission":
                result = self._permission_reads.inspect(context, **prepared)
            elif route == "read.workspace-permission-history":
                result = self._permission_reads.history(context, **prepared)
            elif route == "read.managed-runtime-assignments":
                result = self._management_reads.list(context, **prepared)
            elif route == "read.managed-runtime-assignment":
                result = self._management_reads.inspect(context, **prepared)
            else:
                result = self._management_reads.history(context, **prepared)
            return result.descriptor()
        except WorkspacePermissionDenied:
            failure = (403, "workspace administration is denied")
        except (WorkspacePermissionNotFound, ManagedRuntimeAssignmentNotFound):
            failure = (404, "requested administration resource was not found")
        except (WorkspacePermissionConflict, ManagedRuntimeAssignmentConflict):
            failure = (409, "administration command conflicts with retained truth")
        except Exception:
            failure = (503, "administration outcome is unavailable")
        raise CpkServerApplicationError(*failure)


_PROVIDER_POLICY_ROUTES = frozenset(
    {
        "command.provider-policy.grant",
        "command.provider-policy.revoke",
        "command.provider-policy.reconcile",
        "read.provider-policy-command",
        "read.provider-policy-grant",
        "read.provider-policy-grants",
    }
)

_PROVIDER_POLICY_PATH_FIELDS = {
    "command.provider-policy.grant": {"logical_provider_id"},
    "command.provider-policy.revoke": {"logical_provider_id", "grant_id"},
    "command.provider-policy.reconcile": {"logical_provider_id", "command_id"},
    "read.provider-policy-command": {"logical_provider_id", "command_id"},
    "read.provider-policy-grant": {"logical_provider_id", "grant_id"},
    "read.provider-policy-grants": {"logical_provider_id"},
}
_PROVIDER_POLICY_COMMAND_DESCRIPTOR_BYTES = 60 * 1024


def _provider_policy_selector(request: CpkServerRouteRequest) -> str:
    """Read only the bounded admission selector before decoding other MCP fields."""
    if type(request.path_parameters) is not dict or type(request.payload) is not dict:
        raise ValueError("provider-policy argument mappings are malformed")
    if request.surface == "http":
        required = _PROVIDER_POLICY_PATH_FIELDS[request.route_id]
        if set(request.path_parameters) != required:
            raise ValueError("provider-policy path is malformed")
        value = request.path_parameters.get("logical_provider_id")
    elif request.surface == "mcp":
        if request.path_parameters:
            raise ValueError("provider-policy MCP path is malformed")
        value = request.payload.get("logical_provider_id")
    else:
        raise ValueError("provider-policy surface is malformed")
    if type(value) is not str:
        raise ValueError("provider-policy selector is malformed")
    return value


def _provider_policy_arguments(
    request: CpkServerRouteRequest,
) -> tuple[dict[str, str], dict[str, object]]:
    required = _PROVIDER_POLICY_PATH_FIELDS[request.route_id]
    raw_path = request.path_parameters
    raw_payload = request.payload
    if request.surface == "http":
        valid = set(raw_path) == required and not set(raw_path) & set(raw_payload)
        path = dict(raw_path)
        payload = deepcopy(dict(raw_payload))
    elif request.surface == "mcp":
        valid = not raw_path and required <= set(raw_payload)
        path = {name: raw_payload[name] for name in required}
        payload = deepcopy(
            {name: value for name, value in raw_payload.items() if name not in required}
        )
    else:
        valid = False
        path, payload = {}, {}
    if (
        not valid
        or any(type(value) is not str for value in path.values())
        or path.get("logical_provider_id") is None
    ):
        raise ValueError("provider-policy arguments are malformed")
    return path, payload


def _provider_policy_coordinate(value: object) -> ProviderPolicyCoordinate:
    if not isinstance(value, Mapping) or set(value) != {
        "subject",
        "workspace_id",
        "action",
        "intent",
    }:
        raise ValueError("provider-policy coordinate is malformed")
    return ProviderPolicyCoordinate(
        value["subject"], value["workspace_id"], value["action"], value["intent"]
    )


def _decode_provider_policy_request(
    route: str,
    payload: Mapping[str, object],
    context: ProviderPolicyInvocationContext,
    path: Mapping[str, str],
):
    if route in {"command.provider-policy.grant", "command.provider-policy.revoke"}:
        if set(payload) != {"coordinate", "expected_revision", "idempotency_key"}:
            raise ValueError("provider-policy mutation is malformed")
        arguments = dict(
            context=context,
            coordinate=_provider_policy_coordinate(payload["coordinate"]),
            expected_revision=payload["expected_revision"],
            idempotency_key=IdempotencyKey(payload["idempotency_key"]),
        )
        if route == "command.provider-policy.grant":
            return GrantProviderPolicy(**arguments)
        ProviderPolicyReadRequest(
            context.binding.logical_provider_id, path["grant_id"]
        )
        return RevokeProviderPolicy(**arguments, grant_id=path["grant_id"])
    if route == "command.provider-policy.reconcile":
        if payload:
            raise ValueError("provider-policy reconcile request is malformed")
        return ReconcileProviderPolicy(context, path["command_id"])
    if route == "read.provider-policy-command":
        if payload:
            raise ValueError("provider-policy command read is malformed")
        command_id = path["command_id"]
        if (
            len(command_id) != 64
            or any(value not in "0123456789abcdef" for value in command_id)
        ):
            raise ValueError("provider-policy command_id is malformed")
        return command_id
    if route == "read.provider-policy-grant":
        if payload:
            raise ValueError("provider-policy grant read is malformed")
        return ProviderPolicyReadRequest(
            context.binding.logical_provider_id, path["grant_id"]
        )
    allowed = {
        "subject",
        "workspace_id",
        "action",
        "intent_mode",
        "intent",
        "limit",
        "after_grant_id",
    }
    if not set(payload) <= allowed:
        raise ValueError("provider-policy list request is malformed")
    return ProviderPolicyListRequest(
        logical_provider_id=context.binding.logical_provider_id,
        subject=payload.get("subject"),
        workspace_id=payload.get("workspace_id"),
        action=payload.get("action"),
        intent_mode=ProviderPolicyIntentMode(payload.get("intent_mode", "any")),
        intent=payload.get("intent"),
        limit=payload.get("limit", 100),
        after_grant_id=payload.get("after_grant_id"),
    )


def _provider_policy_grant_descriptor(
    grant: ProviderPolicyGrantRecord,
) -> dict[str, object]:
    if type(grant) is not ProviderPolicyGrantRecord:
        raise ValueError("provider-policy grant result is malformed")
    return {
        "grant_id": grant.grant_id,
        "coordinate": grant.coordinate.descriptor(),
        "origin": grant.origin,
        "granted_at": grant.granted_at,
        "revoked_at": grant.revoked_at,
    }


def _provider_policy_result_descriptor(
    result: ProviderPolicyCommandResult,
) -> dict[str, object]:
    return {
        "operation": result.operation.value,
        "coordinate": result.coordinate.descriptor(),
        "expected_revision": result.expected_revision,
        "outcome": result.outcome.value,
        "code": result.code,
        "grant_id": result.grant_id,
        "resulting_revision": result.resulting_revision,
        "occurred_at": result.occurred_at,
    }


def _provider_policy_observation_descriptor(
    observation: ProviderPolicyOutcomeObservation,
) -> dict[str, object]:
    result = None
    failure = None
    if observation.canonical_result is not None:
        result = _provider_policy_result_descriptor(observation.canonical_result)
    else:
        failure = {
            "code": observation.failure.code.value,
            "effect_may_have_occurred": observation.failure.effect_may_have_occurred,
        }
    return {
        "source": observation.source.value,
        "observed_at": observation.observed_at,
        "matches_intent": observation.matches_intent,
        "result": result,
        "failure": failure,
    }


def _provider_policy_record_descriptor(
    record: ProviderPolicyCommandRecord,
) -> dict[str, object]:
    if type(record) is not ProviderPolicyCommandRecord:
        raise ValueError("provider-policy command result is malformed")
    descriptor = {
        "command_id": record.command_id,
        "logical_provider_id": record.command.logical_provider_id,
        "operation": record.command.operation.value,
        "coordinate": record.command.coordinate.descriptor(),
        "expected_revision": record.command.expected_revision,
        "grant_id": getattr(record.command, "grant_id", None),
        "state": record.state.value,
        "created_at": record.created_at,
        "dispatch_claimed_at": record.dispatch_claimed_at,
        "observation_count": record.observation_count,
        "evidence_integrity_conflict": record.evidence_integrity_conflict,
        "has_matching_result": record.has_matching_result,
        "has_definite_refusal": record.has_definite_refusal,
        "observations": [],
        "observations_omitted": record.observation_count,
    }
    if _provider_policy_json_bytes(descriptor) > _PROVIDER_POLICY_COMMAND_DESCRIPTOR_BYTES:
        raise ValueError("provider-policy command summary exceeds its public budget")
    for observation in record.observations:
        projected = _provider_policy_observation_descriptor(observation)
        candidate = {**descriptor, "observations": [*descriptor["observations"], projected]}
        candidate["observations_omitted"] = record.observation_count - len(
            candidate["observations"]
        )
        if _provider_policy_json_bytes(candidate) > _PROVIDER_POLICY_COMMAND_DESCRIPTOR_BYTES:
            break
        descriptor = candidate
    return descriptor


def _provider_policy_json_bytes(value: Mapping[str, object]) -> int:
    return len(
        json.dumps(
            value,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
    )


def _provider_policy_response_descriptor(result) -> dict[str, object]:
    if type(result) is ProviderPolicyCommandRecord:
        return _provider_policy_record_descriptor(result)
    if type(result) is ProviderPolicyGrantRead:
        return {
            "revision": result.revision,
            "grant": _provider_policy_grant_descriptor(result.grant),
        }
    if type(result) is ProviderPolicyGrantPage:
        return {
            "revision": result.revision,
            "grants": [
                _provider_policy_grant_descriptor(grant) for grant in result.grants
            ],
            "next_after": result.next_after,
        }
    raise ValueError("provider-policy response is malformed")


class CpkServerProviderPolicyAdministrationService:
    """Closed public adapter over dedicated provider-policy Operations owners."""

    def __init__(
        self,
        *,
        administration_policy: ProviderPolicyAdministrationPolicy,
        commands: ProviderPolicyCommandService,
        current_reads: ProviderPolicyCurrentReadService,
    ) -> None:
        if type(administration_policy) is not ProviderPolicyAdministrationPolicy:
            raise ValueError("provider-policy administration policy is required")
        for owner, methods in (
            (commands, ("grant", "revoke", "reconcile", "read")),
            (current_reads, ("read", "list")),
        ):
            if any(not callable(getattr(owner, method, None)) for method in methods):
                raise ValueError("provider-policy owner is malformed")
        self._policy = administration_policy
        self._commands = commands
        self._current_reads = current_reads

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if (
            request.service_role is not ControlPlaneServiceRole.AUTHORIZATION
            or request.route_id not in _PROVIDER_POLICY_ROUTES
        ):
            raise CpkServerApplicationError(404, "unknown provider-policy route")
        try:
            logical_provider_id = _provider_policy_selector(request)
        except (ValueError, TypeError, KeyError):
            raise CpkServerApplicationError(
                400, "provider-policy arguments are malformed"
            ) from None
        try:
            context = self._policy.authorize(request.principal, logical_provider_id)
        except ProviderPolicyAdministrationDenied:
            raise CpkServerApplicationError(
                403, "provider-policy administration is denied"
            ) from None
        except ProviderPolicyCommandError:
            raise CpkServerApplicationError(
                400, "provider-policy arguments are malformed"
            ) from None
        try:
            path, payload = _provider_policy_arguments(request)
            prepared = _decode_provider_policy_request(
                request.route_id, payload, context, path
            )
        except (ValueError, TypeError, KeyError, OverflowError, ProviderPolicyCommandError):
            raise CpkServerApplicationError(
                400, "provider-policy arguments are malformed"
            ) from None
        try:
            route = request.route_id
            if route == "command.provider-policy.grant":
                result = self._commands.grant(prepared)
            elif route == "command.provider-policy.revoke":
                result = self._commands.revoke(prepared)
            elif route == "command.provider-policy.reconcile":
                result = self._commands.reconcile(prepared)
            elif route == "read.provider-policy-command":
                result = self._commands.read(context, prepared)
            elif route == "read.provider-policy-grant":
                result = self._current_reads.read(context, prepared)
            else:
                result = self._current_reads.list(context, prepared)
            return _provider_policy_response_descriptor(result)
        except ProviderPolicyAdministrationDenied:
            failure = (403, "provider-policy administration is denied")
        except ProviderPolicyCommandNotFound:
            failure = (404, "provider-policy command was not found")
        except ProviderPolicyCommandConflict:
            failure = (409, "provider-policy command conflicts with retained truth")
        except ProviderPolicyCommandUnavailable:
            failure = (503, "provider-policy command outcome is unavailable")
        except ProviderPolicyFailure as error:
            status = {
                ProviderPolicyErrorCode.DENIED: 403,
                ProviderPolicyErrorCode.MISSING: 404,
                ProviderPolicyErrorCode.CONFLICT: 409,
            }.get(error.code, 503)
            failure = (status, "provider-policy current state is unavailable")
        except Exception:
            failure = (503, "provider-policy outcome is unavailable")
        raise CpkServerApplicationError(*failure)


class CpkServerAuthorizationService:
    """Closed route-family dispatch for independently authorized services."""

    def __init__(
        self,
        *,
        workspace_administration: CpkServerWorkspaceAdministrationService | None = None,
        provider_policy_administration: CpkServerProviderPolicyAdministrationService
        | None = None,
    ) -> None:
        self._workspace = workspace_administration
        self._provider_policy = provider_policy_administration

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if request.service_role is not ControlPlaneServiceRole.AUTHORIZATION:
            raise CpkServerApplicationError(404, "unknown authorization route")
        if request.route_id in _ADMINISTRATION_ARGUMENTS:
            if self._workspace is None:
                raise CpkServerApplicationError(404, "workspace administration is unavailable")
            return self._workspace.handle(request)
        if request.route_id in _PROVIDER_POLICY_ROUTES:
            if self._provider_policy is None:
                raise CpkServerApplicationError(404, "provider-policy administration is unavailable")
            return self._provider_policy.handle(request)
        raise CpkServerApplicationError(404, "unknown authorization route")


class CpkServerUnsupportedService:
    """Explicit placeholder for service roles not extracted into operations yet."""

    def __init__(self, role: ControlPlaneServiceRole) -> None:
        self._role = role

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        _trusted_context(request)
        raise CpkServerApplicationError(
            501,
            f"{self._role.value} service is not implemented in operations yet",
        )


def _handle_lease_renewal(request, service):
    from control_plane_kit_operations.lifecycle import (
        RunLifecycleConflict, RunLifecycleDenied, RunLifecycleIdempotencyConflict, RunLifecycleNotFound,
    )

    context = _trusted_context(request)
    confirm = request.route_id == "command.execution-lease-renewal.confirm"
    if confirm:
        path = {"workspace_id", "run_id"}
        body = {"idempotency_key", "proposal_fingerprint"}
        if request.surface == "http":
            valid = set(request.path_parameters) == path and set(request.payload) == body
        else:
            valid = request.surface == "mcp" and not request.path_parameters and set(request.payload) == path | body
        if not valid:
            raise CpkServerApplicationError(400, "invalid lease confirmation arguments")
        values = _arguments(request)
        fingerprint = values["proposal_fingerprint"]
        if type(fingerprint) is not str or re.fullmatch(r"[a-f0-9]{64}", fingerprint) is None:
            raise CpkServerApplicationError(400, "invalid lease proposal fingerprint")
    else:
        values = _closed_read_arguments(request)
    try:
        run_id = RunId(values["run_id"]).value
        for key, max_bytes in (("action_id", 512), ("idempotency_key", 200)):
            if key in values:
                value = values[key]
                if type(value) is not str or not value.strip() or len(value.encode()) > max_bytes or not value.isprintable():
                    raise ValueError
    except ValueError:
        raise CpkServerApplicationError(400, "invalid lease renewal identifier") from None

    if service is None:
        raise CpkServerApplicationError(503, "workspace lease renewal is unavailable")
    try:
        if confirm:
            return service.confirm(context, run_id=run_id, proposal_fingerprint=fingerprint,
                                   idempotency_key=values["idempotency_key"])
        if request.route_id == "read.execution-lease-renewal-receipt":
            return service.receipt(context, run_id=run_id, action_id=values["action_id"])
        return service.preview(context, run_id=run_id)
    except (WorkspacePermissionDenied, RunLifecycleDenied):
        raise CpkServerApplicationError(403, "workspace lease permission denied") from None
    except RunLifecycleNotFound:
        raise CpkServerApplicationError(404, "lease renewal record not found") from None
    except RunLifecycleIdempotencyConflict:
        raise CpkServerApplicationError(409, "renewal key already identifies a different decision") from None
    except RunLifecycleConflict:
        raise CpkServerApplicationError(409, "renewal checkpoint changed or is ineligible") from None


class CpkServerRecoveryService(CpkServerUnsupportedService):
    def __init__(self, lease_renewal):
        super().__init__(ControlPlaneServiceRole.RECOVERY)
        self._renewal = lease_renewal

    def handle(self, request: CpkServerRouteRequest) -> Mapping[str, object]:
        if request.route_id == "command.execution-lease-renewal.confirm":
            return _handle_lease_renewal(request, self._renewal)
        return super().handle(request)


def cpk_server_services(
    *,
    unit_of_work_factory: Callable[[], Any],
    planning: ActivityPlanningCommandService,
    approval: ApprovalCommandService,
    admission: ExecutionAdmissionCommandService,
    lifecycle: RunLifecycleCommandService,
    execution: ExecutionCoordinator,
    workspaces: WorkspaceCommandService | None = None,
    products: ProductRegistrationService | None = None,
    image_pull_authorities: ImagePullAuthorityRegistrationService | None = None,
    runtime_authorities: RuntimeAuthorityRegistrationService | None = None,
    ingress_authorities: IngressAuthorityRegistrationService | None = None,
    secret_providers: SecretProviderRegistrationService | None = None,
    delegation_signing_keys: DelegationSigningKeyRegistrationService | None = None,
    delegation_key_generation: DelegationKeyGenerationCommandService | None = None,
    secret_material_provision: SecretMaterialProvisionCommandService | None = None,
    desired_topology_drafts: DesiredTopologyDraftCommandService | None = None,
    desired_graphs: DesiredGraphCommandService | None = None,
    operations: OperationCommandService | None = None,
    advancement: CurrentGraphAdvancementCommandService | None = None,
    gateway_probes: GatewayProbeCommandService | None = None,
    current_health_observations=None,
    deployment_program: DeploymentProgram | None = None,
    workspace_administration: CpkServerWorkspaceAdministrationService | None = None,
    provider_policy_administration: CpkServerProviderPolicyAdministrationService
    | None = None,
    clock: Callable[[], object] | None = None,
    lease_renewal_installation_id: str | None = None,
) -> Mapping[ControlPlaneServiceRole, CpkServerApplicationService]:
    """Return the complete service map required by cpk-server composition."""
    from control_plane_kit_operations.execution_lease_recovery_interpreter import ExecutionLeaseRecoveryCommandService
    from control_plane_kit_operations.competing_execution_retirement import CompetingExecutionRetirementService
    from control_plane_kit_operations.prepared_replacement_handoff_approval import PreparedReplacementHandoffApprovalService
    from control_plane_kit_operations.health_reobservation import HealthReobservationApprovalService

    renewal = None
    if lease_renewal_installation_id is not None:
        renewal = ExecutionLeaseRecoveryCommandService(
            unit_of_work_factory, id_factory=lambda: str(uuid4()), installation_id=lease_renewal_installation_id,
        )
    if (
        deployment_program is None
        and operations is not None
        and desired_graphs is not None
    ):
        deployment_program = DeploymentProgram(
            operations,
            desired_graphs,
            planning,
            approval,
            saved_preparations=SavedDeploymentPreparationService(unit_of_work_factory, operations),
        )
    return {
        ControlPlaneServiceRole.PLANNING: CpkServerPlanningService(
            planning,
            workspaces=workspaces,
            products=products,
            image_pull_authorities=image_pull_authorities,
            runtime_authorities=runtime_authorities,
            ingress_authorities=ingress_authorities,
            secret_providers=secret_providers,
            delegation_signing_keys=delegation_signing_keys,
            desired_topology_drafts=desired_topology_drafts,
            product_topologies=ProductTopologyAuthoringService(unit_of_work_factory),
            desired_graphs=desired_graphs,
            deployment_program=deployment_program,
        ),
        ControlPlaneServiceRole.APPROVAL: CpkServerApprovalService(approval,
            handoff=PreparedReplacementHandoffApprovalService(unit_of_work_factory, installation_id=None),
            health_reobservation=HealthReobservationApprovalService(unit_of_work_factory, installation_id=None),
            retirement=CompetingExecutionRetirementService(unit_of_work_factory)),
        ControlPlaneServiceRole.ADMISSION: CpkServerAdmissionService(admission),
        ControlPlaneServiceRole.LIFECYCLE: CpkServerLifecycleService(
            lifecycle,
            operations=operations,
            advancement=advancement,
        ),
        ControlPlaneServiceRole.EXECUTION: CpkServerExecutionService(
            execution,
            lifecycle=lifecycle,
            delegation_key_generation=delegation_key_generation,
            secret_material_provision=secret_material_provision,
        ),
        ControlPlaneServiceRole.READS: CpkServerReadService(
            unit_of_work_factory,
            clock=clock,
            lease_renewal=renewal,
            current_health_observations=current_health_observations,
        ),
        ControlPlaneServiceRole.OBSERVATION: CpkServerObservationService(
            CpkServerUnsupportedService(ControlPlaneServiceRole.OBSERVATION)
            if gateway_probes is None
            else CpkServerGatewayProbeService(gateway_probes),
            current_health_observations,
        ),
        ControlPlaneServiceRole.RECOVERY: CpkServerRecoveryService(renewal),
        ControlPlaneServiceRole.AUTHORIZATION: CpkServerAuthorizationService(
            workspace_administration=workspace_administration,
            provider_policy_administration=provider_policy_administration,
        ),
    }


def _read_model(
    service: InstanceReadService,
    request: CpkServerRouteRequest,
    *,
    arguments: Mapping[str, object] | None = None,
    page_request: ReadPageRequest | None = None,
) -> Any:
    args = _arguments(request) if arguments is None else dict(arguments)
    route_id = request.route_id
    if route_id == "read.workspace":
        return service.workspace(_workspace_id(args))
    if route_id == "read.current-graph":
        return service.current_graph(_workspace_id(args))
    if route_id == "read.desired-graph":
        return service.desired_graph(_workspace_id(args))
    if route_id in {"read.desired-topology-drafts", "read.desired-topology-draft-revisions"}:
        return service.desired_topology_drafts(_required_page_request(page_request, _PAGED_READ_COLLECTIONS[route_id]))
    if route_id == "read.desired-topology-draft-revision-metadata":
        return service.desired_topology_draft_revision_metadata(
            _workspace_id(args), _text(args, "draft_id"), _draft_revision(args))
    if route_id == "read.desired-topology-draft-revision":
        return service.desired_topology_draft_revision(_workspace_id(args), _text(args, "draft_id"), _draft_revision(args))
    if route_id in {"read.desired-topology-draft-revision-preparations", "read.desired-topology-draft-revision-attempts"}:
        return service.desired_topology_draft_revision_history(_required_page_request(page_request, _PAGED_READ_COLLECTIONS[route_id]))
    if route_id == "read.operator-graph":
        return service.operator_graph(
            _workspace_id(args),
            pointer=_optional_text(args, "pointer") or "current",
        )
    if route_id == "read.operator-overview":
        return service.operator_overview(
            _workspace_id(args),
            limit=_positive_int(args, "limit", default=50),
            after=None if args.get("after") is None else read_cursor_from_mapping(args["after"]),
        )
    if route_id == "read.activity":
        return service.activity_sessions(
            _required_page_request(page_request, ReadCollection.ACTIVITY_SESSIONS)
        )
    if route_id == "read.sessions":
        return service.open_sessions(
            _required_page_request(page_request, ReadCollection.OPEN_SESSIONS)
        )
    if route_id == "read.session-detail":
        return service.session_detail(
            _workspace_id(args),
            _text(args, "session_id"),
        )
    if route_id == "read.session-actions":
        return service.session_actions(
            _required_page_request(page_request, ReadCollection.SESSION_ACTIONS)
        )
    if route_id == "read.session-plans":
        return service.session_plans(
            _required_page_request(page_request, ReadCollection.SESSION_PLANS)
        )
    if route_id == "read.session-approvals":
        return service.session_approvals(
            _required_page_request(page_request, ReadCollection.SESSION_APPROVALS)
        )
    if route_id == "read.run-events":
        return service.run_events(
            _required_page_request(page_request, ReadCollection.RUN_EVENTS)
        )
    if route_id == "read.plan-detail":
        return service.plan_detail(
            _workspace_id(args),
            _text(args, "plan_id"),
        )
    if route_id == "read.plan-runs":
        return service.plan_runs(
            _required_page_request(page_request, ReadCollection.PLAN_RUNS)
        )
    if route_id == "read.approval-detail":
        return service.approval_detail(
            _workspace_id(args),
            _text(args, "approval_id"),
        )
    if route_id == "read.pending-approvals":
        return service.pending_approvals(
            _required_page_request(page_request, ReadCollection.PENDING_APPROVALS)
        )
    if route_id == "read.observed-state":
        return service.observed_state(
            _required_page_request(page_request, ReadCollection.LATEST_OBSERVATIONS)
        )
    if route_id == "read.control-surface":
        return service.control_surface(
            _workspace_id(args),
            pointer=_optional_text(args, "pointer") or "current",
        )
    if route_id == "read.runtime-authorities":
        return service.runtime_authorities(
            _required_page_request(page_request, ReadCollection.RUNTIME_AUTHORITIES)
        )
    if route_id == "read.runtime-authority-detail":
        return service.runtime_authority_detail(
            _workspace_id(args),
            RuntimeAuthorityReference(
                _path_or_payload(args, "authority_ref", "authority_ref")
            ),
        )
    if route_id == "read.runtime-authority-deliveries":
        return service.runtime_authority_deliveries(
            _required_page_request(
                page_request,
                ReadCollection.RUNTIME_AUTHORITY_DELIVERIES,
            )
        )
    if route_id == "read.runtime-authority-delivery-detail":
        return service.runtime_authority_delivery_detail(
            _workspace_id(args),
            RuntimeAuthorityReference(
                _path_or_payload(args, "authority_ref", "authority_ref")
            ),
        )
    if route_id == "read.ingress-authorities":
        return service.ingress_authorities(
            _required_page_request(page_request, ReadCollection.INGRESS_AUTHORITIES)
        )
    if route_id == "read.ingress-authority-detail":
        return service.ingress_authority_detail(
            _workspace_id(args),
            IngressAuthorityReference(
                _path_or_payload(args, "authority_ref", "authority_ref")
            ),
        )
    if route_id == "read.products":
        return service.products(_required_page_request(page_request, ReadCollection.REGISTERED_PRODUCTS))
    if route_id == "read.product-detail":
        return service.product_detail(_workspace_id(args), _text(args, "descriptor_sha256"))
    if route_id == "read.secret-providers":
        return service.secret_providers(
            _required_page_request(page_request, ReadCollection.SECRET_PROVIDERS)
        )
    if route_id == "read.secret-provider-detail":
        return service.secret_provider_detail(
            _workspace_id(args),
            SecretProviderId(
                _path_or_payload(args, "provider_id", "provider_id")
            ),
        )
    if route_id == "read.secret-references":
        return service.secret_references(
            _required_page_request(page_request, ReadCollection.SECRET_REFERENCES)
        )
    if route_id == "read.secret-reference-detail":
        return service.secret_reference_detail(
            _workspace_id(args),
            _path_or_payload(
                args,
                "registration_id",
                "registration_id",
            ),
        )
    if route_id == "read.gateway-probe-timeline":
        return service.gateway_probe_timeline(
            _required_page_request(page_request, ReadCollection.GATEWAY_PROBES)
        )
    if route_id == "read.gateway-probe-detail":
        return service.gateway_probe_detail(
            _workspace_id(args),
            _text(args, "probe_id"),
        )
    if route_id == "read.delegation-keys":
        return service.delegation_signing_keys(
            _required_page_request(
                page_request,
                ReadCollection.DELEGATION_SIGNING_KEYS,
            )
        )
    if route_id == "read.delegation-key-generation":
        return service.delegation_key_generation(_workspace_id(args), _text(args, "request_id"))
    if route_id == "read.secret-material-provision":
        return service.secret_material_provision(_workspace_id(args), _text(args, "request_id"))
    if route_id == "read.gateway-verifier-configuration":
        return service.gateway_verifier_configuration(
            _workspace_id(args),
            _path_or_payload(args, "gateway_node_id", "gateway_node_id"),
        )
    if route_id == "read.workload-verifier-configuration":
        return service.workload_verifier_configuration(
            _workspace_id(args), _workload_verifier_purposes(args),
        )
    raise _unsupported_route(request)


def _workload_verifier_purposes(
    values: Mapping[str, object],
) -> tuple[DelegationKeyPurpose, ...]:
    selector = values.get("purposes")
    if type(selector) is not str or not 1 <= len(selector) <= 192:
        raise CpkServerApplicationError(400, "workload verifier purposes are malformed")
    tokens = selector.split(",")
    if not 1 <= len(tokens) <= 3:
        raise CpkServerApplicationError(400, "workload verifier purposes are malformed")
    try:
        return tuple(DelegationKeyPurpose(token) for token in tokens)
    except ValueError:
        pass
    raise CpkServerApplicationError(400, "workload verifier purposes are malformed")


def _explicit_secret_choices(payload, graph):
    """Decode existing selected values; authority comes only from trusted context."""
    try:
        document = payload.get("explicit_secret_choices", {})
        if not isinstance(document, Mapping) or len(document) > 1024:
            raise ValueError
        choices = {}
        for node_id, descriptors in document.items():
            if type(node_id) is not str or node_id not in graph.nodes:
                raise ValueError
            values = secret_selections_from_descriptor(descriptors)
            if (not values or any(type(value) is not SecretVersionSelection for value in values)
                    or len({(value.reference, value.intent) for value in values}) != len(values)):
                raise ValueError
            choices[node_id] = values
        return choices
    except (ValueError, TypeError, AttributeError):
        raise CpkServerApplicationError(400, "explicit secret choices are malformed") from None


def _arguments(request: CpkServerRouteRequest) -> dict[str, object]:
    return {
        **dict(request.payload),
        **dict(request.path_parameters),
    }


_CLOSED_READ_ARGUMENTS = {
    "read.delegation-key-generation": ("request_id", False),
    "read.secret-material-provision": ("request_id", False),
    "read.products": (None, True),
    "read.product-detail": ("descriptor_sha256", False),
    "read.receiver-authoring-context": (None, False),
    "read.workload-verifier-configuration": ("purposes", False),
    "read.desired-topology-drafts": (None, True),
    "read.desired-topology-draft-revisions": ("draft_id", True),
    "read.desired-topology-draft-revision": (("draft_id", "revision"), False),
    "read.desired-topology-draft-revision-metadata": (("draft_id", "revision"), False),
    "read.desired-topology-draft-revision-preparations": (("draft_id", "revision"), True),
    "read.desired-topology-draft-revision-attempts": (("draft_id", "revision"), True),
    "read.operator-overview": (None, True),
    "read.activity": (None, True),
    "read.sessions": (None, True),
    "read.session-actions": ("session_id", True),
    "read.session-plans": ("session_id", True),
    "read.session-approvals": ("session_id", True),
    "read.pending-approvals": (None, True),
    "read.plan-runs": ("plan_id", True),
    "read.run-events": ("run_id", True),
    "read.run-graph": ("run_id", False),
    "read.execution-lease-renewal": ("run_id", False),
    "read.execution-lease-renewal-receipt": (("run_id", "action_id"), False),
    "read.session-detail": ("session_id", False),
    "read.plan-detail": ("plan_id", False),
    "read.approval-detail": ("approval_id", False),
    "read.observed-state": (None, True),
    "read.runtime-authorities": (None, True),
    "read.runtime-authority-deliveries": (None, True),
    "read.ingress-authorities": (None, True),
    "read.secret-providers": (None, True),
    "read.secret-references": (None, True),
    "read.gateway-probe-timeline": (None, True),
    "read.delegation-keys": (None, True),
}

_PAGED_READ_COLLECTIONS = {
    "read.products": ReadCollection.REGISTERED_PRODUCTS,
    "read.desired-topology-drafts": ReadCollection.DESIRED_TOPOLOGY_DRAFTS,
    "read.desired-topology-draft-revisions": ReadCollection.DESIRED_TOPOLOGY_DRAFT_REVISIONS,
    "read.desired-topology-draft-revision-preparations": ReadCollection.DESIRED_TOPOLOGY_DRAFT_REVISION_PREPARATIONS,
    "read.desired-topology-draft-revision-attempts": ReadCollection.DESIRED_TOPOLOGY_DRAFT_REVISION_ATTEMPTS,
    "read.activity": ReadCollection.ACTIVITY_SESSIONS,
    "read.sessions": ReadCollection.OPEN_SESSIONS,
    "read.session-actions": ReadCollection.SESSION_ACTIONS,
    "read.session-plans": ReadCollection.SESSION_PLANS,
    "read.session-approvals": ReadCollection.SESSION_APPROVALS,
    "read.pending-approvals": ReadCollection.PENDING_APPROVALS,
    "read.plan-runs": ReadCollection.PLAN_RUNS,
    "read.run-events": ReadCollection.RUN_EVENTS,
    "read.observed-state": ReadCollection.LATEST_OBSERVATIONS,
    "read.runtime-authorities": ReadCollection.RUNTIME_AUTHORITIES,
    "read.runtime-authority-deliveries": ReadCollection.RUNTIME_AUTHORITY_DELIVERIES,
    "read.ingress-authorities": ReadCollection.INGRESS_AUTHORITIES,
    "read.secret-providers": ReadCollection.SECRET_PROVIDERS,
    "read.secret-references": ReadCollection.SECRET_REFERENCES,
    "read.gateway-probe-timeline": ReadCollection.GATEWAY_PROBES,
    "read.delegation-keys": ReadCollection.DELEGATION_SIGNING_KEYS,
}


def _inventory_operator(principal):
    if (type(principal) is not AuthenticatedPrincipal
            or principal.identity.kind is not PrincipalKind.OPERATOR):
        raise CpkServerApplicationError(403, "Workspace list access is denied")


def _inventory_arguments(request):
    if (request.surface not in {"http", "mcp"} or type(request.path_parameters) is not dict
            or request.path_parameters or type(request.payload) is not dict
            or not set(request.payload) <= {"limit", "after"}):
        raise CpkServerApplicationError(400, "Workspace list arguments are malformed")
    return dict(request.payload)


def _closed_read_arguments(request: CpkServerRouteRequest) -> dict[str, object]:
    if type(request.path_parameters) is not dict or type(request.payload) is not dict:
        raise CpkServerApplicationError(400, "read arguments are malformed")
    parent, paged = _CLOSED_READ_ARGUMENTS[request.route_id]
    required = {"workspace_id"} | (set() if parent is None else set(parent) if isinstance(parent, tuple) else {parent})
    optional = {"limit", "after"} if paged else set()
    if request.route_id == "read.receiver-authoring-context":
        optional = {"expected", "pending_draft"}
    elif request.route_id == "read.run-graph":
        optional = {"activity_id"}
    path = dict(request.path_parameters)
    payload = dict(request.payload)
    if request.surface == "http":
        valid = set(path) == required and set(payload) <= optional
    elif request.surface == "mcp":
        valid = not path and required <= set(payload) <= required | optional
    else:
        valid = False
    if not valid or set(path) & set(payload):
        raise CpkServerApplicationError(400, "read arguments are malformed")
    return {**path, **payload}


def _read_page_request(
    values: Mapping[str, object],
    *,
    collection: ReadCollection,
    scope: ReadScope,
) -> ReadPageRequest:
    raw_cursor = values.get("after")
    cursor = None if raw_cursor is None else read_cursor_from_mapping(raw_cursor)
    return ReadPageRequest(
        collection,
        scope,
        _positive_int(values, "limit", default=read_collection_spec(collection).default_page_size),
        cursor,
    )


def _read_page_request_for_route(
    route_id: str,
    values: Mapping[str, object],
) -> ReadPageRequest:
    collection = _PAGED_READ_COLLECTIONS[route_id]
    workspace_id = _workspace_id(values)
    if collection in {
        ReadCollection.SESSION_ACTIONS,
        ReadCollection.SESSION_PLANS,
        ReadCollection.SESSION_APPROVALS,
    }:
        scope: ReadScope = SessionReadScope(
            workspace_id,
            _text(values, "session_id"),
        )
    elif collection is ReadCollection.DESIRED_TOPOLOGY_DRAFT_REVISIONS:
        scope = DraftReadScope(workspace_id, _text(values, "draft_id"))
    elif collection in {ReadCollection.DESIRED_TOPOLOGY_DRAFT_REVISION_PREPARATIONS,
                        ReadCollection.DESIRED_TOPOLOGY_DRAFT_REVISION_ATTEMPTS}:
        scope = RevisionReadScope(workspace_id, _text(values, "draft_id"), _draft_revision(values))
    elif collection is ReadCollection.PLAN_RUNS:
        scope = PlanReadScope(workspace_id, _text(values, "plan_id"))
    elif collection is ReadCollection.RUN_EVENTS:
        scope = RunReadScope(workspace_id, _text(values, "run_id"))
    else:
        scope = WorkspaceReadScope(workspace_id)
    return _read_page_request(values, collection=collection, scope=scope)


def _required_page_request(
    request: ReadPageRequest | None,
    collection: ReadCollection,
) -> ReadPageRequest:
    if request is None or request.collection is not collection:
        raise ReadPageError("prepared read page request is incongruent")
    return request


def _closed_generation_arguments(request):
    if type(request.path_parameters) is not dict or type(request.payload) is not dict:
        raise CpkServerApplicationError(400, "generation arguments are malformed")
    path, payload = request.path_parameters, request.payload
    if request.route_id == "command.delegation-key.generate":
        path_fields = {"workspace_id"}
        body_fields = {"request_id", "provider_registration_id", "secret_reference", "purpose", "issuer"}
    else:
        path_fields = {"workspace_id", "request_id"}
        body_fields = set()
    valid = (
        request.surface == "http" and set(path) == path_fields and set(payload) == body_fields
    ) or (
        request.surface == "mcp" and not path and set(payload) == path_fields | body_fields
    )
    if not valid:
        raise CpkServerApplicationError(400, "generation arguments are malformed")
    return {**path, **payload}


def _trusted_context(
    request: CpkServerRouteRequest,
    *,
    values: Mapping[str, object] | None = None,
) -> TrustedCommandContext:
    values = _arguments(request) if values is None else values
    workspace_id = _workspace_id(values)
    principal = getattr(request, "principal", None)
    if not isinstance(principal, AuthenticatedPrincipal):
        raise CpkServerApplicationError(403, "authenticated principal is required")
    workspace_denied = False
    try:
        if type(request) is _AdmittedRouteRequest and request.dynamic_admission:
            context = request.context
            if (type(context) is not TrustedCommandContext or context.workspace_id != workspace_id
                    or context.principal.identity != principal.identity):
                raise IdentityContractError("admitted request context is incongruent")
        else:
            context = principal.command_context(workspace_id)
    except IdentityContractError:
        workspace_denied = True
    if workspace_denied:
        raise CpkServerApplicationError(403, "workspace access is denied")
    try:
        policy = _ROUTE_AUTHORIZATION_POLICIES[request.route_id]
    except KeyError as error:
        raise CpkServerApplicationError(404, f"unknown route {request.route_id!r}") from error
    policy.authorize(context)
    return context


def _workspace_id(values: Mapping[str, object]) -> str:
    return _text(values, "workspace_id")


def _path_or_payload(
    values: Mapping[str, object],
    path_name: str,
    payload_name: str,
) -> str:
    if path_name in values:
        return _text(values, path_name)
    return _text(values, payload_name)


def _mapping(
    values: Mapping[str, object],
    name: str,
    *,
    default: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    value = values.get(name, default)
    if not isinstance(value, Mapping):
        raise CpkServerApplicationError(400, f"{name} must be an object")
    return value


def _graph_lineage(
    values: Mapping[str, object],
    name: str,
) -> GraphProjectionLineage:
    value = _mapping(values, name)
    if set(value) != {"authored_graph_id", "realized_projection_id"}:
        raise CpkServerApplicationError(400, f"{name} is malformed")
    return GraphProjectionLineage(
        _text(value, "authored_graph_id"),
        _text(value, "realized_projection_id"),
    )


def _optional_graph_lineage(
    values: Mapping[str, object],
    name: str,
) -> GraphProjectionLineage | None:
    if values.get(name) is None:
        return None
    return _graph_lineage(values, name)


def _string_mapping(
    values: Mapping[str, object],
    name: str,
    *,
    default: Mapping[str, object],
) -> Mapping[str, str]:
    value = _mapping(values, name, default=default)
    if not all(
        isinstance(key, str) and isinstance(item, str)
        for key, item in value.items()
    ):
        raise CpkServerApplicationError(400, f"{name} must be an object of text values")
    return dict(value)


def _text(values: Mapping[str, object], name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value.strip():
        raise CpkServerApplicationError(400, f"{name} is required")
    return value


def _optional_text(values: Mapping[str, object], name: str) -> str | None:
    value = values.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CpkServerApplicationError(400, f"{name} must be text")
    return value


def _optional_nonnegative_integer(
    values: Mapping[str, object],
    name: str,
) -> int | None:
    value = values.get(name)
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise CpkServerApplicationError(400, f"{name} must be nonnegative integer")
    return value


def _nonnegative_integer(values: Mapping[str, object], name: str) -> int:
    value = _optional_nonnegative_integer(values, name)
    if value is None:
        raise CpkServerApplicationError(400, f"{name} is required")
    return value


def _lease_duration(values: Mapping[str, object]) -> ExecutionLeaseDuration:
    value = values.get("lease_duration_seconds")
    if type(value) is not int or not 1 <= value <= 3600:
        raise CpkServerApplicationError(
            400,
            "lease_duration_seconds is invalid",
        )
    return ExecutionLeaseDuration(value)


def _text_tuple(
    values: Mapping[str, object],
    name: str,
) -> tuple[str, ...]:
    value = values.get(name)
    if (
        not isinstance(value, (list, tuple))
        or not value
        or len(value) > 32
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        raise CpkServerApplicationError(
            400,
            f"{name} must be a nonempty bounded list of text",
        )
    return tuple(value)


def _receiver_expectation(values):
    from control_plane_kit_operations.receiver_lifecycle import ReceiverLifecycleExpectation
    if "receiver_lifecycle" not in values:
        return None
    value = values["receiver_lifecycle"]
    if type(value) is not dict or set(value) != {"current_graph_id", "current_realized_projection_id",
            "desired_graph_id", "desired_realized_projection_id", "desired_graph_revision"}:
        raise CpkServerApplicationError(400, "receiver expectation is malformed")
    try:
        return ReceiverLifecycleExpectation(**value)
    except (TypeError, ValueError):
        raise CpkServerApplicationError(400, "receiver expectation is malformed") from None


def _draft_idempotency_key(values: Mapping[str, object]) -> IdempotencyKey:
    try:
        return IdempotencyKey(_text(values, "idempotency_key"))
    except (ValueError, InvalidOperationCommand):
        raise CpkServerApplicationError(400, "draft idempotency key is malformed") from None


def _draft_revision(values: Mapping[str, object]) -> int:
    value = values.get("revision")
    if type(value) is str and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or not 1 <= value <= 9_223_372_036_854_775_807:
        raise CpkServerApplicationError(400, "revision must be positive and bounded")
    return value


def _positive_int(values: Mapping[str, object], name: str, *, default: int) -> int:
    value = values.get(name, default)
    if type(value) is not int or value < 1:
        raise CpkServerApplicationError(400, f"{name} must be a positive integer")
    return value


def _claim_generation(values: Mapping[str, object]) -> int:
    value = values.get("claim_generation")
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise CpkServerApplicationError(400, "claim_generation is invalid")
    return value


def _non_negative_int(values: Mapping[str, object], name: str, *, default: int) -> int:
    value = values.get(name, default)
    if type(value) is not int or value < 0:
        raise CpkServerApplicationError(400, f"{name} must be a non-negative integer")
    return value


def _runtime_authority(values: Mapping[str, object]) -> object:
    raw = _mapping(values, "authority")
    kind = _text(raw, "kind")
    if kind == "local-docker-socket":
        return LocalDockerSocketAuthority()
    if kind == "remote-docker-tls":
        try:
            return RemoteDockerTlsAuthority(
                endpoint=_text(raw, "endpoint"),
                ca_certificate=SecretReference(_text(raw, "ca_certificate")),
                client_certificate=SecretReference(_text(raw, "client_certificate")),
                client_key=SecretReference(_text(raw, "client_key")),
            )
        except (TypeError, ValueError) as error:
            raise CpkServerApplicationError(400, str(error)) from error
    raise CpkServerApplicationError(400, "unsupported runtime authority")


def _ingress_authority(values: Mapping[str, object]) -> object:
    raw = _mapping(values, "authority")
    provider_kind = _text(raw, "provider_kind")
    if provider_kind == "cloudflare":
        try:
            return CloudflareZoneIngressAuthority(
                account_id=_text(raw, "account_id"),
                zone_id=_text(raw, "zone_id"),
                zone_name=_text(raw, "zone_name"),
                api_token_ref=SecretReference(_text(raw, "api_token_ref")),
                allowed_hostname_pattern=_text(raw, "allowed_hostname_pattern"),
                generated_secret_provider_registration_id=_text(
                    raw,
                    "generated_secret_provider_registration_id",
                ),
                generated_secret_reference_prefix=SecretReference(
                    _text(raw, "generated_secret_reference_prefix")
                ),
            )
        except (TypeError, ValueError) as error:
            raise CpkServerApplicationError(400, str(error)) from error
    raise CpkServerApplicationError(400, "unsupported ingress authority provider")


def _worker_authority(context: TrustedCommandContext) -> ExecutionWorkerAuthority:
    return ExecutionWorkerAuthority(
        worker_id=context.actor_id,
        scopes=context.granted_scopes,
    )


def _readiness(values: Mapping[str, object]) -> tuple[ExternalReadinessAttestation, ...]:
    raw = values.get("readiness", [])
    if not isinstance(raw, list):
        raise CpkServerApplicationError(400, "readiness must be a list")
    items: list[ExternalReadinessAttestation] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise CpkServerApplicationError(400, "readiness entries must be objects")
        items.append(
            ExternalReadinessAttestation(
                activity_id=_text(item, "activity_id"),
                evidence_ref=_text(item, "evidence_ref"),
            )
        )
    return tuple(items)


def _unsupported_route(request: CpkServerRouteRequest) -> CpkServerApplicationError:
    return CpkServerApplicationError(404, f"unknown route {request.route_id!r}")


def _service_not_configured(request: CpkServerRouteRequest) -> CpkServerApplicationError:
    return CpkServerApplicationError(
        501,
        f"{request.route_id!r} is not configured in cpk-server operations",
    )


def _registered_image_pull_authority_descriptor(value: Any) -> dict[str, object]:
    return {
        "authority_id": value.authority_id,
        "workspace_id": value.workspace_id,
        "authority": value.authority.descriptor(),
        "admitted_by": value.admitted_by,
        "admitted_at": value.admitted_at,
        "status": value.status.value,
        "metadata": dict(value.metadata),
    }


def _registered_runtime_authority_descriptor(
    value: RegisteredRuntimeAuthority,
) -> dict[str, object]:
    return value.descriptor()


def _registered_runtime_authority_delivery_descriptor(
    value: RegisteredRuntimeAuthorityDelivery,
) -> dict[str, object]:
    return value.descriptor()


def _registered_ingress_authority_descriptor(
    value: RegisteredIngressAuthority,
) -> dict[str, object]:
    return value.descriptor()


def _registered_product_descriptor(value: Any) -> dict[str, object]:
    return {
        "registration_id": value.registration_id,
        "workspace_id": value.workspace_id,
        "reference": value.reference.descriptor(),
        "status": value.status.value,
        "product": {
            "display_name": value.descriptor_document.product.display_name,
            "description": value.descriptor_document.product.description,
        },
    }


def _read_error_status(error: ReadModelError) -> int:
    message = str(error)
    if message.startswith(
        (
            "missing registered product",
            "missing workspace",
            "missing draft",
            "missing session",
            "missing plan",
            "missing run in workspace",
            "missing runtime authority",
            "missing runtime authority delivery",
            "missing ingress authority",
            "missing secret provider",
            "missing secret reference",
            "missing generation request",
            "missing provision request",
        )
    ):
        return 404
    if "store is not configured" in message:
        return 503
    if (
        "references missing graph truth" in message
        or "references graph truth outside workspace" in message
        or "invalid recovery graph truth" in message
    ):
        return 409
    return 400
