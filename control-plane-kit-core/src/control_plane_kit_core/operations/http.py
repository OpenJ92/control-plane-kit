"""Pure HTTP API route and schema contract values."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Mapping

from control_plane_kit_core.operations.services import ControlPlaneServiceRole


class InvalidHttpApiContract(ValueError):
    """Raised when an HTTP API contract is incoherent."""


class HttpMethod(StrEnum):
    """Closed HTTP methods supported by control-plane API contracts."""

    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    PATCH = "PATCH"
    DELETE = "DELETE"


class HttpAuthScope(StrEnum):
    """Closed authorization scopes for operator HTTP API routes."""

    READ = "read"
    PLAN_WRITE = "plan:write"
    APPROVAL_DECIDE = "approval:decide"
    NODE_CONTROL_EXECUTE = "node-control:execute"
    RECOVERY_RENEW_CLAIM = "recovery:renew-claim"
    EXECUTION_RUN = "execution:run"
    ADMIN = "admin"


class HttpOperationSafety(StrEnum):
    """Closed route safety classification for review and authorization."""

    READ_ONLY = "read-only"
    COMMAND = "command"
    DESTRUCTIVE = "destructive"


@dataclass(frozen=True)
class HttpSchemaRef:
    """Bounded named request or response schema reference."""

    name: str
    max_bytes: int = 65536

    def __post_init__(self) -> None:
        _validate_identity(self.name, "schema name")
        if type(self.max_bytes) is not int or not 1 <= self.max_bytes <= 1048576:
            raise InvalidHttpApiContract(
                "schema max_bytes must be an integer from 1 through 1048576"
            )

    def descriptor(self) -> dict[str, object]:
        return {
            "name": self.name,
            "max_bytes": self.max_bytes,
        }

    @classmethod
    def from_descriptor(cls, value: Mapping[str, object]) -> "HttpSchemaRef":
        if set(value) != {"name", "max_bytes"}:
            raise InvalidHttpApiContract("schema descriptor has unexpected keys")
        name = value["name"]
        max_bytes = value["max_bytes"]
        if not isinstance(name, str):
            raise InvalidHttpApiContract("schema name must be text")
        if type(max_bytes) is not int:
            raise InvalidHttpApiContract("schema max_bytes must be an integer")
        return cls(name, max_bytes=max_bytes)


@dataclass(frozen=True)
class HttpErrorContract:
    """Bounded error payload contract shared by operator HTTP routes."""

    statuses: tuple[int, ...] = (400, 401, 403, 404, 409, 422, 503)
    schema: HttpSchemaRef = field(
        default_factory=lambda: HttpSchemaRef("BoundedError", max_bytes=8192)
    )

    def __post_init__(self) -> None:
        if not isinstance(self.statuses, tuple) or not all(
            type(status) is int for status in self.statuses
        ):
            raise InvalidHttpApiContract("error statuses must be integers")
        if tuple(sorted(set(self.statuses))) != self.statuses:
            raise InvalidHttpApiContract("error statuses must be unique and sorted")
        if not all(400 <= status <= 599 for status in self.statuses):
            raise InvalidHttpApiContract("error statuses must be 4xx or 5xx")
        if not isinstance(self.schema, HttpSchemaRef):
            raise InvalidHttpApiContract("error schema must be HttpSchemaRef")

    def descriptor(self) -> dict[str, object]:
        return {
            "statuses": list(self.statuses),
            "schema": self.schema.descriptor(),
        }

    @classmethod
    def from_descriptor(cls, value: Mapping[str, object]) -> "HttpErrorContract":
        if set(value) != {"statuses", "schema"}:
            raise InvalidHttpApiContract("error descriptor has unexpected keys")
        statuses = value["statuses"]
        schema = value["schema"]
        if not isinstance(statuses, list):
            raise InvalidHttpApiContract("error statuses must be a list")
        if not isinstance(schema, Mapping):
            raise InvalidHttpApiContract("error schema must be a descriptor")
        return cls(
            statuses=tuple(statuses),
            schema=HttpSchemaRef.from_descriptor(schema),
        )


@dataclass(frozen=True)
class HttpApiRouteContract:
    """Pure route contract over one control-plane application service."""

    route_id: str
    method: HttpMethod
    path_template: str
    service_role: ControlPlaneServiceRole
    auth_scope: HttpAuthScope
    safety: HttpOperationSafety
    request_schema: HttpSchemaRef = field(
        default_factory=lambda: HttpSchemaRef("EmptyRequest", max_bytes=1024)
    )
    response_schema: HttpSchemaRef = field(
        default_factory=lambda: HttpSchemaRef("JsonResponse")
    )
    errors: HttpErrorContract = field(default_factory=HttpErrorContract)

    def __post_init__(self) -> None:
        _validate_identity(self.route_id, "route_id")
        if not isinstance(self.method, HttpMethod):
            raise InvalidHttpApiContract("route method must be HttpMethod")
        _validate_path_template(self.path_template)
        if not isinstance(self.service_role, ControlPlaneServiceRole):
            raise InvalidHttpApiContract(
                "route service_role must be ControlPlaneServiceRole"
            )
        if not isinstance(self.auth_scope, HttpAuthScope):
            raise InvalidHttpApiContract("route auth_scope must be HttpAuthScope")
        if not isinstance(self.safety, HttpOperationSafety):
            raise InvalidHttpApiContract("route safety must be HttpOperationSafety")
        if not isinstance(self.request_schema, HttpSchemaRef):
            raise InvalidHttpApiContract("request_schema must be HttpSchemaRef")
        if not isinstance(self.response_schema, HttpSchemaRef):
            raise InvalidHttpApiContract("response_schema must be HttpSchemaRef")
        if not isinstance(self.errors, HttpErrorContract):
            raise InvalidHttpApiContract("errors must be HttpErrorContract")

        if self.safety is HttpOperationSafety.READ_ONLY:
            if self.method not in {HttpMethod.GET, HttpMethod.POST}:
                raise InvalidHttpApiContract("read-only routes must use GET or an explicit POST query")
            if (self.service_role, self.auth_scope) not in {
                (ControlPlaneServiceRole.READS, HttpAuthScope.READ),
                (ControlPlaneServiceRole.AUTHORIZATION, HttpAuthScope.ADMIN),
            }:
                raise InvalidHttpApiContract(
                    "read-only routes require reads/read or authorization/admin"
                )
            if self.method is HttpMethod.POST and (self.service_role, self.auth_scope) != (
                    ControlPlaneServiceRole.READS, HttpAuthScope.READ):
                raise InvalidHttpApiContract("read-only POST queries require reads/read")
        elif self.safety is HttpOperationSafety.COMMAND:
            if self.method is HttpMethod.GET:
                raise InvalidHttpApiContract("command routes must not use GET")
            if self.auth_scope is HttpAuthScope.READ:
                raise InvalidHttpApiContract("command routes require command scope")
            if self.service_role is ControlPlaneServiceRole.READS:
                raise InvalidHttpApiContract("command routes must not use reads service")
        elif self.safety is HttpOperationSafety.DESTRUCTIVE:
            if self.method is HttpMethod.GET:
                raise InvalidHttpApiContract("destructive routes must not use GET")
            if self.auth_scope not in {
                HttpAuthScope.EXECUTION_RUN,
                HttpAuthScope.ADMIN,
            }:
                raise InvalidHttpApiContract(
                    "destructive routes require execution or admin scope"
                )

    def descriptor(self) -> dict[str, object]:
        return {
            "route_id": self.route_id,
            "method": self.method.value,
            "path_template": self.path_template,
            "service_role": self.service_role.value,
            "auth_scope": self.auth_scope.value,
            "safety": self.safety.value,
            "request_schema": self.request_schema.descriptor(),
            "response_schema": self.response_schema.descriptor(),
            "errors": self.errors.descriptor(),
        }

    @classmethod
    def from_descriptor(
        cls,
        value: Mapping[str, object],
    ) -> "HttpApiRouteContract":
        if set(value) != {
            "route_id",
            "method",
            "path_template",
            "service_role",
            "auth_scope",
            "safety",
            "request_schema",
            "response_schema",
            "errors",
        }:
            raise InvalidHttpApiContract("route descriptor has unexpected keys")
        try:
            request_schema = value["request_schema"]
            response_schema = value["response_schema"]
            errors = value["errors"]
            if not isinstance(request_schema, Mapping):
                raise InvalidHttpApiContract("request_schema must be a descriptor")
            if not isinstance(response_schema, Mapping):
                raise InvalidHttpApiContract("response_schema must be a descriptor")
            if not isinstance(errors, Mapping):
                raise InvalidHttpApiContract("errors must be a descriptor")
            return cls(
                route_id=_text(value["route_id"], "route_id"),
                method=HttpMethod(_text(value["method"], "method")),
                path_template=_text(value["path_template"], "path_template"),
                service_role=ControlPlaneServiceRole(
                    _text(value["service_role"], "service_role")
                ),
                auth_scope=HttpAuthScope(_text(value["auth_scope"], "auth_scope")),
                safety=HttpOperationSafety(_text(value["safety"], "safety")),
                request_schema=HttpSchemaRef.from_descriptor(request_schema),
                response_schema=HttpSchemaRef.from_descriptor(response_schema),
                errors=HttpErrorContract.from_descriptor(errors),
            )
        except ValueError as error:
            raise InvalidHttpApiContract(str(error)) from error


@dataclass(frozen=True)
class HttpApiContract:
    """Pure HTTP API contract for a set of operator routes."""

    routes: tuple[HttpApiRouteContract, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.routes, tuple) or not all(
            isinstance(route, HttpApiRouteContract) for route in self.routes
        ):
            raise InvalidHttpApiContract("routes must be HttpApiRouteContract values")
        by_route_id = {route.route_id: route for route in self.routes}
        if len(by_route_id) != len(self.routes):
            raise InvalidHttpApiContract("route_id values must be unique")
        by_method_path = {
            (route.method, route.path_template): route for route in self.routes
        }
        if len(by_method_path) != len(self.routes):
            raise InvalidHttpApiContract("method and path_template pairs must be unique")
        ordered = tuple(
            sorted(
                self.routes,
                key=lambda route: (
                    route.path_template,
                    route.method.value,
                    route.route_id,
                ),
            )
        )
        object.__setattr__(self, "routes", ordered)

    def route(self, route_id: str) -> HttpApiRouteContract:
        for route in self.routes:
            if route.route_id == route_id:
                return route
        raise InvalidHttpApiContract(f"unknown route_id {route_id!r}")

    def descriptor(self) -> dict[str, object]:
        return {
            "kind": "http-api-contract",
            "routes": [route.descriptor() for route in self.routes],
        }

    @classmethod
    def from_descriptor(cls, value: Mapping[str, object]) -> "HttpApiContract":
        if set(value) != {"kind", "routes"}:
            raise InvalidHttpApiContract("HTTP API descriptor has unexpected keys")
        if value["kind"] != "http-api-contract":
            raise InvalidHttpApiContract("HTTP API descriptor has wrong kind")
        routes = value["routes"]
        if not isinstance(routes, list):
            raise InvalidHttpApiContract("routes must be a list")
        route_contracts = []
        for route in routes:
            if not isinstance(route, Mapping):
                raise InvalidHttpApiContract("routes must contain descriptors")
            route_contracts.append(HttpApiRouteContract.from_descriptor(route))
        return cls(tuple(route_contracts))


def operator_read_http_routes() -> tuple[HttpApiRouteContract, ...]:
    """Return the frozen read-route contract without importing a web framework."""

    return tuple(
        _read_route(route_id, path, response_schema)
        for route_id, path, response_schema in (
            ("read.workspaces", "/workspaces", "WorkspaceInventoryPage"),
            (
                "read.workspace",
                "/workspaces/{workspace_id}",
                "WorkspaceReadResponse",
            ),
            (
                "read.receiver-authoring-context",
                "/workspaces/{workspace_id}/receiver-authoring-context",
                "ReceiverAuthoringContextReadResponse",
            ),
            (
                "read.current-graph",
                "/workspaces/{workspace_id}/graphs/current",
                "GraphReadResponse",
            ),
            (
                "read.desired-graph",
                "/workspaces/{workspace_id}/graphs/desired",
                "GraphReadResponse",
            ),
            (
                "read.desired-topology-drafts",
                "/workspaces/{workspace_id}/desired-topology-drafts",
                "DesiredTopologyDraftsReadResponse",
            ),
            (
                "read.desired-topology-draft-revisions",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions",
                "DesiredTopologyDraftRevisionsReadResponse",
            ),
            (
                "read.desired-topology-draft-revision",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}",
                "DesiredTopologyDraftRevisionReadResponse",
            ),
            (
                "read.desired-topology-draft-revision-metadata",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/metadata",
                "DesiredTopologyDraftRevisionMetadataReadResponse",
            ),
            (
                "read.desired-topology-draft-revision-preparations",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/preparations",
                "DesiredTopologyDraftRevisionPreparationsReadResponse",
            ),
            (
                "read.desired-topology-draft-revision-attempts",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/attempts",
                "DesiredTopologyDraftRevisionAttemptsReadResponse",
            ),
            (
                "read.operator-overview",
                "/workspaces/{workspace_id}/overview",
                "OperatorOverviewReadResponse",
            ),
            (
                "read.operator-graph",
                "/workspaces/{workspace_id}/operator-graph",
                "OperatorGraphReadResponse",
            ),
            (
                "read.activity",
                "/workspaces/{workspace_id}/activity",
                "ActivityTimelineReadResponse",
            ),
            (
                "read.sessions",
                "/workspaces/{workspace_id}/sessions",
                "OpenSessionsReadResponse",
            ),
            (
                "read.session-detail",
                "/workspaces/{workspace_id}/sessions/{session_id}",
                "SessionDetailReadResponse",
            ),
            (
                "read.session-actions",
                "/workspaces/{workspace_id}/sessions/{session_id}/actions",
                "SessionActionsReadResponse",
            ),
            (
                "read.session-plans",
                "/workspaces/{workspace_id}/sessions/{session_id}/plans",
                "SessionPlansReadResponse",
            ),
            (
                "read.session-approvals",
                "/workspaces/{workspace_id}/sessions/{session_id}/approvals",
                "SessionApprovalsReadResponse",
            ),
            (
                "read.plan-detail",
                "/workspaces/{workspace_id}/plans/{plan_id}",
                "PlanDetailReadResponse",
            ),
            (
                "read.plan-runs",
                "/workspaces/{workspace_id}/plans/{plan_id}/runs",
                "PlanRunsReadResponse",
            ),
            (
                "read.run-graph",
                "/workspaces/{workspace_id}/runs/{run_id}/graph",
                "RunGraphReadResponse",
            ),
            (
                "read.run-events",
                "/workspaces/{workspace_id}/runs/{run_id}/events",
                "RunEventsReadResponse",
            ),
            (
                "read.approval-detail",
                "/workspaces/{workspace_id}/approvals/{approval_id}",
                "ApprovalDetailReadResponse",
            ),
            (
                "read.delegation-keys",
                "/workspaces/{workspace_id}/delegation-keys",
                "DelegationSigningKeyCollectionReadResponse",
            ),
            (
                "read.delegation-key-generation",
                "/workspaces/{workspace_id}/delegation-key-generations/{request_id}",
                "GeneratedDelegationKeyReceipt",
            ),
            (
                "read.secret-material-provision",
                "/workspaces/{workspace_id}/secret-material-provisions/{request_id}",
                "ProvisionedSecretMaterialReceipt",
            ),
            (
                "read.gateway-verifier-configuration",
                "/workspaces/{workspace_id}/gateways/{gateway_node_id}/verifier-configuration",
                "GatewayVerifierConfigurationReadResponse",
            ),
            (
                "read.workload-verifier-configuration",
                "/workspaces/{workspace_id}/workload-verifier-configuration/{purposes}",
                "WorkloadVerifierConfigurationReadResponse",
            ),
            (
                "read.pending-approvals",
                "/workspaces/{workspace_id}/approvals/pending",
                "PendingApprovalsReadResponse",
            ),
            (
                "read.observed-state",
                "/workspaces/{workspace_id}/observed-state",
                "ObservedStateReadResponse",
            ),
            (
                "read.ingress-authorities",
                "/workspaces/{workspace_id}/ingress-authorities",
                "IngressAuthorityCollectionReadResponse",
            ),
            (
                "read.ingress-authority-detail",
                "/workspaces/{workspace_id}/ingress-authorities/{authority_ref}",
                "IngressAuthorityDetailReadResponse",
            ),
            (
                "read.gateway-probe-timeline",
                "/workspaces/{workspace_id}/gateway-probes",
                "GatewayProbeTimelineReadResponse",
            ),
            (
                "read.gateway-probe-detail",
                "/workspaces/{workspace_id}/gateway-probes/{probe_id}",
                "GatewayProbeDetailReadResponse",
            ),
            (
                "read.control-surface",
                "/workspaces/{workspace_id}/control-surface",
                "ControlSurfaceReadResponse",
            ),
            (
                "read.runtime-authorities",
                "/workspaces/{workspace_id}/runtime-authorities",
                "RuntimeAuthorityCollectionReadResponse",
            ),
            (
                "read.runtime-authority-detail",
                "/workspaces/{workspace_id}/runtime-authorities/{authority_ref}",
                "RuntimeAuthorityDetailReadResponse",
            ),
            (
                "read.runtime-authority-deliveries",
                "/workspaces/{workspace_id}/runtime-authority-deliveries",
                "RuntimeAuthorityDeliveryCollectionReadResponse",
            ),
            (
                "read.runtime-authority-delivery-detail",
                "/workspaces/{workspace_id}/runtime-authority-deliveries/{authority_ref}",
                "RuntimeAuthorityDeliveryDetailReadResponse",
            ),
            ("read.execution-lease-renewal", "/workspaces/{workspace_id}/runs/{run_id}/lease-renewal", "ExecutionLeaseRenewalProposal"),
            (
                "read.execution-lease-renewal-receipt",
                "/workspaces/{workspace_id}/runs/{run_id}/lease-renewals/{action_id}",
                "ExecutionLeaseRenewalReceipt",
            ),
            ("read.current-health-observation",
             "/workspaces/{workspace_id}/health-observations/{observation_id}",
             "CurrentHealthObservationReceipt"),
            ("read.health-reobservation", "/workspaces/{workspace_id}/health-reobservations/preview", "HealthReobservationProposal"),
            ("read.prepared-replacement-handoff", "/workspaces/{workspace_id}/prepared-replacement-handoffs/preview", "PreparedReplacementHandoffProposal"),
            ("read.products", "/workspaces/{workspace_id}/products", "RegisteredProductsReadResponse"),
            ("read.product-detail", "/workspaces/{workspace_id}/products/{descriptor_sha256}", "RegisteredProductDetailReadResponse"),
            ("read.product-topology-preview", "/workspaces/{workspace_id}/topology-authoring/preview", "ProductTopologyPreviewResponse"),
            (
                "read.secret-providers",
                "/workspaces/{workspace_id}/secret-providers",
                "SecretProviderCollectionReadResponse",
            ),
            (
                "read.secret-provider-detail",
                "/workspaces/{workspace_id}/secret-providers/{provider_id}",
                "SecretProviderDetailReadResponse",
            ),
            (
                "read.secret-references",
                "/workspaces/{workspace_id}/secret-references",
                "SecretReferenceCollectionReadResponse",
            ),
            (
                "read.secret-reference-detail",
                "/workspaces/{workspace_id}/secret-references/{registration_id}",
                "SecretReferenceDetailReadResponse",
            ),
        )
    ) + tuple(
        HttpApiRouteContract(
            route_id=route_id, method=HttpMethod.GET, path_template=path,
            service_role=ControlPlaneServiceRole.AUTHORIZATION,
            auth_scope=HttpAuthScope.ADMIN, safety=HttpOperationSafety.READ_ONLY,
            request_schema=HttpSchemaRef("WorkspaceAdministrationReadRequest"),
            response_schema=HttpSchemaRef(schema, max_bytes=1048576 if schema.endswith("Page") else 65536),
            errors=HttpErrorContract(statuses=(400, 401, 403, 404, 409, 413, 503)),
        )
        for route_id, path, schema in (
            ("read.workspace-permissions", "/workspaces/{workspace_id}/permissions", "WorkspacePermissionPage"),
            ("read.workspace-permission", "/workspaces/{workspace_id}/permissions/inspect", "WorkspacePermissionRecord"),
            ("read.workspace-permission-history", "/workspaces/{workspace_id}/permissions/history", "WorkspacePermissionPage"),
            ("read.managed-runtime-assignments", "/workspaces/{workspace_id}/runtime-management", "ManagedRuntimeAssignmentPage"),
            ("read.managed-runtime-assignment", "/workspaces/{workspace_id}/runtime-management/inspect", "ManagedRuntimeAssignment"),
            ("read.managed-runtime-assignment-history", "/workspaces/{workspace_id}/runtime-management/history", "ManagedRuntimeAssignmentPage"),
        )
    ) + tuple(
        HttpApiRouteContract(
            route_id=route_id,
            method=HttpMethod.GET,
            path_template=path,
            service_role=ControlPlaneServiceRole.AUTHORIZATION,
            auth_scope=HttpAuthScope.ADMIN,
            safety=HttpOperationSafety.READ_ONLY,
            request_schema=HttpSchemaRef(request_schema),
            response_schema=HttpSchemaRef(
                response_schema,
                max_bytes=(
                    1048576
                    if response_schema == "ProviderPolicyGrantPageResponse"
                    else 65536
                ),
            ),
            errors=HttpErrorContract(
                statuses=(400, 401, 403, 404, 409, 413, 503)
            ),
        )
        for route_id, path, request_schema, response_schema in (
            (
                "read.provider-policy-command",
                "/administration/provider-policies/{logical_provider_id}/commands/{command_id}",
                "ProviderPolicyCommandReadRequest",
                "ProviderPolicyCommandRecordResponse",
            ),
            (
                "read.provider-policy-grant",
                "/administration/provider-policies/{logical_provider_id}/grants/{grant_id}",
                "ProviderPolicyGrantReadRequest",
                "ProviderPolicyGrantReadResponse",
            ),
            (
                "read.provider-policy-grants",
                "/administration/provider-policies/{logical_provider_id}/grants",
                "ProviderPolicyGrantListRequest",
                "ProviderPolicyGrantPageResponse",
            ),
        )
    )


def operator_command_http_routes() -> tuple[HttpApiRouteContract, ...]:
    """Return the operator command-route contract without hosting an API."""

    return tuple(
        _command_route(
            route_id=route_id,
            path_template=path,
            service_role=service_role,
            auth_scope=auth_scope,
            safety=safety,
            request_schema=request_schema,
            response_schema=response_schema,
        )
        for (
            route_id,
            path,
            service_role,
            auth_scope,
            safety,
            request_schema,
            response_schema,
        ) in (
            ("command.workspace-administration.create", "/administration/workspaces",
                ControlPlaneServiceRole.AUTHORIZATION, HttpAuthScope.ADMIN, HttpOperationSafety.COMMAND,
                "CreateWorkspaceAsAdministratorRequest", "WorkspaceAdministrationResult"),
            ("command.workspace-permission.grant", "/workspaces/{workspace_id}/permissions/grant",
                ControlPlaneServiceRole.AUTHORIZATION, HttpAuthScope.ADMIN, HttpOperationSafety.COMMAND,
                "GrantWorkspacePermissionsRequest", "WorkspacePermissionResult"),
            ("command.workspace-permission.revoke", "/workspaces/{workspace_id}/permissions/revoke",
                ControlPlaneServiceRole.AUTHORIZATION, HttpAuthScope.ADMIN, HttpOperationSafety.COMMAND,
                "RevokeWorkspacePermissionsRequest", "WorkspacePermissionResult"),
            ("command.managed-runtime-access.grant", "/workspaces/{workspace_id}/runtime-management/grant",
                ControlPlaneServiceRole.AUTHORIZATION, HttpAuthScope.ADMIN, HttpOperationSafety.COMMAND,
                "GrantManagedRuntimeAccessRequest", "ManagedRuntimeAssignmentResult"),
            ("command.managed-runtime-access.revoke", "/workspaces/{workspace_id}/runtime-management/revoke",
                ControlPlaneServiceRole.AUTHORIZATION, HttpAuthScope.ADMIN, HttpOperationSafety.COMMAND,
                "RevokeManagedRuntimeAccessRequest", "ManagedRuntimeAssignmentResult"),
            (
                "command.provider-policy.grant",
                "/administration/provider-policies/{logical_provider_id}/grants",
                ControlPlaneServiceRole.AUTHORIZATION,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "GrantProviderPolicyRequest",
                "ProviderPolicyCommandRecordResponse",
            ),
            (
                "command.provider-policy.revoke",
                "/administration/provider-policies/{logical_provider_id}/grants/{grant_id}/revoke",
                ControlPlaneServiceRole.AUTHORIZATION,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RevokeProviderPolicyRequest",
                "ProviderPolicyCommandRecordResponse",
            ),
            (
                "command.provider-policy.reconcile",
                "/administration/provider-policies/{logical_provider_id}/commands/{command_id}/reconcile",
                ControlPlaneServiceRole.AUTHORIZATION,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "ReconcileProviderPolicyRequest",
                "ProviderPolicyCommandRecordResponse",
            ),
            (
                "command.delegation-key.register",
                "/workspaces/{workspace_id}/delegation-keys",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RegisterDelegationSigningKeyRequest",
                "RegisteredDelegationSigningKeyResponse",
            ),
            (
                "command.delegation-key.activate",
                "/workspaces/{workspace_id}/delegation-keys/{issuer}/{key_id}/activate",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "ActivateDelegationSigningKeyRequest",
                "RegisteredDelegationSigningKeyResponse",
            ),
            (
                "command.delegation-key.retire",
                "/workspaces/{workspace_id}/delegation-keys/{issuer}/{key_id}/retire",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RetireDelegationSigningKeyRequest",
                "RegisteredDelegationSigningKeyResponse",
            ),
            (
                "command.delegation-key.revoke",
                "/workspaces/{workspace_id}/delegation-keys/{issuer}/{key_id}/revoke",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RevokeDelegationSigningKeyRequest",
                "RegisteredDelegationSigningKeyResponse",
            ),
            (
                "command.current-health.observe",
                "/workspaces/{workspace_id}/health-observations",
                ControlPlaneServiceRole.OBSERVATION,
                HttpAuthScope.NODE_CONTROL_EXECUTE,
                HttpOperationSafety.COMMAND,
                "CurrentHealthObservationRequest",
                "CurrentHealthObservationReceipt",
            ),
            (
                "command.gateway-probe.request",
                "/workspaces/{workspace_id}/gateways/{gateway_node_id}/probes",
                ControlPlaneServiceRole.OBSERVATION,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.COMMAND,
                "GatewayProbeCommandRequest",
                "GatewayProbeCommandResponse",
            ),
            (
                "command.delegation-key.generate",
                "/workspaces/{workspace_id}/delegation-keys/generate",
                ControlPlaneServiceRole.EXECUTION, HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "GenerateDelegationKeyRequest", "GeneratedDelegationKeyReceipt",
            ),
            (
                "command.secret-material.provision",
                "/workspaces/{workspace_id}/secret-material/provision",
                ControlPlaneServiceRole.EXECUTION, HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "ProvisionSecretMaterialRequest", "ProvisionedSecretMaterialReceipt",
            ),
            (
                "command.delegation-key-generation.reconcile",
                "/workspaces/{workspace_id}/delegation-key-generations/{request_id}/reconcile",
                ControlPlaneServiceRole.EXECUTION, HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "ReconcileDelegationKeyGenerationRequest", "GeneratedDelegationKeyReceipt",
            ),
            (
                "command.workspace.create",
                "/workspaces",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "CreateWorkspaceRequest",
                "WorkspaceReadResponse",
            ),
            (
                "command.product.import",
                "/workspaces/{workspace_id}/products/import",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "ImportProductDescriptorRequest",
                "RegisteredProductResponse",
            ),
            (
                "command.image-pull-authority.register",
                "/workspaces/{workspace_id}/image-pull-authorities",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RegisterImagePullAuthorityRequest",
                "RegisteredImagePullAuthorityResponse",
            ),
            (
                "command.runtime-authority.register",
                "/workspaces/{workspace_id}/runtime-authorities",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RegisterRuntimeAuthorityRequest",
                "RegisteredRuntimeAuthorityResponse",
            ),
            (
                "command.runtime-authority.revoke",
                "/workspaces/{workspace_id}/runtime-authorities/{authority_ref}/revoke",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RevokeRuntimeAuthorityRequest",
                "RegisteredRuntimeAuthorityResponse",
            ),
            (
                "command.runtime-authority-delivery.register",
                "/workspaces/{workspace_id}/runtime-authority-deliveries",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RegisterRuntimeAuthorityDeliveryRequest",
                "RegisteredRuntimeAuthorityDeliveryResponse",
            ),
            (
                "command.runtime-authority-delivery.revoke",
                "/workspaces/{workspace_id}/runtime-authority-deliveries/{authority_ref}/revoke",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RevokeRuntimeAuthorityDeliveryRequest",
                "RegisteredRuntimeAuthorityDeliveryResponse",
            ),
            (
                "command.ingress-authority.register",
                "/workspaces/{workspace_id}/ingress-authorities",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RegisterIngressAuthorityRequest",
                "RegisteredIngressAuthorityResponse",
            ),
            (
                "command.ingress-authority.revoke",
                "/workspaces/{workspace_id}/ingress-authorities/{authority_ref}/revoke",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RevokeIngressAuthorityRequest",
                "RegisteredIngressAuthorityResponse",
            ),
            (
                "command.secret-provider.register",
                "/workspaces/{workspace_id}/secret-providers",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RegisterSecretProviderRequest",
                "RegisteredSecretProviderResponse",
            ),
            (
                "command.secret-provider.revoke",
                "/workspaces/{workspace_id}/secret-providers/{provider_id}/revoke",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RevokeSecretProviderRequest",
                "RegisteredSecretProviderResponse",
            ),
            (
                "command.secret-reference.register",
                "/workspaces/{workspace_id}/secret-references",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RegisterSecretReferenceRequest",
                "RegisteredSecretReferenceResponse",
            ),
            (
                "command.secret-reference.revoke",
                "/workspaces/{workspace_id}/secret-references/{registration_id}/revoke",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.ADMIN,
                HttpOperationSafety.COMMAND,
                "RevokeSecretReferenceRequest",
                "RegisteredSecretReferenceResponse",
            ),
            (
                "command.operation-session.start",
                "/workspaces/{workspace_id}/sessions",
                ControlPlaneServiceRole.LIFECYCLE,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "StartOperationSessionRequest",
                "OperationCommandResult",
            ),
            (
                "command.operation-session.close",
                "/workspaces/{workspace_id}/sessions/{session_id}/close",
                ControlPlaneServiceRole.LIFECYCLE,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "CloseOperationSessionRequest",
                "OperationCommandResult",
            ),
            (
                "command.operation-session.cancel",
                "/workspaces/{workspace_id}/sessions/{session_id}/cancel",
                ControlPlaneServiceRole.LIFECYCLE,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "CancelOperationSessionRequest",
                "OperationCommandResult",
            ),
            (
                "command.operation-session.record-action",
                "/workspaces/{workspace_id}/sessions/{session_id}/actions",
                ControlPlaneServiceRole.LIFECYCLE,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "RecordOperationActionRequest",
                "OperationCommandResult",
            ),
            (
                "command.desired-topology-draft.create",
                "/workspaces/{workspace_id}/desired-topology-drafts",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "CreateDesiredTopologyDraftRequest",
                "DesiredTopologyDraftResult",
            ),
            (
                "command.desired-topology-draft.revise",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "ReviseDesiredTopologyDraftRequest",
                "DesiredTopologyDraftResult",
            ),
            (
                "command.desired-topology-draft.select",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/select",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "SelectDesiredTopologyDraftRequest",
                "DesiredTopologyDraftSelectionResult",
            ),
            (
                "command.desired-topology-draft.delete",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/delete",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "DeleteDesiredTopologyDraftRequest",
                "DesiredTopologyDraftDeletionResult",
            ),
            (
                "command.desired-graph.set",
                "/workspaces/{workspace_id}/graphs/desired",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "SetDesiredGraphRequest",
                "DesiredGraphEditResult",
            ),
            (
                "command.deployment.plan",
                "/workspaces/{workspace_id}/plans",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "PlanDeploymentRequest",
                "PlanDeploymentResponse",
            ),
            (
                "command.deployment.prepare",
                "/workspaces/{workspace_id}/deployments/prepare",
                ControlPlaneServiceRole.PLANNING,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "PrepareDeploymentProgramRequest",
                "DeploymentPreparationResponse",
            ),
            (
                "command.approval.request",
                "/workspaces/{workspace_id}/plans/{plan_id}/approval",
                ControlPlaneServiceRole.APPROVAL,
                HttpAuthScope.PLAN_WRITE,
                HttpOperationSafety.COMMAND,
                "ApprovalRequestRequest",
                "ApprovalRequestResponse",
            ),
            (
                "command.approval.decide",
                "/workspaces/{workspace_id}/approvals/{approval_id}/decision",
                ControlPlaneServiceRole.APPROVAL,
                HttpAuthScope.APPROVAL_DECIDE,
                HttpOperationSafety.COMMAND,
                "ApprovalDecisionRequest",
                "ApprovalDecisionResponse",
            ),
            (
                "command.health-reobservation.approve",
                "/workspaces/{workspace_id}/health-reobservations/approve",
                ControlPlaneServiceRole.APPROVAL, HttpAuthScope.APPROVAL_DECIDE, HttpOperationSafety.COMMAND,
                "ApproveHealthReobservation", "HealthReobservationReceipt",
            ),
            (
                "command.deployment.reobserve-health",
                "/workspaces/{workspace_id}/runs/{run_id}/reobserve-health",
                ControlPlaneServiceRole.EXECUTION, HttpAuthScope.EXECUTION_RUN, HttpOperationSafety.COMMAND,
                "ReobserveHealthRequest", "ExecutionRunResponse",
            ),
            (
                "command.prepared-replacement-handoff.approve",
                "/workspaces/{workspace_id}/prepared-replacement-handoffs/approve",
                ControlPlaneServiceRole.APPROVAL, HttpAuthScope.APPROVAL_DECIDE, HttpOperationSafety.COMMAND,
                "ApprovePreparedReplacementHandoff", "PreparedReplacementHandoffReceipt",
            ),
            (
                "command.prepared-replacement-handoff.retire-competitor",
                "/workspaces/{workspace_id}/prepared-replacement-handoffs/retire-competitor",
                ControlPlaneServiceRole.APPROVAL, HttpAuthScope.APPROVAL_DECIDE, HttpOperationSafety.COMMAND,
                "RetireCompetingExecutionApproval", "CompetingExecutionRetirementReceipt",
            ),
            (
                "command.prepared-replacement-handoff.execute",
                "/workspaces/{workspace_id}/runs/{run_id}/prepared-replacement-handoffs/execute",
                ControlPlaneServiceRole.EXECUTION, HttpAuthScope.EXECUTION_RUN, HttpOperationSafety.COMMAND,
                "ExecutePreparedReplacementHandoff", "ExecutionRunResponse",
            ),
            (
                "command.deployment.admit",
                "/workspaces/{workspace_id}/plans/{plan_id}/admission",
                ControlPlaneServiceRole.ADMISSION,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.COMMAND,
                "AdmitDeploymentRequest",
                "AdmittedRunResponse",
            ),
            (
                "command.run.claim",
                "/workspaces/{workspace_id}/runs/{run_id}/claim",
                ControlPlaneServiceRole.LIFECYCLE,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.COMMAND,
                "ClaimRunRequest",
                "ClaimRunResponse",
            ),
            (
                "command.run.start",
                "/workspaces/{workspace_id}/runs/{run_id}/start",
                ControlPlaneServiceRole.EXECUTION,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.COMMAND,
                "StartRunRequest",
                "ActivityRunTransitionResult",
            ),
            (
                "command.deployment.execute",
                "/workspaces/{workspace_id}/runs/{run_id}/execute",
                ControlPlaneServiceRole.EXECUTION,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.DESTRUCTIVE,
                "ExecuteDeploymentRequest",
                "ExecutionRunResponse",
            ),
            (
                "command.deployment.reobserve-connector",
                "/workspaces/{workspace_id}/runs/{run_id}/reobserve-connector",
                ControlPlaneServiceRole.EXECUTION,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.COMMAND,
                "ReobserveConnectorConnectionRequest",
                "ExecutionRunResponse",
            ),
            (
                "command.graph.advance-current",
                "/workspaces/{workspace_id}/runs/{run_id}/advance-current-graph",
                ControlPlaneServiceRole.LIFECYCLE,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.COMMAND,
                "AdvanceCurrentGraphRequest",
                "CurrentGraphAdvancementResult",
            ),
            (
                "command.execution-lease-renewal.confirm",
                "/workspaces/{workspace_id}/runs/{run_id}/lease-renewal/confirm",
                ControlPlaneServiceRole.RECOVERY,
                HttpAuthScope.RECOVERY_RENEW_CLAIM,
                HttpOperationSafety.COMMAND,
                "ConfirmExecutionLeaseRenewal",
                "ExecutionLeaseRenewalReceipt",
            ),
            (
                "command.recovery.decide",
                "/workspaces/{workspace_id}/runs/{run_id}/recovery",
                ControlPlaneServiceRole.RECOVERY,
                HttpAuthScope.EXECUTION_RUN,
                HttpOperationSafety.COMMAND,
                "RecoveryDecisionRequest",
                "RecoveryDecisionResponse",
            ),
        )
    )


_READ_REQUEST_SCHEMAS = {
    "read.health-reobservation": ("HealthReobservationQuery", 4096),
    "read.prepared-replacement-handoff": ("PreparedReplacementHandoffQuery", 4096),
    "read.product-topology-preview": ("ProductTopologyPreviewRequest", 1048576),
    "read.workspaces": ("WorkspaceInventoryReadRequest", 16384),
    "read.receiver-authoring-context": ("ReceiverAuthoringContextReadRequest", 16384),
    "read.run-graph": ("RunGraphReadRequest", 16384),
}


def _read_route(
    route_id: str,
    path_template: str,
    response_schema: str,
) -> HttpApiRouteContract:
    return HttpApiRouteContract(
        route_id=route_id,
        method=HttpMethod.POST if route_id in ("read.product-topology-preview", "read.prepared-replacement-handoff", "read.health-reobservation") else HttpMethod.GET,
        path_template=path_template,
        service_role=ControlPlaneServiceRole.READS,
        auth_scope=HttpAuthScope.READ,
        safety=HttpOperationSafety.READ_ONLY,
        request_schema=HttpSchemaRef(*_READ_REQUEST_SCHEMAS.get(route_id, ("EmptyRequest", 1024))),
        response_schema=HttpSchemaRef(response_schema, max_bytes=1048576 if route_id in {
            "read.receiver-authoring-context",
            "read.run-graph",
            "read.product-topology-preview",
            "read.workspaces",
            "read.products", "read.product-detail",
            "read.desired-topology-draft-revision-metadata",
            "read.desired-topology-draft-revision-preparations",
            "read.desired-topology-draft-revision-attempts",
        } else 65536),
    )


def _command_route(
    *,
    route_id: str,
    path_template: str,
    service_role: ControlPlaneServiceRole,
    auth_scope: HttpAuthScope,
    safety: HttpOperationSafety,
    request_schema: str,
    response_schema: str,
) -> HttpApiRouteContract:
    return HttpApiRouteContract(
        route_id=route_id,
        method=HttpMethod.POST,
        path_template=path_template,
        service_role=service_role,
        auth_scope=auth_scope,
        safety=safety,
        request_schema=HttpSchemaRef(request_schema, max_bytes=1048576
            if route_id == "command.desired-topology-draft.create" else 98304
            if route_id == "command.secret-material.provision" else 65536),
        response_schema=HttpSchemaRef(response_schema),
        errors=HttpErrorContract(statuses=(400, 401, 403, 404, 409, 413, 503))
        if service_role is ControlPlaneServiceRole.AUTHORIZATION else HttpErrorContract(),
    )


def _validate_identity(value: str, field: str) -> None:
    if not isinstance(value, str) or not value:
        raise InvalidHttpApiContract(f"{field} must be non-empty text")
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    if any(character not in allowed for character in value):
        raise InvalidHttpApiContract(
            f"{field} must contain only letters, numbers, dots, dashes, or underscores"
        )


def _validate_path_template(value: str) -> None:
    if not isinstance(value, str) or not value.startswith("/") or value == "/":
        raise InvalidHttpApiContract(
            "path_template must be an absolute non-root path"
        )
    if "?" in value or "#" in value or any(character.isspace() for character in value):
        raise InvalidHttpApiContract(
            "path_template must not include query, fragment, or whitespace"
        )


def _text(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidHttpApiContract(f"{field} must be text")
    return value
