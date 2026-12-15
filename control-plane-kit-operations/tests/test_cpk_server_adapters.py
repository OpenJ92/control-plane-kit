from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import os
import unittest

import psycopg

from control_plane_kit_core.operations import (
    ControlPlaneServiceRole,
    operator_command_http_routes,
    operator_read_http_routes,
)
from control_plane_kit_core.operations.commands import OperatorCommandKind
from control_plane_kit_core.identity import (
    AuthenticatedPrincipal,
    PrincipalIdentity,
    PrincipalKind,
    WorkspaceGrant,
)
from control_plane_kit_core.planning import ActivityPlan
from control_plane_kit_core.probe_intents import (
    EndpointContext,
    ProbeKind,
    ProbeOutcome,
)
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.secret_selections import SecretVersionSelection
from control_plane_kit_core.secrets import SecretReference, SecretUseIntent
from control_plane_kit_core.public_ingress import IngressAuthorityReference
from control_plane_kit_core.algebra import (
    BlockSockets,
    DeploymentTopology,
    DockerRuntime,
    ProviderSocket,
)
from control_plane_kit_core.runtime_effects import (
    ImagePullAuthority,
    RuntimeEffectResult,
)
from control_plane_kit_core.products import (
    ContainerServerProduct,
    OciImageReference,
    ProductDescriptorCodec,
    ProductIdentity,
    ProductInstanceConfiguration,
    ProductRuntimeContract,
    instantiate_product,
)
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC, DeploymentGraph, compile_topology
from control_plane_kit_core.types import Protocol
from control_plane_kit_operations.cpk_server import (
    _ROUTE_AUTHORIZATION_POLICIES,
    CpkServerAdmissionService,
    CpkServerApplicationError,
    CpkServerApprovalService,
    CpkServerExecutionService,
    CpkServerLifecycleService,
    CpkServerOperationsApplication,
    CpkServerPlanningService,
    CpkServerReadService,
    CpkServerUnsupportedService,
    cpk_server_services,
)
from control_plane_kit_operations.admission import ExecutionAdmissionCommandService
from control_plane_kit_operations.advancement import CurrentGraphAdvancementCommandService
from control_plane_kit_operations.approvals import ApprovalCommandService, RequestApproval
from control_plane_kit_operations.coordinator import (
    ActivityExecutionOutcome,
    ExecutionCoordinator,
)
from control_plane_kit_operations.effect_attempt_fold_interpreter import (
    EffectAttemptFoldService,
)
from control_plane_kit_operations.effect_attempt_reconciliation_interpreter import (
    EffectAttemptReconciliationService,
)
from control_plane_kit_operations.effect_attempt_start_interpreter import (
    EffectAttemptStartService,
)
from control_plane_kit_operations.lifecycle import RunLifecycleCommandService
from control_plane_kit_operations.delegation_signing_keys import (
    DelegationSigningKeyRegistrationService,
)
from control_plane_kit_operations.deployment_program import (
    DeploymentProgramReference,
    PrepareDeploymentProgram,
)
from control_plane_kit_operations.deployment_program_interpreter import (
    DeploymentProgram,
)
from control_plane_kit_operations.deployment_program_projections import (
    DeploymentApprovalRequired,
    DeploymentNoChanges,
    DeploymentReviewBlocked,
)
from control_plane_kit_operations.ingress_authorities import (
    IngressAuthorityRegistrationService,
)
from control_plane_kit_operations.planning import (
    ActivityPlanningCommandService,
    DesiredGraphCommandService,
    RequestActivityPlan,
)
from control_plane_kit_operations.postgres import PostgresUnitOfWork, install_schema
from control_plane_kit_operations.products import (
    ImagePullAuthorityRegistrationService,
    ProductRegistrationService,
)
from control_plane_kit_operations.records import (
    ActivityPlanRecord,
    ActivityPlanStatus,
    BoundedEvidence,
    GraphVersionRecord,
    GraphProjectionLineage,
    OperationActionRecord,
    OperationSessionRecord,
    OperationSessionStatus,
    ObservationFreshness,
    ObservationRecord,
    ObservationStatus,
    WorkspaceRecord,
)
from control_plane_kit_operations.runtime_authorities import (
    RuntimeAuthorityRegistrationService,
)
from control_plane_kit_operations.secret_providers import (
    SecretProviderRegistrationService,
)
from control_plane_kit_operations.workflows import (
    IdempotencyKey,
    InvalidOperationCommand,
    OperationCommandService,
)
from control_plane_kit_operations.workspaces import WorkspaceCommandService


def operator_principal(
    *,
    subject_id: str = "operator-a",
    workspace_ids: tuple[str, ...] = ("workspace-a", "missing"),
    scopes: tuple[PolicyScope, ...] = tuple(PolicyScope),
) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        PrincipalIdentity(
            issuer="urn:test:cpk-server-adapters",
            subject_id=subject_id,
            kind=PrincipalKind.OPERATOR,
        ),
        tuple(WorkspaceGrant(workspace_id, scopes) for workspace_id in workspace_ids),
    )


def worker_principal(
    *,
    subject_id: str = "worker-a",
    scopes: tuple[PolicyScope, ...] = (PolicyScope.EXECUTION_OPERATE,),
) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        PrincipalIdentity(
            issuer="urn:test:cpk-server-adapters",
            subject_id=subject_id,
            kind=PrincipalKind.WORKER,
        ),
        (WorkspaceGrant("workspace-a", scopes),),
    )


@dataclass(frozen=True)
class RouteRequest:
    surface: str
    route_id: str
    service_role: ControlPlaneServiceRole
    path_parameters: dict[str, str]
    payload: dict[str, object]
    principal: AuthenticatedPrincipal = field(default_factory=operator_principal)


class RecordingService:
    def __init__(self) -> None:
        self.commands: list[object] = []

    def execute(self, command: object):
        self.commands.append(command)
        return DescriptorResult({"command_type": type(command).__name__})

    def execute_with_diagnostic(self, command):
        from tests.test_current_graph_advancement import _contract_result
        self.commands.append(command)
        return _contract_result(command.run_id, replayed=False)


class RecordingDeploymentProgram:
    def __init__(self, result: object) -> None:
        self.result = result
        self.commands: list[PrepareDeploymentProgram] = []

    def prepare(self, command: PrepareDeploymentProgram) -> object:
        self.commands.append(command)
        return self.result


class DescriptorResult:
    def __init__(self, descriptor: dict[str, object]) -> None:
        self._descriptor = descriptor

    def descriptor(self) -> dict[str, object]:
        return dict(self._descriptor)


class GeneratedIds:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.next = 0

    def __call__(self) -> str:
        self.next += 1
        return f"{self.prefix}-{self.next}"


class SucceedingActivityAdapter:
    def __init__(self) -> None:
        self.activities: list[str] = []

    def execute(self, context) -> ActivityExecutionOutcome:
        activity_id = context.activity.activity_id.value
        self.activities.append(activity_id)
        return ActivityExecutionOutcome.succeeded(
            BoundedEvidence.from_mapping({"activity_id": activity_id})
        )

    def execute_runtime(self, context, request) -> RuntimeEffectResult:
        activity_id = context.activity.activity_id.value
        self.activities.append(activity_id)
        return RuntimeEffectResult.succeeded(
            request.effect_id,
            evidence={"activity_id": activity_id},
        )


class _ForbiddenObserver:
    def observe(self, _request, _authority):
        raise AssertionError("server predecessor unexpectedly reconciled an effect")


class _UnreadableArguments(dict):
    def __getitem__(self, key):
        raise AssertionError("unsupported recovery arguments were decoded")

    def __iter__(self):
        raise AssertionError("unsupported recovery arguments were decoded")

    def get(self, key, default=None):
        raise AssertionError("unsupported recovery arguments were decoded")

    def items(self):
        raise AssertionError("unsupported recovery arguments were decoded")


def foreign_worker_principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        PrincipalIdentity(
            issuer="urn:test:cpk-server-adapters",
            subject_id="worker-a",
            kind=PrincipalKind.WORKER,
        ),
        (
            WorkspaceGrant(
                "workspace-other",
                (PolicyScope.EXECUTION_OPERATE,),
            ),
        ),
    )


class RunIdentityAdapterContractTests(unittest.TestCase):
    def test_advancement_adapter_refuses_unbound_owner_diagnostic_without_redispatch(self):
        from control_plane_kit_operations.advancement import CurrentGraphAdvancementFailure
        calls = []
        class UnboundOwner:
            def execute_with_diagnostic(self, command):
                calls.append(command)
                return CurrentGraphAdvancementFailure("preconditions", "conflict",
                    "workspace-other", command.run_id, command.plan_id, command.idempotency_key.value)
        service = CpkServerLifecycleService(RecordingService(), advancement=UnboundOwner())
        request = self.command_request("command.graph.advance-current", ControlPlaneServiceRole.LIFECYCLE,
            surface="http", run_id="run-a")
        with self.assertRaises(CpkServerApplicationError) as captured:
            service.handle(request)
        self.assertEqual(captured.exception.descriptor(), {
            "error": {"status": 500, "message": "application service failed"}})
        self.assertEqual(len(calls), 1)

    def services(self):
        lifecycle = RecordingService()
        execution = RecordingService()
        advancement = RecordingService()
        return (
            CpkServerExecutionService(execution, lifecycle=lifecycle),
            CpkServerLifecycleService(RecordingService(), advancement=advancement),
            lifecycle,
            execution,
            advancement,
        )

    def command_request(
        self,
        route_id: str,
        role: ControlPlaneServiceRole,
        *,
        surface: str,
        run_id: str,
        principal: AuthenticatedPrincipal | None = None,
    ) -> RouteRequest:
        path = {"workspace_id": "workspace-a", "run_id": run_id}
        payload: dict[str, object]
        if route_id == "command.run.start":
            payload = {
                "idempotency_key": "start-a",
                "claim_generation": 1,
            }
        elif route_id == "command.deployment.execute":
            payload = {
                "idempotency_key": "execute-a",
                "claim_generation": 1,
                "max_effects": 1,
            }
        else:
            payload = {
                "plan_id": "plan-a",
                "expected_current_graph_id": "graph-current",
                "expected_current_realized_projection_id": "projection-current",
                "desired_graph_id": "graph-desired",
                "desired_realized_projection_id": "projection-desired",
                "expected_desired_graph_revision": 1,
                "claim_generation": 1,
                "idempotency_key": "advance-a",
            }
        if surface == "mcp":
            payload = {**path, **payload}
            path = {}
        return RouteRequest(
            surface=surface,
            route_id=route_id,
            service_role=role,
            path_parameters=path,
            payload=payload,
            principal=principal or worker_principal(),
        )

    def test_implemented_http_and_mcp_routes_reject_noncanonical_run_before_callback(self) -> None:
        execution_service, lifecycle_service, lifecycle, execution, advancement = (
            self.services()
        )
        cases = (
            (
                "command.run.start",
                ControlPlaneServiceRole.EXECUTION,
                execution_service,
            ),
            (
                "command.deployment.execute",
                ControlPlaneServiceRole.EXECUTION,
                execution_service,
            ),
            (
                "command.graph.advance-current",
                ControlPlaneServiceRole.LIFECYCLE,
                lifecycle_service,
            ),
        )
        for route_id, role, service in cases:
            for surface in ("http", "mcp"):
                with self.subTest(route_id=route_id, surface=surface):
                    with self.assertRaises(InvalidOperationCommand) as captured:
                        service.handle(
                            self.command_request(
                                route_id,
                                role,
                                surface=surface,
                                run_id="slash/run-canary",
                            )
                        )
                    self.assertIsNone(captured.exception.__cause__)
                    self.assertIsNone(captured.exception.__context__)
                    self.assertNotIn("slash/run-canary", repr(captured.exception))
        self.assertEqual(lifecycle.commands, [])
        self.assertEqual(execution.commands, [])
        self.assertEqual(advancement.commands, [])

        entered = False

        def forbidden_unit_of_work():
            nonlocal entered
            entered = True
            raise AssertionError("malformed run reached read unit of work")

        read_service = CpkServerReadService(forbidden_unit_of_work)
        for surface in ("http", "mcp"):
            path = {
                "workspace_id": "workspace-a",
                "run_id": "slash/run-canary",
            }
            payload: dict[str, object] = {"limit": 1}
            if surface == "mcp":
                payload = {**path, **payload}
                path = {}
            with self.subTest(route_id="read.run-events", surface=surface):
                with self.assertRaises(CpkServerApplicationError) as captured:
                    read_service.handle(
                        RouteRequest(
                            surface=surface,
                            route_id="read.run-events",
                            service_role=ControlPlaneServiceRole.READS,
                            path_parameters=path,
                            payload=payload,
                        )
                    )
                self.assertEqual(captured.exception.status, 400)
                self.assertEqual(captured.exception.message, "read page request is malformed")
                self.assertNotIn("slash/run-canary", repr(captured.exception))
        self.assertFalse(entered)

    def test_workspace_denial_precedes_run_and_cursor_decoding_for_all_routes(self) -> None:
        execution_service, lifecycle_service, lifecycle, execution, advancement = (
            self.services()
        )
        cases = (
            (
                "command.run.start",
                ControlPlaneServiceRole.EXECUTION,
                execution_service,
            ),
            (
                "command.deployment.execute",
                ControlPlaneServiceRole.EXECUTION,
                execution_service,
            ),
            (
                "command.graph.advance-current",
                ControlPlaneServiceRole.LIFECYCLE,
                lifecycle_service,
            ),
        )
        for route_id, role, service in cases:
            for surface in ("http", "mcp"):
                with self.subTest(route_id=route_id, surface=surface):
                    with self.assertRaises(CpkServerApplicationError) as captured:
                        service.handle(
                            self.command_request(
                                route_id,
                                role,
                                surface=surface,
                                run_id="slash/run-canary",
                                principal=foreign_worker_principal(),
                            )
                        )
                    self.assertEqual(captured.exception.status, 403)
        self.assertEqual(lifecycle.commands, [])
        self.assertEqual(execution.commands, [])
        self.assertEqual(advancement.commands, [])

    def test_post_claim_routes_require_bounded_generation_before_service_entry(self) -> None:
        cases = (
            ("command.run.start", ControlPlaneServiceRole.EXECUTION, 0),
            ("command.deployment.execute", ControlPlaneServiceRole.EXECUTION, 1),
            ("command.graph.advance-current", ControlPlaneServiceRole.LIFECYCLE, 2),
        )
        for route_id, role, recorder_index in cases:
            for surface in ("http", "mcp"):
                for candidate in (None, True, 0, -1, 2**63, "generation-canary"):
                    execution_service, lifecycle_service, lifecycle, execution, advancement = (
                        self.services()
                    )
                    services = {
                        ControlPlaneServiceRole.EXECUTION: execution_service,
                        ControlPlaneServiceRole.LIFECYCLE: lifecycle_service,
                    }
                    recorders = (lifecycle, execution, advancement)
                    request = self.command_request(
                        route_id,
                        role,
                        surface=surface,
                        run_id="run-a",
                    )
                    payload = dict(request.payload)
                    if candidate is None:
                        payload.pop("claim_generation", None)
                    else:
                        payload["claim_generation"] = candidate
                    with self.subTest(
                        route_id=route_id,
                        surface=surface,
                        candidate=candidate,
                    ):
                        with self.assertRaises(CpkServerApplicationError) as captured:
                            services[role].handle(
                                replace(request, payload=payload)
                            )
                        self.assertEqual(captured.exception.status, 400)
                        self.assertEqual(
                            captured.exception.message,
                            "claim_generation is invalid",
                        )
                        self.assertNotIn("generation-canary", repr(captured.exception))
                        self.assertEqual(recorders[recorder_index].commands, [])

    def test_execution_fence_worker_comes_only_from_authenticated_actor(self) -> None:
        execution_service, lifecycle_service, lifecycle, execution, advancement = (
            self.services()
        )

        for route_id, role, service, recorder in (
            (
                "command.run.start",
                ControlPlaneServiceRole.EXECUTION,
                execution_service,
                lifecycle,
            ),
            (
                "command.deployment.execute",
                ControlPlaneServiceRole.EXECUTION,
                execution_service,
                execution,
            ),
            (
                "command.graph.advance-current",
                ControlPlaneServiceRole.LIFECYCLE,
                lifecycle_service,
                advancement,
            ),
        ):
            request = self.command_request(
                route_id,
                role,
                surface="http",
                run_id="run-a",
                principal=worker_principal(subject_id="trusted-worker"),
            )
            service.handle(
                replace(
                    request,
                    payload={
                        **request.payload,
                        "worker_id": "hostile-worker-canary",
                        "claim_generation": 7,
                    },
                )
            )

            command = recorder.commands[-1]
            self.assertEqual(command.authority.worker_id, "trusted-worker")
            self.assertEqual(command.fence.worker_id, "trusted-worker")
            self.assertEqual(command.fence.generation, 7)

        entered = False

        def forbidden_unit_of_work():
            nonlocal entered
            entered = True
            raise AssertionError("denied read reached unit of work")

        read_service = CpkServerReadService(forbidden_unit_of_work)
        with self.assertRaises(CpkServerApplicationError) as captured:
            read_service.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.run-events",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "run_id": "slash/run-canary",
                    },
                    payload={"after": {"hostile": True}, "limit": 1},
                    principal=operator_principal(workspace_ids=("workspace-other",)),
                )
            )
        self.assertEqual(captured.exception.status, 403)
        self.assertFalse(entered)

    def test_claim_and_unsupported_recovery_routes_do_not_parse_run_identity(self) -> None:
        commands = RecordingService()
        lifecycle_service = CpkServerLifecycleService(commands)
        try:
            result = lifecycle_service.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.run.claim",
                    service_role=ControlPlaneServiceRole.LIFECYCLE,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "run_id": "request/legacy",
                    },
                    payload={
                        "lease_duration_seconds": 600,
                        "idempotency_key": "claim-a",
                    },
                    principal=worker_principal(),
                )
            )
        except CpkServerApplicationError as error:
            self.fail(
                f"bounded lease-duration claim was rejected with {error.status}"
            )
        self.assertEqual(result["command_type"], "ClaimAndOpenActivityRun")
        self.assertEqual(
            len(commands.commands),
            1,
            "bounded lease-duration claim did not reach the lifecycle service",
        )
        self.assertEqual(commands.commands[0].request_id, "request/legacy")
        self.assertEqual(commands.commands[0].lease_duration.seconds, 600)

        with self.assertRaises(CpkServerApplicationError) as captured:
            lifecycle_service.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.run.claim",
                    service_role=ControlPlaneServiceRole.LIFECYCLE,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "run_id": "request/legacy",
                    },
                    payload={
                        "lease_expires_at": "2026-08-14T13:00:00Z",
                        "idempotency_key": "claim-old",
                    },
                    principal=worker_principal(),
                )
            )
        self.assertEqual(captured.exception.status, 400)

        unsupported = CpkServerUnsupportedService(ControlPlaneServiceRole.RECOVERY)
        for surface in ("http", "mcp"):
            with self.subTest(surface=surface):
                with self.assertRaises(CpkServerApplicationError) as captured:
                    unsupported.handle(
                        RouteRequest(
                            surface=surface,
                            route_id="command.recovery.decide",
                            service_role=ControlPlaneServiceRole.RECOVERY,
                            path_parameters={
                                "workspace_id": "workspace-a",
                                "run_id": "not/a/run",
                            },
                            payload=_UnreadableArguments(),
                            principal=worker_principal(),
                        )
                    )
                self.assertEqual(captured.exception.status, 501)


class CpkServerOperationsAdapterTests(unittest.TestCase):
    def test_retirement_accepts_only_exact_bindings_and_redacts_uncertain_reply(self):
        from unittest.mock import Mock

        retirement = Mock()
        retirement.retire.return_value = {"status": "retired"}
        service = CpkServerApprovalService(RecordingService(), retirement=retirement)
        original = {name: f"original-{name}" for name in ("request_id", "run_id", "plan_id", "approval_request_id")}
        later = {name: f"later-{name}" for name in original}
        request = RouteRequest(
            surface="mcp", route_id="command.prepared-replacement-handoff.retire-competitor",
            service_role=ControlPlaneServiceRole.APPROVAL,
            path_parameters={"workspace_id": "workspace-a"},
            payload={"original": original, "later": later, "idempotency_key": "retirement-a"},
        )
        self.assertEqual(service.handle(request), {"status": "retired"})
        self.assertEqual(retirement.retire.call_args.kwargs, dict(request.payload))
        self.assertEqual(retirement.retire.call_args.args[0].workspace_id, "workspace-a")
        for patch in ({"later": {}}, {"original": {**original, "actor_id": "spoof"}},
                      {"workspace_id": "other"}, {"later": {**later, "plan_id": None}}):
            with self.subTest(patch=patch), self.assertRaises(CpkServerApplicationError) as raised:
                service.handle(replace(request, payload={**request.payload, **patch}))
            self.assertEqual(raised.exception.status, 400)
        self.assertEqual(retirement.retire.call_count, 1)
        retirement.retire.side_effect = OSError("private storage failure")
        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(request)
        self.assertEqual(raised.exception.status, 503)
        self.assertIn("same retirement key", raised.exception.message)
        self.assertIsNone(raised.exception.__context__)

    def test_health_reobservation_routes_separate_read_approval_and_execution(self):
        for route, policy in (
            ("read.health-reobservation", "read.prepared-replacement-handoff"),
            ("command.health-reobservation.approve", "command.prepared-replacement-handoff.approve"),
            ("command.deployment.reobserve-health", "command.deployment.execute"),
        ):
            self.assertEqual(_ROUTE_AUTHORIZATION_POLICIES[route], _ROUTE_AUTHORIZATION_POLICIES[policy])

    def test_health_reobservation_preview_rejects_ambiguous_arguments_before_reading(self):
        def forbidden():
            self.fail("invalid route arguments opened a unit of work")

        service = CpkServerReadService(forbidden)
        request = RouteRequest("http", "read.health-reobservation", ControlPlaneServiceRole.READS,
            {"workspace_id": "workspace-a"}, {"run_id": "run-a", "activity_id": "activity-a", "attempt": 1,
             "dispatch_id": "a" * 64, "next_worker_id": "worker-b"})
        for invalid in ({"attempt": True}, {"workspace_id": "workspace-a"}, {"next_worker_id": "x" * 201},
                        {"key_material": "unexpected"}):
            with self.subTest(invalid=invalid), self.assertRaises(CpkServerApplicationError) as raised:
                service.handle(replace(request, payload={**request.payload, **invalid}))
            self.assertEqual(raised.exception.status, 400)

    def test_health_reobservation_worker_uses_only_the_approved_identity_and_one_effect(self):
        from control_plane_kit_operations.coordinator import health_reobservation_command_key
        import asyncio

        calls = []
        class Coordinator:
            async def reobserve_health(self, command, *, authorization_id):
                calls.append((command, authorization_id))
                if len(calls) > 1:
                    raise OSError("private provider exception")
                return DescriptorResult({"status": "completed"})

        service = CpkServerExecutionService(Coordinator())
        authorization = "health-reobservation:" + "a" * 64
        request = RouteRequest("http", "command.deployment.reobserve-health", ControlPlaneServiceRole.EXECUTION,
            {"workspace_id": "workspace-a", "run_id": "run-a"}, {"authorization_id": authorization,
            "claim_generation": 3}, principal=worker_principal())
        self.assertEqual(asyncio.run(service.handle_async(request)), {"status": "completed"})
        (submission, identity), = calls
        execution = submission.execution
        self.assertEqual((identity, execution.run_id, execution.max_effects, execution.fence.generation),
                         (authorization, "run-a", 1, 3))
        self.assertEqual(execution.authority.worker_id, request.principal.identity.subject_id)
        self.assertEqual(execution.idempotency_key.value, health_reobservation_command_key(authorization))
        for invalid in ({"idempotency_key": "mine"}, {"max_effects": 2}, {"run_id": "different"},
                        {"authorization_id": "anything"}, {"claim_generation": True}):
            with self.subTest(invalid=invalid), self.assertRaises(CpkServerApplicationError) as raised:
                asyncio.run(service.handle_async(replace(request, payload={**request.payload, **invalid})))
            self.assertEqual(raised.exception.status, 400)
        self.assertEqual(len(calls), 1)
        with self.assertRaises(CpkServerApplicationError) as raised:
            asyncio.run(service.handle_async(request))
        self.assertEqual(raised.exception.status, 503)
        self.assertIn("inspect the run", raised.exception.message)
        self.assertIsNone(raised.exception.__context__)

    def test_health_reobservation_approval_preserves_replay_guidance(self):
        class Approval:
            def approve(self, context, **fields):
                self.context, self.fields = context, fields
                if fields["idempotency_key"] == "lost-reply":
                    raise OSError("private database details")
                return {"authorization_id": "public", "idempotency_key": "private", "original_command_key": "private"}

        approval = Approval()
        service = CpkServerApprovalService(RecordingService(), health_reobservation=approval)
        request = RouteRequest("http", "command.health-reobservation.approve", ControlPlaneServiceRole.APPROVAL,
            {"workspace_id": "workspace-a"}, {"run_id": "run-a", "activity_id": "activity-a", "attempt": 1,
            "dispatch_id": "f" * 64, "proposal_fingerprint": "e" * 64, "idempotency_key": "approval-id",
            "next_worker_identity": worker_principal().identity.descriptor()})
        self.assertEqual(service.handle(request), {"authorization_id": "public"})
        self.assertEqual(approval.context.workspace_id, "workspace-a")
        self.assertEqual(approval.fields["next_worker"], worker_principal().identity)
        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(replace(request, payload={**request.payload, "idempotency_key": "lost-reply"}))
        self.assertEqual(raised.exception.status, 503)
        self.assertIn("same approval key", raised.exception.message)
        self.assertNotIn("private", raised.exception.message)

    def test_handoff_unavailable_outcome_preserves_replay_guidance(self):
        from unittest.mock import Mock

        handoff = Mock()
        service = CpkServerApprovalService(RecordingService(), handoff=handoff)
        request = RouteRequest(
            surface="mcp", route_id="command.prepared-replacement-handoff.approve",
            service_role=ControlPlaneServiceRole.APPROVAL,
            path_parameters={"workspace_id": "workspace-a"},
            payload={"run_id": "run-a", "activity_id": "activity-a", "attempt": 1,
                     "dispatch_id": "dispatch-a", "proposal_fingerprint": "a" * 64,
                     "idempotency_key": "approval-a",
                     "next_worker_identity": worker_principal().identity.descriptor()},
        )
        for fault in (psycopg.OperationalError, OSError, RuntimeError):
            handoff.approve.side_effect = fault("private connection diagnostics")
            with self.subTest(fault=fault), self.assertRaises(CpkServerApplicationError) as raised:
                service.handle(request)
            self.assertEqual(raised.exception.status, 503)
            self.assertIn("same approval key", raised.exception.message)
            self.assertNotIn("private", raised.exception.message)
            self.assertIsNone(raised.exception.__context__)
        handoff.approve.reset_mock()
        invalid = replace(request, payload={**request.payload, "attempt": "invalid"})
        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(invalid)
        self.assertEqual(raised.exception.status, 400)
        handoff.approve.assert_not_called()

    def test_http_sample_intent_maps_both_operations_routes_and_rejects_malformed_presence(self):
        from control_plane_kit_operations import planning
        intent = getattr(planning, "HttpVerificationPlanningIntent", None)
        self.assertIsNotNone(intent, "typed sample planning intent is missing")
        for route in ("command.deployment.plan", "command.deployment.prepare"):
            if route.endswith(".plan"):
                payload = dict(session_id="session-a", expected_current_graph_id="current",
                    expected_desired_graph_id="desired", idempotency_key="key")
            else:
                payload = dict(desired_graph=DEFAULT_GRAPH_CODEC.encode(DeploymentGraph("desired")),
                    expected_current=dict(authored_graph_id="current", realized_projection_id="projection"),
                    expected_desired=None, expected_desired_graph_revision=0, title="prepare", idempotency_key="key")
            for surface in ("http", "mcp"):
                recording = RecordingService()
                program = RecordingDeploymentProgram(DeploymentNoChanges(DeploymentProgramReference("workspace-a", "plan-a")))
                service = CpkServerPlanningService(recording, deployment_program=program)
                def request(values):
                    return RouteRequest(surface=surface, route_id=route,
                        service_role=ControlPlaneServiceRole.PLANNING,
                        path_parameters={"workspace_id": "workspace-a"}, payload=values)
                service.handle(request({**payload, "http_verification_intent": "authenticated-samples"}))
                command = (recording.commands if route.endswith(".plan") else program.commands)[0]
                self.assertIs(command.http_verification_intent, intent.AUTHENTICATED_SAMPLES)
                for value in (None, False, "unknown", "managed-http-sample-bootstrap-v1"):
                    with self.subTest(route=route, surface=surface, value=value), self.assertRaises(CpkServerApplicationError):
                        service.handle(request({**payload, "http_verification_intent": value}))
                with self.assertRaises(CpkServerApplicationError):
                    service.handle(request({**payload, "derivation_profile": "managed-http-sample-bootstrap-v1"}))

    def setUp(self) -> None:
        database_url = os.environ.get("CPK_OPERATIONS_TEST_DATABASE_URL")
        if not database_url:
            raise RuntimeError(
                "CPK_OPERATIONS_TEST_DATABASE_URL is required. Run "
                "./control-plane-kit-operations/test.sh so Docker starts Postgres."
            )
        self.database_url = database_url
        self.connection = psycopg.connect(database_url, autocommit=True)
        install_schema(self.connection)
        self.connection.execute("TRUNCATE TABLE cpk_workspaces CASCADE")

    def tearDown(self) -> None:
        self.connection.close()

    def unit_of_work(self) -> PostgresUnitOfWork:
        return PostgresUnitOfWork(lambda: psycopg.connect(self.database_url))

    def seed_workspace(self) -> None:
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.workspaces.create(
                WorkspaceRecord("workspace-a", "Workspace A")
            )
            unit_of_work.stores.graphs.save(
                GraphVersionRecord.from_graph(
                    graph_id="graph-current",
                    workspace_id="workspace-a",
                    version=1,
                    graph=DeploymentGraph("current"),
                    created_by="operator-a",
                    created_at="2026-07-22T10:00:00Z",
                )
            )
            unit_of_work.stores.workspaces.set_current_graph(
                "workspace-a",
                "graph-current",
            )
            unit_of_work.commit()

    def test_http_and_mcp_retain_two_verification_checks_for_one_node(self) -> None:
        self.seed_workspace()
        digest = "d" * 64
        subjects = (
            "verification:" + "a" * 64,
            "verification:" + "b" * 64,
        )
        checks = (
            (subjects[0], "liveness", "/health/live", None, None),
            (subjects[1], "root-response", "/", digest, True),
        )
        with self.unit_of_work() as unit_of_work:
            for index, (subject, check_id, path, expected, matched) in enumerate(
                checks,
                start=1,
            ):
                unit_of_work.stores.observed_state.put(
                    ObservationRecord(
                        observation_id=f"verification-observation-{index}",
                        workspace_id="workspace-a",
                        subject_id=subject,
                        status=ObservationStatus.VERIFIED,
                        observed_at="2026-07-22T13:00:00Z",
                        evidence=BoundedEvidence.from_mapping(
                            {
                                "http_verification": {
                                    "run_id": "run-a",
                                    "activity_id": "verify-router",
                                    "attempt": 1,
                                    "effect_id": "effect-router",
                                    "node_id": "router",
                                    "check_id": check_id,
                                    "provider_socket": "public",
                                    "path": path,
                                    "http_status": 200,
                                    "response_bytes": 21,
                                    "expected_body_sha256": expected,
                                    "body_sha256_matches": matched,
                                }
                            }
                        ),
                        freshness=ObservationFreshness.FRESH,
                        graph_id="graph-current",
                        probe_kind=ProbeKind.APPLICATION_HEALTH,
                        probe_outcome=ProbeOutcome.HEALTHY,
                        endpoint_context=EndpointContext.RUNTIME_PRIVATE,
                    )
                )
            unit_of_work.commit()

        service = CpkServerReadService(
            self.unit_of_work,
            clock=lambda: datetime(2026, 7, 22, 13, 1, tzinfo=timezone.utc),
        )

        def request(surface: str) -> RouteRequest:
            return RouteRequest(
                surface=surface,
                route_id="read.observed-state",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters=(
                    {"workspace_id": "workspace-a"} if surface == "http" else {}
                ),
                payload=(
                    {"limit": 100}
                    if surface == "http"
                    else {"workspace_id": "workspace-a", "limit": 100}
                ),
            )

        http = service.handle(request("http"))
        mcp = service.handle(request("mcp"))

        self.assertEqual(http, mcp)
        self.assertEqual(http["next_cursor"], None)
        self.assertEqual(
            tuple(item["subject_id"] for item in http["items"]),
            subjects,
        )
        self.assertEqual(
            tuple(
                item["payload"]["http_verification"]["check_id"]
                for item in http["items"]
            ),
            ("liveness", "root-response"),
        )

    def seed_session_action(self) -> None:
        self.seed_workspace()
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.activity_history.add_session(
                OperationSessionRecord(
                    session_id="session-a",
                    workspace_id="workspace-a",
                    actor_id="operator-a",
                    title="Demo",
                    status=OperationSessionStatus.OPEN,
                    created_at="2026-07-22T11:00:00Z",
                )
            )
            unit_of_work.stores.activity_history.add_action(
                OperationActionRecord(
                    action_id="action-a",
                    session_id="session-a",
                    ordinal=1,
                    action_type=OperatorCommandKind.SET_DESIRED_GRAPH,
                    actor_id="operator-a",
                    payload={"api_token": "do-not-disclose", "note": "ok"},
                    created_at="2026-07-22T11:01:00Z",
                )
            )
            unit_of_work.commit()

    def seed_run_event(self) -> None:
        self.seed_reviewable_plan()
        self.connection.execute(
            """
            INSERT INTO cpk_approval_requests
              (request_id, session_id, plan_id, subject_kind, subject_payload,
               review_digest, requested_by, requested_at,
               required_scope, max_risk, destructive)
            VALUES ('approval-a', 'session-a', 'plan-a', 'activity-plan',
                    '{"kind":"activity-plan","plan_id":"plan-a"}'::jsonb,
                    encode(sha256(convert_to('activity-plan:plan-a', 'UTF8')), 'hex'),
                    'operator-a', '2026-07-22T10:04:00Z',
                    'plan:approve', 'low', false);
            INSERT INTO cpk_approval_decisions
              (decision_id, request_id, actor_id, decision, scope, decided_at)
            VALUES ('decision-a', 'approval-a', 'manager-a', 'approved',
                    'plan:approve', '2026-07-22T10:05:00Z');
            """
        )
        from tests.receiver_scope_history_fixture import insert_recorded_request
        insert_recorded_request(self.connection, requested_at="2026-07-22T10:06:00Z",
            approval_request_id="approval-a", approval_decision_id="decision-a")
        self.connection.execute(
            """
            INSERT INTO cpk_activity_runs
              (run_id, plan_id, request_id, attempt, status, created_at, metadata)
            VALUES ('run-a', 'plan-a', 'request-a', 1, 'claimed',
                    '2026-07-22T10:07:00Z', '{}'::jsonb);
            INSERT INTO cpk_activity_events
              (event_id, run_id, ordinal, event_type, occurred_at, payload)
            VALUES ('event-a', 'run-a', 1, 'run_started',
                    '2026-07-22T10:08:00Z',
                    '{"evidence":{"note":"ok"}}'::jsonb);
            """
        )

    def seed_reviewable_plan(self) -> None:
        self.seed_workspace()
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.graphs.save(
                GraphVersionRecord.from_graph(
                    graph_id="graph-desired",
                    workspace_id="workspace-a",
                    version=2,
                    graph=DeploymentGraph("desired"),
                    created_by="operator-a",
                    created_at="2026-07-22T10:01:00Z",
                )
            )
            unit_of_work.stores.workspaces.set_desired_graph(
                "workspace-a",
                "graph-desired",
            )
            workspace = unit_of_work.stores.workspaces.get("workspace-a")
            unit_of_work.stores.activity_history.add_session(
                OperationSessionRecord(
                    session_id="session-a",
                    workspace_id="workspace-a",
                    actor_id="operator-a",
                    title="Initial deployment",
                    status=OperationSessionStatus.OPEN,
                    created_at="2026-07-22T10:02:00Z",
                )
            )
            unit_of_work.stores.activity_history.add_plan(
                ActivityPlanRecord(
                    plan_id="plan-a",
                    session_id="session-a",
                    base_graph_id="graph-current",
                    desired_graph_id="graph-desired",
                    status=ActivityPlanStatus.PLANNED,
                    created_at="2026-07-22T10:03:00Z",
                    plan=ActivityPlan(()),
                    base_realized_projection_id=(
                        workspace.current_realized_projection_id
                    ),
                    desired_realized_projection_id=(
                        workspace.desired_realized_projection_id
                    ),
                )
            )
            unit_of_work.commit()

    def test_every_workspace_targeted_public_route_has_an_explicit_authorization_policy(self) -> None:
        route_ids = {
            route.route_id
            for route in operator_read_http_routes() + operator_command_http_routes()
            # Administration routes use WorkspaceAdministrationPolicy instead
            # of deriving authority from ordinary workspace scope grants.
            if route.service_role is not ControlPlaneServiceRole.AUTHORIZATION
            # Inventory has no single target workspace. Its closed dynamic
            # profile applies operator eligibility and durable per-item grants.
            and route.route_id != "read.workspaces"
        }

        self.assertEqual(set(_ROUTE_AUTHORIZATION_POLICIES), route_ids)

    def test_forged_payload_scopes_do_not_authorize_an_ungranted_principal(self) -> None:
        recording = RecordingService()
        service = CpkServerApprovalService(recording)

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.approval.request",
                    service_role=ControlPlaneServiceRole.APPROVAL,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "session_id": "session-a",
                        "plan_id": "plan-a",
                        "actor_id": "forged-operator",
                        "actor_scopes": [scope.value for scope in PolicyScope],
                        "idempotency_key": "approval-a",
                    },
                    principal=AuthenticatedPrincipal(
                        PrincipalIdentity(
                            issuer="urn:test:cpk-server-adapters",
                            subject_id="ungranted-operator",
                            kind=PrincipalKind.OPERATOR,
                        )
                    ),
                )
            )

        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(recording.commands, [])

    def test_principal_for_another_workspace_is_denied_before_store_access(self) -> None:
        store_accessed = False

        def forbidden_unit_of_work():
            nonlocal store_accessed
            store_accessed = True
            raise AssertionError("authorization must precede store access")

        service = CpkServerReadService(forbidden_unit_of_work)

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.workspace",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={},
                    principal=operator_principal(workspace_ids=("workspace-b",)),
                )
            )

        self.assertEqual(raised.exception.status, 403)
        self.assertFalse(store_accessed)

    def test_operator_overview_authorizes_before_query_and_matches_http_mcp(self) -> None:
        store_accessed = False

        def forbidden_unit_of_work():
            nonlocal store_accessed
            store_accessed = True
            raise AssertionError("authorization must precede overview store access")

        denied_service = CpkServerReadService(forbidden_unit_of_work)
        with self.assertRaises(CpkServerApplicationError) as raised:
            denied_service.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.operator-overview",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={},
                    principal=operator_principal(
                        workspace_ids=("workspace-b",),
                        scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,),
                    ),
                )
            )
        self.assertEqual(raised.exception.status, 403)
        self.assertFalse(store_accessed)

        self.seed_run_event()
        service = CpkServerReadService(self.unit_of_work)

        http = service.handle(
            RouteRequest(
                surface="http",
                route_id="read.operator-overview",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={},
            )
        )
        mcp = service.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.operator-overview",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={"workspace_id": "workspace-a"},
            )
        )
        self.assertEqual(http, mcp)
        self.assertEqual(http["workspace_id"], "workspace-a")
        self.assertEqual(http["kind"], "operator-overview")
        self.assertNotIn("do-not-disclose", repr(http))

    def test_workspace_denial_is_bounded_before_command_service_access(self) -> None:
        recording = RecordingService()
        service = CpkServerApprovalService(recording)

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.approval.request",
                    service_role=ControlPlaneServiceRole.APPROVAL,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "session_id": "session-a",
                        "plan_id": "plan-a",
                        "idempotency_key": "approval-a",
                    },
                    principal=operator_principal(
                        workspace_ids=("workspace-b",),
                        scopes=(PolicyScope.PLAN_REQUEST,),
                    ),
                )
            )

        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(str(raised.exception), "workspace access is denied")
        self.assertNotIn("workspace-a", repr(raised.exception))
        self.assertNotIn("workspace-b", repr(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        self.assertEqual(recording.commands, [])

    def test_command_provenance_and_scopes_come_from_trusted_principal(self) -> None:
        recording = RecordingService()
        service = CpkServerApprovalService(recording)
        principal = operator_principal(
            subject_id="trusted-operator",
            scopes=(PolicyScope.PLAN_REQUEST,),
        )

        service.handle(
            RouteRequest(
                surface="http",
                route_id="command.approval.request",
                service_role=ControlPlaneServiceRole.APPROVAL,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    "session_id": "session-a",
                    "plan_id": "plan-a",
                    "actor_id": "forged-operator",
                    "actor_scopes": [PolicyScope.PLAN_APPROVE.value],
                    "idempotency_key": "approval-a",
                },
                principal=principal,
            )
        )

        command = recording.commands[0]
        self.assertEqual(command.actor_id, "trusted-operator")
        self.assertEqual(command.actor_scopes, (PolicyScope.PLAN_REQUEST,))

    def test_use_and_read_permissions_do_not_imply_execution_or_mutation(self) -> None:
        admission_recording = RecordingService()
        admission = CpkServerAdmissionService(admission_recording)

        with self.assertRaises(CpkServerApplicationError) as use_only:
            admission.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.deployment.admit",
                    service_role=ControlPlaneServiceRole.ADMISSION,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "plan_id": "plan-a",
                    },
                    payload={
                        "session_id": "session-a",
                        "approval_request_id": "approval-a",
                        "actor_scopes": [PolicyScope.PLAN_EXECUTE.value],
                        "idempotency_key": "admit-a",
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.RUNTIME_AUTHORITY_USE,)
                    ),
                )
            )

        self.assertEqual(use_only.exception.status, 403)
        self.assertEqual(admission_recording.commands, [])

        planning_recording = RecordingService()
        desired_recording = RecordingService()
        planning = CpkServerPlanningService(
            planning_recording,
            desired_graphs=desired_recording,
        )
        with self.assertRaises(CpkServerApplicationError) as read_only:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.desired-graph.set",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "session_id": "session-a",
                        "graph": DEFAULT_GRAPH_CODEC.encode(
                            DeploymentGraph("desired")
                        ),
                        "idempotency_key": "desired-a",
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)
                    ),
                )
            )

        self.assertEqual(read_only.exception.status, 403)
        self.assertEqual(planning_recording.commands, [])
        self.assertEqual(desired_recording.commands, [])

    def test_http_read_route_uses_operations_read_projection_not_demo_echo(self) -> None:
        self.seed_workspace()
        service = CpkServerReadService(
            self.unit_of_work,
            clock=lambda: datetime(2026, 7, 22, 13, 0, tzinfo=timezone.utc),
        )

        result = service.handle(
            RouteRequest(
                surface="http",
                route_id="read.current-graph",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={},
            )
        )

        self.assertEqual(result["graph_id"], "graph-current")
        self.assertEqual(result["graph_name"], "current")
        self.assertNotIn("service", result)
        self.assertNotIn("payload", result)

    def test_mcp_read_arguments_use_same_read_service_boundary(self) -> None:
        self.seed_workspace()
        service = CpkServerReadService(self.unit_of_work)

        result = service.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.workspace",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={"workspace_id": "workspace-a"},
            )
        )

        self.assertEqual(result["workspace"]["workspace_id"], "workspace-a")
        self.assertEqual(result["current_graph"]["graph_id"], "graph-current")

    def test_http_and_mcp_session_action_pages_are_identical(self) -> None:
        self.seed_session_action()
        service = CpkServerReadService(self.unit_of_work)

        http = service.handle(
            RouteRequest(
                surface="http",
                route_id="read.session-actions",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "session_id": "session-a",
                },
                payload={"limit": 1},
            )
        )
        mcp = service.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.session-actions",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "session_id": "session-a",
                    "limit": 1,
                },
            )
        )

        self.assertEqual(http, mcp)
        self.assertEqual(
            set(http),
            {"workspace_id", "kind", "limit", "items", "next_cursor"},
        )
        self.assertEqual(http["items"][0]["payload"]["api_token"], "<redacted>")

    def test_http_and_mcp_run_event_pages_are_identical(self) -> None:
        self.seed_run_event()
        service = CpkServerReadService(self.unit_of_work)

        http = service.handle(
            RouteRequest(
                surface="http",
                route_id="read.run-events",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a", "run_id": "run-a"},
                payload={"limit": 1},
            )
        )
        mcp = service.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.run-events",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={"workspace_id": "workspace-a", "run_id": "run-a", "limit": 1},
            )
        )

        self.assertEqual(http, mcp)
        self.assertEqual(set(http), {"workspace_id", "kind", "limit", "items", "next_cursor"})
        self.assertEqual(http["items"][0]["payload"]["note"], "ok")

    def test_http_and_mcp_temporal_history_pages_are_identical(self) -> None:
        self.seed_run_event()
        service = CpkServerReadService(self.unit_of_work)
        cases = (
            ("read.activity", {}, None),
            ("read.sessions", {}, None),
            ("read.session-plans", {"session_id": "session-a"}, "plan-a"),
            (
                "read.session-approvals",
                {"session_id": "session-a"},
                "approval-a",
            ),
            ("read.pending-approvals", {}, None),
            ("read.plan-runs", {"plan_id": "plan-a"}, "run-a"),
        )

        for route_id, parent, expected_id in cases:
            with self.subTest(route_id=route_id):
                http = service.handle(
                    RouteRequest(
                        surface="http",
                        route_id=route_id,
                        service_role=ControlPlaneServiceRole.READS,
                        path_parameters={"workspace_id": "workspace-a", **parent},
                        payload={"limit": 10},
                    )
                )
                mcp = service.handle(
                    RouteRequest(
                        surface="mcp",
                        route_id=route_id,
                        service_role=ControlPlaneServiceRole.READS,
                        path_parameters={},
                        payload={"workspace_id": "workspace-a", **parent, "limit": 10},
                    )
                )

                self.assertEqual(http, mcp)
                self.assertEqual(
                    set(http),
                    {"workspace_id", "kind", "limit", "items", "next_cursor"},
                )
                if expected_id is not None:
                    identities = {
                        str(value)
                        for item in http["items"]
                        for key, value in item.items()
                        if key in {"plan_id", "request_id", "run_id"}
                    }
                    self.assertIn(expected_id, identities)

    def test_journal_routes_reject_ambiguous_or_unbounded_arguments_before_uow(self) -> None:
        entered = False

        def forbidden_unit_of_work():
            nonlocal entered
            entered = True
            raise AssertionError("invalid journal arguments must precede store access")

        service = CpkServerReadService(forbidden_unit_of_work)
        cases = (
            ({"workspace_id": "workspace-a", "session_id": "session-a"}, {"workspace_id": "workspace-a"}),
            ({"workspace_id": "workspace-a", "session_id": "session-a"}, {"offset": 0}),
            ({"workspace_id": "workspace-a", "session_id": "session-a"}, {"direction": "ascending"}),
            ({"workspace_id": "workspace-a", "session_id": "session-a"}, {"unknown": True}),
            ({"workspace_id": "workspace-a", "session_id": "session-a"}, {"cursor": {}}),
        )
        for path, payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(CpkServerApplicationError) as raised:
                    service.handle(
                        RouteRequest(
                            surface="http",
                            route_id="read.session-actions",
                            service_role=ControlPlaneServiceRole.READS,
                            path_parameters=path,
                            payload=payload,
                        )
                    )
                self.assertEqual(raised.exception.status, 400)
        self.assertFalse(entered)

    def test_temporal_pages_and_scalar_details_reject_stale_arguments_before_uow(self) -> None:
        entered = False

        def forbidden_unit_of_work():
            nonlocal entered
            entered = True
            raise AssertionError("invalid read arguments must precede store access")

        service = CpkServerReadService(forbidden_unit_of_work)
        cases = (
            ("read.activity", {"workspace_id": "workspace-a"}, {"offset": 0}),
            ("read.sessions", {"workspace_id": "workspace-a"}, {"direction": "ascending"}),
            (
                "read.session-plans",
                {"workspace_id": "workspace-a", "session_id": "session-a"},
                {"unknown": True},
            ),
            (
                "read.session-approvals",
                {"workspace_id": "workspace-a", "session_id": "session-a"},
                {"cursor": {}},
            ),
            ("read.pending-approvals", {"workspace_id": "workspace-a"}, {"offset": 0}),
            (
                "read.plan-runs",
                {"workspace_id": "workspace-a", "plan_id": "plan-a"},
                {"direction": "ascending"},
            ),
            (
                "read.session-detail",
                {"workspace_id": "workspace-a", "session_id": "session-a"},
                {"limit": 1},
            ),
            (
                "read.plan-detail",
                {"workspace_id": "workspace-a", "plan_id": "plan-a"},
                {"after": {}},
            ),
            (
                "read.approval-detail",
                {"workspace_id": "workspace-a", "approval_id": "approval-a"},
                {"offset": 0},
            ),
        )

        for route_id, path, payload in cases:
            with self.subTest(route_id=route_id, payload=payload):
                with self.assertRaises(CpkServerApplicationError) as raised:
                    service.handle(
                        RouteRequest(
                            surface="http",
                            route_id=route_id,
                            service_role=ControlPlaneServiceRole.READS,
                            path_parameters=path,
                            payload=payload,
                        )
                    )
                self.assertEqual(raised.exception.status, 400)

        self.assertFalse(entered)

    def test_journal_routes_reject_hostile_mapping_subclasses_without_iteration(self) -> None:
        class HostileDict(dict):
            def __iter__(self):
                raise AssertionError("hostile mapping must not be iterated")

        service = CpkServerReadService(
            lambda: (_ for _ in ()).throw(
                AssertionError("hostile arguments must precede store access")
            )
        )

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.session-actions",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "session_id": "session-a",
                    },
                    payload=HostileDict(),
                )
            )

        self.assertEqual(raised.exception.status, 400)

    def test_journal_cursor_scope_and_collection_must_match_route(self) -> None:
        service = CpkServerReadService(self.unit_of_work)
        cursors = (
            {
                "format_version": 1,
                "collection": "session-actions",
                "scope": {
                    "workspace_id": "workspace-b",
                    "session_id": "session-a",
                },
                "position": {"ordinal": 1, "item_id": "action-a"},
            },
            {
                "format_version": 1,
                "collection": "session-actions",
                "scope": {
                    "workspace_id": "workspace-a",
                    "session_id": "session-b",
                },
                "position": {"ordinal": 1, "item_id": "action-a"},
            },
            {
                "format_version": 1,
                "collection": "run-events",
                "scope": {"workspace_id": "workspace-a", "run_id": "run-a"},
                "position": {"ordinal": 1, "item_id": "event-a"},
            },
        )

        for cursor in cursors:
            with self.subTest(cursor=cursor):
                with self.assertRaises(CpkServerApplicationError) as raised:
                    service.handle(
                        RouteRequest(
                            surface="http",
                            route_id="read.session-actions",
                            service_role=ControlPlaneServiceRole.READS,
                            path_parameters={
                                "workspace_id": "workspace-a",
                                "session_id": "session-a",
                            },
                            payload={"after": cursor},
                        )
                    )
                self.assertEqual(raised.exception.status, 400)

    def test_workspace_denial_precedes_journal_cursor_decoding(self) -> None:
        entered = False

        def forbidden_unit_of_work():
            nonlocal entered
            entered = True
            raise AssertionError("authorization must precede store access")

        service = CpkServerReadService(forbidden_unit_of_work)
        candidate = {"api_token": "do-not-disclose"}
        requests = (
            RouteRequest(
                surface="http",
                route_id="read.session-actions",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "session_id": "session-a",
                },
                payload={"after": candidate},
                principal=operator_principal(
                    workspace_ids=("workspace-b",),
                    scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,),
                ),
            ),
            RouteRequest(
                surface="mcp",
                route_id="read.session-actions",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "session_id": "session-a",
                    "after": candidate,
                },
                principal=operator_principal(
                    workspace_ids=("workspace-b",),
                    scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,),
                ),
            ),
        )

        for request in requests:
            with self.subTest(surface=request.surface):
                with self.assertRaises(CpkServerApplicationError) as raised:
                    service.handle(request)

                self.assertEqual(raised.exception.status, 403)
                self.assertEqual(
                    str(raised.exception),
                    "workspace access is denied",
                )
                self.assertNotIn("api_token", repr(raised.exception))
                self.assertNotIn("do-not-disclose", repr(raised.exception))
                self.assertNotIn("workspace-a", repr(raised.exception))
                self.assertNotIn("workspace-b", repr(raised.exception))
                self.assertIsNone(raised.exception.__cause__)
                self.assertIsNone(raised.exception.__context__)
        self.assertFalse(entered)

    def test_journal_cursor_errors_are_bounded_and_cause_free(self) -> None:
        service = CpkServerReadService(self.unit_of_work)

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.session-actions",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "session_id": "session-a",
                    },
                    payload={"after": {"api_token": "do-not-disclose"}},
                )
            )

        self.assertEqual(raised.exception.status, 400)
        self.assertNotIn("api_token", str(raised.exception))
        self.assertNotIn("do-not-disclose", repr(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)

    def test_read_errors_are_bounded_without_sql_or_secret_leakage(self) -> None:
        service = CpkServerReadService(self.unit_of_work)

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.workspace",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "missing"},
                    payload={"api_token": "do-not-disclose"},
                )
            )

        self.assertEqual(raised.exception.status, 404)
        descriptor = raised.exception.descriptor()
        self.assertIn("missing workspace", descriptor["error"]["message"])
        self.assertNotIn("do-not-disclose", str(descriptor))
        self.assertNotIn("SELECT", str(descriptor).upper())

    def test_setup_routes_create_workspace_import_product_and_set_desired_graph(self) -> None:
        product_document = ProductDescriptorCodec().encode_document(
            self.product("hello-server")
        )
        graph = self.graph_from_document(product_document.product)
        planning = CpkServerPlanningService(
            RecordingService(),
            workspaces=WorkspaceCommandService(
                self.unit_of_work,
                clock=lambda: "2026-07-22T10:00:00Z",
                id_factory=self.ids("graph-empty"),
            ),
            products=ProductRegistrationService(self.unit_of_work),
            image_pull_authorities=ImagePullAuthorityRegistrationService(
                self.unit_of_work
            ),
            desired_graphs=DesiredGraphCommandService(
                self.unit_of_work,
                clock=lambda: "2026-07-22T10:05:00Z",
                id_factory=self.ids("graph-desired", "action-desired"),
            ),
        )
        lifecycle = CpkServerLifecycleService(
            RecordingService(),
            operations=OperationCommandService(
                self.unit_of_work,
                clock=lambda: "2026-07-22T10:01:00Z",
                id_factory=self.ids("session-a", "action-start"),
            ),
        )

        workspace = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.workspace.create",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "name": "Workspace A",
                    "actor_id": "operator-a",
                    "idempotency_key": "workspace-a",
                },
            )
        )
        self.assertEqual(workspace["workspace"]["current_graph_id"], "graph-empty")

        authority = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.image-pull-authority.register",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    "registry": "ghcr.io",
                    "repository": "openj92/control-plane-kit-servers",
                    "credential_reference": "secret://docker-config/ghcr.io",
                    "actor_id": "operator-a",
                    "admitted_at": "2026-07-22T10:01:30Z",
                    "idempotency_key": "pull-authority-a",
                },
            )
        )
        self.assertEqual(authority["workspace_id"], "workspace-a")
        self.assertEqual(authority["authority"]["registry"], "ghcr.io")
        self.assertEqual(
            authority["authority"]["credential_reference"],
            "secret://docker-config/ghcr.io",
        )
        self.assertNotIn("token", str(authority).lower())

        registered = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.product.import",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    "descriptor_document": json.loads(
                        product_document.content.decode("utf-8")
                    ),
                    "actor_id": "operator-a",
                    "imported_at": "2026-07-22T10:02:00Z",
                    "idempotency_key": "import-product-a",
                },
            )
        )
        self.assertEqual(
            registered["reference"]["identity"]["name"],
            "hello-server",
        )
        self.assertEqual(registered["status"], "active")

        session = lifecycle.handle(
            RouteRequest(
                surface="http",
                route_id="command.operation-session.start",
                service_role=ControlPlaneServiceRole.LIFECYCLE,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    "actor_id": "operator-a",
                    "title": "Initial deployment",
                    "idempotency_key": "session-a",
                },
            )
        )
        self.assertEqual(session["session_id"], "session-a")

        desired = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.desired-graph.set",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    "session_id": "session-a",
                    "actor_id": "operator-a",
                    "graph": DEFAULT_GRAPH_CODEC.encode(graph),
                    "expected_desired_graph_id": None,
                    "idempotency_key": "desired-a",
                },
            )
        )
        self.assertEqual(desired["desired_graph_id"], "graph-desired")

        with self.unit_of_work() as unit_of_work:
            workspace_record = unit_of_work.stores.workspaces.get("workspace-a")
            self.assertEqual(workspace_record.current_graph_id, "graph-empty")
            self.assertEqual(workspace_record.desired_graph_id, "graph-desired")
            self.assertEqual(
                unit_of_work.stores.activity_history.get_session("session-a").workspace_id,
                "workspace-a",
            )

    def test_ingress_authority_routes_share_operations_boundary_and_scopes(self) -> None:
        self.seed_workspace()
        planning = CpkServerPlanningService(
            RecordingService(),
            ingress_authorities=IngressAuthorityRegistrationService(self.unit_of_work),
        )
        reads = CpkServerReadService(self.unit_of_work)
        authority_payload = {
            "authority_ref": "openj92-public-ingress",
            "authority": {
                "provider_kind": "cloudflare",
                "account_id": "account-openj92",
                "zone_id": "zone-openj92",
                "zone_name": "openj92.dev",
                "api_token_ref": "secret://cloudflare/openj92/api-token",
                "allowed_hostname_pattern": "cpk-gateway-*.openj92.dev",
                "generated_secret_provider_registration_id": (
                    "sprov-generated-ingress"
                ),
                "generated_secret_reference_prefix": (
                    "secret://generated/ingress"
                ),
            },
            "actor_id": "operator-a",
            "admitted_at": "2026-07-27T22:50:00Z",
            "idempotency_key": "ingress-authority-a",
            "actor_scopes": [PolicyScope.PLAN_EXECUTE.value],
        }

        with self.assertRaises(CpkServerApplicationError) as denied:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.ingress-authority.register",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload=authority_payload,
                    principal=operator_principal(
                        scopes=(PolicyScope.PLAN_EXECUTE,)
                    ),
                )
            )
        self.assertEqual(denied.exception.status, 403)

        registered = planning.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.ingress-authority.register",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    **authority_payload,
                    "actor_scopes": [PolicyScope.INGRESS_AUTHORITY_REGISTER.value],
                },
            )
        )
        self.assertEqual(registered["authority_ref"], "openj92-public-ingress")
        self.assertEqual(registered["provider_kind"], "cloudflare")
        self.assertNotIn("cf_api_token", repr(registered).lower())
        self.assertNotIn("bearer", repr(registered).lower())

        with self.assertRaises(CpkServerApplicationError) as read_denied:
            reads.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.ingress-authorities",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={},
                    principal=operator_principal(
                        scopes=(PolicyScope.PLAN_EXECUTE,)
                    ),
                )
            )
        self.assertEqual(read_denied.exception.status, 403)

        listed = reads.handle(
            RouteRequest(
                surface="http",
                route_id="read.ingress-authorities",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={},
            )
        )
        detail = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.ingress-authority-detail",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "authority_ref": "openj92-public-ingress",
                    "actor_scopes": [PolicyScope.INGRESS_AUTHORITY_READ.value],
                },
            )
        )

        self.assertEqual(listed["items"][0]["authority_ref"], "openj92-public-ingress")
        self.assertEqual(
            detail["ingress_authority"]["registration_id"],
            registered["registration_id"],
        )

        with self.unit_of_work() as unit_of_work:
            selected = unit_of_work.stores.ingress_authorities.require_active_for_hostname(
                "workspace-a",
                IngressAuthorityReference("openj92-public-ingress"),
                "cpk-gateway-001.openj92.dev",
            )
            self.assertEqual(selected.registration_id, registered["registration_id"])

        with self.assertRaises(CpkServerApplicationError) as revoke_denied:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.ingress-authority.revoke",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "authority_ref": "openj92-public-ingress",
                    },
                    payload={
                        "idempotency_key": "revoke-ingress-a",
                        "actor_scopes": [PolicyScope.PLAN_EXECUTE.value],
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.PLAN_EXECUTE,)
                    ),
                )
            )
        self.assertEqual(revoke_denied.exception.status, 403)

        revoked = planning.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.ingress-authority.revoke",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "authority_ref": "openj92-public-ingress",
                },
                payload={
                    "idempotency_key": "revoke-ingress-a",
                    "actor_scopes": [PolicyScope.INGRESS_AUTHORITY_REVOKE.value],
                },
            )
        )
        self.assertEqual(revoked["status"], "revoked")

    def test_deployment_prepare_maps_http_and_mcp_to_closed_redacted_results(self) -> None:
        reference = DeploymentProgramReference("workspace-a", "plan-a")
        cases = (
            (
                DeploymentNoChanges(reference),
                {
                    "status": "no-changes",
                    "workspace_id": "workspace-a",
                    "plan_id": "plan-a",
                },
            ),
            (
                DeploymentReviewBlocked(reference),
                {
                    "status": "review-blocked",
                    "workspace_id": "workspace-a",
                    "plan_id": "plan-a",
                },
            ),
            (
                DeploymentApprovalRequired(reference, "approval-a"),
                {
                    "status": "approval-required",
                    "workspace_id": "workspace-a",
                    "plan_id": "plan-a",
                    "approval_request_id": "approval-a",
                },
            ),
        )
        payload = {
            "desired_graph": DEFAULT_GRAPH_CODEC.encode(DeploymentGraph("desired")),
            "expected_current": {
                "authored_graph_id": "graph-current",
                "realized_projection_id": "projection-current",
            },
            "expected_desired": {
                "authored_graph_id": "graph-prior-desired",
                "realized_projection_id": "projection-prior-desired",
            },
            "expected_desired_graph_revision": 7,
            "title": "do-not-disclose title",
            "idempotency_key": "prepare-a",
            "approval_comment": "do-not-disclose comment",
        }

        for projection, expected in cases:
            with self.subTest(status=expected["status"]):
                program = RecordingDeploymentProgram(projection)
                service = CpkServerPlanningService(
                    RecordingService(),
                    deployment_program=program,
                )
                http = service.handle(
                    RouteRequest(
                        surface="http",
                        route_id="command.deployment.prepare",
                        service_role=ControlPlaneServiceRole.PLANNING,
                        path_parameters={"workspace_id": "workspace-a"},
                        payload=payload,
                    )
                )
                mcp = service.handle(
                    RouteRequest(
                        surface="mcp",
                        route_id="command.deployment.prepare",
                        service_role=ControlPlaneServiceRole.PLANNING,
                        path_parameters={},
                        payload={"workspace_id": "workspace-a", **payload},
                    )
                )

                self.assertEqual(http, expected)
                self.assertEqual(mcp, expected)
                self.assertEqual(program.commands[0], program.commands[1])
                command = program.commands[0]
                self.assertEqual(command.context.actor_id, "operator-a")
                self.assertEqual(command.desired, DeploymentGraph("desired"))
                self.assertEqual(
                    command.expected_current,
                    GraphProjectionLineage("graph-current", "projection-current"),
                )
                self.assertEqual(command.expected_desired_graph_revision, 7)
                self.assertEqual(command.idempotency_key, IdempotencyKey("prepare-a"))
                rendered = repr(http)
                self.assertNotIn("do-not-disclose", rendered)
                self.assertNotIn("desired_graph", rendered)

    def test_deployment_prepare_authorizes_before_program_access(self) -> None:
        program = RecordingDeploymentProgram(
            DeploymentNoChanges(
                DeploymentProgramReference("workspace-a", "plan-a")
            )
        )
        service = CpkServerPlanningService(
            RecordingService(),
            deployment_program=program,
        )
        payload = {
            "desired_graph": DEFAULT_GRAPH_CODEC.encode(DeploymentGraph("desired")),
            "expected_current": {
                "authored_graph_id": "graph-current",
                "realized_projection_id": "projection-current",
            },
            "expected_desired": None,
            "expected_desired_graph_revision": 0,
            "title": "Prepare deployment",
            "idempotency_key": "prepare-a",
        }
        principals = (
            operator_principal(workspace_ids=("workspace-b",)),
            operator_principal(scopes=(PolicyScope.PLAN_REQUEST,)),
        )

        for principal in principals:
            with self.subTest(principal=principal.identity.subject_id):
                with self.assertRaises(CpkServerApplicationError) as raised:
                    service.handle(
                        RouteRequest(
                            surface="http",
                            route_id="command.deployment.prepare",
                            service_role=ControlPlaneServiceRole.PLANNING,
                            path_parameters={"workspace_id": "workspace-a"},
                            payload=payload,
                            principal=principal,
                        )
                    )
                self.assertEqual(raised.exception.status, 403)
        self.assertEqual(program.commands, [])

    def test_public_secret_choices_use_authenticated_scopes_on_http_and_mcp(self):
        desired = RecordingService()
        service = CpkServerPlanningService(RecordingService(), desired_graphs=desired)
        graph = self.graph_from_document(self.product("selected"))
        node = next(iter(graph.nodes))
        selection = SecretVersionSelection(SecretReference("secret://workspace-secrets/workspace-a/token"),
            SecretUseIntent.APPLICATION_CONTROL_TOKEN, "version-1")
        scopes = (PolicyScope.INSTANCE_WORKSPACE_EDIT,)
        payload = {"workspace_id": "workspace-a", "session_id": "session-a",
            "graph": DEFAULT_GRAPH_CODEC.encode(graph), "expected_desired_graph_id": None,
            "idempotency_key": "selected", "explicit_secret_choices": {node: [selection.descriptor()]},
            "actor_scopes": [PolicyScope.SECRET_PROVIDER_USE.value]}
        for surface in ("http", "mcp"):
            service.handle(RouteRequest(surface=surface, route_id="command.desired-graph.set",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={} if surface == "mcp" else {"workspace_id": "workspace-a"},
                payload=payload, principal=operator_principal(scopes=scopes)))
        for command in desired.commands:
            self.assertEqual(getattr(command, "explicit_secret_choices", None), {node: (selection,)})
            self.assertEqual(command.actor_scopes, scopes)

    def test_public_secret_choices_malformed_or_unselected_refuse_before_dispatch(self):
        desired = RecordingService()
        service = CpkServerPlanningService(RecordingService(), desired_graphs=desired)
        graph = self.graph_from_document(self.product("selected"))
        node = next(iter(graph.nodes))
        selection = {"reference_id": "secret://workspace-secrets/workspace-a/token",
            "intent": SecretUseIntent.APPLICATION_CONTROL_TOKEN.value, "version_id": "version-1"}
        for choices in ([], {node: [{**selection, "version_id": None}]},
                {node: [selection, selection]}, {"absent-node": [selection]}):
            with self.subTest(choices=choices):
                with self.assertRaises(CpkServerApplicationError):
                    service.handle(RouteRequest(surface="mcp", route_id="command.desired-graph.set",
                        service_role=ControlPlaneServiceRole.PLANNING, path_parameters={},
                        payload={"workspace_id": "workspace-a", "session_id": "session-a",
                            "graph": DEFAULT_GRAPH_CODEC.encode(graph),
                            "expected_desired_graph_id": None, "idempotency_key": "invalid",
                            "explicit_secret_choices": choices}))
        self.assertEqual(desired.commands, [])

    def test_proposed_identity_is_forwarded_by_http_and_mcp_desired_graph_commands(self):
        desired = RecordingService()
        service = CpkServerPlanningService(RecordingService(), desired_graphs=desired)
        graph = DeploymentGraph("client-complete-graph")
        payload = {"workspace_id": "workspace-a", "session_id": "session-a",
            "graph": DEFAULT_GRAPH_CODEC.encode(graph), "expected_desired_graph_id": None,
            "expected_desired_graph_revision": 0, "idempotency_key": "proposed",
            "proposed_graph_id": "client-revision"}
        for surface in ("http", "mcp"):
            service.handle(RouteRequest(surface=surface,
                route_id="command.desired-graph.set", service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={} if surface == "mcp" else {"workspace_id": "workspace-a"},
                payload=payload, principal=operator_principal()))
        self.assertEqual(len(desired.commands), 2)
        for command in desired.commands:
            self.assertEqual(command.proposed_graph_id, "client-revision")
            self.assertEqual(DEFAULT_GRAPH_CODEC.encode(command.graph), payload["graph"])

    def test_proposed_identity_is_forwarded_by_http_and_mcp_inline_prepare(self):
        projection = DeploymentNoChanges(DeploymentProgramReference("workspace-a", "plan-a"))
        program = RecordingDeploymentProgram(projection)
        service = CpkServerPlanningService(RecordingService(), deployment_program=program)
        payload = {"workspace_id": "workspace-a",
            "desired_graph": DEFAULT_GRAPH_CODEC.encode(DeploymentGraph("complete-input")),
            "expected_current": {"authored_graph_id": "current", "realized_projection_id": "projection"},
            "expected_desired": None, "expected_desired_graph_revision": 0,
            "title": "Proposed graph", "idempotency_key": "proposed",
            "proposed_graph_id": "client-revision"}
        for surface in ("http", "mcp"):
            result = service.handle(RouteRequest(surface=surface,
                route_id="command.deployment.prepare", service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={} if surface == "mcp" else {"workspace_id": "workspace-a"},
                payload=payload, principal=operator_principal()))
            self.assertEqual(result["status"], "no-changes")
        self.assertEqual(len(program.commands), 2)
        for command in program.commands:
            self.assertEqual(command.proposed_graph_id, "client-revision")
            self.assertEqual(DEFAULT_GRAPH_CODEC.encode(command.desired), payload["desired_graph"])

    def test_deployment_prepare_replays_durable_no_change_without_effects(self) -> None:
        self.seed_workspace()
        with self.unit_of_work() as unit_of_work:
            workspace = unit_of_work.stores.workspaces.get("workspace-a")
        program = DeploymentProgram(
            OperationCommandService(
                self.unit_of_work,
                clock=lambda: "2026-08-31T12:00:00Z",
                id_factory=GeneratedIds("prepare-session"),
            ),
            DesiredGraphCommandService(
                self.unit_of_work,
                clock=lambda: "2026-08-31T12:01:00Z",
                id_factory=GeneratedIds("prepare-desired"),
            ),
            ActivityPlanningCommandService(
                self.unit_of_work,
                clock=lambda: "2026-08-31T12:02:00Z",
                id_factory=GeneratedIds("prepare-plan"),
            ),
            ApprovalCommandService(
                self.unit_of_work,
                clock=lambda: "2026-08-31T12:03:00Z",
                id_factory=GeneratedIds("prepare-approval"),
            ),
        )
        service = CpkServerPlanningService(
            RecordingService(),
            deployment_program=program,
        )
        payload = {
            "desired_graph": DEFAULT_GRAPH_CODEC.encode(DeploymentGraph("current")),
            "expected_current": {
                "authored_graph_id": "graph-current",
                "realized_projection_id": workspace.current_realized_projection_id,
            },
            "expected_desired": None,
            "expected_desired_graph_revision": 0,
            "title": "No-change deployment",
            "idempotency_key": "prepare-replay-a",
        }

        http = service.handle(
            RouteRequest(
                surface="http",
                route_id="command.deployment.prepare",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={"workspace_id": "workspace-a"},
                payload=payload,
            )
        )
        mcp = service.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.deployment.prepare",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={},
                payload={"workspace_id": "workspace-a", **payload},
            )
        )

        self.assertEqual(http, mcp)
        self.assertEqual(http["status"], "no-changes")
        self.assertEqual(
            self.connection.execute(
                "SELECT count(*) FROM cpk_operation_sessions"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.connection.execute(
                "SELECT count(*) FROM cpk_activity_plans"
            ).fetchone()[0],
            1,
        )
        for relation in (
            "cpk_approval_requests",
            "cpk_execution_requests",
            "cpk_activity_runs",
            "cpk_effect_attempts",
        ):
            with self.subTest(relation=relation):
                count = self.connection.execute(
                    f"SELECT count(*) FROM {relation}"
                ).fetchone()[0]
                self.assertEqual(count, 0)

    def test_command_route_translates_payload_to_existing_planning_command(self) -> None:
        recording = RecordingService()
        service = CpkServerPlanningService(recording)
        payload = {
            "session_id": "session-a",
            "actor_id": "operator-a",
            "expected_current_graph_id": "graph-current",
            "expected_desired_graph_id": "graph-desired",
            "expected_current_realized_projection_id": "projection-current",
            "expected_desired_realized_projection_id": "projection-desired",
            "expected_desired_graph_revision": 7,
            "idempotency_key": "plan-a",
        }

        for surface in ("http", "mcp"):
            result = service.handle(
                RouteRequest(
                    surface=surface,
                    route_id="command.deployment.plan",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload=payload,
                )
            )
            self.assertEqual(result, {"command_type": "RequestActivityPlan"})

        self.assertEqual(recording.commands[0], recording.commands[1])
        command = recording.commands[0]
        self.assertIsInstance(command, RequestActivityPlan)
        self.assertEqual(command.workspace_id, "workspace-a")
        self.assertEqual(command.expected_current_graph_id, "graph-current")
        self.assertEqual(
            command.expected_current_realized_projection_id,
            "projection-current",
        )
        self.assertEqual(
            command.expected_desired_realized_projection_id,
            "projection-desired",
        )
        self.assertEqual(command.expected_desired_graph_revision, 7)
        self.assertEqual(command.idempotency_key.value, "plan-a")

    def test_approval_request_route_translates_payload_to_existing_command(self) -> None:
        recording = RecordingService()
        service = CpkServerApprovalService(recording)

        result = service.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.approval.request",
                service_role=ControlPlaneServiceRole.APPROVAL,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    "session_id": "session-a",
                    "plan_id": "plan-a",
                    "actor_id": "operator-a",
                    "actor_scopes": [PolicyScope.PLAN_REQUEST.value],
                    "idempotency_key": "request-approval-a",
                    "comment": "Please review the deployment.",
                },
                principal=operator_principal(scopes=(PolicyScope.PLAN_REQUEST,)),
            )
        )

        self.assertEqual(result, {"command_type": "RequestApproval"})
        command = recording.commands[0]
        self.assertIsInstance(command, RequestApproval)
        self.assertEqual(command.session_id, "session-a")
        self.assertEqual(command.plan_id, "plan-a")
        self.assertEqual(command.idempotency_key.value, "request-approval-a")
        self.assertEqual(
            command.actor_scopes,
            (PolicyScope.PLAN_REQUEST,),
        )

    def test_public_approval_loop_persists_and_reads_queue_detail_and_decision(self) -> None:
        self.seed_reviewable_plan()
        approval = CpkServerApprovalService(
            ApprovalCommandService(
                self.unit_of_work,
                clock=lambda: "2026-07-22T10:04:00Z",
                id_factory=self.ids(
                    "approval-a",
                    "action-approval",
                    "decision-a",
                    "action-decision",
                ),
            )
        )
        reads = CpkServerReadService(self.unit_of_work)

        requested = approval.handle(
            RouteRequest(
                surface="http",
                route_id="command.approval.request",
                service_role=ControlPlaneServiceRole.APPROVAL,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "plan_id": "plan-a",
                },
                payload={
                    "session_id": "session-a",
                    "actor_id": "operator-a",
                    "actor_scopes": [PolicyScope.PLAN_REQUEST.value],
                    "idempotency_key": "request-approval-a",
                    "comment": "Please review the deployment.",
                },
            )
        )
        self.assertEqual(requested["request_id"], "approval-a")
        self.assertEqual(requested["state"], "pending")

        pending = reads.handle(
            RouteRequest(
                surface="http",
                route_id="read.pending-approvals",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={"limit": 10},
            )
        )
        self.assertEqual(pending["items"][0]["request_id"], "approval-a")

        detail = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.approval-detail",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "approval_id": "approval-a",
                },
            )
        )
        self.assertEqual(detail["approval"]["request_id"], "approval-a")
        self.assertEqual(detail["plan"]["plan_id"], "plan-a")
        self.assertEqual(detail["plan"]["risk_summary"]["ready_for_execution"], True)

        decided = approval.handle(
            RouteRequest(
                surface="http",
                route_id="command.approval.decide",
                service_role=ControlPlaneServiceRole.APPROVAL,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "approval_id": "approval-a",
                },
                payload={
                    "session_id": "session-a",
                    "actor_id": "manager-a",
                    "actor_scopes": [requested["required_scope"]],
                    "decision": "approved",
                    "idempotency_key": "decide-approval-a",
                    "comment": "Approved.",
                },
                principal=operator_principal(
                    subject_id="manager-a",
                    scopes=(PolicyScope.PLAN_APPROVE,),
                ),
            )
        )
        self.assertEqual(decided["state"], "approved")
        self.assertEqual(decided["request_id"], "approval-a")

    def test_public_deployment_chain_derives_coordinates_replays_and_advances(self) -> None:
        adapter = SucceedingActivityAdapter()
        lifecycle = RunLifecycleCommandService(
            self.unit_of_work,
            clock=lambda: "2026-07-22T10:10:00Z",
            id_factory=GeneratedIds("lifecycle"),
        )
        fold = EffectAttemptFoldService(
            self.unit_of_work,
            id_factory=GeneratedIds("effect-fold"),
        )
        application = CpkServerOperationsApplication(
            cpk_server_services(
                unit_of_work_factory=self.unit_of_work,
                planning=ActivityPlanningCommandService(
                    self.unit_of_work,
                    clock=lambda: "2026-07-22T10:04:00Z",
                    id_factory=GeneratedIds("plan"),
                ),
                workspaces=WorkspaceCommandService(
                    self.unit_of_work,
                    clock=lambda: "2026-07-22T10:00:00Z",
                    id_factory=GeneratedIds("workspace"),
                ),
                products=ProductRegistrationService(self.unit_of_work),
                desired_graphs=DesiredGraphCommandService(
                    self.unit_of_work,
                    clock=lambda: "2026-07-22T10:02:00Z",
                    id_factory=GeneratedIds("desired"),
                ),
                approval=ApprovalCommandService(
                    self.unit_of_work,
                    clock=lambda: "2026-07-22T10:05:00Z",
                    id_factory=GeneratedIds("approval"),
                ),
                admission=ExecutionAdmissionCommandService(
                    self.unit_of_work,
                    clock=lambda: "2026-07-22T10:06:00Z",
                    id_factory=GeneratedIds("admission"),
                ),
                lifecycle=lifecycle,
                operations=OperationCommandService(
                    self.unit_of_work,
                    clock=lambda: "2026-07-22T10:01:00Z",
                    id_factory=GeneratedIds("session"),
                ),
                execution=ExecutionCoordinator(
                    self.unit_of_work,
                    lifecycle=lifecycle,
                    adapter=adapter,
                    start_service=EffectAttemptStartService(
                        self.unit_of_work,
                        id_factory=GeneratedIds("effect-start"),
                    ),
                    fold_service=fold,
                    reconciliation_service=EffectAttemptReconciliationService(
                        self.unit_of_work,
                        _ForbiddenObserver(),
                        fold,
                    ),
                    clock=lambda: "2026-07-22T10:11:00Z",
                    id_factory=GeneratedIds("execution"),
                ),
                advancement=CurrentGraphAdvancementCommandService(
                    self.unit_of_work,
                    clock=lambda: "2026-07-22T10:12:00Z",
                    id_factory=GeneratedIds("advance"),
                ),
                clock=lambda: datetime(2026, 7, 22, 10, 13, tzinfo=timezone.utc),
            )
        )
        product_document = ProductDescriptorCodec().encode_document(
            self.product("hello-server")
        )

        def invoke(
            surface: str,
            route_id: str,
            service_role: ControlPlaneServiceRole,
            *,
            path: dict[str, str] | None = None,
            payload: dict[str, object] | None = None,
            principal: AuthenticatedPrincipal | None = None,
        ) -> dict[str, object]:
            path_parameters = dict(path or {})
            arguments = dict(payload or {})
            if surface == "mcp":
                arguments = {**path_parameters, **arguments}
                path_parameters = {}
            return dict(
                application.handle(
                    RouteRequest(
                        surface=surface,
                        route_id=route_id,
                        service_role=service_role,
                        path_parameters=path_parameters,
                        payload=arguments,
                        principal=principal or operator_principal(),
                    )
                )
            )

        def read_both(
            route_id: str,
            *,
            path: dict[str, str],
            payload: dict[str, object] | None = None,
        ) -> dict[str, object]:
            http = invoke(
                "http",
                route_id,
                ControlPlaneServiceRole.READS,
                path=path,
                payload=payload,
            )
            mcp = invoke(
                "mcp",
                route_id,
                ControlPlaneServiceRole.READS,
                path=path,
                payload=payload,
            )
            self.assertEqual(mcp, http)
            return http

        def assert_replay(
            original: dict[str, object], replay: dict[str, object]
        ) -> None:
            self.assertFalse(original["replayed"])
            self.assertTrue(replay["replayed"])
            self.assertEqual(
                {key: value for key, value in replay.items() if key != "replayed"},
                {key: value for key, value in original.items() if key != "replayed"},
            )

        workspace = invoke(
            "http",
            "command.workspace.create",
            ControlPlaneServiceRole.PLANNING,
            payload={
                "workspace_id": "workspace-a",
                "name": "Workspace A",
                "idempotency_key": "workspace-a",
            },
        )
        workspace_truth = dict(workspace["workspace"])
        current_graph_id = str(workspace_truth["current_graph_id"])
        current_projection_id = str(
            workspace_truth["current_realized_projection_id"]
        )

        invoke(
            "mcp",
            "command.product.import",
            ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": str(workspace_truth["workspace_id"])},
            payload={
                "descriptor_document": json.loads(
                    product_document.content.decode("utf-8")
                ),
                "imported_at": "2026-07-22T10:00:30Z",
                "idempotency_key": "import-product-a",
            },
        )

        prepare_payload = {
            "desired_graph": DEFAULT_GRAPH_CODEC.encode(
                self.graph_from_document(product_document.product)
            ),
            "expected_current": {
                "authored_graph_id": current_graph_id,
                "realized_projection_id": current_projection_id,
            },
            "expected_desired": None,
            "expected_desired_graph_revision": int(
                workspace_truth["desired_graph_revision"]
            ),
            "title": "Initial deployment",
            "idempotency_key": "prepare-a",
        }
        prepared = invoke(
            "http",
            "command.deployment.prepare",
            ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"},
            payload=prepare_payload,
        )
        prepared_replay = invoke(
            "mcp",
            "command.deployment.prepare",
            ControlPlaneServiceRole.PLANNING,
            path={"workspace_id": "workspace-a"},
            payload=prepare_payload,
        )
        self.assertEqual(prepared_replay, prepared)
        self.assertEqual(prepared["status"], "approval-required")
        plan_id = str(prepared["plan_id"])
        approval_request_id = str(prepared["approval_request_id"])

        plan_detail = read_both(
            "read.plan-detail",
            path={"workspace_id": "workspace-a", "plan_id": plan_id},
        )
        plan = dict(plan_detail["plan"])
        session_id = str(plan["session_id"])
        self.assertEqual(plan["base_graph_id"], current_graph_id)
        self.assertEqual(
            plan["base_realized_projection_id"], current_projection_id
        )
        desired_graph_id = str(plan["desired_graph_id"])
        desired_projection_id = str(plan["desired_realized_projection_id"])
        desired_revision = int(plan["desired_graph_revision"])

        approval_detail = read_both(
            "read.approval-detail",
            path={
                "workspace_id": "workspace-a",
                "approval_id": approval_request_id,
            },
        )
        approval = dict(approval_detail["approval"])
        self.assertEqual(approval["request_id"], approval_request_id)
        self.assertEqual(approval["session_id"], session_id)
        self.assertEqual(approval_detail["plan"], plan)
        self.assertEqual(approval["state"], "pending")
        self.assertEqual(
            approval["destructive"],
            bool(dict(plan["risk_summary"])["destructive_count"]),
        )

        session_plans = read_both(
            "read.session-plans",
            path={"workspace_id": "workspace-a", "session_id": session_id},
            payload={"limit": 10},
        )
        session_approvals = read_both(
            "read.session-approvals",
            path={"workspace_id": "workspace-a", "session_id": session_id},
            payload={"limit": 10},
        )
        self.assertEqual(
            [item["plan_id"] for item in session_plans["items"]], [plan_id]
        )
        self.assertEqual(
            [item["request_id"] for item in session_approvals["items"]],
            [approval_request_id],
        )

        decision_payload = {
            "session_id": session_id,
            "decision": "approved",
            "idempotency_key": "approval-decision-a",
        }
        manager = operator_principal(
            subject_id="manager-a",
            scopes=(PolicyScope.PLAN_APPROVE,),
        )
        decided = invoke(
            "mcp",
            "command.approval.decide",
            ControlPlaneServiceRole.APPROVAL,
            path={
                "workspace_id": "workspace-a",
                "approval_id": approval_request_id,
            },
            payload=decision_payload,
            principal=manager,
        )
        decided_replay = invoke(
            "http",
            "command.approval.decide",
            ControlPlaneServiceRole.APPROVAL,
            path={
                "workspace_id": "workspace-a",
                "approval_id": approval_request_id,
            },
            payload=decision_payload,
            principal=manager,
        )
        assert_replay(decided, decided_replay)
        self.assertEqual(decided["scope"], approval["required_scope"])
        self.assertEqual(decided["destructive"], approval["destructive"])

        admission_payload = {
            "session_id": str(approval["session_id"]),
            "approval_request_id": str(approval["request_id"]),
            "idempotency_key": "admit-a",
            "readiness": [],
        }
        admitted = invoke(
            "http",
            "command.deployment.admit",
            ControlPlaneServiceRole.ADMISSION,
            path={"workspace_id": "workspace-a", "plan_id": plan_id},
            payload=admission_payload,
        )
        admitted_replay = invoke(
            "mcp",
            "command.deployment.admit",
            ControlPlaneServiceRole.ADMISSION,
            path={"workspace_id": "workspace-a", "plan_id": plan_id},
            payload=admission_payload,
        )
        assert_replay(admitted, admitted_replay)
        request_id = str(admitted["execution_request_id"])

        worker = worker_principal()
        claim_payload = {
            "lease_duration_seconds": 1800,
            "idempotency_key": "claim-a",
        }
        claimed = invoke(
            "mcp",
            "command.run.claim",
            ControlPlaneServiceRole.LIFECYCLE,
            path={"workspace_id": "workspace-a", "run_id": request_id},
            payload=claim_payload,
            principal=worker,
        )
        claimed_replay = invoke(
            "http",
            "command.run.claim",
            ControlPlaneServiceRole.LIFECYCLE,
            path={"workspace_id": "workspace-a", "run_id": request_id},
            payload=claim_payload,
            principal=worker,
        )
        assert_replay(claimed, claimed_replay)
        run_id = str(claimed["run_id"])
        claim_generation = int(claimed["claim_generation"])

        start_payload = {
            "claim_generation": claim_generation,
            "idempotency_key": "start-a",
        }
        started = invoke(
            "http",
            "command.run.start",
            ControlPlaneServiceRole.EXECUTION,
            path={"workspace_id": "workspace-a", "run_id": run_id},
            payload=start_payload,
            principal=worker,
        )
        started_replay = invoke(
            "mcp",
            "command.run.start",
            ControlPlaneServiceRole.EXECUTION,
            path={"workspace_id": "workspace-a", "run_id": run_id},
            payload=start_payload,
            principal=worker,
        )
        assert_replay(started, started_replay)

        plan_runs = read_both(
            "read.plan-runs",
            path={"workspace_id": "workspace-a", "plan_id": plan_id},
            payload={"limit": 100},
        )
        self.assertEqual([item["run_id"] for item in plan_runs["items"]], [run_id])

        terminal = None
        for ordinal in range(1, 16):
            execute_payload = {
                "claim_generation": claim_generation,
                "idempotency_key": f"execute-{ordinal}",
                "max_effects": 1,
            }
            surface = "mcp" if ordinal % 2 else "http"
            replay_surface = "http" if surface == "mcp" else "mcp"
            executed = invoke(
                surface,
                "command.deployment.execute",
                ControlPlaneServiceRole.EXECUTION,
                path={"workspace_id": "workspace-a", "run_id": run_id},
                payload=execute_payload,
                principal=worker,
            )
            status = str(executed["coordinator_status"])
            if status not in {"progressed", "completed"}:
                self.assertIn(
                    status,
                    {"in-flight", "uncertain", "blocked", "failed", "unsupported"},
                )
                stopped_current = read_both(
                    "read.current-graph",
                    path={"workspace_id": "workspace-a"},
                )
                self.assertEqual(stopped_current["graph_id"], current_graph_id)
                terminal = executed
                break

            activities_after_execute = tuple(adapter.activities)
            events_after_execute = read_both(
                "read.run-events",
                path={"workspace_id": "workspace-a", "run_id": run_id},
                payload={"limit": 100},
            )
            replay = invoke(
                replay_surface,
                "command.deployment.execute",
                ControlPlaneServiceRole.EXECUTION,
                path={"workspace_id": "workspace-a", "run_id": run_id},
                payload=execute_payload,
                principal=worker,
            )
            events_after_replay = read_both(
                "read.run-events",
                path={"workspace_id": "workspace-a", "run_id": run_id},
                payload={"limit": 100},
            )
            self.assertEqual(
                (replay, tuple(adapter.activities), events_after_replay),
                (executed, activities_after_execute, events_after_execute),
            )
            if status == "completed":
                terminal = executed
                break

            before_advance = read_both(
                "read.current-graph",
                path={"workspace_id": "workspace-a"},
            )
            self.assertEqual(before_advance["graph_id"], current_graph_id)

        self.assertIsNotNone(terminal)
        self.assertEqual(terminal["coordinator_status"], "completed")
        self.assertEqual(terminal["run_status"], "succeeded")

        advance_payload = {
            "plan_id": plan_id,
            "expected_current_graph_id": current_graph_id,
            "expected_current_realized_projection_id": current_projection_id,
            "desired_graph_id": desired_graph_id,
            "desired_realized_projection_id": desired_projection_id,
            "expected_desired_graph_revision": desired_revision,
            "claim_generation": claim_generation,
            "idempotency_key": "advance-a",
        }
        advanced = invoke(
            "http",
            "command.graph.advance-current",
            ControlPlaneServiceRole.LIFECYCLE,
            path={"workspace_id": "workspace-a", "run_id": run_id},
            payload=advance_payload,
            principal=worker,
        )
        advanced_mcp = invoke(
            "mcp",
            "command.graph.advance-current",
            ControlPlaneServiceRole.LIFECYCLE,
            path={"workspace_id": "workspace-a", "run_id": run_id},
            payload=advance_payload,
            principal=worker,
        )
        self.assertEqual(advanced["from_graph_id"], current_graph_id)
        self.assertEqual(advanced["to_graph_id"], desired_graph_id)
        self.assertEqual(
            advanced["from_realized_projection_id"],
            current_projection_id,
        )
        self.assertEqual(
            advanced["to_realized_projection_id"],
            desired_projection_id,
        )
        self.assertEqual(advanced["desired_graph_revision"], desired_revision)
        self.assertTrue(advanced_mcp["replayed"])
        self.assertEqual(
            advanced_mcp["to_realized_projection_id"],
            advanced["to_realized_projection_id"],
        )

        current = read_both(
            "read.current-graph",
            path={"workspace_id": "workspace-a"},
        )
        self.assertEqual(current["graph_id"], desired_graph_id)
        self.assertEqual(current["authored_graph_id"], desired_graph_id)
        self.assertEqual(
            current["realized_projection_id"],
            desired_projection_id,
        )
        completed_runs = read_both(
            "read.plan-runs",
            path={"workspace_id": "workspace-a", "plan_id": plan_id},
            payload={"limit": 100},
        )
        completed_events = read_both(
            "read.run-events",
            path={"workspace_id": "workspace-a", "run_id": run_id},
            payload={"limit": 100},
        )
        self.assertEqual(len(completed_runs["items"]), 1)
        self.assertEqual(completed_runs["items"][0]["status"], "succeeded")
        event_ids = [item["event_id"] for item in completed_events["items"]]
        self.assertEqual(len(event_ids), len(set(event_ids)))
        self.assertEqual(len(adapter.activities), len(set(adapter.activities)))

    def test_unsupported_services_fail_closed_until_extracted(self) -> None:
        service = CpkServerUnsupportedService(ControlPlaneServiceRole.RECOVERY)

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="mcp",
                    route_id="command.recovery.decide",
                    service_role=ControlPlaneServiceRole.RECOVERY,
                    path_parameters={"workspace_id": "workspace-a", "run_id": "run-a"},
                    payload={"actor_scopes": [PolicyScope.EXECUTION_OPERATE.value]},
                    principal=worker_principal(),
                )
            )

        self.assertEqual(raised.exception.status, 501)
        self.assertIn("not implemented", raised.exception.message)

    def test_image_pull_authority_route_requires_service_and_idempotency_key(self) -> None:
        service = CpkServerPlanningService(RecordingService())

        with self.assertRaises(CpkServerApplicationError) as not_configured:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.image-pull-authority.register",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "registry": "ghcr.io",
                        "credential_reference": "secret://docker-config/ghcr.io",
                        "actor_id": "operator-a",
                        "admitted_at": "2026-07-22T10:01:30Z",
                        "idempotency_key": "pull-authority-a",
                    },
                )
            )
        self.assertEqual(not_configured.exception.status, 501)

        service = CpkServerPlanningService(
            RecordingService(),
            image_pull_authorities=ImagePullAuthorityRegistrationService(
                self.unit_of_work
            ),
        )
        with self.assertRaises(CpkServerApplicationError) as missing_key:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.image-pull-authority.register",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "registry": "ghcr.io",
                        "credential_reference": "secret://docker-config/ghcr.io",
                        "actor_id": "operator-a",
                        "admitted_at": "2026-07-22T10:01:30Z",
                    },
                )
            )
        self.assertEqual(missing_key.exception.status, 400)
        self.assertIn("idempotency_key", missing_key.exception.message)

    def test_runtime_authority_routes_enforce_focused_scopes_and_redact_detail(self) -> None:
        self.seed_workspace()
        planning = CpkServerPlanningService(
            RecordingService(),
            runtime_authorities=RuntimeAuthorityRegistrationService(self.unit_of_work),
        )
        reads = CpkServerReadService(self.unit_of_work)

        with self.assertRaises(CpkServerApplicationError) as missing_register_scope:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.runtime-authority.register",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "authority_ref": "remote-docker",
                        "runtime_kind": "docker",
                        "authority": {
                            "kind": "remote-docker-tls",
                            "endpoint": "tcp://mac-mini.local:2376",
                            "ca_certificate": "secret://docker/ca",
                            "client_certificate": "secret://docker/cert",
                            "client_key": "secret://docker/key",
                        },
                        "actor_id": "operator-a",
                        "actor_scopes": [PolicyScope.PLAN_EXECUTE.value],
                        "admitted_at": "2026-07-22T10:01:30Z",
                        "idempotency_key": "runtime-authority-a",
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.PLAN_EXECUTE,)
                    ),
                )
            )
        self.assertEqual(missing_register_scope.exception.status, 403)
        self.assertIn("runtime-authority:register", missing_register_scope.exception.message)

        registered = planning.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.runtime-authority.register",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "authority_ref": "remote-docker",
                    "runtime_kind": "docker",
                    "authority": {
                        "kind": "remote-docker-tls",
                        "endpoint": "tcp://mac-mini.local:2376",
                        "ca_certificate": "secret://docker/ca",
                        "client_certificate": "secret://docker/cert",
                        "client_key": "secret://docker/key",
                    },
                    "actor_id": "operator-a",
                    "actor_scopes": [PolicyScope.RUNTIME_AUTHORITY_REGISTER.value],
                    "admitted_at": "2026-07-22T10:01:30Z",
                    "idempotency_key": "runtime-authority-a",
                },
            )
        )

        self.assertEqual(registered["workspace_id"], "workspace-a")
        self.assertEqual(registered["authority_ref"], "remote-docker")
        self.assertEqual(registered["authority"]["endpoint"], "<redacted>")
        self.assertNotIn("mac-mini.local", repr(registered))
        self.assertNotIn("2376", repr(registered))

        with self.assertRaises(CpkServerApplicationError) as missing_read_scope:
            reads.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.runtime-authorities",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={},
                    principal=operator_principal(
                        scopes=(PolicyScope.PLAN_EXECUTE,)
                    ),
                )
            )
        self.assertEqual(missing_read_scope.exception.status, 403)
        self.assertIn("runtime-authority:read", missing_read_scope.exception.message)

        listed = reads.handle(
            RouteRequest(
                surface="http",
                route_id="read.runtime-authorities",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={},
            )
        )
        self.assertEqual(listed["items"][0]["authority_ref"], "remote-docker")
        self.assertNotIn("mac-mini.local", repr(listed))

        detail = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.runtime-authority-detail",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "authority_ref": "remote-docker",
                    "actor_scopes": [PolicyScope.RUNTIME_AUTHORITY_READ.value],
                },
            )
        )
        self.assertEqual(
            detail["runtime_authority"]["authority"]["endpoint"],
            "<redacted>",
        )
        self.assertNotIn("mac-mini.local", repr(detail))

        delivery_payload = {
            "authority_ref": {"reference_id": "remote-docker"},
            "delivery_kind": "remote-docker-tls-secret-files",
            "secret_references": [
                {
                    "label": "ca-cert",
                    "reference_id": "secret://docker/ca",
                },
                {
                    "label": "client-cert",
                    "reference_id": "secret://docker/cert",
                },
                {
                    "label": "client-key",
                    "reference_id": "secret://docker/key",
                },
            ],
        }
        with self.assertRaises(CpkServerApplicationError) as missing_delivery_scope:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.runtime-authority-delivery.register",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "delivery": delivery_payload,
                        "actor_id": "operator-a",
                        "actor_scopes": [PolicyScope.RUNTIME_AUTHORITY_REGISTER.value],
                        "admitted_at": "2026-07-22T10:02:00Z",
                        "idempotency_key": "runtime-authority-delivery-a",
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.RUNTIME_AUTHORITY_REGISTER,)
                    ),
                )
            )
        self.assertEqual(missing_delivery_scope.exception.status, 403)
        self.assertIn(
            "runtime-authority-delivery:register",
            missing_delivery_scope.exception.message,
        )

        delivery = planning.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.runtime-authority-delivery.register",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "delivery": delivery_payload,
                    "actor_id": "operator-a",
                    "actor_scopes": [
                        PolicyScope.RUNTIME_AUTHORITY_DELIVERY_REGISTER.value
                    ],
                    "admitted_at": "2026-07-22T10:02:00Z",
                    "idempotency_key": "runtime-authority-delivery-a",
                },
            )
        )
        self.assertEqual(delivery["workspace_id"], "workspace-a")
        self.assertEqual(delivery["authority_ref"], "remote-docker")
        self.assertEqual(delivery["delivery_kind"], "remote-docker-tls-secret-files")
        self.assertNotIn("mac-mini.local", repr(delivery))
        self.assertNotIn("PRIVATE KEY", repr(delivery))

        listed_deliveries = reads.handle(
            RouteRequest(
                surface="http",
                route_id="read.runtime-authority-deliveries",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={},
            )
        )
        self.assertEqual(
            listed_deliveries["items"][0]["delivery"]["secret_references"],
            "<redacted>",
        )
        self.assertNotIn("secret://docker/key", repr(listed_deliveries))

        delivery_detail = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.runtime-authority-delivery-detail",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "authority_ref": "remote-docker",
                    "actor_scopes": [
                        PolicyScope.RUNTIME_AUTHORITY_DELIVERY_READ.value
                    ],
                },
            )
        )
        self.assertEqual(
            delivery_detail["runtime_authority_delivery"]["authority_ref"],
            "remote-docker",
        )

        with self.assertRaises(CpkServerApplicationError) as missing_delivery_revoke:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.runtime-authority-delivery.revoke",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "authority_ref": "remote-docker",
                    },
                    payload={
                        "actor_scopes": [
                            PolicyScope.RUNTIME_AUTHORITY_DELIVERY_REGISTER.value
                        ],
                        "idempotency_key": "revoke-runtime-authority-delivery-a",
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.RUNTIME_AUTHORITY_DELIVERY_REGISTER,)
                    ),
                )
            )
        self.assertEqual(missing_delivery_revoke.exception.status, 403)
        self.assertIn(
            "runtime-authority-delivery:revoke",
            missing_delivery_revoke.exception.message,
        )

        revoked_delivery = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.runtime-authority-delivery.revoke",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "authority_ref": "remote-docker",
                },
                payload={
                    "actor_scopes": [
                        PolicyScope.RUNTIME_AUTHORITY_DELIVERY_REVOKE.value
                    ],
                    "idempotency_key": "revoke-runtime-authority-delivery-a",
                },
            )
        )
        self.assertEqual(revoked_delivery["status"], "revoked")

        with self.assertRaises(CpkServerApplicationError) as missing_revoke_scope:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.runtime-authority.revoke",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "authority_ref": "remote-docker",
                    },
                    payload={
                        "actor_scopes": [PolicyScope.RUNTIME_AUTHORITY_REGISTER.value],
                        "idempotency_key": "revoke-runtime-authority-a",
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.RUNTIME_AUTHORITY_REGISTER,)
                    ),
                )
            )
        self.assertEqual(missing_revoke_scope.exception.status, 403)
        self.assertIn("runtime-authority:revoke", missing_revoke_scope.exception.message)

        revoked = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.runtime-authority.revoke",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "authority_ref": "remote-docker",
                },
                payload={
                    "actor_scopes": [PolicyScope.RUNTIME_AUTHORITY_REVOKE.value],
                    "idempotency_key": "revoke-runtime-authority-a",
                },
            )
        )
        self.assertEqual(revoked["status"], "revoked")

    def test_secret_provider_routes_use_trusted_context_and_public_references(
        self,
    ) -> None:
        self.seed_workspace()
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.workspaces.create(
                WorkspaceRecord("workspace-b", "Workspace B")
            )
            unit_of_work.commit()
        secret_providers = SecretProviderRegistrationService(self.unit_of_work)
        planning = CpkServerPlanningService(
            RecordingService(),
            secret_providers=secret_providers,
        )
        reads = CpkServerReadService(self.unit_of_work)
        provider_payload = {
            "workspace_id": "workspace-a",
            "provider_id": "workspace-secrets",
            "provider_kind": "control-plane-kit-secrets",
            "display_name": "Workspace secrets",
            "endpoint_reference": "workspace-secrets",
            "credential_reference": "secret://bootstrap/provider/client-token",
            "allowed_reference_prefixes": [
                "secret://workspace-secrets/workspace-a"
            ],
            "allowed_intents": [
                "application.control-token",
                "postgres.password",
            ],
            "admitted_at": "2026-07-30T12:00:00Z",
            "idempotency_key": "provider-a",
            "actor_id": "forged-actor",
            "actor_scopes": [scope.value for scope in PolicyScope],
            "metadata": {"environment": "test"},
        }

        unrelated_scopes = (
            PolicyScope.SECRET_PROVIDER_READ,
            PolicyScope.SECRET_PROVIDER_USE,
            PolicyScope.SECRET_PROVIDER_REVOKE,
            PolicyScope.RUNTIME_AUTHORITY_REGISTER,
            PolicyScope.INGRESS_AUTHORITY_REGISTER,
            PolicyScope.EXECUTION_OPERATE,
        )
        for scope in unrelated_scopes:
            with self.assertRaises(CpkServerApplicationError) as denied:
                planning.handle(
                    RouteRequest(
                        surface="http",
                        route_id="command.secret-provider.register",
                        service_role=ControlPlaneServiceRole.PLANNING,
                        path_parameters={"workspace_id": "workspace-a"},
                        payload=provider_payload,
                        principal=operator_principal(scopes=(scope,)),
                    )
                )
            self.assertEqual(denied.exception.status, 403)

        provider = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.secret-provider.register",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={"workspace_id": "workspace-a"},
                payload=provider_payload,
                principal=operator_principal(
                    subject_id="trusted-operator",
                    scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,),
                ),
            )
        )
        self.assertEqual(provider["admitted_by"], "trusted-operator")
        self.assertEqual(provider["endpoint_reference"], "workspace-secrets")
        self.assertEqual(
            provider["credential_reference"],
            "secret://bootstrap/provider/client-token",
        )
        provider_registration_id = str(provider["registration_id"])

        with self.assertRaises(CpkServerApplicationError) as register_cannot_read:
            reads.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.secret-providers",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={},
                    principal=operator_principal(
                        scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,)
                    ),
                )
            )
        self.assertEqual(register_cannot_read.exception.status, 403)

        listed_providers = reads.handle(
            RouteRequest(
                surface="http",
                route_id="read.secret-providers",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={},
                principal=operator_principal(
                    scopes=(PolicyScope.SECRET_PROVIDER_READ,)
                ),
            )
        )
        self.assertEqual(len(listed_providers["items"]), 1)
        self.assertEqual(
            listed_providers["items"][0]["credential_reference"],
            "secret://bootstrap/provider/client-token",
        )

        provider_detail = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.secret-provider-detail",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "provider_id": "workspace-secrets",
                },
                principal=operator_principal(
                    scopes=(PolicyScope.SECRET_PROVIDER_READ,)
                ),
            )
        )
        self.assertEqual(
            provider_detail["secret_provider"]["registration_id"],
            provider_registration_id,
        )

        reference = planning.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.secret-reference.register",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "reference": (
                        "secret://workspace-secrets/workspace-a/postgres/password"
                    ),
                    "provider_registration_id": provider_registration_id,
                    "allowed_intents": ["postgres.password"],
                    "admitted_at": "2026-07-30T12:01:00Z",
                    "idempotency_key": "reference-a",
                    "actor_id": "forged-actor",
                    "actor_scopes": [scope.value for scope in PolicyScope],
                    "metadata": {"purpose": "postgres"},
                },
                principal=operator_principal(
                    subject_id="trusted-operator",
                    scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,),
                ),
            )
        )
        self.assertEqual(reference["admitted_by"], "trusted-operator")
        reference_registration_id = str(reference["registration_id"])

        listed_references = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.secret-references",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={"workspace_id": "workspace-a"},
                principal=operator_principal(
                    scopes=(PolicyScope.SECRET_PROVIDER_READ,)
                ),
            )
        )
        self.assertEqual(
            listed_references["items"][0]["reference_id"],
            "secret://workspace-secrets/workspace-a/postgres/password",
        )
        reference_detail = reads.handle(
            RouteRequest(
                surface="http",
                route_id="read.secret-reference-detail",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "registration_id": reference_registration_id,
                },
                payload={},
                principal=operator_principal(
                    scopes=(PolicyScope.SECRET_PROVIDER_READ,)
                ),
            )
        )
        self.assertEqual(
            reference_detail["secret_reference"]["provider_registration_id"],
            provider_registration_id,
        )

        with self.assertRaises(CpkServerApplicationError) as cross_workspace:
            reads.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.secret-reference-detail",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={
                        "workspace_id": "workspace-b",
                        "registration_id": reference_registration_id,
                    },
                    payload={},
                    principal=operator_principal(
                        workspace_ids=("workspace-b",),
                        scopes=(PolicyScope.SECRET_PROVIDER_READ,),
                    ),
                )
            )
        self.assertEqual(cross_workspace.exception.status, 404)
        self.assertNotIn(reference_registration_id, cross_workspace.exception.message)

        with self.assertRaises(CpkServerApplicationError) as read_cannot_revoke:
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.secret-reference.revoke",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "registration_id": reference_registration_id,
                    },
                    payload={
                        "revoked_at": "2026-07-30T12:02:00Z",
                        "idempotency_key": "revoke-reference-a",
                    },
                    principal=operator_principal(
                        scopes=(PolicyScope.SECRET_PROVIDER_READ,)
                    ),
                )
            )
        self.assertEqual(read_cannot_revoke.exception.status, 403)

        revoked_reference = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.secret-reference.revoke",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "registration_id": reference_registration_id,
                },
                payload={
                    "revoked_at": "2026-07-30T12:02:00Z",
                    "idempotency_key": "revoke-reference-a",
                },
                principal=operator_principal(
                    subject_id="trusted-revoker",
                    scopes=(PolicyScope.SECRET_PROVIDER_REVOKE,),
                ),
            )
        )
        self.assertEqual(revoked_reference["revoked_by"], "trusted-revoker")

        revoked_provider = planning.handle(
            RouteRequest(
                surface="mcp",
                route_id="command.secret-provider.revoke",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "provider_id": "workspace-secrets",
                    "revoked_at": "2026-07-30T12:03:00Z",
                    "idempotency_key": "revoke-provider-a",
                },
                principal=operator_principal(
                    subject_id="trusted-revoker",
                    scopes=(PolicyScope.SECRET_PROVIDER_REVOKE,),
                ),
            )
        )
        self.assertEqual(revoked_provider["status"], "revoked")
        self.assertEqual(revoked_provider["revoked_by"], "trusted-revoker")
        leaked = repr(
            (
                provider,
                listed_providers,
                provider_detail,
                reference,
                listed_references,
                reference_detail,
                revoked_reference,
                revoked_provider,
            )
        ).lower()
        for forbidden in (
            "https://secrets.internal",
            "raw-provider-token",
            "plaintext",
            "ciphertext",
            "bearer ",
        ):
            self.assertNotIn(forbidden, leaked)

    def test_delegation_key_routes_drive_overlap_through_http_and_mcp(self) -> None:
        self.seed_workspace()
        planning = CpkServerPlanningService(
            RecordingService(),
            secret_providers=SecretProviderRegistrationService(self.unit_of_work),
            delegation_signing_keys=DelegationSigningKeyRegistrationService(
                self.unit_of_work
            ),
        )
        reads = CpkServerReadService(self.unit_of_work)
        register_principal = operator_principal(
            subject_id="security-operator",
            scopes=(
                PolicyScope.SECRET_PROVIDER_REGISTER,
                PolicyScope.DELEGATION_KEY_REGISTER,
                PolicyScope.DELEGATION_KEY_ACTIVATE,
                PolicyScope.DELEGATION_KEY_RETIRE,
            ),
        )
        provider = planning.handle(
            RouteRequest(
                surface="http",
                route_id="command.secret-provider.register",
                service_role=ControlPlaneServiceRole.PLANNING,
                path_parameters={"workspace_id": "workspace-a"},
                payload={
                    "provider_id": "delegation-secrets",
                    "provider_kind": "control-plane-kit-secrets",
                    "display_name": "Delegation secrets",
                    "endpoint_reference": "delegation-secrets",
                    "credential_reference": "secret://bootstrap/provider/client-token",
                    "allowed_reference_prefixes": [
                        "secret://delegation-secrets/workspace-a"
                    ],
                    "allowed_intents": ["gateway.probe-signing-key"],
                    "admitted_at": "2026-08-01T10:00:00Z",
                    "idempotency_key": "provider-delegation",
                },
                principal=register_principal,
            )
        )
        for key_id in ("key-a", "key-b"):
            planning.handle(
                RouteRequest(
                    surface="mcp",
                    route_id="command.secret-reference.register",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={},
                    payload={
                        "workspace_id": "workspace-a",
                        "reference": (
                            f"secret://delegation-secrets/workspace-a/{key_id}"
                        ),
                        "provider_registration_id": provider["registration_id"],
                        "allowed_intents": ["gateway.probe-signing-key"],
                        "admitted_at": "2026-08-01T10:01:00Z",
                        "idempotency_key": f"reference-{key_id}",
                    },
                    principal=register_principal,
                )
            )

        public_keys = {
            "key-a": """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa=
-----END PUBLIC KEY-----
""",
            "key-b": """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb=
-----END PUBLIC KEY-----
""",
        }
        for surface, key_id in (("http", "key-a"), ("mcp", "key-b")):
            registered = planning.handle(
                RouteRequest(
                    surface=surface,
                    route_id="command.delegation-key.register",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "purpose": "gateway-probe",
                        "issuer": "cpk-server-a",
                        "key_id": key_id,
                        "algorithm": "ed25519",
                        "public_key_pem": public_keys[key_id],
                        "private_key_reference": (
                            f"secret://delegation-secrets/workspace-a/{key_id}"
                        ),
                        "admitted_at": "2026-08-01T10:02:00Z",
                        "idempotency_key": f"register-{key_id}",
                    },
                    principal=register_principal,
                )
            )
            self.assertEqual(registered["admitted_by"], "security-operator")
            self.assertNotIn("PUBLIC KEY", str(registered))

        for key_id, activated_at in (
            ("key-a", "2026-08-01T10:03:00Z"),
            ("key-b", "2026-08-01T10:04:00Z"),
        ):
            planning.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.delegation-key.activate",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={
                        "workspace_id": "workspace-a",
                        "issuer": "cpk-server-a",
                        "key_id": key_id,
                    },
                    payload={
                        "activated_at": activated_at,
                        "idempotency_key": f"activate-{key_id}",
                    },
                    principal=register_principal,
                )
            )

        read_principal = operator_principal(
            scopes=(PolicyScope.DELEGATION_KEY_READ,)
        )
        listed = reads.handle(
            RouteRequest(
                surface="http",
                route_id="read.delegation-keys",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={"workspace_id": "workspace-a"},
                payload={},
                principal=read_principal,
            )
        )
        self.assertEqual(
            {item["key_id"]: item["status"] for item in listed["items"]},
            {"key-a": "verify-only", "key-b": "active"},
        )
        listed_mcp = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.delegation-keys",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={"workspace_id": "workspace-a"},
                principal=read_principal,
            )
        )
        self.assertEqual(listed_mcp, listed)
        for rendered in (repr(listed), repr(listed_mcp)):
            self.assertNotIn("secret://delegation-secrets", rendered)
            self.assertNotIn("BEGIN PUBLIC KEY", rendered)
            self.assertNotIn("private_key_reference", rendered)
        configuration = reads.handle(
            RouteRequest(
                surface="mcp",
                route_id="read.gateway-verifier-configuration",
                service_role=ControlPlaneServiceRole.READS,
                path_parameters={},
                payload={
                    "workspace_id": "workspace-a",
                    "gateway_node_id": "gateway-renamed",
                },
                principal=read_principal,
            )
        )["gateway_verifier_configuration"]
        self.assertEqual(
            configuration["audience"],
            "gateway:workspace-a:gateway-renamed",
        )
        self.assertEqual(
            [value["key_id"] for value in configuration["public_keys"]],
            ["key-a", "key-b"],
        )
        self.assertNotIn("private_key_reference", str(configuration))

        with self.assertRaises(CpkServerApplicationError) as denied:
            reads.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.delegation-keys",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={},
                    principal=operator_principal(
                        scopes=(PolicyScope.DELEGATION_KEY_REGISTER,)
                    ),
                )
            )
        self.assertEqual(denied.exception.status, 403)

    def test_secret_provider_payload_rejects_raw_endpoint_and_secret_material(
        self,
    ) -> None:
        self.seed_workspace()
        planning = CpkServerPlanningService(
            RecordingService(),
            secret_providers=SecretProviderRegistrationService(self.unit_of_work),
        )
        base = {
            "provider_id": "workspace-secrets",
            "provider_kind": "control-plane-kit-secrets",
            "display_name": "Workspace secrets",
            "endpoint_reference": "workspace-secrets",
            "credential_reference": "secret://bootstrap/provider/client-token",
            "allowed_reference_prefixes": [
                "secret://workspace-secrets/workspace-a"
            ],
            "allowed_intents": ["postgres.password"],
            "admitted_at": "2026-07-30T12:00:00Z",
            "idempotency_key": "provider-a",
        }
        for changed in (
            {"endpoint_reference": "https://secrets.internal"},
            {"credential_reference": "raw-provider-token"},
            {"metadata": {"api_token": "raw-provider-token"}},
            {"metadata": {"note": "Bearer raw-provider-token"}},
        ):
            with self.assertRaises(CpkServerApplicationError) as rejected:
                planning.handle(
                    RouteRequest(
                        surface="http",
                        route_id="command.secret-provider.register",
                        service_role=ControlPlaneServiceRole.PLANNING,
                        path_parameters={"workspace_id": "workspace-a"},
                        payload={**base, **changed},
                        principal=operator_principal(
                            scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,)
                        ),
                    )
                )
            self.assertEqual(rejected.exception.status, 400)
            rendered = repr(rejected.exception.descriptor()).lower()
            self.assertNotIn("https://secrets.internal", rendered)
            self.assertNotIn("raw-provider-token", rendered)

    def test_product_import_requires_public_command_idempotency_key(self) -> None:
        product_document = ProductDescriptorCodec().encode_document(
            self.product("hello-server")
        )
        service = CpkServerPlanningService(
            RecordingService(),
            products=ProductRegistrationService(self.unit_of_work),
        )

        with self.assertRaises(CpkServerApplicationError) as raised:
            service.handle(
                RouteRequest(
                    surface="http",
                    route_id="command.product.import",
                    service_role=ControlPlaneServiceRole.PLANNING,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={
                        "descriptor_document": json.loads(
                            product_document.content.decode("utf-8")
                        ),
                        "actor_id": "operator-a",
                        "imported_at": "2026-07-22T10:02:00Z",
                    },
                )
            )

        self.assertEqual(raised.exception.status, 400)
        self.assertIn("idempotency_key", raised.exception.message)

    def ids(self, *values: str):
        remaining = list(values)

        def next_id() -> str:
            if not remaining:
                raise AssertionError("id factory exhausted")
            return remaining.pop(0)

        return next_id

    def product(
        self,
        name: str,
        *,
        digest: str = "sha256:" + "b" * 64,
    ) -> ContainerServerProduct:
        return ContainerServerProduct(
            identity=ProductIdentity("cpk-servers", name, 1),
            image=OciImageReference(
                "ghcr.io",
                f"openj92/control-plane-kit-servers/{name}",
                digest,
                tag="v1",
            ),
            runtime_contract=ProductRuntimeContract(
                sockets=BlockSockets(providers=(ProviderSocket("http", Protocol.HTTP),))
            ),
            display_name=name,
            description="Server product used for cpk-server adapter tests.",
        )

    def graph_from_document(self, product: ContainerServerProduct) -> DeploymentGraph:
        block = instantiate_product(product, "app", ProductInstanceConfiguration())
        return compile_topology(
            DeploymentTopology("desired", DockerRuntime(children=(block,)))
        )

    def test_payload_actor_fields_cannot_change_trusted_command_authority(self) -> None:
        recording = RecordingService()
        service = CpkServerApprovalService(recording)

        service.handle(
            RouteRequest(
                surface="http",
                route_id="command.approval.decide",
                service_role=ControlPlaneServiceRole.APPROVAL,
                path_parameters={
                    "workspace_id": "workspace-a",
                    "approval_id": "approval-a",
                },
                payload={
                    "session_id": "session-a",
                    "actor_id": "forged-operator",
                    "actor_scopes": [PolicyScope.INSTANCE_WORKSPACE_READ.value, 17],
                    "decision": "approved",
                    "idempotency_key": "approval-a",
                },
                principal=operator_principal(
                    subject_id="trusted-manager",
                    scopes=(PolicyScope.PLAN_APPROVE,),
                ),
            )
        )

        command = recording.commands[0]
        self.assertEqual(command.actor_id, "trusted-manager")
        self.assertEqual(command.actor_scopes, (PolicyScope.PLAN_APPROVE,))

    def test_application_boundary_requires_one_service_for_every_role(self) -> None:
        services = {
            role: CpkServerUnsupportedService(role) for role in ControlPlaneServiceRole
        }
        application = CpkServerOperationsApplication(services)

        with self.assertRaises(CpkServerApplicationError) as raised:
            application.handle(
                RouteRequest(
                    surface="http",
                    route_id="read.workspace",
                    service_role=ControlPlaneServiceRole.READS,
                    path_parameters={"workspace_id": "workspace-a"},
                    payload={},
                )
            )

        self.assertEqual(raised.exception.status, 501)


class WorkspaceLeaseRenewalRouteTests(unittest.TestCase):
    """Check route authority and argument framing before any durable access."""

    def setUp(self):
        services = cpk_server_services(
            unit_of_work_factory=self.unexpected_store,
            planning=None, approval=None, admission=None, lifecycle=None, execution=None,
        )
        self.app = CpkServerOperationsApplication(services)
        self.confirm = RouteRequest(
            "mcp", "command.execution-lease-renewal.confirm", ControlPlaneServiceRole.RECOVERY,
            {}, {"workspace_id": "workspace-a", "run_id": "run-a",
                 "proposal_fingerprint": "a" * 64, "idempotency_key": "decision-a"},
            operator_principal(scopes=(PolicyScope.RECOVERY_RENEW_CLAIM,)),
        )

    def unexpected_store(self):
        self.fail("a refused request reached the database")

    def assert_status(self, request, status):
        with self.assertRaises(CpkServerApplicationError) as raised:
            self.app.handle(request)
        self.assertEqual(raised.exception.status, status)

    def test_execution_permission_cannot_confirm_and_workers_cannot_confirm(self):
        for principal in (
            operator_principal(scopes=(PolicyScope.EXECUTION_OPERATE,)),
            worker_principal(scopes=(PolicyScope.RECOVERY_RENEW_CLAIM,)),
            operator_principal(workspace_ids=("workspace-b",)),
        ):
            with self.subTest(principal=principal.identity.kind):
                self.assert_status(replace(self.confirm, principal=principal), 403)

    def test_disabled_installation_cannot_confirm(self):
        self.assert_status(self.confirm, 503)

    def test_preview_and_receipt_require_workspace_read(self):
        for route_id, extra in (
            ("read.execution-lease-renewal", {}),
            ("read.execution-lease-renewal-receipt", {"action_id": "action-a"}),
        ):
            request = replace(self.confirm, route_id=route_id, service_role=ControlPlaneServiceRole.READS,
                payload={"workspace_id": "workspace-a", "run_id": "run-a", **extra})
            with self.subTest(route=route_id):
                self.assert_status(request, 403)
                self.assert_status(replace(request, principal=operator_principal(
                    scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,))), 503)

    def test_receipt_and_idempotency_key_use_their_own_byte_bounds(self):
        receipt = replace(self.confirm, route_id="read.execution-lease-renewal-receipt",
            service_role=ControlPlaneServiceRole.READS,
            principal=operator_principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)))
        for size, expected in ((512, 503), (513, 400)):
            with self.subTest(action_id_bytes=size):
                self.assert_status(replace(receipt, payload={"workspace_id": "workspace-a",
                    "run_id": "run-a", "action_id": "r" * size}), expected)
        for size, expected in ((200, 503), (201, 400)):
            with self.subTest(idempotency_key_bytes=size):
                self.assert_status(replace(self.confirm, payload={**self.confirm.payload,
                    "idempotency_key": "k" * size}), expected)

    def test_closed_envelope_rejects_forged_fields_and_ambiguous_ids(self):
        for request in (
            replace(self.confirm, payload={**self.confirm.payload, "authority": "admin"}),
            replace(self.confirm, payload={**self.confirm.payload, "lease_duration_seconds": 3600}),
            replace(self.confirm, payload={**self.confirm.payload, "proposal_fingerprint": "invalid"}),
            replace(self.confirm, surface="http", path_parameters={"workspace_id": "workspace-a",
                "run_id": "run-b"}),
        ):
            with self.subTest(surface=request.surface, names=tuple(request.payload)):
                self.assert_status(request, 400)


if __name__ == "__main__":
    unittest.main()


class CurrentHealthRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        class ObservationService:
            async def observe(self, context, **arguments):
                return {"workspace": context.workspace_id, **arguments}

            def receipt(self, context, *, observation_id):
                return {"workspace": context.workspace_id, "observation_id": observation_id}

        self.app = CpkServerOperationsApplication(cpk_server_services(
            unit_of_work_factory=lambda: self.fail("unexpected database access"),
            planning=None, approval=None, admission=None, lifecycle=None, execution=None,
            current_health_observations=ObservationService(),
        ))
        self.body = {"node_id": "hello", "provider_socket_name": "management",
                     "health_kind": "readiness", "idempotency_key": "test-1"}
        self.command = RouteRequest("http", "command.current-health.observe",
            ControlPlaneServiceRole.OBSERVATION, {"workspace_id": "workspace-a"}, self.body)
        self.read = RouteRequest("mcp", "read.current-health-observation",
            ControlPlaneServiceRole.READS, {}, {"workspace_id": "workspace-a", "observation_id": "obs-1"})

    async def test_command_and_receipt_go_to_separate_owner_methods(self):
        self.assertEqual(await self.app.handle_async(self.command), {"workspace": "workspace-a", **self.body})
        self.assertEqual(await self.app.handle_async(self.read), {"workspace": "workspace-a", "observation_id": "obs-1"})

    async def test_rejects_untrusted_endpoints_duplicate_coordinates_and_missing_grants(self):
        for request, status in (
            (replace(self.command, payload={**self.body, "url": "https://elsewhere.invalid/"}), 400),
            (replace(self.command, payload={**self.body, "workspace_id": "workspace-b"}), 400),
            (replace(self.command, principal=operator_principal(scopes=(PolicyScope.NODE_CONTROL_READ,))), 403),
            (replace(self.read, principal=operator_principal(workspace_ids=("other",))), 403),
        ):
            with self.subTest(status=status, route=request.route_id):
                with self.assertRaises(CpkServerApplicationError) as error:
                    await self.app.handle_async(request)
                self.assertEqual(error.exception.status, status)
