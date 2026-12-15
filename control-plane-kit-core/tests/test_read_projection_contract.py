import unittest

from contract_security_assertions import assert_descriptor_excludes_secret_material
from control_plane_kit_core.operations import (
    AdapterParityContract,
    ControlPlaneServiceRole,
    HttpApiContract,
    HttpAuthScope,
    HttpOperationSafety,
    HttpSchemaRef,
    InvalidReadProjectionContract,
    McpStreamableHttpContract,
    ReadProjectionContract,
    ReadProjectionKind,
    ReadProjectionPolicy,
    ReadProjectionSet,
    canonical_operator_read_projection_set,
    operator_read_http_routes,
    operator_read_projection_parity,
)


class ReadProjectionContractTests(unittest.TestCase):
    def test_workspace_inventory_is_a_bounded_read_without_target_workspace(self):
        projection = canonical_operator_read_projection_set().projection("read.workspaces")
        self.assertFalse(projection.requires_workspace_scope)
        self.assertTrue(projection.paged)
        self.assertEqual(projection.max_page_size, 100)
        route = HttpApiContract(operator_read_http_routes()).route("read.workspaces")
        self.assertEqual(route.path_template, "/workspaces")
        self.assertEqual(route.auth_scope, HttpAuthScope.READ)
        self.assertEqual(route.safety, HttpOperationSafety.READ_ONLY)
        self.assertEqual(route.request_schema, HttpSchemaRef("WorkspaceInventoryReadRequest", max_bytes=16384))
        self.assertEqual(route.response_schema, HttpSchemaRef("WorkspaceInventoryPage", max_bytes=1048576))

    def test_operator_overview_is_one_closed_http_mcp_read_projection(self) -> None:
        projections = canonical_operator_read_projection_set()
        http_api = HttpApiContract(operator_read_http_routes())
        parity = operator_read_projection_parity(
            http_api,
            McpStreamableHttpContract(),
        )

        with self.subTest(boundary="projection"):
            self.assertEqual(
                [
                    (
                        projection.operation_id,
                        projection.kind.value,
                        projection.response_schema,
                        projection.policy.value,
                        projection.requires_workspace_scope,
                        projection.paged,
                        projection.max_page_size,
                    )
                    for projection in projections.projections
                    if projection.operation_id == "read.operator-overview"
                ],
                [
                    (
                        "read.operator-overview",
                        "operator-overview",
                        "OperatorOverviewReadResponse",
                        "redacted-operator-overview",
                        True,
                        True,
                        100,
                    )
                ],
            )
        with self.subTest(boundary="http"):
            self.assertEqual(
                [
                    (
                        route.route_id,
                        route.method.value,
                        route.path_template,
                        route.response_schema,
                        route.auth_scope.value,
                        route.safety.value,
                    )
                    for route in http_api.routes
                    if route.route_id == "read.operator-overview"
                ],
                [
                    (
                        "read.operator-overview",
                        "GET",
                        "/workspaces/{workspace_id}/overview",
                        HttpSchemaRef("OperatorOverviewReadResponse", max_bytes=65536),
                        "read",
                        "read-only",
                    )
                ],
            )
        with self.subTest(boundary="mcp-parity"):
            self.assertEqual(
                [
                    (
                        binding.operation_id,
                        binding.http_route_id,
                        binding.mcp_tool_name,
                        binding.projection_schema,
                    )
                    for binding in parity.projections
                    if binding.operation_id == "read.operator-overview"
                ],
                [
                    (
                        "read.operator-overview",
                        "read.operator-overview",
                        "get_operator_overview",
                        "OperatorOverviewReadResponse",
                    )
                ],
            )

    def test_gateway_probe_timeline_uses_the_common_page_bound(self) -> None:
        projection = canonical_operator_read_projection_set().projection(
            "read.gateway-probe-timeline"
        )

        self.assertTrue(projection.paged)
        self.assertEqual(projection.max_page_size, 100)

    def test_canonical_projection_set_is_closed_bounded_and_read_only(self) -> None:
        projections = canonical_operator_read_projection_set()
        ordinary = tuple(projection for projection in projections.projections
            if projection.service_role is ControlPlaneServiceRole.READS)
        history_attempts = getattr(ReadProjectionKind, "DESIRED_TOPOLOGY_DRAFT_REVISION_ATTEMPTS", None)
        history_preparations = getattr(ReadProjectionKind, "DESIRED_TOPOLOGY_DRAFT_REVISION_PREPARATIONS", None)
        self.assertIsNotNone(history_attempts, "missing revision history attempts projection")
        self.assertIsNotNone(history_preparations, "missing revision history preparations projection")

        self.assertEqual(
            [
                (
                    projection.operation_id,
                    projection.kind,
                    projection.response_schema,
                    projection.policy,
                    projection.requires_workspace_scope,
                    projection.paged,
                )
                for projection in ordinary
            ],
            [
                (
                    "read.activity-timeline",
                    ReadProjectionKind.ACTIVITY_TIMELINE,
                    "ActivityTimelineReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.approval-detail",
                    ReadProjectionKind.APPROVAL_DETAIL,
                    "ApprovalDetailReadResponse",
                    ReadProjectionPolicy.PINNED_PLAN_AND_RECOVERY,
                    True,
                    False,
                ),
                (
                    "read.control-surface",
                    ReadProjectionKind.CONTROL_SURFACE,
                    "ControlSurfaceReadResponse",
                    ReadProjectionPolicy.REDACTED_CONTROL_SURFACE,
                    True,
                    False,
                ),
                (
                    "read.current-graph",
                    ReadProjectionKind.CURRENT_GRAPH,
                    "GraphReadResponse",
                    ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
                    True,
                    False,
                ),
                (
                    "read.current-health-observation", ReadProjectionKind.CURRENT_HEALTH_OBSERVATION,
                    "CurrentHealthObservationReceipt", ReadProjectionPolicy.REDACTED_CURRENT_HEALTH_RECEIPT,
                    True, False,
                ),
                (
                    "read.delegation-key-generation", ReadProjectionKind.DELEGATION_KEY_GENERATION,
                    "GeneratedDelegationKeyReceipt", ReadProjectionPolicy.AUTHORIZED_GENERATION_RECEIPT,
                    True, False,
                ),
                (
                    "read.delegation-keys",
                    ReadProjectionKind.DELEGATION_KEYS,
                    "DelegationSigningKeyCollectionReadResponse",
                    ReadProjectionPolicy.REDACTED_DELEGATION_KEY,
                    True,
                    True,
                ),
                (
                    "read.desired-graph",
                    ReadProjectionKind.DESIRED_GRAPH,
                    "GraphReadResponse",
                    ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
                    True,
                    False,
                ),
                (
                    "read.desired-topology-draft-revision",
                    ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISION,
                    "DesiredTopologyDraftRevisionReadResponse",
                    ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
                    True,
                    False,
                ),
                (
                    "read.desired-topology-draft-revision-attempts",
                    history_attempts,
                    "DesiredTopologyDraftRevisionAttemptsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.desired-topology-draft-revision-metadata",
                    ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISION_METADATA,
                    "DesiredTopologyDraftRevisionMetadataReadResponse",
                    ReadProjectionPolicy.CONFIGURATION_ARTIFACT_METADATA,
                    True,
                    False,
                ),
                (
                    "read.desired-topology-draft-revision-preparations",
                    history_preparations,
                    "DesiredTopologyDraftRevisionPreparationsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.desired-topology-draft-revisions",
                    ReadProjectionKind.DESIRED_TOPOLOGY_DRAFT_REVISIONS,
                    "DesiredTopologyDraftRevisionsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.desired-topology-drafts",
                    ReadProjectionKind.DESIRED_TOPOLOGY_DRAFTS,
                    "DesiredTopologyDraftsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.execution-lease-renewal",
                    ReadProjectionKind.EXECUTION_LEASE_RENEWAL,
                    "ExecutionLeaseRenewalProposal",
                    ReadProjectionPolicy.REDACTED_HANDOFF_PROPOSAL,
                    True,
                    False,
                ),
                (
                    "read.execution-lease-renewal-receipt",
                    ReadProjectionKind.EXECUTION_LEASE_RENEWAL_RECEIPT,
                    "ExecutionLeaseRenewalReceipt",
                    ReadProjectionPolicy.AUTHORIZED_LEASE_RENEWAL_RECEIPT,
                    True,
                    False,
                ),
                (
                    "read.gateway-probe-detail",
                    ReadProjectionKind.GATEWAY_PROBE_DETAIL,
                    "GatewayProbeDetailReadResponse",
                    ReadProjectionPolicy.DELEGATED_GATEWAY_PROBE_EVIDENCE,
                    True,
                    False,
                ),
                (
                    "read.gateway-probe-timeline",
                    ReadProjectionKind.GATEWAY_PROBE_TIMELINE,
                    "GatewayProbeTimelineReadResponse",
                    ReadProjectionPolicy.DELEGATED_GATEWAY_PROBE_EVIDENCE,
                    True,
                    True,
                ),
                (
                    "read.gateway-verifier-configuration",
                    ReadProjectionKind.GATEWAY_VERIFIER_CONFIGURATION,
                    "GatewayVerifierConfigurationReadResponse",
                    ReadProjectionPolicy.PUBLIC_GATEWAY_VERIFIER_CONFIGURATION,
                    True,
                    False,
                ),
                ("read.health-reobservation", ReadProjectionKind.HEALTH_REOBSERVATION, "HealthReobservationProposal", ReadProjectionPolicy.REDACTED_HANDOFF_PROPOSAL, True, False),
                (
                    "read.ingress-authorities",
                    ReadProjectionKind.INGRESS_AUTHORITIES,
                    "IngressAuthorityCollectionReadResponse",
                    ReadProjectionPolicy.REDACTED_INGRESS_AUTHORITY,
                    True,
                    True,
                ),
                (
                    "read.ingress-authority-detail",
                    ReadProjectionKind.INGRESS_AUTHORITY_DETAIL,
                    "IngressAuthorityDetailReadResponse",
                    ReadProjectionPolicy.REDACTED_INGRESS_AUTHORITY,
                    True,
                    False,
                ),
                (
                    "read.observed-state",
                    ReadProjectionKind.OBSERVED_STATE,
                    "ObservedStateReadResponse",
                    ReadProjectionPolicy.OBSERVED_STATE_EVIDENCE,
                    True,
                    True,
                ),
                (
                    "read.open-sessions",
                    ReadProjectionKind.OPEN_SESSIONS,
                    "OpenSessionsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.operator-graph",
                    ReadProjectionKind.OPERATOR_GRAPH,
                    "OperatorGraphReadResponse",
                    ReadProjectionPolicy.REDACTED_GRAPH_DESCRIPTOR,
                    True,
                    False,
                ),
                (
                    "read.operator-overview",
                    ReadProjectionKind.OPERATOR_OVERVIEW,
                    "OperatorOverviewReadResponse",
                    ReadProjectionPolicy.REDACTED_OPERATOR_OVERVIEW,
                    True,
                    True,
                ),
                (
                    "read.pending-approvals",
                    ReadProjectionKind.PENDING_APPROVALS,
                    "PendingApprovalsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.plan-detail",
                    ReadProjectionKind.PLAN_DETAIL,
                    "PlanDetailReadResponse",
                    ReadProjectionPolicy.PINNED_PLAN_AND_RECOVERY,
                    True,
                    False,
                ),
                (
                    "read.plan-runs",
                    ReadProjectionKind.PLAN_RUNS,
                    "PlanRunsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                ("read.prepared-replacement-handoff", ReadProjectionKind.PREPARED_REPLACEMENT_HANDOFF, "PreparedReplacementHandoffProposal", ReadProjectionPolicy.REDACTED_HANDOFF_PROPOSAL, True, False),
                ("read.product-detail", ReadProjectionKind.REGISTERED_PRODUCT_DETAIL, "RegisteredProductDetailReadResponse", ReadProjectionPolicy.REDACTED_PRODUCT_DIRECTORY, True, False),
                ("read.product-topology-preview", ReadProjectionKind.PRODUCT_TOPOLOGY_PREVIEW, "ProductTopologyPreviewResponse", ReadProjectionPolicy.PUBLIC_PRODUCT_TOPOLOGY_PROPOSAL, True, False),
                ("read.products", ReadProjectionKind.REGISTERED_PRODUCTS, "RegisteredProductsReadResponse", ReadProjectionPolicy.REDACTED_PRODUCT_DIRECTORY, True, True),
                (
                    "read.receiver-authoring-context",
                    getattr(ReadProjectionKind, "RECEIVER_AUTHORING_CONTEXT", None),
                    "ReceiverAuthoringContextReadResponse",
                    getattr(ReadProjectionPolicy, "PUBLIC_RECEIVER_AUTHORING_CONTEXT", None),
                    True,
                    False,
                ),
                (
                    "read.run-events",
                    ReadProjectionKind.RUN_EVENTS,
                    "RunEventsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                ("read.run-graph", getattr(ReadProjectionKind, "RUN_GRAPH", None),
                 "RunGraphReadResponse", getattr(ReadProjectionPolicy, "REDACTED_RUN_EVIDENCE", None), True, False),
                (
                    "read.runtime-authorities",
                    ReadProjectionKind.RUNTIME_AUTHORITIES,
                    "RuntimeAuthorityCollectionReadResponse",
                    ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY,
                    True,
                    True,
                ),
                (
                    "read.runtime-authority-deliveries",
                    ReadProjectionKind.RUNTIME_AUTHORITY_DELIVERIES,
                    "RuntimeAuthorityDeliveryCollectionReadResponse",
                    ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY_DELIVERY,
                    True,
                    True,
                ),
                (
                    "read.runtime-authority-delivery-detail",
                    ReadProjectionKind.RUNTIME_AUTHORITY_DELIVERY_DETAIL,
                    "RuntimeAuthorityDeliveryDetailReadResponse",
                    ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY_DELIVERY,
                    True,
                    False,
                ),
                (
                    "read.runtime-authority-detail",
                    ReadProjectionKind.RUNTIME_AUTHORITY_DETAIL,
                    "RuntimeAuthorityDetailReadResponse",
                    ReadProjectionPolicy.REDACTED_RUNTIME_AUTHORITY,
                    True,
                    False,
                ),
                (
                    "read.secret-material-provision",
                    ReadProjectionKind.SECRET_MATERIAL_PROVISION,
                    "ProvisionedSecretMaterialReceipt",
                    ReadProjectionPolicy.AUTHORIZED_PROVISION_RECEIPT,
                    True,
                    False,
                ),
                (
                    "read.secret-provider-detail",
                    ReadProjectionKind.SECRET_PROVIDER_DETAIL,
                    "SecretProviderDetailReadResponse",
                    ReadProjectionPolicy.REDACTED_SECRET_PROVIDER,
                    True,
                    False,
                ),
                (
                    "read.secret-providers",
                    ReadProjectionKind.SECRET_PROVIDERS,
                    "SecretProviderCollectionReadResponse",
                    ReadProjectionPolicy.REDACTED_SECRET_PROVIDER,
                    True,
                    True,
                ),
                (
                    "read.secret-reference-detail",
                    ReadProjectionKind.SECRET_REFERENCE_DETAIL,
                    "SecretReferenceDetailReadResponse",
                    ReadProjectionPolicy.REDACTED_SECRET_REFERENCE,
                    True,
                    False,
                ),
                (
                    "read.secret-references",
                    ReadProjectionKind.SECRET_REFERENCES,
                    "SecretReferenceCollectionReadResponse",
                    ReadProjectionPolicy.REDACTED_SECRET_REFERENCE,
                    True,
                    True,
                ),
                (
                    "read.session-actions",
                    ReadProjectionKind.SESSION_ACTIONS,
                    "SessionActionsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.session-approvals",
                    ReadProjectionKind.SESSION_APPROVALS,
                    "SessionApprovalsReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.session-detail",
                    ReadProjectionKind.SESSION_DETAIL,
                    "SessionDetailReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    False,
                ),
                (
                    "read.session-plans",
                    ReadProjectionKind.SESSION_PLANS,
                    "SessionPlansReadResponse",
                    ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                    True,
                    True,
                ),
                (
                    "read.workload-verifier-configuration",
                    ReadProjectionKind.WORKLOAD_VERIFIER_CONFIGURATION,
                    "WorkloadVerifierConfigurationReadResponse",
                    ReadProjectionPolicy.PUBLIC_WORKLOAD_VERIFIER_CONFIGURATION,
                    True,
                    False,
                ),
                (
                    "read.workspace",
                    ReadProjectionKind.WORKSPACE,
                    "WorkspaceReadResponse",
                    ReadProjectionPolicy.REDACTED_WORKSPACE,
                    True,
                    False,
                ),
                ("read.workspaces", ReadProjectionKind.WORKSPACES,
                    "WorkspaceInventoryPage", ReadProjectionPolicy.AUTHORIZED_WORKSPACE_INVENTORY,
                    False, True),
            ],
        )
        self.assertTrue(
            all(
                projection.service_role is ControlPlaneServiceRole.READS
                for projection in ordinary
            )
        )
        self.assertTrue(
            all(
                projection.auth_scope is HttpAuthScope.READ
                for projection in ordinary
            )
        )
        self.assertTrue(
            all(
                projection.safety is HttpOperationSafety.READ_ONLY
                for projection in projections.projections
            )
        )

    def test_descriptor_round_trips_without_server_or_store_terms(self) -> None:
        projections = canonical_operator_read_projection_set()
        descriptor = projections.descriptor()

        self.assertEqual(descriptor["kind"], "operator-read-projection-set")
        self.assertEqual(ReadProjectionSet.from_descriptor(descriptor), projections)
        self.assertNotIn("fastapi", repr(descriptor).lower())
        self.assertNotIn("mcp-server", repr(descriptor).lower())
        self.assertNotIn("postgres", repr(descriptor).lower())
        self.assertNotIn("store", repr(descriptor).lower())
        self.assertNotIn("token", repr(descriptor).lower())
        assert_descriptor_excludes_secret_material(self, descriptor)

        with self.assertRaises(InvalidReadProjectionContract):
            ReadProjectionSet.from_descriptor({**descriptor, "extra": True})

    def test_projection_contract_rejects_mutation_and_unbounded_shapes(self) -> None:
        with self.assertRaises(InvalidReadProjectionContract):
            ReadProjectionContract(
                operation_id="read.workspace",
                kind=ReadProjectionKind.WORKSPACE,
                service_role=ControlPlaneServiceRole.PLANNING,
                response_schema="WorkspaceReadResponse",
                policy=ReadProjectionPolicy.REDACTED_WORKSPACE,
                auth_scope=HttpAuthScope.READ,
                safety=HttpOperationSafety.READ_ONLY,
                requires_workspace_scope=True,
                paged=False,
                max_page_size=None,
            )

        with self.assertRaises(InvalidReadProjectionContract):
            ReadProjectionContract(
                operation_id="read.activity-timeline",
                kind=ReadProjectionKind.ACTIVITY_TIMELINE,
                service_role=ControlPlaneServiceRole.READS,
                response_schema="ActivityTimelineReadResponse",
                policy=ReadProjectionPolicy.REDACTED_PAGED_HISTORY,
                auth_scope=HttpAuthScope.READ,
                safety=HttpOperationSafety.READ_ONLY,
                requires_workspace_scope=True,
                paged=True,
                max_page_size=None,
            )

    def test_http_and_mcp_projection_parity_uses_same_projection_identities(self) -> None:
        projections = canonical_operator_read_projection_set()
        parity = operator_read_projection_parity(
            HttpApiContract(operator_read_http_routes()),
            McpStreamableHttpContract(),
        )

        self.assertIsInstance(parity, AdapterParityContract)
        self.assertEqual(
            [projection.operation_id for projection in projections.projections],
            [binding.operation_id for binding in parity.projections],
        )
        self.assertEqual(
            [projection.response_schema for projection in projections.projections],
            [binding.projection_schema for binding in parity.projections],
        )


if __name__ == "__main__":
    unittest.main()
