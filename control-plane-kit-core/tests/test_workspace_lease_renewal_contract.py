"""The operator can inspect and confirm renewal without acquiring worker execution."""
import unittest

from control_plane_kit_core.identity import WorkspaceGrant
from control_plane_kit_core.operations import (
    ControlPlaneServiceRole, HttpApiContract, HttpAuthScope, HttpMethod, HttpOperationSafety,
    McpStreamableHttpContract, canonical_operator_read_projection_set,
    operator_command_http_routes, operator_command_parity,
    operator_read_http_routes, operator_read_projection_parity,
)
from control_plane_kit_core.operations.lifecycle import RecoveryScope
from control_plane_kit_core.policies import PolicyScope
from tests.test_workspace_administration_contract import administration_uow


class WorkspaceLeaseRenewalContractTests(unittest.TestCase):
    def test_renewal_is_separately_grantable(self):
        names = {scope.value: scope for scope in PolicyScope}
        self.assertIn(RecoveryScope.RENEW_CLAIM.value, names)
        grant = WorkspaceGrant("workspace-a", (names[RecoveryScope.RENEW_CLAIM.value],))
        self.assertNotIn(PolicyScope.EXECUTION_OPERATE, grant.scopes)
        self.assertEqual(grant.descriptor()["scopes"], ("recovery:renew-claim",))

    def test_preview_and_confirmation_have_separate_mcp_bindings(self):
        routes = operator_read_http_routes() + operator_command_http_routes()
        http = HttpApiContract(routes)
        mcp = McpStreamableHttpContract()
        reads = operator_read_projection_parity(http, mcp)
        commands = operator_command_parity(http, mcp, administration_uow())
        for tool, entries, safety, role in (
            ("preview_execution_lease_renewal", reads.projections,
             HttpOperationSafety.READ_ONLY, ControlPlaneServiceRole.READS),
            ("confirm_execution_lease_renewal", commands.commands,
             HttpOperationSafety.COMMAND, ControlPlaneServiceRole.RECOVERY),
        ):
            with self.subTest(tool=tool):
                binding = next((b for b in entries if b.mcp_tool_name == tool), None)
                self.assertIsNotNone(binding, f"missing declared MCP tool {tool}")
                route = next(r for r in routes if r.route_id == binding.http_route_id)
                self.assertIn("{workspace_id}", route.path_template)
                self.assertIs(route.safety, safety)
                self.assertIs(route.service_role, role)
                if safety is HttpOperationSafety.COMMAND:
                    self.assertEqual(route.auth_scope.value, RecoveryScope.RENEW_CLAIM.value)
                    self.assertIs(route.method, HttpMethod.POST)

    def test_receipt_is_an_exact_workspace_run_action_read(self):
        operation = "read.execution-lease-renewal-receipt"
        http = HttpApiContract(operator_read_http_routes())
        reads = operator_read_projection_parity(http, McpStreamableHttpContract())
        bindings = [b for b in reads.projections if b.mcp_tool_name == "get_execution_lease_renewal_receipt"]
        self.assertEqual([b.http_route_id for b in bindings], [operation])
        route = http.route(operation)
        self.assertEqual(
            route.path_template,
            "/workspaces/{workspace_id}/runs/{run_id}/lease-renewals/{action_id}",
        )
        self.assertIs(route.method, HttpMethod.GET)
        self.assertIs(route.service_role, ControlPlaneServiceRole.READS)
        self.assertIs(route.auth_scope, HttpAuthScope.READ)
        self.assertIs(route.safety, HttpOperationSafety.READ_ONLY)
        self.assertEqual(route.response_schema.name, "ExecutionLeaseRenewalReceipt")
        projection = canonical_operator_read_projection_set().projection(operation)
        self.assertTrue(projection.requires_workspace_scope)
        self.assertFalse(projection.paged)
        self.assertEqual(projection.policy.value, "authorized-lease-renewal-receipt")
