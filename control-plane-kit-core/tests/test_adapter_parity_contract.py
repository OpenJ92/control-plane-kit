import unittest

from contract_security_assertions import assert_descriptor_excludes_secret_material
from control_plane_kit_core.operations import (
    AdapterParityContract,
    AdapterProjectionBinding,
    ControlPlaneServiceRole,
    HttpApiContract,
    InvalidAdapterParityContract,
    McpStreamableHttpContract,
    operator_read_http_routes,
    operator_read_projection_parity,
)


class AdapterParityContractTests(unittest.TestCase):
    def test_operator_read_projection_parity_maps_frozen_http_routes_and_mcp_tools(self) -> None:
        http_api = HttpApiContract(operator_read_http_routes())
        parity = operator_read_projection_parity(http_api, McpStreamableHttpContract())

        self.assertEqual(
            [
                (
                    binding.operation_id,
                    binding.http_route_id,
                    binding.mcp_tool_name,
                    binding.projection_schema,
                )
                for binding in parity.projections
                if binding.service_role is ControlPlaneServiceRole.READS
            ],
            [
                (
                    "read.activity-timeline",
                    "read.activity",
                    "get_activity_timeline",
                    "ActivityTimelineReadResponse",
                ),
                (
                    "read.approval-detail",
                    "read.approval-detail",
                    "get_approval_detail",
                    "ApprovalDetailReadResponse",
                ),
                (
                    "read.control-surface",
                    "read.control-surface",
                    "get_control_surface",
                    "ControlSurfaceReadResponse",
                ),
                (
                    "read.current-graph",
                    "read.current-graph",
                    "get_current_graph",
                    "GraphReadResponse",
                ),
                (
                    "read.current-health-observation", "read.current-health-observation",
                    "get_current_health_observation", "CurrentHealthObservationReceipt",
                ),
                (
                    "read.delegation-key-generation", "read.delegation-key-generation",
                    "get_delegation_key_generation", "GeneratedDelegationKeyReceipt",
                ),
                (
                    "read.delegation-keys",
                    "read.delegation-keys",
                    "list_delegation_keys",
                    "DelegationSigningKeyCollectionReadResponse",
                ),
                (
                    "read.desired-graph",
                    "read.desired-graph",
                    "get_desired_graph",
                    "GraphReadResponse",
                ),
                (
                    "read.desired-topology-draft-revision",
                    "read.desired-topology-draft-revision",
                    "get_desired_topology_draft_revision",
                    "DesiredTopologyDraftRevisionReadResponse",
                ),
                (
                    "read.desired-topology-draft-revision-attempts",
                    "read.desired-topology-draft-revision-attempts",
                    "list_desired_topology_draft_revision_attempts",
                    "DesiredTopologyDraftRevisionAttemptsReadResponse",
                ),
                (
                    "read.desired-topology-draft-revision-metadata",
                    "read.desired-topology-draft-revision-metadata",
                    "get_desired_topology_draft_revision_metadata",
                    "DesiredTopologyDraftRevisionMetadataReadResponse",
                ),
                (
                    "read.desired-topology-draft-revision-preparations",
                    "read.desired-topology-draft-revision-preparations",
                    "list_desired_topology_draft_revision_preparations",
                    "DesiredTopologyDraftRevisionPreparationsReadResponse",
                ),
                (
                    "read.desired-topology-draft-revisions",
                    "read.desired-topology-draft-revisions",
                    "list_desired_topology_draft_revisions",
                    "DesiredTopologyDraftRevisionsReadResponse",
                ),
                (
                    "read.desired-topology-drafts",
                    "read.desired-topology-drafts",
                    "list_desired_topology_drafts",
                    "DesiredTopologyDraftsReadResponse",
                ),
                (
                    "read.execution-lease-renewal",
                    "read.execution-lease-renewal",
                    "preview_execution_lease_renewal",
                    "ExecutionLeaseRenewalProposal",
                ),
                (
                    "read.execution-lease-renewal-receipt",
                    "read.execution-lease-renewal-receipt",
                    "get_execution_lease_renewal_receipt",
                    "ExecutionLeaseRenewalReceipt",
                ),
                (
                    "read.gateway-probe-detail",
                    "read.gateway-probe-detail",
                    "get_gateway_probe_detail",
                    "GatewayProbeDetailReadResponse",
                ),
                (
                    "read.gateway-probe-timeline",
                    "read.gateway-probe-timeline",
                    "list_gateway_probes",
                    "GatewayProbeTimelineReadResponse",
                ),
                (
                    "read.gateway-verifier-configuration",
                    "read.gateway-verifier-configuration",
                    "get_gateway_verifier_configuration",
                    "GatewayVerifierConfigurationReadResponse",
                ),
                ("read.health-reobservation", "read.health-reobservation", "preview_health_reobservation", "HealthReobservationProposal"),
                (
                    "read.ingress-authorities",
                    "read.ingress-authorities",
                    "list_ingress_authorities",
                    "IngressAuthorityCollectionReadResponse",
                ),
                (
                    "read.ingress-authority-detail",
                    "read.ingress-authority-detail",
                    "get_ingress_authority_detail",
                    "IngressAuthorityDetailReadResponse",
                ),
                (
                    "read.observed-state",
                    "read.observed-state",
                    "get_observed_state",
                    "ObservedStateReadResponse",
                ),
                (
                    "read.open-sessions",
                    "read.sessions",
                    "list_open_sessions",
                    "OpenSessionsReadResponse",
                ),
                (
                    "read.operator-graph",
                    "read.operator-graph",
                    "get_operator_graph",
                    "OperatorGraphReadResponse",
                ),
                (
                    "read.operator-overview",
                    "read.operator-overview",
                    "get_operator_overview",
                    "OperatorOverviewReadResponse",
                ),
                (
                    "read.pending-approvals",
                    "read.pending-approvals",
                    "list_pending_approvals",
                    "PendingApprovalsReadResponse",
                ),
                (
                    "read.plan-detail",
                    "read.plan-detail",
                    "get_plan_detail",
                    "PlanDetailReadResponse",
                ),
                (
                    "read.plan-runs",
                    "read.plan-runs",
                    "list_plan_runs",
                    "PlanRunsReadResponse",
                ),
                ("read.prepared-replacement-handoff", "read.prepared-replacement-handoff", "preview_prepared_replacement_handoff", "PreparedReplacementHandoffProposal"),
                ("read.product-detail", "read.product-detail", "get_registered_product", "RegisteredProductDetailReadResponse"),
                ("read.product-topology-preview", "read.product-topology-preview", "preview_product_topology", "ProductTopologyPreviewResponse"),
                ("read.products", "read.products", "list_registered_products", "RegisteredProductsReadResponse"),
                (
                    "read.receiver-authoring-context",
                    "read.receiver-authoring-context",
                    "get_receiver_authoring_context",
                    "ReceiverAuthoringContextReadResponse",
                ),
                (
                    "read.run-events",
                    "read.run-events",
                    "list_run_events",
                    "RunEventsReadResponse",
                ),
                ("read.run-graph", "read.run-graph", "get_run_graph", "RunGraphReadResponse"),
                (
                    "read.runtime-authorities",
                    "read.runtime-authorities",
                    "list_runtime_authorities",
                    "RuntimeAuthorityCollectionReadResponse",
                ),
                (
                    "read.runtime-authority-deliveries",
                    "read.runtime-authority-deliveries",
                    "list_runtime_authority_deliveries",
                    "RuntimeAuthorityDeliveryCollectionReadResponse",
                ),
                (
                    "read.runtime-authority-delivery-detail",
                    "read.runtime-authority-delivery-detail",
                    "get_runtime_authority_delivery_detail",
                    "RuntimeAuthorityDeliveryDetailReadResponse",
                ),
                (
                    "read.runtime-authority-detail",
                    "read.runtime-authority-detail",
                    "get_runtime_authority_detail",
                    "RuntimeAuthorityDetailReadResponse",
                ),
                (
                    "read.secret-material-provision", "read.secret-material-provision",
                    "get_secret_material_provision", "ProvisionedSecretMaterialReceipt",
                ),
                (
                    "read.secret-provider-detail",
                    "read.secret-provider-detail",
                    "get_secret_provider_detail",
                    "SecretProviderDetailReadResponse",
                ),
                (
                    "read.secret-providers",
                    "read.secret-providers",
                    "list_secret_providers",
                    "SecretProviderCollectionReadResponse",
                ),
                (
                    "read.secret-reference-detail",
                    "read.secret-reference-detail",
                    "get_secret_reference_detail",
                    "SecretReferenceDetailReadResponse",
                ),
                (
                    "read.secret-references",
                    "read.secret-references",
                    "list_secret_references",
                    "SecretReferenceCollectionReadResponse",
                ),
                (
                    "read.session-actions",
                    "read.session-actions",
                    "list_session_actions",
                    "SessionActionsReadResponse",
                ),
                (
                    "read.session-approvals",
                    "read.session-approvals",
                    "list_session_approvals",
                    "SessionApprovalsReadResponse",
                ),
                (
                    "read.session-detail",
                    "read.session-detail",
                    "get_session_detail",
                    "SessionDetailReadResponse",
                ),
                (
                    "read.session-plans",
                    "read.session-plans",
                    "list_session_plans",
                    "SessionPlansReadResponse",
                ),
                (
                    "read.workload-verifier-configuration",
                    "read.workload-verifier-configuration",
                    "get_workload_verifier_configuration",
                    "WorkloadVerifierConfigurationReadResponse",
                ),
                (
                    "read.workspace",
                    "read.workspace",
                    "get_workspace",
                    "WorkspaceReadResponse",
                ),
                ("read.workspaces", "read.workspaces", "list_workspaces", "WorkspaceInventoryPage"),
            ],
        )
        self.assertEqual(
            {binding.service_role for binding in parity.projections},
            {ControlPlaneServiceRole.READS, ControlPlaneServiceRole.AUTHORIZATION},
        )

    def test_parity_descriptor_is_closed_and_round_trips(self) -> None:
        parity = operator_read_projection_parity(
            HttpApiContract(operator_read_http_routes()),
            McpStreamableHttpContract(),
        )
        descriptor = parity.descriptor()

        self.assertEqual(descriptor["kind"], "adapter-parity-contract")
        self.assertEqual(
            descriptor["http_api"]["kind"],
            "http-api-contract",
        )
        self.assertEqual(
            descriptor["mcp"]["kind"],
            "mcp-streamable-http",
        )
        self.assertEqual(AdapterParityContract.from_descriptor(descriptor), parity)

        with self.assertRaises(InvalidAdapterParityContract):
            AdapterParityContract.from_descriptor({**descriptor, "extra": True})

    def test_projection_bindings_must_match_http_route_service_and_schema(self) -> None:
        http_api = HttpApiContract(operator_read_http_routes())

        with self.assertRaises(InvalidAdapterParityContract):
            AdapterParityContract(
                http_api=http_api,
                mcp=McpStreamableHttpContract(),
                projections=(
                    AdapterProjectionBinding(
                        operation_id="read.workspace",
                        service_role=ControlPlaneServiceRole.READS,
                        projection_schema="WrongSchema",
                        http_route_id="read.workspace",
                        mcp_tool_name="get_workspace",
                    ),
                ),
            )

        with self.assertRaises(InvalidAdapterParityContract):
            AdapterParityContract(
                http_api=http_api,
                mcp=McpStreamableHttpContract(),
                projections=(
                    AdapterProjectionBinding(
                        operation_id="read.workspace",
                        service_role=ControlPlaneServiceRole.PLANNING,
                        projection_schema="WorkspaceReadResponse",
                        http_route_id="read.workspace",
                        mcp_tool_name="get_workspace",
                    ),
                ),
            )

    def test_duplicate_operations_routes_or_tools_fail_closed(self) -> None:
        http_api = HttpApiContract(operator_read_http_routes())
        binding = AdapterProjectionBinding(
            operation_id="read.workspace",
            service_role=ControlPlaneServiceRole.READS,
            projection_schema="WorkspaceReadResponse",
            http_route_id="read.workspace",
            mcp_tool_name="get_workspace",
        )
        with self.assertRaises(InvalidAdapterParityContract):
            AdapterParityContract(
                http_api=http_api,
                mcp=McpStreamableHttpContract(),
                projections=(binding, binding),
            )

    def test_parity_does_not_smuggle_transport_private_projection_state(self) -> None:
        parity = operator_read_projection_parity(
            HttpApiContract(operator_read_http_routes()),
            McpStreamableHttpContract(),
        )
        rendered = repr(parity.descriptor()).lower()

        self.assertNotIn("fastapi", rendered)
        self.assertNotIn("uvicorn", rendered)
        self.assertNotIn("dockerfile", rendered)
        self.assertNotIn("private_projection", rendered)
        assert_descriptor_excludes_secret_material(self, parity.descriptor())


if __name__ == "__main__":
    unittest.main()
