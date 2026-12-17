from __future__ import annotations

import concurrent.futures
from dataclasses import replace
import json
import os
import queue
import time
import unittest
from unittest import mock

import psycopg
from tests.runtime_management_fixtures import (
    management_graph, sdk_health_graph, registered_management_product,
    omitted_management_graph,
    bootstrap_management_graph,
)

from control_plane_kit_core.operations import EffectResultKind
from control_plane_kit_core.operations.lifecycle import (
    ActivityEventKind,
    ActivityRunStatus,
    ExecutionRequestStatus,
    FailureCategory,
)
from control_plane_kit_core.runtime_effects import (
    RuntimeEffectFailure,
    RuntimeEffectResult,
)
from control_plane_kit_core.probe_intents import ProbeKind, ProbeOutcome
from control_plane_kit_core.products import (
    ContainerServerProduct,
    OciImageReference,
    ProductDescriptorCodec,
    ProductIdentity,
    ProductReference,
    ProductRuntimeContract,
)
from control_plane_kit_core.planning import (
    ActivityDependency,
    ActivityId,
    ActivityPlan,
    AddSocketConnection,
    NodeTarget,
    PlannedActivity,
    StartNode,
    StopNode,
    SocketConnectionTarget,
)
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.public_ingress import (
    IngressAuthorityReference,
    PublicIngressLifecycle,
)
from control_plane_kit_core.secrets import SecretReference
from control_plane_kit_core.algebra import BlockSockets, BlockSpec
from control_plane_kit_core.topology import (
    DEFAULT_GRAPH_CODEC,
    DeploymentGraph,
    Node,
    RuntimeRecord,
)
from control_plane_kit_core.types import BlockFamily, RuntimeKind
from control_plane_kit_operations.coordinator import (
    ActivityExecutionOutcome,
    ActivityRealizationContext,
    CoordinatorStatus,
    ExecuteActivityRun,
    ExecutionCoordinator,
    ExecutionCoordinatorConflict,
    ExecutionCoordinatorDenied,
    ExecutionCoordinatorNotFound,
)
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.effect_attempt_fold_interpreter import (
    EffectAttemptFoldService,
)
from control_plane_kit_operations.effect_attempt_reconciliation_interpreter import (
    EffectAttemptReconciliationService,
)
from control_plane_kit_operations.effect_attempt_start_interpreter import (
    EffectAttemptStartService,
)
from control_plane_kit_operations.ingress_authorities import (
    CloudflareOwnedIngressResource,
    GeneratedIngressSecretReference,
    GeneratedSecretPurpose,
    IngressAuthorityProviderKind,
)
from control_plane_kit_operations.products import InlineDescriptorSource
from control_plane_kit_operations.lifecycle import (
    ClaimAndOpenActivityRun,
    CompleteActivityRun,
    ExecutionLeaseDuration,
    ExecutionWorkerAuthority,
    FailActivityRun,
    RunLifecycleCommandService,
    StartActivityRun,
)
from control_plane_kit_operations.postgres import PostgresUnitOfWork, install_schema
from control_plane_kit_operations.postgres.execution import PostgresExecutionStore
from control_plane_kit_operations.records import (
    ActivityEventRecord,
    ActivityPlanRecord,
    ActivityPlanStatus,
    BoundedEvidence,
    ExecutionCommandReceiptRecord,
    FailureEvidence,
    GraphVersionRecord,
    ObservationRecord,
    ObservationStatus,
    OperationsRecordError,
)
from control_plane_kit_operations.workflows import IdempotencyKey, InvalidOperationCommand


class _RunTextSubclass(str):
    pass


INVALID_RUN_IDS = (
    (object(), ()),
    (True, ("True",)),
    (_RunTextSubclass("subclass-canary"), ("subclass-canary",)),
    ("", ()),
    (" ", ()),
    ("-leading-canary", ("leading-canary",)),
    (".leading-canary", ("leading-canary",)),
    ("_leading-canary", ("leading-canary",)),
    (":leading-canary", ("leading-canary",)),
    ("slash/canary", ("slash/canary",)),
    ("space canary", ("space canary",)),
    *tuple(
        (f"a{chr(code)}control-canary", ("control-canary",))
        for code in (*range(32), 127)
    ),
    ("a" * 201, ("a" * 32,)),
)


class ExecuteActivityRunContractTests(unittest.TestCase):
    def test_run_identity_is_canonical_before_any_execution_callback(self) -> None:
        authority = ExecutionWorkerAuthority(
            "worker-a",
            (PolicyScope.EXECUTION_OPERATE,),
        )
        key = IdempotencyKey("execute-a")
        fence = ExecutionLeaseFence("worker-a", 1)
        callbacks: list[object] = []

        def forbidden_execute(command: object) -> None:
            callbacks.append(command)

        for run_id in ("a", "a._:-0", "a" * 200):
            with self.subTest(run_id=run_id, boundary="valid"):
                command = ExecuteActivityRun(run_id, authority, fence, key)
                self.assertEqual(command.run_id, run_id)

        for run_id, canaries in INVALID_RUN_IDS:
            with self.subTest(run_type=type(run_id).__name__):
                with self.assertRaises(InvalidOperationCommand) as captured:
                    forbidden_execute(
                        ExecuteActivityRun(run_id, authority, fence, key)
                    )
                error = captured.exception
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)
                rendered = f"{error!s} {error!r}"
                self.assertLessEqual(len(rendered), 256)
                for canary in canaries:
                    self.assertNotIn(canary, rendered)
        self.assertEqual(callbacks, [])


class Sequence:
    def __init__(self, *values: str) -> None:
        self._values = list(values)
        self._next = 0

    def __call__(self) -> str:
        if self._values:
            return self._values.pop(0)
        self._next += 1
        return f"generated-{self._next}"


class TrackingUnitOfWorkFactory:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.active = 0
        self.entered = 0
        self.committed = 0

    def __call__(self) -> "TrackingUnitOfWork":
        return TrackingUnitOfWork(self, PostgresUnitOfWork(self._connect))

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.database_url)


class TrackingUnitOfWork:
    def __init__(
        self,
        factory: TrackingUnitOfWorkFactory,
        inner: PostgresUnitOfWork,
    ) -> None:
        self._factory = factory
        self._inner = inner

    @property
    def stores(self):
        return self._inner.stores

    @property
    def _commit_requested(self):
        return self._inner._commit_requested

    def __enter__(self) -> "TrackingUnitOfWork":
        self._factory.entered += 1
        self._factory.active += 1
        self._inner.__enter__()
        return self

    def commit(self) -> None:
        self._factory.committed += 1
        self._inner.commit()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        try:
            self._inner.__exit__(exc_type, exc, traceback)
        finally:
            self._factory.active -= 1


class _ForbiddenObserver:
    def observe(self, _request, _authority):
        raise AssertionError("predecessor coordinator unexpectedly observed runtime")


def _runtime_result_for_outcome(
    outcome: ActivityExecutionOutcome,
    effect_id: str,
) -> RuntimeEffectResult:
    evidence = outcome.evidence.descriptor()
    if outcome.kind is EffectResultKind.SUCCEEDED:
        return RuntimeEffectResult.succeeded(effect_id, evidence=evidence)
    assert outcome.failure is not None
    failure = RuntimeEffectFailure(
        outcome.failure.code,
        outcome.failure.message,
        outcome.failure.details.descriptor(),
    )
    if outcome.kind is EffectResultKind.FAILED:
        return RuntimeEffectResult.failed(effect_id, failure)
    if outcome.kind is EffectResultKind.UNSUPPORTED:
        return RuntimeEffectResult.unsupported(effect_id, failure)
    return RuntimeEffectResult.uncertain(effect_id, failure)


class RecordingAdapter:
    def __init__(self, tracker: TrackingUnitOfWorkFactory, *outcomes: object) -> None:
        self.tracker = tracker
        self.outcomes = list(outcomes)
        self.calls: list[str] = []
        self.contexts: list[ActivityRealizationContext] = []
        self.active_during_calls: list[int] = []

    def _next(self, context: ActivityRealizationContext):
        self.contexts.append(context)
        self.calls.append(context.activity.activity_id.value)
        self.active_during_calls.append(self.tracker.active)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def execute(
        self,
        context: ActivityRealizationContext,
    ) -> ActivityExecutionOutcome:
        outcome = self._next(context)
        if not isinstance(outcome, ActivityExecutionOutcome):
            raise AssertionError("test adapter outcome must be ActivityExecutionOutcome")
        return outcome

    def execute_runtime(self, context, request):
        outcome = self._next(context)
        if callable(outcome):
            return outcome(context, request)
        if type(outcome) is RuntimeEffectResult:
            return outcome
        if not isinstance(outcome, ActivityExecutionOutcome):
            raise AssertionError("test adapter outcome must be a runtime result")
        return _runtime_result_for_outcome(outcome, request.effect_id)


class GenerationReplacingAdapter:
    def __init__(self, database_url: str, *, raises: bool = False) -> None:
        self.database_url = database_url
        self.raises = raises
        self.calls: list[str] = []
        self.contexts: list[ActivityRealizationContext] = []

    def execute(
        self,
        context: ActivityRealizationContext,
    ) -> ActivityExecutionOutcome:
        self.calls.append(context.activity.activity_id.value)
        self.contexts.append(context)
        with psycopg.connect(self.database_url, autocommit=True) as connection:
            connection.execute(
                "UPDATE cpk_execution_requests SET claim_generation = 2 "
                "WHERE request_id = 'request-a'"
            )
        if self.raises:
            raise RuntimeError("provider-canary")
        return ActivityExecutionOutcome.succeeded(
            observations=(
                ObservationRecord(
                    "stale-observation",
                    "workspace-a",
                    "api",
                    ObservationStatus.PROCESS_STARTED,
                    "2026-07-22T13:01:05Z",
                ),
            )
        )

    def execute_runtime(self, context, request):
        return _runtime_result_for_outcome(self.execute(context), request.effect_id)


class RecordingLifecycle:
    def __init__(self, inner: RunLifecycleCommandService) -> None:
        self.inner = inner
        self.commands: list[object] = []

    def execute(self, command: object):
        self.commands.append(command)
        return self.inner.execute(command)


class SideEvidenceWritingAdapter:
    def __init__(self, tracker: TrackingUnitOfWorkFactory) -> None:
        self.tracker = tracker
        self.calls: list[str] = []
        self.contexts: list[ActivityRealizationContext] = []
        self.active_during_calls: list[int] = []

    def execute(
        self,
        context: ActivityRealizationContext,
    ) -> ActivityExecutionOutcome:
        self.calls.append(context.activity.activity_id.value)
        self.contexts.append(context)
        self.active_during_calls.append(self.tracker.active)
        if context.activity.activity_id == ActivityId("start-api"):
            self._record_side_evidence(context)
        return ActivityExecutionOutcome.succeeded()

    def execute_runtime(self, context, request):
        return _runtime_result_for_outcome(self.execute(context), request.effect_id)

    def _record_side_evidence(self, context: ActivityRealizationContext) -> None:
        with self.tracker() as unit_of_work:
            unit_of_work.stores.ingress_resources.record_cloudflare(
                _cloudflare_resource(
                    workspace_id=context.request.identity.workspace_id,
                    source_run_id=context.run.run_id,
                    source_activity_id=context.activity.activity_id.value,
                    source_event_id=context.intent_event.event_id,
                )
            )
            unit_of_work.stores.generated_ingress_secrets.record(
                GeneratedIngressSecretReference(
                    workspace_id=context.request.identity.workspace_id,
                    purpose=GeneratedSecretPurpose.CLOUDFLARED_TUNNEL_TOKEN,
                    secret_ref=SecretReference(
                        "secret://generated/ingress/workspace-a/token"
                    ),
                    provider_registration_id="sprov-generated-ingress",
                    reference_registration_id="sref-generated-ingress",
                    custody_id="scust-generated-ingress",
                    provider_version_id="version-generated-ingress",
                    provider_version_number=1,
                    recorded_at="2026-07-22T13:01:10Z",
                    source_run_id=context.run.run_id,
                    source_activity_id=context.activity.activity_id.value,
                    source_event_id=context.intent_event.event_id,
                )
            )
            unit_of_work.commit()


class ExecutionCoordinatorTests(unittest.TestCase):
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
        self.ids = Sequence()
        self.tracker = TrackingUnitOfWorkFactory(database_url)
        self.seed_execution_request(plan=single_activity_plan())

    def tearDown(self) -> None:
        self.connection.close()

    def unit_of_work(self) -> TrackingUnitOfWork:
        return self.tracker()

    def lifecycle(self) -> RunLifecycleCommandService:
        return RunLifecycleCommandService(
            self.unit_of_work,
            clock=lambda: "2026-07-22T13:00:00Z",
            id_factory=self.ids,
        )

    def lifecycle_with_ids(self, *ids: str) -> RunLifecycleCommandService:
        return RunLifecycleCommandService(
            self.unit_of_work,
            clock=lambda: "2026-07-22T13:00:00Z",
            id_factory=Sequence(*ids),
        )

    def coordinator(
        self,
        adapter,
        *,
        lifecycle=None,
        unit_of_work_factory=None,
        clock=None,
    ) -> ExecutionCoordinator:
        unit_of_work_factory = unit_of_work_factory or self.unit_of_work
        fold_service = EffectAttemptFoldService(
            unit_of_work_factory,
            id_factory=self.ids,
        )
        return ExecutionCoordinator(
            unit_of_work_factory,
            lifecycle=lifecycle or self.lifecycle(),
            adapter=adapter,
            start_service=EffectAttemptStartService(
                unit_of_work_factory,
                id_factory=self.ids,
            ),
            fold_service=fold_service,
            reconciliation_service=EffectAttemptReconciliationService(
                unit_of_work_factory,
                _ForbiddenObserver(),
                fold_service,
            ),
            clock=clock or (lambda: "2026-07-22T13:01:00Z"),
            id_factory=self.ids,
        )

    def authority(
        self,
        worker_id: str = "worker-a",
        scopes: tuple[PolicyScope, ...] = (PolicyScope.EXECUTION_OPERATE,),
    ) -> ExecutionWorkerAuthority:
        return ExecutionWorkerAuthority(worker_id, scopes)

    def command(
        self,
        *,
        worker_id: str = "worker-a",
        scopes: tuple[PolicyScope, ...] = (PolicyScope.EXECUTION_OPERATE,),
        max_effects: int = 1,
        generation: int = 1,
        idempotency_key: str = "execute-a",
    ) -> ExecuteActivityRun:
        return ExecuteActivityRun(
            "run-a",
            self.authority(worker_id, scopes),
            ExecutionLeaseFence(worker_id, generation),
            IdempotencyKey(idempotency_key),
            max_effects=max_effects,
        )

    def test_success_records_intent_and_result_without_transaction_spanning_adapter(self) -> None:
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            base_projection = stores.realized_graphs.save(
                stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    "graph-current",
                )
            )
            desired_projection = stores.realized_graphs.save(
                stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    "graph-desired",
                )
            )
            unit_of_work.commit()
        self.connection.execute(
            """
            UPDATE cpk_activity_plans
            SET base_realized_projection_id = %s,
                desired_realized_projection_id = %s,
                desired_graph_revision = 1
            WHERE plan_id = 'plan-a'
            """,
            (base_projection.projection_id, desired_projection.projection_id),
        )
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            lambda _context, request: RuntimeEffectResult.succeeded(
                request.effect_id,
                evidence={"adapter": "fake", "claim_generation": 999},
            ),
        )

        result = self.coordinator(adapter).execute(self.command())

        self.assertIs(result.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(result.effects_attempted, 1)
        self.assertEqual(adapter.calls, ["start-api"])
        self.assertEqual(adapter.active_during_calls, [0])
        context = adapter.contexts[0]
        self.assertEqual(context.request.identity.request_id, "request-a")
        self.assertEqual(context.request.identity.workspace_id, "workspace-a")
        self.assertEqual(context.run.run_id, "run-a")
        self.assertEqual(context.plan_record.plan_id, "plan-a")
        self.assertIs(context.plan, context.plan_record.plan)
        self.assertEqual(
            context.base_graph.source_authored_graph_id,
            "graph-current",
        )
        self.assertEqual(
            context.desired_graph.source_authored_graph_id,
            "graph-desired",
        )
        self.assertEqual(
            context.base_graph.projection_id,
            base_projection.projection_id,
        )
        self.assertEqual(
            context.desired_graph.projection_id,
            desired_projection.projection_id,
        )
        self.assertEqual(
            [
                product.descriptor_document.product.identity.name
                for product in context.registered_products
            ],
            ["hello-server"],
        )
        self.assertEqual(context.authority.worker_id, "worker-a")
        self.assertEqual(context.fence, ExecutionLeaseFence("worker-a", 1))
        self.assertEqual(context.intent_event.kind, ActivityEventKind.STEP_STARTED)
        self.assertEqual(context.intent_event.activity_id, "start-api")
        with self.unit_of_work() as unit_of_work:
            run = unit_of_work.stores.execution.get_run("run-a")
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertIs(run.status, ActivityRunStatus.SUCCEEDED)
        self.assertEqual(
            self.connection.execute(
                "SELECT COUNT(*) FROM cpk_effect_attempt_outcomes"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            [event.kind for event in events],
            [
                ActivityEventKind.RUN_OPENED,
                ActivityEventKind.RUN_STARTED,
                ActivityEventKind.STEP_STARTED,
                ActivityEventKind.STEP_SUCCEEDED,
                ActivityEventKind.RUN_SUCCEEDED,
            ],
        )
        self.assertEqual(
            [event.activity_id for event in events if event.activity_id is not None],
            ["start-api", "start-api"],
        )
        step_events = tuple(event for event in events if event.activity_id is not None)
        self.assertTrue(
            all(
                set(event.evidence.descriptor()) == {"effect_attempt"}
                for event in step_events
            )
        )

    def test_stale_generation_before_dispatch_calls_no_adapter(self) -> None:
        self.claim_and_start()
        self.connection.execute(
            "UPDATE cpk_execution_requests SET claim_generation = 2 "
            "WHERE request_id = 'request-a'"
        )
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )

        with self.assertRaises(ExecutionCoordinatorDenied) as captured:
            self.coordinator(adapter).execute(self.command())

        self.assertEqual(adapter.calls, [])
        self.assertIsNone(captured.exception.__cause__)
        self.assertIsNone(captured.exception.__context__)
        self.assertNotIn("worker-a", repr(captured.exception))
        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertEqual(
            tuple(event.kind for event in events),
            (ActivityEventKind.RUN_OPENED, ActivityEventKind.RUN_STARTED),
        )

    def test_missing_run_translation_clears_candidate_bearing_store_error(self) -> None:
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )
        command = ExecuteActivityRun(
            "missing-run-canary",
            self.authority(),
            ExecutionLeaseFence("worker-a", 1),
            IdempotencyKey("execute-missing"),
        )

        with self.assertRaises(ExecutionCoordinatorNotFound) as captured:
            self.coordinator(adapter).execute(command)

        self.assertEqual(str(captured.exception), "activity run was not found")
        self.assertIsNone(captured.exception.__cause__)
        self.assertIsNone(captured.exception.__context__)
        self.assertNotIn("missing-run-canary", repr(captured.exception))
        self.assertEqual(adapter.calls, [])

    def test_coordinator_shared_boundary_locks_request_before_run(self) -> None:
        self.claim_and_start()
        blocker = psycopg.connect(self.database_url)
        blocker.execute(
            "SELECT request_id FROM cpk_execution_requests "
            "WHERE request_id = 'request-a' FOR UPDATE"
        )
        blocker_pid = blocker.info.backend_pid
        worker_pids: queue.Queue[int] = queue.Queue()

        def connection_factory():
            connection = psycopg.connect(self.database_url)
            worker_pids.put(connection.info.backend_pid)
            return connection

        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )
        coordinator = self.coordinator(
            adapter,
            unit_of_work_factory=lambda: PostgresUnitOfWork(connection_factory),
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            try:
                future = executor.submit(coordinator.execute, self.command())
                worker_pid = worker_pids.get(timeout=5)
                candidates = {worker_pid}
                deadline = time.monotonic() + 5
                while True:
                    # Read-only configuration routing can use an earlier UoW;
                    # find the command's actual lock-taking connection.
                    while not worker_pids.empty():
                        candidates.add(worker_pids.get_nowait())
                    if any(blocker_pid in self.connection.execute(
                            "SELECT pg_blocking_pids(%s)", (candidate,)).fetchone()[0]
                            for candidate in candidates):
                        break
                    if future.done():
                        future.result(timeout=1)
                    if time.monotonic() >= deadline:
                        self.fail("coordinator did not block on the request row")
                with psycopg.connect(self.database_url) as probe:
                    probe.execute(
                        "SELECT run_id FROM cpk_activity_runs "
                        "WHERE run_id = 'run-a' FOR UPDATE NOWAIT"
                    )
                blocker.commit()
                result = future.result(timeout=5)
            finally:
                blocker.rollback()
                blocker.close()

        self.assertIs(result.status, CoordinatorStatus.COMPLETED)

    def test_generation_replacement_during_io_preserves_only_step_started(self) -> None:
        self.claim_and_start()
        adapter = GenerationReplacingAdapter(self.database_url)

        with self.assertRaises(ExecutionCoordinatorDenied):
            self.coordinator(adapter).execute(self.command())

        self.assertEqual(adapter.calls, ["start-api"])
        self.assertEqual(adapter.contexts[0].fence, ExecutionLeaseFence("worker-a", 1))
        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
            observation = unit_of_work.stores.observed_state.latest(
                "workspace-a", "api"
            )
        self.assertIsNone(observation)
        self.assertEqual(
            tuple(event.kind for event in events),
            (
                ActivityEventKind.RUN_OPENED,
                ActivityEventKind.RUN_STARTED,
                ActivityEventKind.STEP_STARTED,
            ),
        )
        self.assertEqual(
            set(events[-1].evidence.descriptor()),
            {"effect_attempt"},
        )

    def test_provider_exception_after_replacement_cannot_record_uncertainty(self) -> None:
        self.claim_and_start()
        adapter = GenerationReplacingAdapter(self.database_url, raises=True)

        with self.assertRaises(ExecutionCoordinatorDenied):
            self.coordinator(adapter).execute(self.command())

        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertEqual(adapter.calls, ["start-api"])
        self.assertEqual(events[-1].kind, ActivityEventKind.STEP_STARTED)
        self.assertNotIn("provider-canary", repr(events[-1]))

    def test_exact_result_evidence_persists_without_adapter_observations(self) -> None:
        candidates = (
            (
                BoundedEvidence.from_mapping(
                    {"a": {"b": {"c": {"d": "maximum-depth"}}}}
                ),
                "maximum-depth",
            ),
            (
                BoundedEvidence.from_mapping(
                    {f"k{index}": "x" * 500 for index in range(8)}
                ),
                "x" * 500,
            ),
        )
        for index, (evidence, evidence_canary) in enumerate(candidates):
            if index:
                self.reset_execution_request(plan=single_activity_plan())
            self.claim_and_start()
            adapter = RecordingAdapter(
                self.tracker,
                ActivityExecutionOutcome.succeeded(
                    evidence,
                    observations=(
                        ObservationRecord(
                            "overflow-observation-canary",
                            "workspace-a",
                            "overflow-subject-canary",
                            ObservationStatus.PROCESS_STARTED,
                            "2026-07-22T13:01:05Z",
                        ),
                    ),
                ),
            )

            result = self.coordinator(adapter).execute(self.command(max_effects=1))

            self.assertIs(result.status, CoordinatorStatus.COMPLETED)
            self.assertEqual(result.effects_attempted, 1)
            with self.unit_of_work() as unit_of_work:
                events = unit_of_work.stores.execution.events_for_run("run-a")
                observation = unit_of_work.stores.observed_state.latest(
                    "workspace-a", "overflow-subject-canary"
                )
            self.assertIsNone(observation)
            self.assertEqual(events[-2].kind, ActivityEventKind.STEP_SUCCEEDED)
            self.assertEqual(
                set(events[-2].evidence.descriptor()),
                {"effect_attempt"},
            )
            event_payloads = tuple(
                self.connection.execute(
                    "SELECT payload::text FROM cpk_activity_events "
                    "ORDER BY run_id, ordinal"
                ).fetchall()
            )
            outcome_preimages = tuple(
                self.connection.execute(
                    "SELECT preimage FROM cpk_effect_attempt_outcomes "
                    "ORDER BY run_id, activity_id, attempt"
                ).fetchall()
            )
            self.assertEqual(
                self.connection.execute(
                    "SELECT COUNT(*) FROM cpk_observations "
                    "WHERE observation_id = %s OR subject_id = %s",
                    (
                        "overflow-observation-canary",
                        "overflow-subject-canary",
                    ),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                self.connection.execute(
                    "SELECT COUNT(*) "
                    "FROM cpk_effect_attempt_outcome_observations "
                    "WHERE observation_id = %s",
                    ("overflow-observation-canary",),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(len(outcome_preimages), 1)
            direct_outcome_descriptor = json.loads(
                bytes(outcome_preimages[0][0]).decode("utf-8")
            )
            start_event = next(
                event
                for event in events
                if event.kind is ActivityEventKind.STEP_STARTED
            )
            self.assertEqual(
                direct_outcome_descriptor,
                RuntimeEffectResult.succeeded(
                    start_event.event_id,
                    evidence=evidence.descriptor(),
                ).descriptor(),
            )
            self.assertEqual(
                direct_outcome_descriptor["evidence"],
                evidence.descriptor(),
            )
            self.assertIn(evidence_canary, repr(direct_outcome_descriptor))
            self.assertNotIn("overflow-", repr(event_payloads))
            self.assertNotIn("overflow-", repr(direct_outcome_descriptor))

    def _install_sdk_pair(self, *, equal=False, empty_plan=False, plan=None):
        with self.unit_of_work() as uow:
            record = uow.stores.graphs.get("graph-desired")
        original = DEFAULT_GRAPH_CODEC.decode(record.graph_descriptor).node("api")
        desired = sdk_health_graph(metadata=original.metadata)
        base = desired if equal else DeploymentGraph("empty")
        selected_plan = plan if plan is not None else ActivityPlan(()) if empty_plan else single_activity_plan()
        self.reset_execution_request(plan=selected_plan, base_graph=base, desired_graph=desired)

    def test_malformed_product_reference_refusal_is_independent_of_unrelated_registration(self):
        product = registered_management_product()
        graph = omitted_management_graph(product)
        node = graph.node("api")
        graph = replace(graph, nodes={"api": replace(node, metadata={
            **node.metadata, "product_identity": "test/managed-contract/REFERENCE-CANARY",
        })})
        plan = ActivityPlan((PlannedActivity(ActivityId("start-api"), AddSocketConnection(SocketConnectionTarget("api-upstream"))),))
        cases = (
            (False, plan, DeploymentGraph("empty")),
            (True, plan, DeploymentGraph("empty")),
            (False, ActivityPlan(()), graph),
        )
        for include_unrelated, supplied_plan, base in cases:
            with self.subTest(include_unrelated=include_unrelated, empty_plan=not supplied_plan.activities):
                self.reset_execution_request(plan=supplied_plan, base_graph=base, desired_graph=graph)
                if include_unrelated:
                    with self.unit_of_work() as uow:
                        uow.stores.registered_products.register(
                            workspace_id="workspace-a", descriptor_document=product.descriptor_document,
                            source=product.source, imported_by=product.imported_by, imported_at=product.imported_at,
                        )
                        uow.commit()
                self.claim_and_start()
                adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
                coordinator = self.coordinator(adapter)
                with self.unit_of_work() as uow:
                    before = uow.stores.execution.events_for_run("run-a")
                result = coordinator.execute(self.command())
                self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
                self.assertIs(result.run.status, ActivityRunStatus.RUNNING)
                self.assertEqual(result.effects_attempted, 0)
                self.assertEqual(adapter.calls, [])
                self.assertEqual(coordinator.execute(self.command()), result)
                self.assertNotIn("REFERENCE-CANARY", repr(result))
                with self.unit_of_work() as uow:
                    self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_omitted_declaration_pinned_product_denies_before_legacy_dispatch(self):
        plan = ActivityPlan((PlannedActivity(ActivityId("start-api"), AddSocketConnection(SocketConnectionTarget("api-upstream"))),))
        for transit in (False, True):
            product = registered_management_product(transit=transit)
            graph = omitted_management_graph(product)
            for base, desired in ((DeploymentGraph("empty"), graph), (graph, DeploymentGraph("empty"))):
                with self.subTest(transit=transit, removing=not desired.nodes):
                    self.reset_execution_request(plan=plan, base_graph=base, desired_graph=desired,
                        product_document=product.descriptor_document)
                    self.claim_and_start()
                    adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
                    coordinator = self.coordinator(adapter)
                    with self.unit_of_work() as uow:
                        before = uow.stores.execution.events_for_run("run-a")
                    result = coordinator.execute(self.command())
                    self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
                    self.assertIs(result.run.status, ActivityRunStatus.RUNNING)
                    self.assertEqual(result.effects_attempted, 0)
                    self.assertEqual(adapter.calls, [])
                    self.assertEqual(coordinator.execute(self.command()), result)
                    with self.unit_of_work() as uow:
                        self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_guarded_settled_step_cannot_write_running_run_completion_or_failure(self):
        plan = ActivityPlan((PlannedActivity(ActivityId("start-api"), AddSocketConnection(SocketConnectionTarget("api-upstream"))),))
        for failed in (False, True):
            with self.subTest(failed=failed):
                self._install_sdk_pair(plan=plan)
                self.claim_and_start()
                with self.unit_of_work() as uow:
                    execution = uow.stores.execution
                    execution.add_event(ActivityEventRecord("historical-start", "run-a", execution.next_event_ordinal("run-a"), ActivityEventKind.STEP_STARTED, "2026-07-22T13:00:30Z", activity_id="start-api"))
                    execution.add_event(ActivityEventRecord("historical-settled", "run-a", execution.next_event_ordinal("run-a"), ActivityEventKind.STEP_FAILED if failed else ActivityEventKind.STEP_SUCCEEDED, "2026-07-22T13:00:31Z", activity_id="start-api",
                        failure=FailureEvidence(FailureCategory.TERMINAL, "prior-failure", "prior step failed") if failed else None))
                    uow.commit()
                adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
                coordinator = self.coordinator(adapter)
                with self.unit_of_work() as uow:
                    before = uow.stores.execution.events_for_run("run-a")
                result = coordinator.execute(self.command())
                self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
                self.assertIs(result.run.status, ActivityRunStatus.RUNNING)
                self.assertEqual(result.effects_attempted, 0)
                self.assertEqual(adapter.calls, [])
                self.assertEqual(coordinator.execute(self.command()), result)
                with self.unit_of_work() as uow:
                    self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_unrelated_management_registration_does_not_block_plain_execution(self):
        product = registered_management_product()
        with self.unit_of_work() as uow:
            uow.stores.registered_products.register(
                workspace_id="workspace-a", descriptor_document=product.descriptor_document,
                source=product.source, imported_by=product.imported_by, imported_at=product.imported_at,
            )
            uow.commit()
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        result = self.coordinator(adapter).execute(self.command())
        self.assertIs(result.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(adapter.calls, ["start-api"])

    def test_sdk_missing_path_returns_completed_unsupported_receipt_without_effects(self):
        self._install_sdk_pair()
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        coordinator = self.coordinator(adapter)
        with self.unit_of_work() as uow:
            before = uow.stores.execution.events_for_run("run-a")
        with mock.patch.object(EffectAttemptStartService, "execute", side_effect=AssertionError("unsupported graph reached attempt admission")):
            first = coordinator.execute(self.command())
        self.assertIs(first.status, CoordinatorStatus.UNSUPPORTED)
        self.assertIs(first.run.status, ActivityRunStatus.RUNNING)
        self.assertEqual(first.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])
        replay = coordinator.execute(self.command())
        self.assertEqual(replay, first)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_ready_graph_pair_plan_remains_unsupported_before_effect_attempts(self):
        from control_plane_kit_core.planning import compile_graph_activity_plan
        from control_plane_kit_core.topology import validate_graph
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile

        current = DeploymentGraph("empty")
        desired = bootstrap_management_graph(self)
        plan = compile_graph_activity_plan(validate_graph(current), validate_graph(desired))
        self.assertTrue(plan.ready_for_execution)
        self.reset_execution_request(plan=plan, base_graph=current, desired_graph=desired,
            derivation_profile=PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1)
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        coordinator = self.coordinator(adapter)
        with self.unit_of_work() as uow:
            before = uow.stores.execution.events_for_run("run-a")
        attempts_before = self.connection.execute("SELECT count(*) FROM cpk_effect_attempts").fetchone()[0]
        observations_before = self.connection.execute("SELECT count(*) FROM cpk_observations").fetchone()[0]
        first = coordinator.execute(self.command())
        self.assertIs(first.status, CoordinatorStatus.UNSUPPORTED)
        self.assertIs(first.run.status, ActivityRunStatus.RUNNING)
        self.assertEqual(first.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])
        self.assertEqual(coordinator.execute(self.command()), first)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)
        self.assertEqual(self.connection.execute("SELECT count(*) FROM cpk_effect_attempts").fetchone()[0], attempts_before)
        self.assertEqual(self.connection.execute("SELECT count(*) FROM cpk_observations").fetchone()[0], observations_before)

    def test_canonical_fresh_shape_cannot_bypass_synchronous_managed_execution_guard(self):
        from tests.managed_teardown_fixture import PROFILE, managed_teardown
        from control_plane_kit_core.topology import validate_graph
        from control_plane_kit_operations.deployment_transitions import Deploy
        from control_plane_kit_operations.plan_derivation import derive_activity_plan
        from control_plane_kit_operations.runtime_management_admission import runtime_management_execution_is_unsupported
        from control_plane_kit_operations.runtime_authorities import LocalDockerSocketAuthority

        desired, current, _, products = managed_teardown(self)
        plan = derive_activity_plan(Deploy(validate_graph(current), validate_graph(desired)), profile=PROFILE)
        self.assertFalse(runtime_management_execution_is_unsupported(current, desired, plan,
            registered_products=products, derivation_profile=PROFILE))
        self.reset_execution_request(plan=plan, base_graph=current, desired_graph=desired,
            product_document=products[0].descriptor_document, derivation_profile=PROFILE, source_only=True)
        with self.unit_of_work() as uow:
            for product in products[1:]:
                uow.stores.registered_products.register(workspace_id="workspace-a",
                    descriptor_document=product.descriptor_document, source=product.source,
                    imported_by=product.imported_by, imported_at=product.imported_at)
            uow.stores.runtime_authorities.register(workspace_id="workspace-a",
                authority_ref=desired.runtimes["docker"].authority_ref, runtime_kind=RuntimeKind.DOCKER,
                authority=LocalDockerSocketAuthority(), admitted_by="operator-a", admitted_at="2026-07-22T12:00:00Z")
            uow.commit()
        self.admit_prepared_execution(plan)
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        coordinator = self.coordinator(adapter)
        with self.unit_of_work() as uow:
            before = uow.stores.execution.events_for_run("run-a")
        result = coordinator.execute(self.command())
        self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
        self.assertEqual(result.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])
        self.assertEqual(coordinator.execute(self.command()), result)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)
        self.assertEqual(self.connection.execute("SELECT count(*) FROM cpk_effect_attempts").fetchone()[0], 0)

    def prepare_managed_teardown(self, *, explicit=False, revoke=None):
        from tests.managed_teardown_fixture import managed_teardown, prepare_recorded_managed_origin
        from control_plane_kit_operations.approvals import ApprovalCommandService, RequestApproval, DecideApproval, ApprovalAuthorizationDenied
        from control_plane_kit_operations.admission import ExecutionAdmissionCommandService, RequestPlanExecution, ExecutionAdmissionDenied
        from control_plane_kit_operations.records import ApprovalDecisionKind

        current, desired, plan, products = managed_teardown(self, explicit=explicit)
        workspace = prepare_recorded_managed_origin(self, current, desired, plan, products)
        # Source preparation is separate: the following real approval/admission
        # commands own this destructive plan and its explicit denial cases.
        approvals = ApprovalCommandService(self.unit_of_work, clock=lambda: "2026-07-22T12:03:00Z",
            id_factory=Sequence("approval-request-a", "approval-action", "approval-decision-a", "decision-action"))
        approval = approvals.execute(RequestApproval("session-a", "plan-a", "operator-a",
            (PolicyScope.PLAN_REQUEST,), IdempotencyKey("managed-approval"))).request
        self.assertTrue(approval.destructive)
        self.assertIs(approval.required_scope, PolicyScope.PLAN_APPROVE_DESTRUCTIVE)
        decision = DecideApproval("session-a", approval.request_id, "manager-a", (PolicyScope.PLAN_APPROVE,),
            ApprovalDecisionKind.APPROVED, IdempotencyKey("managed-decision"))
        with self.assertRaises(ApprovalAuthorizationDenied):
            approvals.execute(decision)
        admission = ExecutionAdmissionCommandService(self.unit_of_work, clock=lambda: "2026-07-22T12:04:00Z",
            id_factory=Sequence("request-a", "execution-action"))
        command = RequestPlanExecution("workspace-a", "session-a", "plan-a", approval.request_id,
            "operator-a", (PolicyScope.PLAN_EXECUTE,), IdempotencyKey("managed-request"))
        authorized = replace(command, actor_scopes=(PolicyScope.PLAN_EXECUTE,
            PolicyScope.RUNTIME_AUTHORITY_USE, PolicyScope.INGRESS_AUTHORITY_USE))
        with self.assertRaisesRegex(ExecutionAdmissionDenied, "no approval decision"):
            admission.execute(authorized)
        approvals.execute(replace(decision, actor_scopes=(PolicyScope.PLAN_APPROVE_DESTRUCTIVE,)))
        with self.assertRaises(ExecutionAdmissionDenied):
            admission.execute(command)
        if revoke is not None:
            with self.unit_of_work() as uow:
                if revoke == "runtime":
                    uow.stores.runtime_authorities.revoke("workspace-a", current.runtimes["docker"].authority_ref)
                elif revoke == "ingress":
                    uow.stores.ingress_authorities.revoke("workspace-a", current.public_ingresses[0].authority_ref)
                else:
                    self.assertEqual(revoke, "product")
                    uow.stores.registered_products.revoke("workspace-a", products[0].reference)
                uow.commit()
            with self.assertRaises(ExecutionAdmissionDenied):
                admission.execute(authorized)
            self.assertEqual(self.connection.execute(
                "SELECT count(*) FROM cpk_execution_requests WHERE plan_id='plan-a'").fetchone(), (0,))
            return
        admission.execute(authorized)
        self.claim_and_start()
        return plan, workspace

    def test_explicit_teardown_denies_runtime_revoked_after_approval(self):
        self.prepare_managed_teardown(explicit=True, revoke="runtime")

    def test_explicit_teardown_denies_ingress_revoked_after_approval(self):
        self.prepare_managed_teardown(explicit=True, revoke="ingress")

    def test_explicit_teardown_denies_product_revoked_after_approval(self):
        self.prepare_managed_teardown(explicit=True, revoke="product")

    def test_explicit_teardown_retires_receivers_only_on_advancement(self):
        self.check_managed_teardown(explicit=True)

    def test_managed_teardown_completes_owned_ingress_and_runtime_history_before_advancement(self):
        self.check_managed_teardown(explicit=False)

    def check_managed_teardown(self, *, explicit):
        from control_plane_kit_core.planning import RemoveNodeResource, RemovePublicIngress
        from control_plane_kit_operations.coordinator import ActivityExecutionDispatcher, RuntimeInterpreterDispatcher
        from control_plane_kit_operations.ingress_realization import IngressRealizationAdapter
        from control_plane_kit_operations.ingress_authorities import OwnedIngressResourceStatus
        from control_plane_kit_operations.advancement import AdvanceCurrentGraph, CurrentGraphAdvancementCommandService, CurrentGraphAdvancementIncomplete
        from tests.test_ingress_realization import RecordingIngressInterpreter, RecordingSecretUseAuthorizer

        plan, workspace = self.prepare_managed_teardown(explicit=explicit)
        test = self
        class Runtime:
            def __init__(self): self.calls = []
            def execute(self, request): raise AssertionError("missing runtime authority")
            def execute_with_authority(self, request, authority):
                test.assertEqual(test.tracker.active, 0)
                test.assertEqual(authority.authority_ref, request.authority_ref)
                self.calls.append(request)
                return RuntimeEffectResult.succeeded(request.effect_id)
        runtime = Runtime()
        provider = RecordingIngressInterpreter(self.tracker)
        contexts = []
        class RecordingDispatcher(ActivityExecutionDispatcher):
            def execute_runtime(self, context, request):
                contexts.append(context)
                return super().execute_runtime(context, request)
        adapter = RecordingDispatcher(RuntimeInterpreterDispatcher({RuntimeKind.DOCKER: runtime}),
            IngressRealizationAdapter(self.unit_of_work,
                interpreters={IngressAuthorityProviderKind.CLOUDFLARE: provider},
                secret_use_authorizer=RecordingSecretUseAuthorizer(), clock=lambda: "2026-07-28T09:00:00Z"))
        coordinator = self.coordinator(adapter)
        advance = AdvanceCurrentGraph("workspace-a", "run-a", "plan-a", "graph-current",
            workspace.current_realized_projection_id, "graph-desired", workspace.desired_realized_projection_id,
            workspace.desired_graph_revision, self.authority(), ExecutionLeaseFence("worker-a", 1), IdempotencyKey("advance-managed"))
        advancement = CurrentGraphAdvancementCommandService(self.unit_of_work,
            clock=lambda: "2026-07-28T09:01:00Z", id_factory=self.ids)
        with self.assertRaises(CurrentGraphAdvancementIncomplete):
            advancement.execute(advance)
        with self.assertRaises(ExecutionCoordinatorDenied):
            coordinator.execute(self.command(generation=2,
                scopes=(PolicyScope.EXECUTION_OPERATE, PolicyScope.SECRET_PROVIDER_USE)))
        command = self.command(max_effects=len(plan.activities),
            scopes=(PolicyScope.EXECUTION_OPERATE, PolicyScope.SECRET_PROVIDER_USE))
        result = coordinator.execute(command)
        self.assertIs(result.status, CoordinatorStatus.COMPLETED)
        self.assertIs(result.run.status, ActivityRunStatus.SUCCEEDED)
        self.assertEqual(provider.teardown_active_counts, [0])
        self.assertEqual(len(provider.teardown_resources), 1)
        self.assertEqual({request.activity_id for request in runtime.calls},
                         {activity.activity_id for activity in plan.activities if not isinstance(activity.operation, RemovePublicIngress)})
        with self.unit_of_work() as uow:
            removed_resources = uow.stores.ingress_resources.list_cloudflare("workspace-a")
            self.assertEqual(len(removed_resources), 1)
            self.assertEqual(removed_resources[0].ingress_id, "management")
            self.assertIs(removed_resources[0].status, OwnedIngressResourceStatus.REMOVED)
            before = uow.stores.execution.events_for_run("run-a")
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id, "graph-current")
            if explicit:
                for receiver in ("a" * 32, "b" * 32):
                    origin = uow.stores.graphs.receiver_introduction("workspace-a", receiver)
                    self.assertIsNone(origin.retired_action_id)
        # Re-project original connector cleanup against actual persisted REMOVED
        # ingress evidence. This is pure lowering, not a second provider call.
        from control_plane_kit_operations.runtime_effects import runtime_effect_request_for_context
        connector = next(context for context in contexts
            if isinstance(context.activity.operation, RemoveNodeResource)
            and context.activity.operation.target.node_id == "connector")
        cleanup = runtime_effect_request_for_context(replace(connector, ingress_resources=removed_resources,
            generated_ingress_secrets=()))
        self.assertEqual(cleanup.products[0].product.runtime_contract.secret_deliveries, ())
        self.assertEqual(coordinator.execute(command), result)
        self.assertEqual(len(provider.teardown_resources), 1)
        self.assertEqual(len(runtime.calls), len(plan.activities) - 1)
        accepted = advancement.execute(advance)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id, "graph-desired")
            self.assertTrue(any(event.kind is ActivityEventKind.RUN_SUCCEEDED for event in before))
            if explicit:
                for receiver in ("a" * 32, "b" * 32):
                    origin = uow.stores.graphs.receiver_introduction("workspace-a", receiver)
                    self.assertEqual(origin.retired_action_id, accepted.action.action_id)

    def test_managed_ingress_removal_uncertainty_preserves_current_and_never_redispatches(self):
        from control_plane_kit_operations.coordinator import ActivityExecutionDispatcher
        from control_plane_kit_operations.ingress_realization import IngressRealizationAdapter
        from control_plane_kit_operations.ingress_authorities import OwnedIngressResourceStatus
        from tests.test_ingress_realization import RecordingIngressInterpreter, RecordingSecretUseAuthorizer

        plan, _ = self.prepare_managed_teardown()
        provider = RecordingIngressInterpreter(self.tracker)
        provider.fail_teardown = True
        runtime = RecordingAdapter(self.tracker, *[ActivityExecutionOutcome.succeeded() for _ in plan.activities])
        adapter = ActivityExecutionDispatcher(runtime, IngressRealizationAdapter(self.unit_of_work,
            interpreters={IngressAuthorityProviderKind.CLOUDFLARE: provider},
            secret_use_authorizer=RecordingSecretUseAuthorizer(), clock=lambda: "2026-07-28T09:00:00Z"))
        coordinator = self.coordinator(adapter)
        command = self.command(max_effects=len(plan.activities),
            scopes=(PolicyScope.EXECUTION_OPERATE, PolicyScope.SECRET_PROVIDER_USE))
        result = coordinator.execute(command)
        self.assertIs(result.status, CoordinatorStatus.UNCERTAIN)
        calls = tuple(runtime.calls)
        self.assertEqual(coordinator.execute(command), result)
        self.assertIs(coordinator.execute(replace(command, idempotency_key=IdempotencyKey("observe-held"))).status, CoordinatorStatus.UNCERTAIN)
        self.assertEqual(tuple(runtime.calls), calls)
        self.assertEqual(provider.teardown_active_counts, [0])
        with self.unit_of_work() as uow:
            self.assertIs(uow.stores.ingress_resources.get_cloudflare("workspace-a", "management").status, OwnedIngressResourceStatus.UNCERTAIN)
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id, "graph-current")
            events = uow.stores.execution.events_for_run("run-a")
            self.assertTrue(any(event.kind is ActivityEventKind.STEP_UNCERTAIN for event in events))
            self.assertFalse(any(event.kind is ActivityEventKind.RUN_SUCCEEDED for event in events))

    def test_managed_teardown_missing_custody_scope_cannot_remove_ingress(self):
        from control_plane_kit_operations.coordinator import ActivityExecutionDispatcher
        from control_plane_kit_operations.ingress_realization import IngressRealizationAdapter
        from control_plane_kit_operations.ingress_authorities import OwnedIngressResourceStatus
        from tests.test_ingress_realization import RecordingIngressInterpreter, RecordingSecretUseAuthorizer

        plan, _ = self.prepare_managed_teardown()
        provider = RecordingIngressInterpreter(self.tracker)
        runtime = RecordingAdapter(self.tracker, *[ActivityExecutionOutcome.succeeded() for _ in plan.activities])
        coordinator = self.coordinator(ActivityExecutionDispatcher(runtime, IngressRealizationAdapter(self.unit_of_work,
            interpreters={IngressAuthorityProviderKind.CLOUDFLARE: provider},
            secret_use_authorizer=RecordingSecretUseAuthorizer(), clock=lambda: "2026-07-28T09:00:00Z")))
        result = coordinator.execute(self.command(max_effects=len(plan.activities)))
        self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
        self.assertGreater(result.effects_attempted, 0)
        self.assertEqual(provider.teardown_resources, [])
        with self.unit_of_work() as uow:
            self.assertIs(uow.stores.ingress_resources.get_cloudflare("workspace-a", "management").status, OwnedIngressResourceStatus.ACTIVE)
            self.assertEqual(uow.stores.workspaces.get("workspace-a").current_graph_id, "graph-current")
            self.assertTrue(any(event.kind is ActivityEventKind.STEP_UNSUPPORTED for event in uow.stores.execution.events_for_run("run-a")))

    def test_forged_empty_plan_cannot_complete_nonempty_sdk_transition(self):
        self._install_sdk_pair(empty_plan=True)
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        coordinator = self.coordinator(adapter)
        with self.unit_of_work() as uow:
            before = uow.stores.execution.events_for_run("run-a")
        result = coordinator.execute(self.command())
        self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
        self.assertIs(result.run.status, ActivityRunStatus.RUNNING)
        self.assertEqual(result.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])
        self.assertEqual(coordinator.execute(self.command()), result)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_sdk_transition_denies_before_legacy_socket_step_dispatch(self):
        plan = ActivityPlan((PlannedActivity(ActivityId("start-api"), AddSocketConnection(SocketConnectionTarget("api-upstream"))),))
        self._install_sdk_pair(plan=plan)
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        with self.unit_of_work() as uow:
            before = uow.stores.execution.events_for_run("run-a")
        result = self.coordinator(adapter).execute(self.command())
        self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
        self.assertEqual(result.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_sdk_refusal_receipt_completion_fault_preserves_real_uncertainty(self):
        self._install_sdk_pair()
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        coordinator = self.coordinator(adapter)
        with mock.patch.object(PostgresExecutionStore, "complete_command_receipt", side_effect=RuntimeError("receipt-write-failed")):
            with self.assertRaises(RuntimeError):
                coordinator.execute(self.command())
        replay = coordinator.execute(self.command())
        self.assertIs(replay.status, CoordinatorStatus.UNCERTAIN)
        self.assertEqual(replay.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])

    def test_verified_equal_sdk_graph_pair_may_complete_without_runtime_activity(self):
        self._install_sdk_pair(equal=True, empty_plan=True)
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        result = self.coordinator(adapter).execute(self.command())
        self.assertIs(result.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(result.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])
        with self.unit_of_work() as uow:
            events = uow.stores.execution.events_for_run("run-a")
        self.assertFalse(any(event.kind is ActivityEventKind.STEP_STARTED for event in events))

    def test_explicit_management_and_transit_guard_plain_work_in_both_snapshots(self):
        with self.unit_of_work() as uow:
            original = DEFAULT_GRAPH_CODEC.decode(uow.stores.graphs.get("graph-desired").graph_descriptor).node("api")
        for selected in (True, False):
            graph = management_graph(self, selected=selected, metadata=original.metadata)
            for base, desired in ((DeploymentGraph("empty"), graph), (graph, DeploymentGraph("empty"))):
                with self.subTest(selected=selected, removing=not desired.nodes):
                    operation = StartNode(NodeTarget("api")) if desired.nodes else StopNode(NodeTarget("api"))
                    plan = ActivityPlan((PlannedActivity(ActivityId("start-api"), operation),))
                    self.reset_execution_request(plan=plan, base_graph=base, desired_graph=desired)
                    self.claim_and_start()
                    adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
                    with self.unit_of_work() as uow:
                        before = uow.stores.execution.events_for_run("run-a")
                    with mock.patch.object(EffectAttemptStartService, "execute", side_effect=AssertionError("unsupported graph reached attempt admission")):
                        result = self.coordinator(adapter).execute(self.command())
                    self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
                    self.assertEqual(result.effects_attempted, 0)
                    self.assertEqual(adapter.calls, [])
                    with self.unit_of_work() as uow:
                        self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_equal_explicit_management_pair_completes_without_effect(self):
        graph = management_graph(self)
        self.reset_execution_request(plan=ActivityPlan(()), base_graph=graph, desired_graph=graph)
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        result = self.coordinator(adapter).execute(self.command())
        self.assertIs(result.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(result.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])

    def test_guarded_authoritative_terminal_and_paused_runs_preserve_state(self):
        for run_status, expected in ((ActivityRunStatus.SUCCEEDED, CoordinatorStatus.COMPLETED), (ActivityRunStatus.FAILED, CoordinatorStatus.FAILED), (ActivityRunStatus.PAUSED, CoordinatorStatus.BLOCKED)):
            with self.subTest(status=run_status):
                self._install_sdk_pair()
                self.claim_and_start()
                with self.unit_of_work() as uow:
                    execution = uow.stores.execution
                    execution.compare_and_set_run_status("run-a", expected=ActivityRunStatus.RUNNING, replacement=run_status,
                        settled_at="2026-07-22T13:00:30Z" if run_status is ActivityRunStatus.SUCCEEDED else None)
                    event_kind = {ActivityRunStatus.SUCCEEDED: ActivityEventKind.RUN_SUCCEEDED, ActivityRunStatus.FAILED: ActivityEventKind.RUN_FAILED, ActivityRunStatus.PAUSED: ActivityEventKind.RUN_PAUSED}[run_status]
                    execution.add_event(ActivityEventRecord("historical-run-state", "run-a", execution.next_event_ordinal("run-a"), event_kind, "2026-07-22T13:00:30Z"))
                    uow.commit()
                adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
                with self.unit_of_work() as uow:
                    before = uow.stores.execution.events_for_run("run-a")
                result = self.coordinator(adapter).execute(self.command())
                self.assertIs(result.status, expected)
                self.assertIs(result.run.status, run_status)
                self.assertEqual(result.effects_attempted, 0)
                self.assertEqual(adapter.calls, [])
                with self.unit_of_work() as uow:
                    self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_guarded_authoritative_legacy_inflight_and_uncertain_steps_preserve_state(self):
        plan = ActivityPlan((PlannedActivity(ActivityId("start-api"), AddSocketConnection(SocketConnectionTarget("api-upstream"))),))
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                self._install_sdk_pair(plan=plan)
                self.claim_and_start()
                with self.unit_of_work() as uow:
                    execution = uow.stores.execution
                    execution.add_event(ActivityEventRecord("historical-start", "run-a", execution.next_event_ordinal("run-a"), ActivityEventKind.STEP_STARTED, "2026-07-22T13:00:30Z", activity_id="start-api"))
                    if uncertain:
                        execution.add_event(ActivityEventRecord("historical-uncertain", "run-a", execution.next_event_ordinal("run-a"), ActivityEventKind.STEP_UNCERTAIN, "2026-07-22T13:00:31Z", activity_id="start-api", failure=FailureEvidence(FailureCategory.UNCERTAIN, "lost-response", "prior effect outcome unknown")))
                    uow.commit()
                adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
                with self.unit_of_work() as uow:
                    before = uow.stores.execution.events_for_run("run-a")
                result = self.coordinator(adapter).execute(self.command())
                self.assertIs(result.status, CoordinatorStatus.UNCERTAIN if uncertain else CoordinatorStatus.IN_FLIGHT)
                self.assertEqual(result.effects_attempted, 0)
                self.assertEqual(adapter.calls, [])
                with self.unit_of_work() as uow:
                    self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_equal_sdk_graphs_do_not_exempt_a_nonempty_supplied_plan(self):
        self._install_sdk_pair(equal=True)
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        coordinator = self.coordinator(adapter)
        with self.unit_of_work() as uow:
            before = uow.stores.execution.events_for_run("run-a")
        result = coordinator.execute(self.command())
        self.assertIs(result.status, CoordinatorStatus.UNSUPPORTED)
        self.assertIs(result.run.status, ActivityRunStatus.RUNNING)
        self.assertEqual(result.effects_attempted, 0)
        self.assertEqual(adapter.calls, [])
        self.assertEqual(coordinator.execute(self.command()), result)
        with self.unit_of_work() as uow:
            self.assertEqual(uow.stores.execution.events_for_run("run-a"), before)

    def test_completed_replay_does_not_repeat_effect(self) -> None:
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            base_projection = stores.realized_graphs.save(
                stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    "graph-current",
                )
            )
            desired_projection = stores.realized_graphs.save(
                stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    "graph-desired",
                )
            )
            unit_of_work.commit()
        self.connection.execute(
            """
            UPDATE cpk_activity_plans
            SET base_realized_projection_id = %s,
                desired_realized_projection_id = %s,
                desired_graph_revision = 1
            WHERE plan_id = 'plan-a'
            """,
            (base_projection.projection_id, desired_projection.projection_id),
        )
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )
        coordinator = self.coordinator(adapter)

        completed = coordinator.execute(self.command())
        replay = coordinator.execute(self.command())

        self.assertIs(completed.status, CoordinatorStatus.COMPLETED)
        self.assertIs(replay.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(adapter.calls, ["start-api"])
        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertEqual(
            [event.kind for event in events],
            [
                ActivityEventKind.RUN_OPENED,
                ActivityEventKind.RUN_STARTED,
                ActivityEventKind.STEP_STARTED,
                ActivityEventKind.STEP_SUCCEEDED,
                ActivityEventKind.RUN_SUCCEEDED,
            ],
        )

    def test_completed_progress_replays_exact_result_without_advancing(self) -> None:
        self.reset_execution_request(plan=two_step_plan())
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
            ActivityExecutionOutcome.succeeded(),
        )
        coordinator = self.coordinator(adapter)
        command = self.command(max_effects=1)

        progressed = coordinator.execute(command)
        replay = coordinator.execute(command)

        self.assertEqual(replay, progressed)
        self.assertIs(replay.status, CoordinatorStatus.PROGRESSED)
        self.assertEqual(replay.activity_id, "wait-api")
        self.assertEqual(adapter.calls, ["start-api"])
        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertEqual(
            [event.kind for event in events],
            [
                ActivityEventKind.RUN_OPENED,
                ActivityEventKind.RUN_STARTED,
                ActivityEventKind.STEP_STARTED,
                ActivityEventKind.STEP_SUCCEEDED,
            ],
        )

        completed = coordinator.execute(
            self.command(max_effects=1, idempotency_key="execute-b")
        )
        self.assertIs(completed.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(adapter.calls, ["start-api", "wait-api"])

    def test_completed_replay_preserves_complete_scopes_and_large_effect_bound(
        self,
    ) -> None:
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )
        coordinator = self.coordinator(adapter)
        scopes = tuple(PolicyScope)
        self.assertGreater(len(scopes), 16)
        command = self.command(scopes=scopes, max_effects=2**31)

        completed = coordinator.execute(command)
        replay = coordinator.execute(command)

        self.assertEqual(replay, completed)
        self.assertEqual(adapter.calls, ["start-api"])
        with self.unit_of_work() as unit_of_work:
            receipt = unit_of_work.stores.execution.command_receipt_for_idempotency(
                "run-a",
                "execute-a",
            )
        self.assertIsInstance(receipt, ExecutionCommandReceiptRecord)
        assert receipt is not None
        self.assertEqual(
            receipt.authority_scopes,
            tuple(sorted(scopes, key=lambda scope: scope.value)),
        )
        self.assertEqual(receipt.max_effects, 2**31)
        stored_bound = self.connection.execute(
            "SELECT max_effects FROM cpk_execution_command_receipts "
            "WHERE run_id = 'run-a' AND idempotency_key = 'execute-a'"
        ).fetchone()
        self.assertEqual(stored_bound, (str(2**31),))

    def test_reused_command_key_rejects_changed_intent_before_progress(self) -> None:
        self.reset_execution_request(plan=two_step_plan())
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
            ActivityExecutionOutcome.succeeded(),
        )
        coordinator = self.coordinator(adapter)
        coordinator.execute(self.command(max_effects=1))

        with self.assertRaisesRegex(
            ExecutionCoordinatorConflict,
            "idempotency key conflicts",
        ):
            coordinator.execute(self.command(max_effects=2))

        self.assertEqual(adapter.calls, ["start-api"])
        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertEqual(len(events), 4)

    def test_incomplete_command_replay_reads_current_run_without_progress(self) -> None:
        self.claim_and_start()
        interruption = KeyboardInterrupt()
        adapter = RecordingAdapter(self.tracker, interruption)
        coordinator = self.coordinator(adapter)

        with self.assertRaises(KeyboardInterrupt) as captured:
            coordinator.execute(self.command())
        self.assertIs(captured.exception, interruption)
        self.connection.execute(
            "UPDATE cpk_activity_runs SET status = 'paused' WHERE run_id = 'run-a'"
        )

        replay = coordinator.execute(self.command())

        self.assertIs(replay.status, CoordinatorStatus.UNCERTAIN)
        self.assertIs(replay.run.status, ActivityRunStatus.PAUSED)
        self.assertEqual(replay.effects_attempted, 0)
        self.assertIsNone(replay.activity_id)
        self.assertEqual(adapter.calls, ["start-api"])

    def test_completion_persistence_fault_leaves_attention_receipt(self) -> None:
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )
        coordinator = self.coordinator(adapter)
        persistence_error = RuntimeError("receipt-persistence-canary")

        with mock.patch.object(
            PostgresExecutionStore,
            "complete_command_receipt",
            side_effect=persistence_error,
        ):
            with self.assertRaises(RuntimeError) as captured:
                coordinator.execute(self.command())

        self.assertIs(captured.exception, persistence_error)
        replay = coordinator.execute(self.command())
        self.assertIs(replay.status, CoordinatorStatus.UNCERTAIN)
        self.assertEqual(replay.effects_attempted, 0)
        self.assertEqual(adapter.calls, ["start-api"])

    def test_command_receipt_rejects_malformed_completion_and_store_truth(self) -> None:
        self.claim_and_start()
        coordinator = self.coordinator(
            RecordingAdapter(
                self.tracker,
                ActivityExecutionOutcome.succeeded(),
            )
        )
        coordinator.execute(self.command())
        with self.unit_of_work() as unit_of_work:
            receipt = unit_of_work.stores.execution.command_receipt_for_idempotency(
                "run-a",
                "execute-a",
            )
        assert receipt is not None
        assert receipt.result is not None

        malformed = (
            (
                "fingerprint",
                lambda: replace(receipt, intent_fingerprint="0" * 64),
            ),
            (
                "effect-bound",
                lambda: replace(
                    receipt,
                    result=replace(receipt.result, effects_attempted=2),
                ),
            ),
            (
                "run-lineage",
                lambda: replace(
                    receipt,
                    result=replace(
                        receipt.result,
                        run=replace(receipt.result.run, plan_id="plan-other"),
                    ),
                ),
            ),
            (
                "completion-time",
                lambda: replace(
                    receipt,
                    completed_at="2026-07-22T00:00:00Z",
                ),
            ),
        )
        for boundary, mutation in malformed:
            with self.subTest(boundary=boundary):
                with self.assertRaises(OperationsRecordError):
                    mutation()

        self.connection.execute(
            "UPDATE cpk_execution_command_receipts "
            "SET initial_run = jsonb_set(initial_run, '{plan_id}', '\"plan-other\"') "
            "WHERE run_id = 'run-a' AND idempotency_key = 'execute-a'"
        )
        with self.unit_of_work() as unit_of_work:
            with self.assertRaises(OperationsRecordError):
                unit_of_work.stores.execution.command_receipt_for_idempotency(
                    "run-a",
                    "execute-a",
                )

    def test_incoherent_pinned_graph_material_fails_before_step_intent(self) -> None:
        self.connection.execute(
            """
            INSERT INTO cpk_workspaces (workspace_id, name, lifecycle)
            VALUES ('workspace-b', 'Workspace B', 'created');
            """
        )
        with self.unit_of_work() as unit_of_work:
            unit_of_work.stores.graphs.save(
                GraphVersionRecord.from_graph(
                    graph_id="graph-desired-b",
                    workspace_id="workspace-b",
                    version=1,
                    graph=DeploymentGraph("desired-b"),
                    created_by="operator-a",
                    created_at="2026-07-22T12:00:45Z",
                )
            )
            desired_projection = (
                unit_of_work.stores.realized_graphs.identity_for_authored(
                    "workspace-b",
                    "graph-desired-b",
                )
            )
            unit_of_work.stores.realized_graphs.save(desired_projection)
            unit_of_work.commit()
        original_desired_projection_id = self.connection.execute(
            """
            SELECT desired_realized_projection_id
            FROM cpk_activity_plans
            WHERE plan_id = 'plan-a'
            """
        ).fetchone()[0]
        self.claim_and_start()
        self.connection.execute(
            """
            UPDATE cpk_activity_plans
            SET desired_graph_id = 'graph-desired-b',
                desired_realized_projection_id = %s
            WHERE plan_id = 'plan-a'
            """,
            (desired_projection.projection_id,),
        )
        try:
            adapter = RecordingAdapter(
                self.tracker,
                ActivityExecutionOutcome.succeeded(),
            )

            with self.assertRaisesRegex(
                ExecutionCoordinatorConflict,
                "desired graph must match execution workspace",
            ):
                self.coordinator(adapter).execute(self.command())

            self.assertEqual(adapter.calls, [])
            with self.unit_of_work() as unit_of_work:
                events = unit_of_work.stores.execution.events_for_run("run-a")
            self.assertEqual(
                [event.kind for event in events],
                [
                    ActivityEventKind.RUN_OPENED,
                    ActivityEventKind.RUN_STARTED,
                ],
            )
        finally:
            self.connection.execute(
                """
                UPDATE cpk_activity_plans
                SET desired_graph_id = 'graph-desired',
                    desired_realized_projection_id = %s
                WHERE plan_id = 'plan-a'
                """,
                (original_desired_projection_id,),
            )

    def test_adapter_exception_records_uncertainty_and_does_not_blind_replay(self) -> None:
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, RuntimeError("lost result"))

        uncertain = self.coordinator(adapter).execute(self.command())
        replay = self.coordinator(adapter).execute(self.command())

        self.assertIs(uncertain.status, CoordinatorStatus.UNCERTAIN)
        self.assertIs(replay.status, CoordinatorStatus.UNCERTAIN)
        self.assertEqual(adapter.calls, ["start-api"])
        with self.unit_of_work() as unit_of_work:
            run = unit_of_work.stores.execution.get_run("run-a")
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertIs(run.status, ActivityRunStatus.RUNNING)
        self.assertEqual(events[-1].kind, ActivityEventKind.STEP_UNCERTAIN)
        self.assertEqual(events[-1].failure.category, FailureCategory.UNCERTAIN)

    def test_foreign_runtime_result_becomes_uncertainty_without_persisting_row(self) -> None:
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            RuntimeEffectResult.succeeded("foreign-effect-canary"),
        )

        result = None
        escaped = None
        try:
            result = self.coordinator(adapter).execute(self.command())
        except ExecutionCoordinatorConflict as error:
            escaped = error

        if escaped is not None:
            self.assertEqual(str(escaped), "effect attempt fold truth is invalid")
            self.assertIsNone(escaped.__cause__)
            self.assertIsNone(escaped.__context__)
        self.assertIsNone(
            escaped,
            "foreign runtime result must fold one direct uncertain outcome",
        )
        assert result is not None

        self.assertIs(result.status, CoordinatorStatus.UNCERTAIN)
        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
            workspace_a = unit_of_work.stores.observed_state.latest("workspace-a", "api")
            workspace_b = unit_of_work.stores.observed_state.latest("workspace-b", "api")
        self.assertIsNone(workspace_a)
        self.assertIsNone(workspace_b)
        self.assertEqual(events[-1].kind, ActivityEventKind.STEP_UNCERTAIN)
        self.assertEqual(
            events[-1].failure.code,
            "runtime.effect-uncertain",
        )

    def test_started_event_without_durable_attempt_never_blindly_restarts(self) -> None:
        self.claim_and_start()
        with self.unit_of_work() as unit_of_work:
            stores = unit_of_work.stores
            stores.execution.add_event(
                ActivityEventRecord(
                    "manual-step-intent",
                    "run-a",
                    stores.execution.next_event_ordinal("run-a"),
                    ActivityEventKind.STEP_STARTED,
                    "2026-07-22T13:00:30Z",
                    activity_id="start-api",
                )
            )
            unit_of_work.commit()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )

        with self.assertRaises(ExecutionCoordinatorConflict) as caught:
            self.coordinator(adapter).execute(self.command())

        self.assertEqual(
            str(caught.exception),
            "effect attempt start truth is invalid",
        )
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        self.assertEqual(adapter.calls, [])

    def test_failed_and_unsupported_outcomes_fail_run_but_remain_distinct(self) -> None:
        self.claim_and_start()
        failed = self.coordinator(
            RecordingAdapter(
                self.tracker,
                ActivityExecutionOutcome.failed(
                    FailureEvidence(
                        FailureCategory.TERMINAL,
                        "adapter-failed",
                        "adapter reported failure",
                    )
                ),
            )
        ).execute(self.command())

        self.assertIs(failed.status, CoordinatorStatus.FAILED)
        self.assertIs(failed.run.status, ActivityRunStatus.FAILED)

        self.reset_execution_request(plan=single_activity_plan())
        self.claim_and_start()
        unsupported = self.coordinator(
            RecordingAdapter(
                self.tracker,
                ActivityExecutionOutcome.unsupported(
                    FailureEvidence(
                        FailureCategory.OPERATOR_REVIEW,
                        "unsupported-capability",
                        "adapter does not support this operation",
                    )
                ),
            )
        ).execute(self.command())

        self.assertIs(unsupported.status, CoordinatorStatus.FAILED)
        self.assertIs(unsupported.run.status, ActivityRunStatus.FAILED)
        with self.unit_of_work() as unit_of_work:
            events = unit_of_work.stores.execution.events_for_run("run-a")
        self.assertEqual(events[-2].kind, ActivityEventKind.STEP_UNSUPPORTED)
        self.assertEqual(events[-2].failure.code, "runtime.effect-unsupported")
        self.assertEqual(
            set(events[-2].evidence.descriptor()),
            {"effect_attempt"},
        )

    def test_nested_completion_receives_the_identical_fence_object(self) -> None:
        self.claim_and_start()
        lifecycle = RecordingLifecycle(self.lifecycle())
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )
        command = self.command()
        coordinator = self.coordinator(
            adapter,
            lifecycle=lifecycle,
        )

        result = coordinator.execute(command)

        self.assertIs(result.status, CoordinatorStatus.COMPLETED)
        terminal = tuple(
            value for value in lifecycle.commands if isinstance(value, CompleteActivityRun)
        )
        self.assertEqual(len(terminal), 1)
        self.assertIs(terminal[0].fence, command.fence)

    def test_nested_failure_receives_the_identical_fence_object(self) -> None:
        self.claim_and_start()
        lifecycle = RecordingLifecycle(self.lifecycle())
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.failed(
                FailureEvidence(
                    FailureCategory.TERMINAL,
                    "adapter-failed",
                    "adapter reported failure",
                )
            ),
        )
        command = self.command()
        coordinator = self.coordinator(
            adapter,
            lifecycle=lifecycle,
        )

        result = coordinator.execute(command)

        self.assertIs(result.status, CoordinatorStatus.FAILED)
        terminal = tuple(
            value for value in lifecycle.commands if isinstance(value, FailActivityRun)
        )
        self.assertEqual(len(terminal), 1)
        self.assertIs(terminal[0].fence, command.fence)

    def test_worker_scope_and_claim_ownership_are_checked_before_adapter(self) -> None:
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )
        with self.assertRaises(ExecutionCoordinatorDenied):
            self.coordinator(adapter).execute(self.command(scopes=()))
        with self.assertRaises(ExecutionCoordinatorDenied):
            self.coordinator(adapter).execute(self.command(worker_id="worker-b"))

        self.assertEqual(adapter.calls, [])

    def test_all_writer_phases_reject_stale_fence_without_progress(self) -> None:
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        coordinator = self.coordinator(adapter)
        stale = self.command(generation=2)
        activity = single_activity_plan().activities[0]

        def retained_state():
            with self.unit_of_work() as uow:
                return (
                    uow.stores.execution.get_request("request-a"),
                    uow.stores.execution.get_run("run-a"),
                    uow.stores.execution.events_for_run("run-a"),
                )

        before = retained_state()
        phases = (
            lambda: coordinator._load_context(stale),
            lambda: coordinator._record_step_event(stale, activity, ActivityEventKind.STEP_STARTED),
            lambda: coordinator._record_outcome(stale, activity, ActivityExecutionOutcome.succeeded()),
        )
        for phase in phases:
            with self.subTest(phase=phase):
                with self.assertRaises(ExecutionCoordinatorDenied):
                    phase()
                self.assertEqual(retained_state(), before)
                self.assertEqual(adapter.calls, [])

    def test_all_writer_phases_lock_request_before_run_and_recheck_fence(self) -> None:
        self.claim_and_start()
        adapter = RecordingAdapter(self.tracker, ActivityExecutionOutcome.succeeded())
        activity = single_activity_plan().activities[0]

        def retained_state():
            with self.unit_of_work() as uow:
                return (
                    uow.stores.execution.get_request("request-a"),
                    uow.stores.execution.get_run("run-a"),
                    uow.stores.execution.events_for_run("run-a"),
                )

        def wait_for_blocker(future, worker_pid, blocker_pid):
            deadline = time.monotonic() + 5
            while blocker_pid not in self.connection.execute(
                "SELECT pg_blocking_pids(%s)", (worker_pid,)
            ).fetchone()[0]:
                if future.done():
                    future.result()
                    self.fail("writer phase completed without taking the required lock")
                if time.monotonic() >= deadline:
                    self.fail("writer phase did not wait for the required row lock")
                time.sleep(0.01)

        for phase in ("context", "step", "outcome"):
            with self.subTest(phase=phase):
                self.connection.execute(
                    "UPDATE cpk_execution_requests SET claim_generation=1 "
                    "WHERE request_id='request-a'"
                )
                worker_pids: queue.Queue[int] = queue.Queue()

                def connection_factory():
                    connection = psycopg.connect(self.database_url)
                    worker_pids.put(connection.info.backend_pid)
                    return connection

                coordinator = self.coordinator(adapter,
                    unit_of_work_factory=lambda: PostgresUnitOfWork(connection_factory))
                command = self.command()
                invoke = {
                    "context": lambda: coordinator._load_context(command),
                    "step": lambda: coordinator._record_step_event(
                        command, activity, ActivityEventKind.STEP_STARTED),
                    "outcome": lambda: coordinator._record_outcome(
                        command, activity, ActivityExecutionOutcome.succeeded()),
                }[phase]
                with psycopg.connect(self.database_url) as request_blocker, \
                        psycopg.connect(self.database_url) as run_blocker, \
                        concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    try:
                        request_blocker.execute(
                            "SELECT request_id FROM cpk_execution_requests "
                            "WHERE request_id='request-a' FOR UPDATE"
                        )
                        future = executor.submit(invoke)
                        worker_pid = worker_pids.get(timeout=5)
                        wait_for_blocker(future, worker_pid, request_blocker.info.backend_pid)
                        # The phase must not have locked the run ahead of its request.
                        run_blocker.execute(
                            "SELECT run_id FROM cpk_activity_runs "
                            "WHERE run_id='run-a' FOR UPDATE NOWAIT"
                        )
                        # A claim change committed while the phase waits must be observed.
                        request_blocker.execute(
                            "UPDATE cpk_execution_requests SET claim_generation=2 "
                            "WHERE request_id='request-a'"
                        )
                        request_blocker.commit()
                        wait_for_blocker(future, worker_pid, run_blocker.info.backend_pid)
                        # It must retain the request lock while acquiring the run lock.
                        with psycopg.connect(self.database_url) as probe:
                            with self.assertRaises(psycopg.errors.LockNotAvailable):
                                probe.execute(
                                    "SELECT request_id FROM cpk_execution_requests "
                                    "WHERE request_id='request-a' FOR UPDATE NOWAIT"
                                )
                            probe.rollback()
                        before = retained_state()
                        run_blocker.commit()
                        with self.assertRaises(ExecutionCoordinatorDenied):
                            future.result(timeout=5)
                        self.assertEqual(retained_state(), before)
                        self.assertEqual(adapter.calls, [])
                    finally:
                        request_blocker.rollback()
                        run_blocker.rollback()

    def test_claimed_run_must_be_started_before_coordinator_execution(self) -> None:
        self.claim()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
        )

        with self.assertRaisesRegex(ExecutionCoordinatorConflict, "must be started"):
            self.coordinator(adapter).execute(self.command())

        self.assertEqual(adapter.calls, [])

    def test_max_effects_limits_progress_without_losing_schedule(self) -> None:
        self.reset_execution_request(plan=two_step_plan())
        self.claim_and_start()
        adapter = RecordingAdapter(
            self.tracker,
            ActivityExecutionOutcome.succeeded(),
            ActivityExecutionOutcome.succeeded(),
        )

        progressed = self.coordinator(adapter).execute(self.command(max_effects=1))
        completed = self.coordinator(adapter).execute(
            self.command(max_effects=2, idempotency_key="execute-b")
        )

        self.assertIs(progressed.status, CoordinatorStatus.PROGRESSED)
        self.assertEqual(progressed.effects_attempted, 1)
        self.assertEqual(progressed.activity_id, "wait-api")
        self.assertIs(completed.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(adapter.calls, ["start-api", "wait-api"])

    def test_next_activity_sees_side_evidence_written_by_prior_activity(self) -> None:
        self.reset_execution_request(plan=two_step_plan())
        self.claim_and_start()
        adapter = SideEvidenceWritingAdapter(self.tracker)

        result = self.coordinator(adapter).execute(self.command(max_effects=2))

        self.assertIs(result.status, CoordinatorStatus.COMPLETED)
        self.assertEqual(adapter.calls, ["start-api", "wait-api"])
        self.assertEqual(adapter.active_during_calls, [0, 0])
        self.assertEqual(adapter.contexts[0].ingress_resources, ())
        self.assertEqual(
            [resource.tunnel_id for resource in adapter.contexts[1].ingress_resources],
            ["tunnel-001"],
        )
        self.assertEqual(
            [
                secret.secret_ref.reference_id
                for secret in adapter.contexts[1].generated_ingress_secrets
            ],
            ["secret://generated/ingress/workspace-a/token"],
        )

    def claim(self) -> None:
        self.lifecycle_with_ids("run-a", "event-open", "action-claim").execute(
            ClaimAndOpenActivityRun(
                "request-a",
                self.authority(),
                ExecutionLeaseDuration(600),
                IdempotencyKey("claim-a"),
            )
        )

    def claim_and_start(self) -> None:
        self.claim()
        self.lifecycle_with_ids("event-start", "action-start").execute(
            StartActivityRun(
                "run-a",
                self.authority(),
                ExecutionLeaseFence("worker-a", 1),
                IdempotencyKey("start-a"),
            )
        )

    def seed_execution_request(self, *, plan: ActivityPlan, base_graph=None, desired_graph=None, product_document=None, derivation_profile=None, source_only=False) -> None:
        self.connection.execute(
            """
            INSERT INTO cpk_workspaces (workspace_id, name, lifecycle)
            VALUES ('workspace-a', 'Workspace A', 'created');
            INSERT INTO cpk_operation_sessions
              (session_id, workspace_id, actor_id, title, status, created_at)
            VALUES ('session-a', 'workspace-a', 'operator-a', 'Deploy', 'open',
                    '2026-07-22T12:01:00Z');
            """
        )
        with self.unit_of_work() as unit_of_work:
            product_document = product_document or ProductDescriptorCodec().encode_document(
                ContainerServerProduct(
                    identity=ProductIdentity("control-plane-kit", "hello-server", 1),
                    image=OciImageReference(
                        "ghcr.io",
                        "openj92/control-plane-kit-servers/hello-server",
                        "sha256:" + "a" * 64,
                        tag="v1",
                    ),
                    runtime_contract=ProductRuntimeContract(),
                    display_name="hello-server",
                    description="test product descriptor",
                )
            )
            product_reference = ProductReference.from_document(product_document)
            unit_of_work.stores.graphs.save(
                GraphVersionRecord.from_graph(
                    graph_id="graph-current",
                    workspace_id="workspace-a",
                    version=1,
                    graph=_realized_graph("current", plan, product_reference) if base_graph is None else base_graph,
                    created_by="operator-a",
                    created_at="2026-07-22T12:00:00Z",
                )
            )
            unit_of_work.stores.graphs.save(
                GraphVersionRecord.from_graph(
                    graph_id="graph-desired",
                    workspace_id="workspace-a",
                    version=2,
                    graph=_realized_graph("desired", plan, product_reference) if desired_graph is None else desired_graph,
                    created_by="operator-a",
                    created_at="2026-07-22T12:00:30Z",
                )
            )
            base_projection = (
                unit_of_work.stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    "graph-current",
                )
            )
            desired_projection = (
                unit_of_work.stores.realized_graphs.identity_for_authored(
                    "workspace-a",
                    "graph-desired",
                )
            )
            unit_of_work.stores.realized_graphs.save(base_projection)
            unit_of_work.stores.realized_graphs.save(desired_projection)
            unit_of_work.stores.workspaces.set_current_graph("workspace-a", "graph-current")
            workspace = unit_of_work.stores.workspaces.set_desired_graph("workspace-a", "graph-desired")
            unit_of_work.stores.registered_products.register(
                workspace_id="workspace-a",
                descriptor_document=product_document,
                source=InlineDescriptorSource(),
                imported_by="operator-a",
                imported_at="2026-07-22T12:01:30Z",
            )
            unit_of_work.stores.activity_history.add_plan(
                ActivityPlanRecord(
                    "plan-a",
                    "session-a",
                    "graph-current",
                    "graph-desired",
                    ActivityPlanStatus.PLANNED,
                    "2026-07-22T12:02:00Z",
                    plan,
                    base_realized_projection_id=base_projection.projection_id,
                    desired_realized_projection_id=(
                        desired_projection.projection_id
                    ),
                    derivation_profile=derivation_profile,
                    desired_graph_revision=workspace.desired_graph_revision,
                )
            )
            unit_of_work.commit()
        if source_only:
            return
        self.admit_prepared_execution(plan)

    def admit_prepared_execution(self, plan):
        from control_plane_kit_core.policies import ApprovalPolicy
        from control_plane_kit_core.approval_subjects import ActivityPlanApprovalSubject
        from control_plane_kit_operations.records import ApprovalRequestRecord, ApprovalDecisionRecord, ApprovalDecisionKind
        from tests.receiver_scope_history_fixture import admit_fixture_plan, insert_recorded_request
        requirement = ApprovalPolicy().requirement_for(plan)
        with self.unit_of_work() as uow:
            uow.stores.activity_history.add_approval_request(ApprovalRequestRecord(
                "approval-request-a", "session-a", ActivityPlanApprovalSubject("plan-a"), "operator-a",
                "2026-07-22T12:03:00Z", requirement.required_scope, requirement.max_risk, requirement.destructive))
            uow.stores.activity_history.add_approval_decision(ApprovalDecisionRecord(
                "approval-decision-a", "approval-request-a", "manager-a", ApprovalDecisionKind.APPROVED,
                requirement.required_scope, "2026-07-22T12:03:30Z"))
            uow.commit()
        if not plan.activities:
            # Explicit predecessor empty-plan history for coordinator zero-step
            # and forged-plan laws. Admission intentionally rejects empty plans.
            insert_recorded_request(self.connection)
        else:
            scopes = [PolicyScope.PLAN_EXECUTE]
            with self.unit_of_work() as uow:
                source = uow.stores.activity_history.get_plan("plan-a")
                base_projection = uow.stores.realized_graphs.get(source.base_realized_projection_id)
                desired_projection = uow.stores.realized_graphs.get(source.desired_realized_projection_id)
            for projection in (base_projection, desired_projection):
                graph = DEFAULT_GRAPH_CODEC.decode(projection.graph_descriptor)
                if any(runtime.authority_ref is not None for runtime in graph.runtimes.values()):
                    scopes.append(PolicyScope.RUNTIME_AUTHORITY_USE)
                if graph.public_ingresses:
                    scopes.append(PolicyScope.INGRESS_AUTHORITY_USE)
            admit_fixture_plan(self, actor_scopes=tuple(dict.fromkeys(scopes)))

    def reset_execution_request(self, *, plan: ActivityPlan, base_graph=None, desired_graph=None, product_document=None, derivation_profile=None, source_only=False) -> None:
        self.connection.execute("TRUNCATE TABLE cpk_workspaces CASCADE")
        self.ids = Sequence()
        self.seed_execution_request(plan=plan, base_graph=base_graph, desired_graph=desired_graph,
            product_document=product_document, derivation_profile=derivation_profile, source_only=source_only)


def single_activity_plan() -> ActivityPlan:
    return ActivityPlan(
        (PlannedActivity(ActivityId("start-api"), StartNode(NodeTarget("api"))),)
    )


def two_step_plan() -> ActivityPlan:
    return ActivityPlan(
        (
            PlannedActivity(ActivityId("start-api"), StartNode(NodeTarget("api"))),
            PlannedActivity(
                ActivityId("wait-api"),
                StartNode(NodeTarget("api-ready")),
                (ActivityDependency(ActivityId("start-api")),),
            ),
        )
    )


def _realized_graph(
    name: str,
    plan: ActivityPlan,
    product_reference: ProductReference,
) -> DeploymentGraph:
    node_ids = tuple(
        activity.operation.target.node_id for activity in plan.activities
    )
    nodes = {
        node_id: Node(
            node_id,
            BlockFamily.APPLICATION,
            BlockSpec(node_id),
            "container-server",
            "docker",
            BlockSockets(),
            metadata={
                "product_identity": product_reference.identity.key,
                "product_descriptor_digest": (
                    product_reference.descriptor_sha256.value
                ),
            },
        )
        for node_id in node_ids
    }
    return DeploymentGraph(
        name,
        nodes=nodes,
        runtimes={
            "docker": RuntimeRecord(
                "docker",
                RuntimeKind.DOCKER,
                children=node_ids,
            )
        },
    )


def _cloudflare_resource(
    *,
    workspace_id: str,
    source_run_id: str,
    source_activity_id: str,
    source_event_id: str,
) -> CloudflareOwnedIngressResource:
    return CloudflareOwnedIngressResource(
        workspace_id=workspace_id,
        runtime_id="docker",
        ingress_id="gateway-public",
        authority_ref=IngressAuthorityReference("openj92-public-ingress"),
        provider_kind=IngressAuthorityProviderKind.CLOUDFLARE,
        tunnel_name="cpk-gateway-001",
        tunnel_id="tunnel-001",
        dns_record_id="dns-001",
        hostname="cpk-gateway-001.openj92.dev",
        zone_id="zone-openj92",
        lifecycle=PublicIngressLifecycle.EPHEMERAL,
        created_at="2026-07-22T13:01:05Z",
        observed_at="2026-07-22T13:01:06Z",
        source_run_id=source_run_id,
        source_activity_id=source_activity_id,
        source_event_id=source_event_id,
    )


if __name__ == "__main__":
    unittest.main()
