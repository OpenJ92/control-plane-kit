import unittest

from control_plane_kit_core.operations import (
    ControlPlaneServiceRole,
    HttpApiContract,
    HttpApiRouteContract,
    HttpAuthScope,
    HttpErrorContract,
    HttpMethod,
    HttpOperationSafety,
    HttpSchemaRef,
    InvalidHttpApiContract,
    operator_command_http_routes,
    operator_read_http_routes,
)


class HttpApiContractTests(unittest.TestCase):
    def test_connector_reobservation_declares_authenticated_bounded_command(self) -> None:
        route = next(route for route in operator_command_http_routes()
            if route.route_id == "command.deployment.reobserve-connector")
        self.assertEqual(route, HttpApiRouteContract(
            route_id="command.deployment.reobserve-connector",
            method=HttpMethod.POST,
            path_template="/workspaces/{workspace_id}/runs/{run_id}/reobserve-connector",
            service_role=ControlPlaneServiceRole.EXECUTION,
            auth_scope=HttpAuthScope.EXECUTION_RUN,
            safety=HttpOperationSafety.COMMAND,
            request_schema=HttpSchemaRef("ReobserveConnectorConnectionRequest"),
            response_schema=HttpSchemaRef("ExecutionRunResponse"),
        ))
        self.assertEqual(HttpApiRouteContract.from_descriptor(route.descriptor()), route)

    def test_prepared_replacement_handoff_has_separate_approval_and_worker_routes(self) -> None:
        routes = HttpApiContract(operator_command_http_routes())
        expectations = (
            ("approve", "/workspaces/{workspace_id}/prepared-replacement-handoffs/approve",
             ControlPlaneServiceRole.APPROVAL, HttpAuthScope.APPROVAL_DECIDE,
             "ApprovePreparedReplacementHandoff", "PreparedReplacementHandoffReceipt"),
            ("execute", "/workspaces/{workspace_id}/runs/{run_id}/prepared-replacement-handoffs/execute",
             ControlPlaneServiceRole.EXECUTION, HttpAuthScope.EXECUTION_RUN,
             "ExecutePreparedReplacementHandoff", "ExecutionRunResponse"),
        )
        for verb, path, role, scope, request, response in expectations:
            with self.subTest(verb=verb):
                route = routes.route("command.prepared-replacement-handoff." + verb)
                self.assertEqual(route, HttpApiRouteContract(
                    route_id="command.prepared-replacement-handoff." + verb,
                    method=HttpMethod.POST, path_template=path, service_role=role,
                    auth_scope=scope, safety=HttpOperationSafety.COMMAND,
                    request_schema=HttpSchemaRef(request), response_schema=HttpSchemaRef(response),
                ))
                self.assertEqual(HttpApiRouteContract.from_descriptor(route.descriptor()), route)

    def test_operator_read_routes_preserve_frozen_route_inventory(self) -> None:
        contract = HttpApiContract(tuple(route for route in operator_read_http_routes()
            if route.service_role is ControlPlaneServiceRole.READS))

        self.assertEqual(
            [(route.method.value, route.path_template) for route in contract.routes],
            [
                ("GET", "/workspaces"),
                ("GET", "/workspaces/{workspace_id}"),
                ("GET", "/workspaces/{workspace_id}/activity"),
                ("GET", "/workspaces/{workspace_id}/approvals/pending"),
                ("GET", "/workspaces/{workspace_id}/approvals/{approval_id}"),
                ("GET", "/workspaces/{workspace_id}/control-surface"),
                ("GET", "/workspaces/{workspace_id}/delegation-key-generations/{request_id}"),
                ("GET", "/workspaces/{workspace_id}/delegation-keys"),
                ("GET", "/workspaces/{workspace_id}/desired-topology-drafts"),
                ("GET", "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions"),
                ("GET", "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}"),
                ("GET", "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/attempts"),
                ("GET", "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/metadata"),
                ("GET", "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/preparations"),
                ("GET", "/workspaces/{workspace_id}/gateway-probes"),
                ("GET", "/workspaces/{workspace_id}/gateway-probes/{probe_id}"),
                (
                    "GET",
                    "/workspaces/{workspace_id}/gateways/{gateway_node_id}/verifier-configuration",
                ),
                ("GET", "/workspaces/{workspace_id}/graphs/current"),
                ("GET", "/workspaces/{workspace_id}/graphs/desired"),
                ("GET", "/workspaces/{workspace_id}/health-observations/{observation_id}"),
                ("POST", "/workspaces/{workspace_id}/health-reobservations/preview"),
                ("GET", "/workspaces/{workspace_id}/ingress-authorities"),
                ("GET", "/workspaces/{workspace_id}/ingress-authorities/{authority_ref}"),
                ("GET", "/workspaces/{workspace_id}/observed-state"),
                ("GET", "/workspaces/{workspace_id}/operator-graph"),
                ("GET", "/workspaces/{workspace_id}/overview"),
                ("GET", "/workspaces/{workspace_id}/plans/{plan_id}"),
                ("GET", "/workspaces/{workspace_id}/plans/{plan_id}/runs"),
                ("POST", "/workspaces/{workspace_id}/prepared-replacement-handoffs/preview"),
                ("GET", "/workspaces/{workspace_id}/products"),
                ("GET", "/workspaces/{workspace_id}/products/{descriptor_sha256}"),
                ("GET", "/workspaces/{workspace_id}/receiver-authoring-context"),
                ("GET", "/workspaces/{workspace_id}/runs/{run_id}/events"),
                ("GET", "/workspaces/{workspace_id}/runs/{run_id}/graph"),
                ("GET", "/workspaces/{workspace_id}/runs/{run_id}/lease-renewal"),
                ("GET", "/workspaces/{workspace_id}/runs/{run_id}/lease-renewals/{action_id}"),
                ("GET", "/workspaces/{workspace_id}/runtime-authorities"),
                ("GET", "/workspaces/{workspace_id}/runtime-authorities/{authority_ref}"),
                ("GET", "/workspaces/{workspace_id}/runtime-authority-deliveries"),
                (
                    "GET",
                    "/workspaces/{workspace_id}/runtime-authority-deliveries/{authority_ref}",
                ),
                ("GET", "/workspaces/{workspace_id}/secret-material-provisions/{request_id}"),
                ("GET", "/workspaces/{workspace_id}/secret-providers"),
                (
                    "GET",
                    "/workspaces/{workspace_id}/secret-providers/{provider_id}",
                ),
                ("GET", "/workspaces/{workspace_id}/secret-references"),
                (
                    "GET",
                    "/workspaces/{workspace_id}/secret-references/{registration_id}",
                ),
                ("GET", "/workspaces/{workspace_id}/sessions"),
                ("GET", "/workspaces/{workspace_id}/sessions/{session_id}"),
                (
                    "GET",
                    "/workspaces/{workspace_id}/sessions/{session_id}/actions",
                ),
                (
                    "GET",
                    "/workspaces/{workspace_id}/sessions/{session_id}/approvals",
                ),
                (
                    "GET",
                    "/workspaces/{workspace_id}/sessions/{session_id}/plans",
                ),
                ("POST", "/workspaces/{workspace_id}/topology-authoring/preview"),
                ("GET", "/workspaces/{workspace_id}/workload-verifier-configuration/{purposes}"),
            ],
        )
        self.assertEqual(
            {route.service_role for route in contract.routes},
            {ControlPlaneServiceRole.READS},
        )
        self.assertEqual(
            {route.safety for route in contract.routes},
            {HttpOperationSafety.READ_ONLY},
        )

    def test_route_contract_names_service_auth_safety_and_bounded_shapes(self) -> None:
        route = HttpApiRouteContract(
            route_id="planning.create-plan",
            method=HttpMethod.POST,
            path_template="/workspaces/{workspace_id}/plans",
            service_role=ControlPlaneServiceRole.PLANNING,
            auth_scope=HttpAuthScope.PLAN_WRITE,
            safety=HttpOperationSafety.COMMAND,
            request_schema=HttpSchemaRef("PlanTransitionRequest", max_bytes=65536),
            response_schema=HttpSchemaRef("PlanPreparedResponse", max_bytes=65536),
        )

        self.assertEqual(
            route.descriptor(),
            {
                "route_id": "planning.create-plan",
                "method": "POST",
                "path_template": "/workspaces/{workspace_id}/plans",
                "service_role": "planning",
                "auth_scope": "plan:write",
                "safety": "command",
                "request_schema": {
                    "name": "PlanTransitionRequest",
                    "max_bytes": 65536,
                },
                "response_schema": {
                    "name": "PlanPreparedResponse",
                    "max_bytes": 65536,
                },
                "errors": {
                    "statuses": [400, 401, 403, 404, 409, 422, 503],
                    "schema": {"name": "BoundedError", "max_bytes": 8192},
                },
            },
        )
        self.assertEqual(
            HttpApiRouteContract.from_descriptor(route.descriptor()),
            route,
        )

    def test_contract_descriptor_is_closed_deterministic_and_round_trips(self) -> None:
        contract = HttpApiContract(tuple(reversed(operator_read_http_routes())))
        descriptor = contract.descriptor()

        self.assertEqual(descriptor["kind"], "http-api-contract")
        self.assertEqual(
            [route["path_template"] for route in descriptor["routes"]],
            [
                "/administration/provider-policies/{logical_provider_id}/commands/{command_id}",
                "/administration/provider-policies/{logical_provider_id}/grants",
                "/administration/provider-policies/{logical_provider_id}/grants/{grant_id}",
                "/workspaces",
                "/workspaces/{workspace_id}",
                "/workspaces/{workspace_id}/activity",
                "/workspaces/{workspace_id}/approvals/pending",
                "/workspaces/{workspace_id}/approvals/{approval_id}",
                "/workspaces/{workspace_id}/control-surface",
                "/workspaces/{workspace_id}/delegation-key-generations/{request_id}",
                "/workspaces/{workspace_id}/delegation-keys",
                "/workspaces/{workspace_id}/desired-topology-drafts",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/attempts",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/metadata",
                "/workspaces/{workspace_id}/desired-topology-drafts/{draft_id}/revisions/{revision}/preparations",
                "/workspaces/{workspace_id}/gateway-probes",
                "/workspaces/{workspace_id}/gateway-probes/{probe_id}",
                "/workspaces/{workspace_id}/gateways/{gateway_node_id}/verifier-configuration",
                "/workspaces/{workspace_id}/graphs/current",
                "/workspaces/{workspace_id}/graphs/desired",
                "/workspaces/{workspace_id}/health-observations/{observation_id}",
                "/workspaces/{workspace_id}/health-reobservations/preview",
                "/workspaces/{workspace_id}/ingress-authorities",
                "/workspaces/{workspace_id}/ingress-authorities/{authority_ref}",
                "/workspaces/{workspace_id}/observed-state",
                "/workspaces/{workspace_id}/operator-graph",
                "/workspaces/{workspace_id}/overview",
                "/workspaces/{workspace_id}/permissions",
                "/workspaces/{workspace_id}/permissions/history",
                "/workspaces/{workspace_id}/permissions/inspect",
                "/workspaces/{workspace_id}/plans/{plan_id}",
                "/workspaces/{workspace_id}/plans/{plan_id}/runs",
                "/workspaces/{workspace_id}/prepared-replacement-handoffs/preview",
                "/workspaces/{workspace_id}/products",
                "/workspaces/{workspace_id}/products/{descriptor_sha256}",
                "/workspaces/{workspace_id}/receiver-authoring-context",
                "/workspaces/{workspace_id}/runs/{run_id}/events",
                "/workspaces/{workspace_id}/runs/{run_id}/graph",
                "/workspaces/{workspace_id}/runs/{run_id}/lease-renewal",
                "/workspaces/{workspace_id}/runs/{run_id}/lease-renewals/{action_id}",
                "/workspaces/{workspace_id}/runtime-authorities",
                "/workspaces/{workspace_id}/runtime-authorities/{authority_ref}",
                "/workspaces/{workspace_id}/runtime-authority-deliveries",
                "/workspaces/{workspace_id}/runtime-authority-deliveries/{authority_ref}",
                "/workspaces/{workspace_id}/runtime-management",
                "/workspaces/{workspace_id}/runtime-management/history",
                "/workspaces/{workspace_id}/runtime-management/inspect",
                "/workspaces/{workspace_id}/secret-material-provisions/{request_id}",
                "/workspaces/{workspace_id}/secret-providers",
                "/workspaces/{workspace_id}/secret-providers/{provider_id}",
                "/workspaces/{workspace_id}/secret-references",
                "/workspaces/{workspace_id}/secret-references/{registration_id}",
                "/workspaces/{workspace_id}/sessions",
                "/workspaces/{workspace_id}/sessions/{session_id}",
                "/workspaces/{workspace_id}/sessions/{session_id}/actions",
                "/workspaces/{workspace_id}/sessions/{session_id}/approvals",
                "/workspaces/{workspace_id}/sessions/{session_id}/plans",
                "/workspaces/{workspace_id}/topology-authoring/preview",
                "/workspaces/{workspace_id}/workload-verifier-configuration/{purposes}",
            ],
        )
        self.assertEqual(HttpApiContract.from_descriptor(descriptor), contract)

        with self.assertRaises(InvalidHttpApiContract):
            HttpApiContract.from_descriptor({**descriptor, "extra": True})

    def test_routes_fail_closed_for_invalid_identity_paths_and_duplicates(self) -> None:
        with self.assertRaises(InvalidHttpApiContract):
            HttpApiRouteContract(
                route_id="bad path",
                method=HttpMethod.GET,
                path_template="/workspaces/{workspace_id}",
                service_role=ControlPlaneServiceRole.READS,
                auth_scope=HttpAuthScope.READ,
                safety=HttpOperationSafety.READ_ONLY,
            )

        with self.assertRaises(InvalidHttpApiContract):
            HttpApiRouteContract(
                route_id="read.workspace",
                method=HttpMethod.GET,
                path_template="/workspaces/{workspace_id}?debug=true",
                service_role=ControlPlaneServiceRole.READS,
                auth_scope=HttpAuthScope.READ,
                safety=HttpOperationSafety.READ_ONLY,
            )

        route = operator_read_http_routes()[0]
        with self.assertRaises(InvalidHttpApiContract):
            HttpApiContract((route, route))

    def test_safety_and_scope_are_consistent_with_service_role(self) -> None:
        with self.assertRaises(InvalidHttpApiContract):
            HttpApiRouteContract(
                route_id="read.bad",
                method=HttpMethod.DELETE,
                path_template="/workspaces/{workspace_id}",
                service_role=ControlPlaneServiceRole.READS,
                auth_scope=HttpAuthScope.READ,
                safety=HttpOperationSafety.READ_ONLY,
            )

        preview = next(route for route in operator_read_http_routes()
            if route.route_id == "read.product-topology-preview")
        self.assertEqual(HttpApiRouteContract.from_descriptor(preview.descriptor()), preview)
        with self.assertRaises(InvalidHttpApiContract):
            HttpApiRouteContract.from_descriptor({**preview.descriptor(),
                "service_role": "authorization", "auth_scope": "admin"})

        with self.assertRaises(InvalidHttpApiContract):
            HttpApiRouteContract(
                route_id="execution.bad",
                method=HttpMethod.POST,
                path_template="/runs/{run_id}/execution",
                service_role=ControlPlaneServiceRole.EXECUTION,
                auth_scope=HttpAuthScope.PLAN_WRITE,
                safety=HttpOperationSafety.DESTRUCTIVE,
            )

    def test_error_contract_rejects_success_statuses_and_unknown_shape(self) -> None:
        with self.assertRaises(InvalidHttpApiContract):
            HttpErrorContract(statuses=(200,))

        descriptor = HttpErrorContract().descriptor()
        with self.assertRaises(InvalidHttpApiContract):
            HttpErrorContract.from_descriptor({**descriptor, "headers": []})

    def test_http_contract_does_not_smuggle_process_or_mcp_descriptor_state(self) -> None:
        descriptor = HttpApiContract(operator_read_http_routes()).descriptor()
        rendered = repr(descriptor).lower()

        self.assertNotIn("fastapi", rendered)
        self.assertNotIn("uvicorn", rendered)
        self.assertNotIn("dockerfile", rendered)
        self.assertNotIn("mcp-streamable-http", rendered)


if __name__ == "__main__":
    unittest.main()
