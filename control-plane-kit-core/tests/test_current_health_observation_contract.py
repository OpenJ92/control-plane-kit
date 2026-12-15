"""Independent observations have a command and a workspace-scoped receipt read."""
import unittest

from control_plane_kit_core.operations import (
    ControlPlaneServiceRole, HttpApiContract, HttpMethod, HttpOperationSafety,
    McpStreamableHttpContract, operator_command_http_routes, operator_command_parity,
    operator_read_http_routes, operator_read_projection_parity,
)
from tests.test_workspace_administration_contract import administration_uow


class CurrentHealthObservationContractTests(unittest.TestCase):
    def test_mcp_and_http_separate_observation_from_receipt_readback(self):
        api = HttpApiContract(operator_read_http_routes() + operator_command_http_routes())
        mcp = McpStreamableHttpContract()
        commands = operator_command_parity(api, mcp, administration_uow()).commands
        reads = operator_read_projection_parity(api, mcp).projections
        base = "/workspaces/{workspace_id}/health-observations"
        for bindings, tool, route_id, path, method, scope, role, safety in (
            (commands, "request_current_health_observation", "command.current-health.observe",
             base, HttpMethod.POST, "node-control:execute", ControlPlaneServiceRole.OBSERVATION,
             HttpOperationSafety.COMMAND),
            (reads, "get_current_health_observation", "read.current-health-observation",
             base + "/{observation_id}", HttpMethod.GET, "read", ControlPlaneServiceRole.READS,
             HttpOperationSafety.READ_ONLY),
        ):
            with self.subTest(tool=tool):
                self.assertEqual([b.http_route_id for b in bindings if b.mcp_tool_name == tool], [route_id])
                route = api.route(route_id)
                self.assertEqual((route.path_template, route.method, route.auth_scope.value,
                                  route.service_role, route.safety), (path, method, scope, role, safety))
                self.assertEqual(route.response_schema.name, "CurrentHealthObservationReceipt")
