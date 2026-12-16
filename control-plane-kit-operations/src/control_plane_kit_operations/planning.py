"""Planning-stage operation commands."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from control_plane_kit_core.operations.commands import OperatorCommandKind
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.secret_selections import SecretVersionSelection
from control_plane_kit_core.planning import (
    ActivityPlan,
    InvalidActivityPlan,
    ReconcileNode,
    StartNode,
)
from control_plane_kit_core.topology import (
    DEFAULT_GRAPH_CODEC,
    DeploymentGraph,
    GraphDescriptorCodec,
    GraphDescriptorError,
    GraphValidationError,
    validate_graph,
)
from control_plane_kit_operations.deployment_transitions import (
    Deploy,
    DeploymentTransition,
    InitialDeployment,
    NoOpDeployment,
    TeardownDeployment,
    UpdateDeployment,
)
from control_plane_kit_operations.graph_authoring import (
    GraphAuthoringError,
    GraphAuthoringService,
    SecretVersionMetadataReader,
    SetDesiredGraphCommand,
    _consume_secret_preparation,
    validate_proposed_graph_id,
    product_references_in_graph,
    admit_graph_secret_selections,
    original_carried_secret_graph,
)
from control_plane_kit_operations.products import ProductRegistrationNotFound, RegisteredProductStatus
from control_plane_kit_operations.receiver_lifecycle import (
    ReceiverLifecycleExpectation, ReceiverLifecycleStorageError, _expectation_member,
    _receiver_action_payload, _receiver_replay_payload, _check_receiver_expectation,
    _receiver_sources, _validate_receiver_admission, _validate_receiver_reference,
    derive_receiver_bindings,
)
from control_plane_kit_operations.records import (
    ActivityPlanRecord,
    ActivityPlanStatus,
    OperationActionRecord,
    OperationSessionStatus,
    OperationsRecordError,
    GraphVersionRecord,
    RealizedGraphProjectionRecord,
)
from control_plane_kit_operations.runtime_authorities import (
    RuntimeAuthorityRegistrationError,
    _admitted_runtime_authority_deliveries,
)
from control_plane_kit_operations.runtime_management_admission import (
    retained_image_has_pull_authority,
    runtime_management_plan_profile,
    runtime_management_planning_is_unsupported,
)
from control_plane_kit_operations.plan_derivation import (
    HttpVerificationPlanningIntent,
    ManagedVerificationPlanningIntent,
    PlanDerivationError,
    PlanDerivationProfile,
    derive_activity_plan,
    planning_derivation_matches_action,
)
from control_plane_kit_operations.workflows import (
    IdempotencyKey,
    InvalidOperationCommand,
)


class DesiredGraphCommandError(RuntimeError):
    """Base error for desired-graph command interpretation."""


class DesiredGraphIdempotencyConflict(DesiredGraphCommandError):
    """Raised when one idempotency key is reused for different graph intent."""


class DesiredGraphSessionConflict(DesiredGraphCommandError):
    """Raised when an operation session cannot own this graph edit."""


class DesiredGraphWorkspaceNotFound(DesiredGraphCommandError):
    """Raised when command workspace truth does not exist."""


class StaleDesiredGraph(DesiredGraphCommandError):
    """Raised when desired graph truth changed since the operator read it."""


class ActivityPlanningError(RuntimeError):
    """Base error for transactional activity-plan derivation."""


class ActivityPlanningGraphInvalid(ActivityPlanningError):
    """Raised when durable graph data cannot enter the typed planning pipeline."""


class ActivityPlanningGraphStateConflict(ActivityPlanningError):
    """Raised when graph pointers are absent, stale, or cross-workspace truth."""


class ActivityPlanningIdempotencyConflict(ActivityPlanningError):
    """Raised when one idempotency key is reused for different planning intent."""


class ActivityPlanningSessionConflict(ActivityPlanningError):
    """Raised when an operation session cannot own planning intent."""


class ActivityPlanningWorkspaceNotFound(ActivityPlanningError):
    """Raised when workspace truth does not exist."""


_DEPLOYMENT_TRANSITION_TYPES = (
    InitialDeployment,
    UpdateDeployment,
    TeardownDeployment,
    NoOpDeployment,
)


@dataclass(frozen=True)
class SetDesiredGraph:
    """Replace one workspace's desired topology through an operation session."""

    session_id: str
    workspace_id: str
    actor_id: str
    graph: DeploymentGraph
    expected_desired_graph_id: str | None
    idempotency_key: IdempotencyKey
    expected_desired_realized_projection_id: str | None = None
    expected_desired_graph_revision: int = 0
    proposed_graph_id: str | None = None
    receiver_lifecycle: ReceiverLifecycleExpectation | None = field(default=None, kw_only=True)
    actor_scopes: tuple[PolicyScope, ...] = field(default=(), kw_only=True)
    explicit_secret_choices: Mapping[str, tuple[SecretVersionSelection, ...]] = field(
        default_factory=dict, kw_only=True)

    def __post_init__(self) -> None:
        _required_text(self.session_id, "session_id")
        _required_text(self.workspace_id, "workspace_id")
        _required_text(self.actor_id, "actor_id")
        if not isinstance(self.graph, DeploymentGraph):
            raise InvalidOperationCommand("graph must be DeploymentGraph")
        if self.expected_desired_graph_id is not None:
            _required_text(
                self.expected_desired_graph_id,
                "expected_desired_graph_id",
            )
        if self.expected_desired_realized_projection_id is not None:
            _required_text(
                self.expected_desired_realized_projection_id,
                "expected_desired_realized_projection_id",
            )
        if (
            type(self.expected_desired_graph_revision) is not int
            or self.expected_desired_graph_revision < 0
        ):
            raise InvalidOperationCommand(
                "expected_desired_graph_revision must be nonnegative"
            )
        _require_idempotency_key(self.idempotency_key)
        try:
            admitted = _secret_authoring_command(self)
        except GraphAuthoringError:
            raise InvalidOperationCommand("desired graph secret choices are malformed") from None
        object.__setattr__(self, "explicit_secret_choices", admitted.explicit_secret_choices)
        if self.proposed_graph_id is not None:
            invalid_proposal = False
            try:
                validate_proposed_graph_id(self.proposed_graph_id)
            except GraphAuthoringError:
                invalid_proposal = True
            if invalid_proposal:
                raise InvalidOperationCommand(
                    "proposed_graph_id must be a bounded public graph reference"
                )

    def descriptor(self) -> dict[str, object]:
        result = {
            "command": OperatorCommandKind.SET_DESIRED_GRAPH.value,
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "actor_id": self.actor_id,
            "expected_desired_graph_id": self.expected_desired_graph_id,
            "expected_desired_realized_projection_id": (
                self.expected_desired_realized_projection_id
            ),
            "expected_desired_graph_revision": self.expected_desired_graph_revision,
            "idempotency_key": self.idempotency_key.value,
            "graph": _graph_summary(self.graph),
        }
        if self.proposed_graph_id is not None:
            result["proposed_graph_id"] = self.proposed_graph_id
        result.update(_expectation_member(self.receiver_lifecycle))
        result.update(_explicit_secret_choice_member(self))
        return result


@dataclass(frozen=True)
class DesiredGraphEditResult:
    """Durable desired-graph and operation-action evidence."""

    workspace_id: str
    previous_desired_graph_id: str | None
    graph_version_id: str
    graph_version: int
    action: OperationActionRecord
    desired_realized_projection_id: str
    desired_graph_revision: int
    replayed: bool = False

    def __post_init__(self) -> None:
        _required_text(self.workspace_id, "workspace_id")
        _required_text(self.graph_version_id, "graph_version_id")
        _required_text(
            self.desired_realized_projection_id,
            "desired_realized_projection_id",
        )
        if type(self.graph_version) is not int or self.graph_version < 1:
            raise InvalidOperationCommand("graph_version must be a positive integer")
        if type(self.desired_graph_revision) is not int or self.desired_graph_revision < 1:
            raise InvalidOperationCommand("desired_graph_revision must be positive")
        if self.action.action_type is not OperatorCommandKind.SET_DESIRED_GRAPH:
            raise InvalidOperationCommand(
                "desired graph result requires SET_DESIRED_GRAPH action evidence"
            )
        evidence = self.action.payload
        if evidence.get("workspace_id") != self.workspace_id:
            raise InvalidOperationCommand("action evidence workspace must match result")
        if evidence.get("desired_graph_id") != self.graph_version_id:
            raise InvalidOperationCommand("action evidence graph must match result")
        if (
            evidence.get("desired_realized_projection_id")
            != self.desired_realized_projection_id
        ):
            raise InvalidOperationCommand(
                "action evidence realized projection must match result"
            )
        if evidence.get("desired_graph_revision") != self.desired_graph_revision:
            raise InvalidOperationCommand(
                "action evidence desired revision must match result"
            )
        if evidence.get("previous_desired_graph_id") != self.previous_desired_graph_id:
            raise InvalidOperationCommand(
                "action evidence previous pointer must match result"
            )

    def descriptor(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "previous_desired_graph_id": self.previous_desired_graph_id,
            "desired_graph_id": self.graph_version_id,
            "desired_graph_version": self.graph_version,
            "desired_realized_projection_id": self.desired_realized_projection_id,
            "desired_graph_revision": self.desired_graph_revision,
            "action_id": self.action.action_id,
            "action_ordinal": self.action.ordinal,
            "replayed": self.replayed,
        }


@dataclass(frozen=True)
class RequestActivityPlan:
    """Request a plan for the graph pointers observed by the operator."""

    session_id: str
    workspace_id: str
    actor_id: str
    expected_current_graph_id: str
    expected_desired_graph_id: str
    idempotency_key: IdempotencyKey
    expected_current_realized_projection_id: str | None = None
    expected_desired_realized_projection_id: str | None = None
    expected_desired_graph_revision: int | None = None
    http_verification_intent: HttpVerificationPlanningIntent | None = field(default=None, kw_only=True)
    managed_verification: ManagedVerificationPlanningIntent | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.http_verification_intent is not None and type(self.http_verification_intent) is not HttpVerificationPlanningIntent:
            raise InvalidOperationCommand("HTTP verification planning intent is invalid")
        if ((self.managed_verification is not None and type(self.managed_verification) is not ManagedVerificationPlanningIntent)
                or (self.managed_verification is not None and self.http_verification_intent is not None)):
            raise InvalidOperationCommand("managed verification planning intent is invalid")
        _required_text(self.session_id, "session_id")
        _required_text(self.workspace_id, "workspace_id")
        _required_text(self.actor_id, "actor_id")
        _required_text(self.expected_current_graph_id, "expected_current_graph_id")
        _required_text(self.expected_desired_graph_id, "expected_desired_graph_id")
        for value, field_name in (
            (
                self.expected_current_realized_projection_id,
                "expected_current_realized_projection_id",
            ),
            (
                self.expected_desired_realized_projection_id,
                "expected_desired_realized_projection_id",
            ),
        ):
            if value is not None:
                _required_text(value, field_name)
        if (
            self.expected_desired_graph_revision is not None
            and (
                type(self.expected_desired_graph_revision) is not int
                or self.expected_desired_graph_revision < 0
            )
        ):
            raise InvalidOperationCommand(
                "expected_desired_graph_revision must be nonnegative"
            )
        _require_idempotency_key(self.idempotency_key)

    def descriptor(self) -> dict[str, object]:
        result = {
            "command": OperatorCommandKind.REQUEST_ACTIVITY_PLAN.value,
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "actor_id": self.actor_id,
            "expected_current_graph_id": self.expected_current_graph_id,
            "expected_desired_graph_id": self.expected_desired_graph_id,
            "expected_current_realized_projection_id": (
                self.expected_current_realized_projection_id
            ),
            "expected_desired_realized_projection_id": (
                self.expected_desired_realized_projection_id
            ),
            "expected_desired_graph_revision": self.expected_desired_graph_revision,
            "idempotency_key": self.idempotency_key.value,
        }
        if self.http_verification_intent is not None:
            result["http_verification_intent"] = self.http_verification_intent.value
        if self.managed_verification is not None:
            result["managed_verification"] = self.managed_verification.value
        return result


@dataclass(frozen=True)
class ActivityPlanningResult:
    """Durable plan and operation-action evidence from one command."""

    plan_record: ActivityPlanRecord
    action: OperationActionRecord
    transition: DeploymentTransition = field(repr=False)
    replayed: bool = False

    def __post_init__(self) -> None:
        if type(self.transition) not in _DEPLOYMENT_TRANSITION_TYPES:
            raise InvalidOperationCommand(
                "activity planning result requires DeploymentTransition"
            )
        if self.action.action_type is not OperatorCommandKind.REQUEST_ACTIVITY_PLAN:
            raise InvalidOperationCommand(
                "activity planning result requires REQUEST_ACTIVITY_PLAN action evidence"
            )
        if self.action.session_id != self.plan_record.session_id:
            raise InvalidOperationCommand("plan and action must belong to one session")
        evidence = self.action.payload
        if evidence.get("plan_id") != self.plan_record.plan_id:
            raise InvalidOperationCommand("action evidence must reference the plan")
        if evidence.get("base_graph_id") != self.plan_record.base_graph_id:
            raise InvalidOperationCommand("action evidence must reference base graph")
        if evidence.get("desired_graph_id") != self.plan_record.desired_graph_id:
            raise InvalidOperationCommand("action evidence must reference desired graph")
        if (
            evidence.get("base_realized_projection_id")
            != self.plan_record.base_realized_projection_id
        ):
            raise InvalidOperationCommand(
                "action evidence must reference base realized projection"
            )
        if (
            evidence.get("desired_realized_projection_id")
            != self.plan_record.desired_realized_projection_id
        ):
            raise InvalidOperationCommand(
                "action evidence must reference desired realized projection"
            )
        if (
            evidence.get("desired_graph_revision")
            != self.plan_record.desired_graph_revision
        ):
            raise InvalidOperationCommand(
                "action evidence must reference desired graph revision"
            )
        if not _bounded_text(evidence.get("workspace_id")):
            raise InvalidOperationCommand(
                "action evidence must reference a bounded workspace"
            )
        if not planning_derivation_matches_action(
            self.plan_record.derivation_profile, evidence,
        ):
            raise InvalidOperationCommand("plan and action derivation evidence must match")
        if derive_activity_plan(
            self.transition, profile=self.plan_record.derivation_profile,
        ) != self.plan_record.plan:
            raise InvalidOperationCommand(
                "deployment transition must compile to the persisted plan"
            )

    def descriptor(self) -> dict[str, object]:
        descriptor = {
            "plan_id": self.plan_record.plan_id,
            "session_id": self.plan_record.session_id,
            "base_graph_id": self.plan_record.base_graph_id,
            "desired_graph_id": self.plan_record.desired_graph_id,
            "base_realized_projection_id": (
                self.plan_record.base_realized_projection_id
            ),
            "desired_realized_projection_id": (
                self.plan_record.desired_realized_projection_id
            ),
            "desired_graph_revision": self.plan_record.desired_graph_revision,
            "ready_for_execution": self.plan_record.plan.ready_for_execution,
            "activity_count": len(self.plan_record.plan.activities),
            "action_id": self.action.action_id,
            "action_ordinal": self.action.ordinal,
            "replayed": self.replayed,
        }
        if self.plan_record.derivation_profile is not None:
            descriptor["derivation_profile"] = self.plan_record.derivation_profile.value
        return descriptor


class DesiredGraphCommandService:
    """Persist desired graph edits with operation action evidence."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], Any],
        *,
        clock: Callable[[], str],
        id_factory: Callable[[], str],
        secret_metadata_reader: SecretVersionMetadataReader | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock
        self._id_factory = id_factory
        # Reuse the existing private preparation owner, never its action-free writer.
        self._secret_preparation = GraphAuthoringService(unit_of_work_factory,
            graph_id_factory=id_factory, clock=clock, secret_metadata_reader=secret_metadata_reader)

    def _retained_child_action(self, session_id, idempotency_key):
        """Exact immutable receipt lookup for the owning preparation composition."""
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.stores.activity_history.action_for_idempotency(session_id, idempotency_key)

    def execute(self, command: SetDesiredGraph) -> DesiredGraphEditResult:
        fingerprint = _desired_graph_fingerprint(command)
        coordinate = (command.session_id, command.idempotency_key.value)
        with self._command_unit_of_work(command, fingerprint, coordinate) as (unit_of_work, prepared):
            # The intent digest excludes the action key. Bind both before lookup/replay.
            if (coordinate != (command.session_id, command.idempotency_key.value)
                    or fingerprint != _desired_graph_fingerprint(command)):
                raise DesiredGraphCommandError("desired graph intent changed during preparation")
            history = unit_of_work.stores.activity_history
            history.lock_action_idempotency(*coordinate)
            existing = history.action_for_idempotency(*coordinate)
            if existing is not None:
                result = _desired_graph_replay(unit_of_work, existing, fingerprint, command)
                unit_of_work.commit()
                return result
            lifecycle_guard = unit_of_work.stores.graphs.lock_receiver_lifecycle(
                command.workspace_id
            )
            session = _desired_session(unit_of_work, command)
            if session.status is not OperationSessionStatus.OPEN:
                raise DesiredGraphSessionConflict("operation session is not open")
            created_at = self._clock()
            try:
                # Preserve original input/product admission while this action
                # owner, rather than the action-free helper, owns all writes.
                SetDesiredGraphCommand(command.workspace_id, command.actor_id, command.graph,
                    command.expected_desired_graph_id, command.expected_desired_realized_projection_id,
                    command.expected_desired_graph_revision)
                stores = unit_of_work.stores
                workspace = stores.workspaces.get_for_update(command.workspace_id)
                if (workspace.desired_graph_id, workspace.desired_realized_projection_id,
                        workspace.desired_graph_revision) != (command.expected_desired_graph_id,
                        command.expected_desired_realized_projection_id, command.expected_desired_graph_revision):
                    raise StaleDesiredGraph("stale desired graph pointer")
                _check_receiver_expectation(workspace, command.receiver_lifecycle)
                references = product_references_in_graph(command.graph)
                for reference in references:
                    try:
                        registered = stores.registered_products.get(command.workspace_id, reference)
                    except ProductRegistrationNotFound as error:
                        raise GraphAuthoringError(f"unregistered product {reference.identity.key}") from error
                    if registered.status is not RegisteredProductStatus.ACTIVE:
                        raise GraphAuthoringError(f"unregistered product {reference.identity.key}")
                selected_input = command.graph
                if prepared is not None:
                    _consume_secret_preparation(unit_of_work, prepared.command, prepared)
                    selected_input = prepared.command.graph
                selected_graph = admit_graph_secret_selections(stores, workspace, selected_input,
                    prepared=prepared)
                graph = GraphVersionRecord.from_graph(
                    graph_id=command.proposed_graph_id or self._id_factory(), workspace_id=command.workspace_id,
                    version=stores.graphs.next_version_for_workspace(command.workspace_id), graph=selected_graph,
                    created_by=command.actor_id, created_at=created_at)
                projection = RealizedGraphProjectionRecord.identity_for_authored(authored_record=graph)
                bindings = derive_receiver_bindings(command.workspace_id, graph.graph_id,
                    projection.projection_id, projection.graph_descriptor)
                _validate_receiver_admission(stores, workspace, command.receiver_lifecycle, bindings, lifecycle_guard)
                payload = _receiver_action_payload({
                    "workspace_id": command.workspace_id,
                    "previous_desired_graph_id": command.expected_desired_graph_id,
                    "desired_graph_id": graph.graph_id,
                    "desired_realized_projection_id": projection.projection_id,
                    "desired_graph_revision": workspace.desired_graph_revision + 1,
                    "product_references": [reference.descriptor() for reference in references],
                }, command.receiver_lifecycle)
            except KeyError as error:
                raise DesiredGraphWorkspaceNotFound("workspace was not found") from error
            except (ReceiverLifecycleStorageError, OperationsRecordError):
                raise DesiredGraphCommandError("receiver graph admission is unavailable") from None
            except GraphAuthoringError as error:
                if "stale desired graph" in str(error):
                    raise StaleDesiredGraph(str(error)) from error
                raise DesiredGraphCommandError(str(error)) from error
            action = OperationActionRecord(
                action_id=self._id_factory(),
                session_id=command.session_id,
                ordinal=unit_of_work.stores.activity_history.next_action_ordinal(
                    command.session_id
                ),
                action_type=OperatorCommandKind.SET_DESIRED_GRAPH,
                actor_id=command.actor_id,
                payload=payload,
                created_at=created_at,
                idempotency_key=command.idempotency_key.value,
                intent_fingerprint=fingerprint,
            )
            try:
                stores.graphs._save(graph)
                stores.realized_graphs._save(projection)
                stores.activity_history.add_action(action)
                held = stores.workspaces.get_for_update(command.workspace_id)
                if held != workspace:
                    raise DesiredGraphCommandError("workspace graph truth changed")
                new_ids = _validate_receiver_admission(stores, held, command.receiver_lifecycle,
                    bindings, lifecycle_guard)
                stores.graphs._reserve_new_receiver_introductions(graph, projection,
                    action_id=action.action_id, session_id=action.session_id,
                    new_receiver_ids=new_ids, lifecycle_guard=lifecycle_guard)
                stores.graphs._persist_receiver_bindings(graph, projection, lifecycle_guard=lifecycle_guard)
                _receiver_sources(stores, held)
                _check_receiver_expectation(stores.workspaces.get_for_update(command.workspace_id),
                    command.receiver_lifecycle)
                updated = stores.workspaces._set_desired_graph(command.workspace_id,
                    graph.graph_id, projection.projection_id)
            except ReceiverLifecycleStorageError:
                raise DesiredGraphCommandError("receiver graph admission is unavailable") from None
            except GraphAuthoringError as error:
                raise DesiredGraphCommandError(str(error)) from None
            unit_of_work.commit()
            return DesiredGraphEditResult(
                workspace_id=command.workspace_id,
                previous_desired_graph_id=command.expected_desired_graph_id,
                graph_version_id=graph.graph_id,
                graph_version=graph.version,
                action=action,
                desired_realized_projection_id=(
                    projection.projection_id
                ),
                desired_graph_revision=updated.desired_graph_revision,
            )

    @contextmanager
    def _command_unit_of_work(self, command, fingerprint, coordinate):
        if not command.explicit_secret_choices:
            with self._unit_of_work_factory() as uow:
                yield uow, None
            return
        # Exact history wins before fresh authority/metadata. Keep replay on this UoW.
        with self._unit_of_work_factory() as uow:
            history = uow.stores.activity_history
            history.lock_action_idempotency(*coordinate)
            existing = history.action_for_idempotency(*coordinate)
            if existing is not None:
                _desired_graph_replay(uow, existing, fingerprint, command)
                yield uow, None
                return
            session = _desired_session(uow, command)
            if session.status is not OperationSessionStatus.OPEN:
                raise DesiredGraphSessionConflict("operation session is not open")
            try:
                workspace = uow.stores.workspaces.get(command.workspace_id)
            except KeyError:
                raise DesiredGraphWorkspaceNotFound("workspace was not found") from None
            if (workspace.desired_graph_id, workspace.desired_realized_projection_id,
                    workspace.desired_graph_revision) != (command.expected_desired_graph_id,
                    command.expected_desired_realized_projection_id, command.expected_desired_graph_revision):
                raise StaleDesiredGraph("stale desired graph pointer")
        try:
            authoring = _secret_authoring_command(command)
            with self._secret_preparation._prepare_secret_selections(authoring) as prepared:
                with self._secret_preparation._secret_selection_unit_of_work(prepared) as uow:
                    yield uow, prepared
        except GraphAuthoringError:
            raise DesiredGraphCommandError("secret selection preparation is invalid or unavailable") from None


class ActivityPlanningCommandService:
    """Derive and persist one plan inside one Postgres transaction."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], Any],
        *,
        clock: Callable[[], str],
        id_factory: Callable[[], str],
        graph_codec: GraphDescriptorCodec = DEFAULT_GRAPH_CODEC,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock
        self._id_factory = id_factory
        self._graph_codec = graph_codec

    def execute(self, command: RequestActivityPlan) -> ActivityPlanningResult:
        fingerprint = _activity_plan_fingerprint(command)
        with self._unit_of_work_factory() as unit_of_work:
            history = unit_of_work.stores.activity_history
            history.lock_action_idempotency(
                command.session_id,
                command.idempotency_key.value,
            )
            existing = history.action_for_idempotency(
                command.session_id,
                command.idempotency_key.value,
            )
            if existing is not None:
                result = _activity_plan_replay(
                    unit_of_work,
                    existing,
                    fingerprint,
                    self._graph_codec,
                )
                unit_of_work.commit()
                return result
            unit_of_work.stores.graphs.lock_receiver_lifecycle(command.workspace_id)
            try:
                session = history.get_session_for_update(command.session_id)
            except KeyError as error:
                raise ActivityPlanningSessionConflict(
                    "operation session was not found"
                ) from error
            if session.workspace_id != command.workspace_id:
                raise ActivityPlanningSessionConflict(
                    "operation session and plan must belong to one workspace"
                )
            if session.status is not OperationSessionStatus.OPEN:
                raise ActivityPlanningSessionConflict("operation session is not open")
            try:
                workspace = unit_of_work.stores.workspaces.get_for_update(
                    command.workspace_id
                )
            except KeyError as error:
                raise ActivityPlanningWorkspaceNotFound(
                    "workspace was not found"
                ) from error
            expected_desired_revision = (
                workspace.desired_graph_revision
                if command.expected_desired_graph_revision is None
                else command.expected_desired_graph_revision
            )
            if (
                workspace.current_graph_id != command.expected_current_graph_id
                or workspace.desired_graph_id != command.expected_desired_graph_id
                or workspace.desired_graph_revision != expected_desired_revision
            ):
                raise ActivityPlanningGraphStateConflict(
                    "workspace graph pointers changed"
                )
            expected_current_projection_id = (
                command.expected_current_realized_projection_id
                or unit_of_work.stores.realized_graphs.identity_for_authored(
                    command.workspace_id,
                    command.expected_current_graph_id,
                ).projection_id
            )
            expected_desired_projection_id = (
                command.expected_desired_realized_projection_id
                or unit_of_work.stores.realized_graphs.identity_for_authored(
                    command.workspace_id,
                    command.expected_desired_graph_id,
                ).projection_id
            )
            if (
                workspace.current_realized_projection_id
                != expected_current_projection_id
                or workspace.desired_realized_projection_id
                != expected_desired_projection_id
            ):
                raise ActivityPlanningGraphStateConflict(
                    "workspace graph pointers changed"
                )
            profile = (PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1
                if command.managed_verification is ManagedVerificationPlanningIntent.AUTHENTICATED_LOCAL_POSTGRES_AND_HTTP
                else PlanDerivationProfile.MANAGED_HTTP_SAMPLE_BOOTSTRAP_V1
                if command.http_verification_intent is HttpVerificationPlanningIntent.AUTHENTICATED_SAMPLES
                else PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1)
            invalid_plan = False
            try:
                transition, plan = _planning_transition(
                    unit_of_work,
                    workspace_id=command.workspace_id,
                    base_graph_id=command.expected_current_graph_id,
                    desired_graph_id=command.expected_desired_graph_id,
                    base_projection_id=expected_current_projection_id,
                    desired_projection_id=expected_desired_projection_id,
                    graph_codec=self._graph_codec,
                    profile=profile,
                )
                products = unit_of_work.stores.registered_products.list_active(command.workspace_id)
                selected_profile = profile if (command.http_verification_intent is not None or command.managed_verification is not None) else runtime_management_plan_profile(
                    transition, registered_products=products,
                )
                if selected_profile is None:
                    raise InvalidOperationCommand(
                        "runtime management planning is unsupported"
                    )
                if selected_profile is PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1:
                    runtime, = transition.current.graph.runtimes.values()
                    try:
                        authority = unit_of_work.stores.runtime_authorities.get_active_for_update(
                            command.workspace_id, runtime.authority_ref)
                    except RuntimeAuthorityRegistrationError:
                        raise ActivityPlanningGraphStateConflict("existing Docker runtime authority is unavailable") from None
                    if authority.runtime_kind is not runtime.kind:
                        raise ActivityPlanningGraphStateConflict("existing Docker runtime authority is unavailable")
                if selected_profile is not profile:
                    profile = selected_profile
                    transition, plan = _planning_transition(
                        unit_of_work,
                        workspace_id=command.workspace_id,
                        base_graph_id=command.expected_current_graph_id,
                        desired_graph_id=command.expected_desired_graph_id,
                        base_projection_id=expected_current_projection_id,
                        desired_projection_id=expected_desired_projection_id,
                        graph_codec=self._graph_codec,
                        profile=profile,
                    )
            except InvalidActivityPlan:
                invalid_plan = True
            if invalid_plan:
                raise ActivityPlanningGraphInvalid(
                    "persisted graph pair cannot produce an activity plan"
                )
            # Preserve the graph owner's malformed-material classification.
            # Receiver provenance is checked after pure derivation but before
            # publishing any plan/action or granting execution authority.
            invalid_receiver = False
            try:
                _validate_receiver_reference(unit_of_work.stores, workspace,
                    command.expected_current_graph_id, expected_current_projection_id)
                _validate_receiver_reference(unit_of_work.stores, workspace,
                    command.expected_desired_graph_id, expected_desired_projection_id)
            except (ValueError, KeyError):
                invalid_receiver = True
            if invalid_receiver:
                raise ActivityPlanningError("receiver reference admission is unavailable")
            first_binding = (profile is PlanDerivationProfile.MANAGED_UPDATE_V1
                and plan.ready_for_execution and transition.current.graph.management_edges != transition.desired.graph.management_edges)
            if ((first_binding or profile in (PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
                    PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1))
                    and retained_image_has_pull_authority(unit_of_work.stores.image_pull_authorities,
                        command.workspace_id, plan, transition.desired.graph, products, first_binding=first_binding)):
                raise InvalidOperationCommand("retained image replacement requires no image pull authority")
            if runtime_management_planning_is_unsupported(transition, registered_products=products):
                raise InvalidOperationCommand("runtime management planning is unsupported")
            _require_fresh_plan_delivery_admission(
                unit_of_work, plan, transition.desired.graph,
                workspace_id=command.workspace_id,
            )
            from control_plane_kit_operations._workload_verifier_authority import (
                WorkloadVerifierAuthorityUnavailable, require_verifier_refresh_authority,
            )
            try:
                require_verifier_refresh_authority(unit_of_work.stores, command.workspace_id,
                    transition.current.graph, transition.desired.graph, plan, profile)
            except WorkloadVerifierAuthorityUnavailable:
                unavailable_verifiers = True
            else:
                unavailable_verifiers = False
            if unavailable_verifiers:
                raise ActivityPlanningError("workload verifier configuration is unavailable")
            created_at = self._clock()
            plan_record = ActivityPlanRecord(
                plan_id=self._id_factory(),
                session_id=command.session_id,
                base_graph_id=command.expected_current_graph_id,
                desired_graph_id=command.expected_desired_graph_id,
                status=ActivityPlanStatus.PLANNED,
                created_at=created_at,
                plan=plan,
                base_realized_projection_id=expected_current_projection_id,
                desired_realized_projection_id=expected_desired_projection_id,
                desired_graph_revision=expected_desired_revision,
                derivation_profile=profile,
            )
            unit_of_work.stores.activity_history.add_plan(plan_record)
            action = OperationActionRecord(
                action_id=self._id_factory(),
                session_id=command.session_id,
                ordinal=unit_of_work.stores.activity_history.next_action_ordinal(
                    command.session_id
                ),
                action_type=OperatorCommandKind.REQUEST_ACTIVITY_PLAN,
                actor_id=command.actor_id,
                payload={
                    "workspace_id": command.workspace_id,
                    "plan_id": plan_record.plan_id,
                    "base_graph_id": plan_record.base_graph_id,
                    "desired_graph_id": plan_record.desired_graph_id,
                    "base_realized_projection_id": (
                        plan_record.base_realized_projection_id
                    ),
                    "desired_realized_projection_id": (
                        plan_record.desired_realized_projection_id
                    ),
                    "desired_graph_revision": plan_record.desired_graph_revision,
                    "ready_for_execution": plan.ready_for_execution,
                    "activity_count": len(plan.activities),
                    "derivation_profile": profile.value,
                    **({"http_verification_intent": command.http_verification_intent.value}
                        if command.http_verification_intent is not None else {}),
                    **({"managed_verification": command.managed_verification.value}
                        if command.managed_verification is not None else {}),
                },
                created_at=created_at,
                idempotency_key=command.idempotency_key.value,
                intent_fingerprint=fingerprint,
            )
            unit_of_work.stores.activity_history.add_action(action)
            unit_of_work.commit()
            return ActivityPlanningResult(plan_record, action, transition)


def _desired_session(unit_of_work: Any, command: SetDesiredGraph) -> Any:
    try:
        session = unit_of_work.stores.activity_history.get_session_for_update(
            command.session_id
        )
    except KeyError as error:
        raise DesiredGraphSessionConflict("operation session was not found") from error
    if session.workspace_id != command.workspace_id:
        raise DesiredGraphSessionConflict(
            "operation session and desired graph must belong to one workspace"
        )
    return session


def _desired_graph_replay(
    unit_of_work: Any,
    action: OperationActionRecord,
    fingerprint: str,
    command,
) -> DesiredGraphEditResult:
    if action.action_type is not OperatorCommandKind.SET_DESIRED_GRAPH:
        raise DesiredGraphIdempotencyConflict(
            "idempotency key was already used for another operation action"
        )
    if action.intent_fingerprint != fingerprint:
        raise DesiredGraphIdempotencyConflict(
            "idempotency key was already used for different desired graph intent"
        )
    try:
        _receiver_replay_payload(action.payload, command.receiver_lifecycle, {
            "workspace_id", "previous_desired_graph_id", "desired_graph_id",
            "desired_realized_projection_id", "desired_graph_revision", "product_references",
        })
    except (ValueError, TypeError):
        raise DesiredGraphCommandError("desired graph replay evidence is malformed") from None
    graph_id = action.payload.get("desired_graph_id")
    workspace_id = action.payload.get("workspace_id")
    previous = action.payload.get("previous_desired_graph_id")
    projection_id = action.payload.get("desired_realized_projection_id")
    desired_revision = action.payload.get("desired_graph_revision")
    if not isinstance(graph_id, str) or not isinstance(workspace_id, str):
        raise DesiredGraphCommandError("desired graph action evidence is incomplete")
    if previous is not None and not isinstance(previous, str):
        raise DesiredGraphCommandError("desired graph action has invalid previous pointer")
    if not isinstance(projection_id, str) or type(desired_revision) is not int:
        raise DesiredGraphCommandError("desired graph lineage evidence is incomplete")
    try:
        graph = unit_of_work.stores.graphs.get(graph_id)
        projection = unit_of_work.stores.realized_graphs.get(projection_id)
    except KeyError:
        raise DesiredGraphCommandError("desired graph replay material is unavailable") from None
    try:
        original_material = original_carried_secret_graph(unit_of_work.stores, command)
    except (KeyError, ValueError, TypeError):
        raise DesiredGraphCommandError("desired graph replay material is unavailable") from None
    if (graph.workspace_id != command.workspace_id or workspace_id != command.workspace_id
            or graph.graph_descriptor != DEFAULT_GRAPH_CODEC.encode(original_material)
            or projection != RealizedGraphProjectionRecord.identity_for_authored(authored_record=graph)
            or action.payload["product_references"] != [
                reference.descriptor() for reference in product_references_in_graph(command.graph)]
            or action.actor_id != command.actor_id or action.session_id != command.session_id
            or previous != command.expected_desired_graph_id
            or desired_revision != command.expected_desired_graph_revision + 1):
        raise DesiredGraphCommandError("desired graph replay evidence is incongruent")
    return DesiredGraphEditResult(
        workspace_id=workspace_id,
        previous_desired_graph_id=previous,
        graph_version_id=graph.graph_id,
        graph_version=graph.version,
        action=action,
        desired_realized_projection_id=projection_id,
        desired_graph_revision=desired_revision,
        replayed=True,
    )


def _activity_plan_replay(
    unit_of_work: Any,
    action: OperationActionRecord,
    fingerprint: str,
    graph_codec: GraphDescriptorCodec,
) -> ActivityPlanningResult:
    if action.action_type is not OperatorCommandKind.REQUEST_ACTIVITY_PLAN:
        raise ActivityPlanningIdempotencyConflict(
            "idempotency key was already used for another operation action"
        )
    if action.intent_fingerprint != fingerprint:
        raise ActivityPlanningIdempotencyConflict(
            "idempotency key was already used for different planning intent"
        )
    plan_id = action.payload.get("plan_id")
    if not _bounded_text(plan_id):
        raise ActivityPlanningGraphStateConflict(
            "planning replay evidence is incongruent"
        )
    missing_plan = False
    malformed_plan = False
    try:
        plan_record = unit_of_work.stores.activity_history.get_plan(plan_id)
    except KeyError:
        missing_plan = True
    except PlanDerivationError:
        malformed_plan = True
    if missing_plan:
        raise ActivityPlanningGraphStateConflict("planning replay truth is missing")
    if malformed_plan:
        raise ActivityPlanningGraphStateConflict("persisted plan evidence is invalid")
    if not _planning_evidence_matches(action, plan_record):
        raise ActivityPlanningGraphStateConflict(
            "planning replay evidence is incongruent"
        )
    missing_session = False
    try:
        session = unit_of_work.stores.activity_history.get_session(
            plan_record.session_id
        )
    except KeyError:
        missing_session = True
    if missing_session:
        raise ActivityPlanningSessionConflict("planning replay session is missing")
    workspace_id = action.payload.get("workspace_id")
    if not _bounded_text(workspace_id) or workspace_id != session.workspace_id:
        raise ActivityPlanningGraphStateConflict(
            "planning replay evidence is incongruent"
        )
    if (
        plan_record.base_realized_projection_id is None
        or plan_record.desired_realized_projection_id is None
    ):
        raise ActivityPlanningGraphStateConflict(
            "planning replay evidence is incongruent"
        )
    transition, replayed_plan = _planning_transition(
        unit_of_work,
        workspace_id=workspace_id,
        base_graph_id=plan_record.base_graph_id,
        desired_graph_id=plan_record.desired_graph_id,
        base_projection_id=plan_record.base_realized_projection_id,
        desired_projection_id=plan_record.desired_realized_projection_id,
        graph_codec=graph_codec,
        profile=plan_record.derivation_profile,
    )
    if replayed_plan != plan_record.plan:
        raise ActivityPlanningGraphStateConflict(
            "persisted plan does not match graph transition"
        )
    return ActivityPlanningResult(
        plan_record,
        action,
        transition,
        replayed=True,
    )


def _planning_transition(
    unit_of_work: Any,
    *,
    workspace_id: str,
    base_graph_id: str,
    desired_graph_id: str,
    base_projection_id: str,
    desired_projection_id: str,
    graph_codec: GraphDescriptorCodec,
    profile: PlanDerivationProfile | None = None,
) -> tuple[DeploymentTransition, ActivityPlan]:
    malformed = False
    try:
        current_record = _projection_record(
            unit_of_work,
            base_projection_id,
            base_graph_id,
            workspace_id,
        )
        desired_record = _projection_record(
            unit_of_work,
            desired_projection_id,
            desired_graph_id,
            workspace_id,
        )
    except OperationsRecordError:
        malformed = True
    if malformed:
        raise ActivityPlanningGraphInvalid("persisted graph pair is invalid")

    invalid = False
    try:
        current = validate_graph(
            graph_codec.decode(current_record.graph_descriptor),
            codec=graph_codec,
        )
        current.require_valid()
        desired = validate_graph(
            graph_codec.decode(desired_record.graph_descriptor),
            codec=graph_codec,
        )
        desired.require_valid()
    except (GraphDescriptorError, GraphValidationError):
        invalid = True
    if invalid:
        raise ActivityPlanningGraphInvalid("persisted graph pair is invalid")
    transition = Deploy(current, desired)
    plan = derive_activity_plan(transition, profile=profile)
    return transition, plan


def _require_fresh_plan_delivery_admission(
    unit_of_work: Any,
    plan: ActivityPlan,
    desired: DeploymentGraph,
    *,
    workspace_id: str,
) -> None:
    """Check current admission only before recording a newly requested plan."""
    admissions = None
    denied = False
    try:
        for activity in plan.activities:
            if not isinstance(activity.operation, (StartNode, ReconcileNode)):
                continue
            node = desired.nodes[activity.operation.target.node_id]
            if not node.runtime_authority_deliveries:
                continue
            if admissions is None:
                admissions = unit_of_work.stores.runtime_authority_deliveries.list_active(workspace_id)
            _admitted_runtime_authority_deliveries(
                node.runtime_authority_deliveries, admissions,
                workspace_id=workspace_id,
                authority_ref=desired.runtimes[node.runtime_id].authority_ref,
            )
    except (KeyError, RuntimeAuthorityRegistrationError):
        denied = True
    if denied:
        raise ActivityPlanningGraphStateConflict("planned process authority is not admitted")


def _projection_record(
    unit_of_work: Any,
    projection_id: str,
    authored_graph_id: str,
    workspace_id: str,
) -> Any:
    missing = False
    try:
        record = unit_of_work.stores.realized_graphs.get(projection_id)
    except KeyError:
        missing = True
    if missing:
        raise ActivityPlanningGraphStateConflict(
            "realized graph truth is unavailable"
        )
    if (
        record.workspace_id != workspace_id
        or record.source_authored_graph_id != authored_graph_id
    ):
        raise ActivityPlanningGraphStateConflict(
            "realized graph truth is unavailable"
        )
    return record


def _planning_evidence_matches(
    action: OperationActionRecord,
    plan_record: ActivityPlanRecord,
) -> bool:
    evidence = action.payload
    return (
        action.session_id == plan_record.session_id
        and evidence.get("plan_id") == plan_record.plan_id
        and evidence.get("base_graph_id") == plan_record.base_graph_id
        and evidence.get("desired_graph_id") == plan_record.desired_graph_id
        and evidence.get("base_realized_projection_id")
        == plan_record.base_realized_projection_id
        and evidence.get("desired_realized_projection_id")
        == plan_record.desired_realized_projection_id
        and evidence.get("desired_graph_revision")
        == plan_record.desired_graph_revision
        and _bounded_text(evidence.get("workspace_id"))
        and planning_derivation_matches_action(plan_record.derivation_profile, evidence)
    )


def _secret_authoring_command(command):
    return SetDesiredGraphCommand(command.workspace_id, command.actor_id, command.graph,
        command.expected_desired_graph_id, command.expected_desired_realized_projection_id,
        command.expected_desired_graph_revision, actor_scopes=command.actor_scopes,
        explicit_secret_choices=command.explicit_secret_choices)


def _explicit_secret_choice_member(command):
    if not command.explicit_secret_choices:
        return {}
    return {"explicit_secret_choices": {
        node_id: [selection.descriptor() for selection in values]
        for node_id, values in sorted(command.explicit_secret_choices.items())}}


def _desired_graph_fingerprint(command: SetDesiredGraph) -> str:
    intent = {
        "command": OperatorCommandKind.SET_DESIRED_GRAPH.value,
        "session_id": command.session_id,
        "workspace_id": command.workspace_id,
        "actor_id": command.actor_id,
        "expected_desired_graph_id": command.expected_desired_graph_id,
        "expected_desired_realized_projection_id": (
            command.expected_desired_realized_projection_id
        ),
        "expected_desired_graph_revision": command.expected_desired_graph_revision,
        "graph": DEFAULT_GRAPH_CODEC.encode(command.graph),
    }
    if command.proposed_graph_id is not None:
        intent["proposed_graph_id"] = command.proposed_graph_id
    intent.update(_expectation_member(command.receiver_lifecycle))
    intent.update(_explicit_secret_choice_member(command))
    return _fingerprint(intent)


def _activity_plan_fingerprint(command: RequestActivityPlan) -> str:
    return _fingerprint(command.descriptor())


def _fingerprint(value: Mapping[str, object]) -> str:
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as error:
        raise InvalidOperationCommand("command intent must be JSON serializable") from error
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _graph_summary(graph: DeploymentGraph) -> dict[str, object]:
    return {
        "name": graph.name,
        "runtime_ids": sorted(graph.runtimes),
        "node_ids": sorted(graph.nodes),
        "edge_ids": sorted(graph.edges),
    }


def _required_text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise InvalidOperationCommand(f"{field} must not be empty")


def _bounded_text(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 512
        and not any(ord(character) < 32 for character in value)
    )


def _require_idempotency_key(value: IdempotencyKey) -> None:
    if not isinstance(value, IdempotencyKey):
        raise InvalidOperationCommand("idempotency_key must be IdempotencyKey")
