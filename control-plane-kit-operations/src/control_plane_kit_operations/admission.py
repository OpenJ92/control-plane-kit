"""Execution admission commands for approved activity plans."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Callable

from control_plane_kit_core.approval_subjects import (
    ActivityPlanApprovalSubject,
    GatewayKeyRotationApprovalSubject,
)
from control_plane_kit_core.operations.commands import OperatorCommandKind
from control_plane_kit_core.operations.lifecycle import (
    ExecutionRequestStatus,
    LifecycleOperationKind,
)
from control_plane_kit_core.planning import (
    ActivityId,
    CleanupConfigurationInstances,
    ManagementObservationError,
    PlannedActivity,
    ReconcileNode,
    RiskLevel,
    StartNode,
    SwitchSocketConnection,
)
from control_plane_kit_core.policies import ApprovalPolicy, PolicyScope
from control_plane_kit_core.topology import (
    DEFAULT_GRAPH_CODEC,
    DeploymentGraph,
    GraphDescriptorError,
    GraphValidationError,
    validate_graph,
)
from control_plane_kit_core.types import Protocol, SocketBinding
from control_plane_kit_operations.gateway_key_rotation_projection import (
    GatewayKeyRotationProjectionConflict,
    derive_gateway_key_rotation_projection_graph,
)
from control_plane_kit_operations.gateway_key_rotations import (
    GatewayKeyRotation,
    GatewayKeyRotationDeploymentPhase,
    GatewayKeyRotationStatus,
    gateway_key_rotation_approval_subject,
)
from control_plane_kit_operations.records import (
    ActivityPlanRecord,
    ActivityPlanStatus,
    ApprovalDecisionRecord,
    ApprovalDecisionKind,
    ApprovalRequestRecord,
    ExecutionIdempotency,
    ExecutionRequestIdentity,
    ExecutionRequestRecord,
    OperationActionRecord,
    OperationSessionStatus,
    RealizedGraphProjectionKind,
    WorkspaceRecord,
)
from control_plane_kit_operations.runtime_authorities import (
    RuntimeAuthorityRegistrationError,
    _admitted_runtime_authority_deliveries,
)
from control_plane_kit_operations.workflows import (
    IdempotencyKey,
    InvalidOperationCommand,
)
from control_plane_kit_operations.deployment_transitions import Deploy
from control_plane_kit_operations.plan_derivation import PlanDerivationError, derive_activity_plan


class ExecutionAdmissionError(RuntimeError):
    """Base error for execution admission."""


class ExecutionAdmissionConflict(ExecutionAdmissionError):
    """Raised when durable plan, graph, approval, or session truth conflicts."""


class ExecutionAdmissionDenied(ExecutionAdmissionError):
    """Raised when admission lacks authority or current approval."""


class ExecutionAdmissionIdempotencyConflict(ExecutionAdmissionError):
    """Raised when one idempotency key is reused for different execution intent."""


class ExecutionAdmissionNotFound(ExecutionAdmissionError):
    """Raised when admission target truth is missing."""


class ExecutionReadinessRequired(ExecutionAdmissionError):
    """Raised when an externally gated activity lacks reference evidence."""


@dataclass(frozen=True)
class ExternalReadinessAttestation:
    """Reference-only proof that one activity's external precondition is ready."""

    activity_id: str
    evidence_ref: str

    def __post_init__(self) -> None:
        _require_activity_id(self.activity_id)
        _required_text(self.evidence_ref, "evidence_ref")
        if len(self.evidence_ref) > 256 or not _EVIDENCE_REFERENCE.fullmatch(
            self.evidence_ref
        ):
            raise InvalidOperationCommand(
                "evidence_ref must be a bounded namespaced identifier, not a value or URL"
            )

    def descriptor(self) -> dict[str, str]:
        return {
            "activity_id": self.activity_id,
            "evidence_ref": self.evidence_ref,
        }


@dataclass(frozen=True)
class RequestPlanExecution:
    """Request durable admission of one approved canonical plan."""

    workspace_id: str
    session_id: str
    plan_id: str
    approval_request_id: str
    actor_id: str
    actor_scopes: tuple[PolicyScope, ...]
    idempotency_key: IdempotencyKey
    readiness: tuple[ExternalReadinessAttestation, ...] = ()

    def __post_init__(self) -> None:
        _required_text(self.workspace_id, "workspace_id")
        _required_text(self.session_id, "session_id")
        _required_text(self.plan_id, "plan_id")
        _required_text(self.approval_request_id, "approval_request_id")
        _required_text(self.actor_id, "actor_id")
        object.__setattr__(self, "actor_scopes", _scopes(self.actor_scopes))
        _require_idempotency_key(self.idempotency_key)
        if not all(
            isinstance(item, ExternalReadinessAttestation)
            for item in self.readiness
        ):
            raise InvalidOperationCommand(
                "readiness values must be ExternalReadinessAttestation"
            )
        ids = tuple(item.activity_id for item in self.readiness)
        if len(ids) != len(set(ids)):
            raise InvalidOperationCommand("readiness may attest each activity only once")
        object.__setattr__(
            self,
            "readiness",
            tuple(sorted(self.readiness, key=lambda item: item.activity_id)),
        )

    def descriptor(self) -> dict[str, object]:
        return {
            "command": LifecycleOperationKind.ADMIT_EXECUTION.value,
            "workspace_id": self.workspace_id,
            "session_id": self.session_id,
            "plan_id": self.plan_id,
            "approval_request_id": self.approval_request_id,
            "actor_id": self.actor_id,
            "actor_scopes": tuple(scope.value for scope in self.actor_scopes),
            "idempotency_key": self.idempotency_key.value,
            "readiness": tuple(item.descriptor() for item in self.readiness),
        }


@dataclass(frozen=True)
class ExecutionAdmissionResult:
    """Queued execution request plus operation-action evidence."""

    request: ExecutionRequestRecord
    action: OperationActionRecord
    replayed: bool = False

    def __post_init__(self) -> None:
        if self.action.action_type is not LifecycleOperationKind.ADMIT_EXECUTION:
            raise InvalidOperationCommand(
                "admission result requires ADMIT_EXECUTION action evidence"
            )
        if self.action.session_id != self.request.identity.session_id:
            raise InvalidOperationCommand("request and action must share a session")
        if (
            self.action.payload.get("execution_request_id")
            != self.request.identity.request_id
        ):
            raise InvalidOperationCommand(
                "action must reference execution request truth"
            )

    def descriptor(self) -> dict[str, object]:
        return {
            "execution_request_id": self.request.identity.request_id,
            "workspace_id": self.request.identity.workspace_id,
            "session_id": self.request.identity.session_id,
            "plan_id": self.request.identity.plan_id,
            "status": self.request.status.value,
            "action_id": self.action.action_id,
            "action_ordinal": self.action.ordinal,
            "replayed": self.replayed,
        }


class ExecutionAdmissionCommandService:
    """Admit one approved plan in one Postgres transaction."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], Any],
        *,
        clock: Callable[[], str],
        id_factory: Callable[[], str],
        policy: ApprovalPolicy | None = None,
        http_sample_support=None,
        http_sample_registration=None,
        managed_verification_support=None,
        managed_verification_registration=None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock
        self._id_factory = id_factory
        self._policy = policy or ApprovalPolicy()
        self._http_sample_support, self._http_sample_registration = http_sample_support, http_sample_registration
        self._managed_verification_support = managed_verification_support
        self._managed_verification_registration = managed_verification_registration

    def execute(self, command: RequestPlanExecution) -> ExecutionAdmissionResult:
        fingerprint = _fingerprint(command)
        with self._unit_of_work_factory() as unit_of_work:
            stores = unit_of_work.stores
            history = stores.activity_history
            if PolicyScope.PLAN_EXECUTE not in command.actor_scopes:
                raise ExecutionAdmissionDenied("scope plan:execute is missing")
            history.lock_action_idempotency(
                command.session_id,
                command.idempotency_key.value,
            )
            stores.execution.lock_admission_idempotency(
                command.workspace_id,
                command.idempotency_key.value,
            )
            replay = stores.execution.request_for_idempotency(
                command.workspace_id,
                command.idempotency_key.value,
            )
            if replay is not None:
                result = _replay(history, replay, fingerprint)
                unit_of_work.commit()
                return result
            if history.action_for_idempotency(
                command.session_id,
                command.idempotency_key.value,
            ) is not None:
                raise ExecutionAdmissionIdempotencyConflict(
                    "idempotency key is already owned by another session action"
                )
            lifecycle_guard = stores.graphs.lock_receiver_lifecycle(command.workspace_id)
            try:
                session = history.get_session_for_update(command.session_id)
                workspace = stores.workspaces.get_for_update(command.workspace_id)
                plan = history.get_plan(command.plan_id)
                approval = history.get_approval_request(
                    command.approval_request_id
                )
            except KeyError as error:
                raise ExecutionAdmissionNotFound(str(error)) from error

            if session.workspace_id != command.workspace_id:
                raise ExecutionAdmissionConflict(
                    "session belongs to another workspace"
                )
            if session.status is not OperationSessionStatus.OPEN:
                raise ExecutionAdmissionConflict(
                    "execution admission requires an open session"
                )
            if plan.session_id != command.session_id:
                raise ExecutionAdmissionConflict("plan belongs to another session")
            from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
            if plan.derivation_profile is PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1:
                from control_plane_kit_operations.competing_execution_retirement import load_retirement
                if load_retirement(stores, approval.request_id) is not None:
                    raise ExecutionAdmissionConflict("execution authority for this approval was retired")
            if plan.status is not ActivityPlanStatus.PLANNED:
                raise ExecutionAdmissionConflict(
                    "only planned activity plans may be admitted"
                )
            from control_plane_kit_operations.http_sample_execution import requires_http_sample_execution
            if requires_http_sample_execution(plan):
                from control_plane_kit_operations.runtime_adapter_registration import require_http_sample_execution_support
                try:
                    require_http_sample_execution_support(self._http_sample_support, self._http_sample_registration)
                except Exception:
                    raise ExecutionAdmissionDenied("HTTP sample execution admission is unavailable") from None
            if plan.derivation_profile is PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1:
                from control_plane_kit_operations.runtime_adapter_registration import require_managed_verification_execution_support
                try:
                    require_managed_verification_execution_support(self._managed_verification_support,
                        self._managed_verification_registration)
                except Exception:
                    raise ExecutionAdmissionDenied("managed verification execution admission is unavailable") from None
            if not plan.plan.activities:
                raise ExecutionAdmissionConflict(
                    "activity plan contains no executable changes"
                )
            cleanup = any(type(activity.operation) is CleanupConfigurationInstances
                for activity in plan.plan.activities)
            if cleanup:
                from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
                from control_plane_kit_operations.configuration_cleanup import configuration_cleanup_proposal_fingerprint
                if (plan.derivation_profile not in (PlanDerivationProfile.CONFIGURATION_CLEANUP_V1,
                        PlanDerivationProfile.CONFIGURATION_CLEANUP_V2)
                        or plan.cleanup_proposal is None
                        or approval.subject != ActivityPlanApprovalSubject(plan.plan_id,
                            proposal_fingerprint=configuration_cleanup_proposal_fingerprint(plan.cleanup_proposal))):
                    raise ExecutionAdmissionConflict("cleanup requires its exact approved proposal")
            if not plan.plan.ready_for_execution:
                raise ExecutionAdmissionConflict("plan contains unresolved review blockers")
            decision = history.approval_decision_for_request(
                command.approval_request_id
            )
            rotation_subject: GatewayKeyRotationApprovalSubject | None = None
            if isinstance(approval.subject, ActivityPlanApprovalSubject):
                if (
                    approval.session_id != command.session_id
                    or approval.plan_id != command.plan_id
                ):
                    raise ExecutionAdmissionConflict(
                        "approval does not authorize this plan and session"
                    )
                requirement = self._policy.requirement_for(plan.plan)
                if (
                    approval.required_scope is not requirement.required_scope
                    or approval.destructive is not requirement.destructive
                    or approval.max_risk is not requirement.max_risk
                ):
                    raise ExecutionAdmissionDenied(
                        "approval evidence does not match canonical plan risk"
                    )
                if decision is None:
                    raise ExecutionAdmissionDenied("plan has no approval decision")
                if decision.decision is not ApprovalDecisionKind.APPROVED:
                    raise ExecutionAdmissionDenied("plan approval was rejected")
                if decision.scope is not approval.required_scope:
                    raise ExecutionAdmissionDenied(
                        "approval decision has insufficient scope"
                    )
            elif isinstance(approval.subject, GatewayKeyRotationApprovalSubject):
                rotation_subject = approval.subject
                if decision is None:
                    raise ExecutionAdmissionDenied(
                        "rotation has no approval decision"
                    )
                if decision.decision is not ApprovalDecisionKind.APPROVED:
                    raise ExecutionAdmissionDenied("rotation approval was rejected")
                if decision.scope is not PolicyScope.DELEGATION_KEY_ROTATE_APPROVE:
                    raise ExecutionAdmissionDenied(
                        "rotation approval decision has insufficient scope"
                    )
            else:
                raise ExecutionAdmissionDenied(
                    "approval subject cannot authorize execution"
                )
            base_projection_id = (
                plan.base_realized_projection_id
                or stores.realized_graphs.identity_for_authored(
                    command.workspace_id,
                    plan.base_graph_id,
                ).projection_id
            )
            desired_projection_id = (
                plan.desired_realized_projection_id
                or stores.realized_graphs.identity_for_authored(
                    command.workspace_id,
                    plan.desired_graph_id,
                ).projection_id
            )
            plan_revision = plan.desired_graph_revision
            if (
                workspace.current_graph_id != plan.base_graph_id
                or workspace.desired_graph_id != plan.desired_graph_id
                or workspace.current_realized_projection_id != base_projection_id
                or workspace.desired_realized_projection_id != desired_projection_id
                or workspace.desired_graph_revision != plan_revision
            ):
                raise ExecutionAdmissionConflict("plan graph references are stale")

            current = _graph(
                stores.realized_graphs,
                base_projection_id,
                plan.base_graph_id,
                command.workspace_id,
            )
            desired = _graph(
                stores.realized_graphs,
                desired_projection_id,
                plan.desired_graph_id,
                command.workspace_id,
            )
            _require_receiver_execution_provenance(stores, workspace,
                plan.base_graph_id, base_projection_id, plan.desired_graph_id, desired_projection_id)
            self._require_registered_plan_support(stores, command.workspace_id, plan, current, desired,
                base_projection_id, desired_projection_id)
            if cleanup:
                from control_plane_kit_operations.configuration_cleanup_planning import revalidate_cleanup_proposal
                try:
                    revalidate_cleanup_proposal(stores, plan)
                    runtime_id = plan.plan.activities[0].operation.instances[0].runtime_id
                    runtime, other = current.runtimes.get(runtime_id), desired.runtimes.get(runtime_id)
                    if (runtime is None or other is None or runtime.authority_ref is None
                            or (runtime.kind, runtime.authority_ref) != (other.kind, other.authority_ref)):
                        raise ValueError("cleanup runtime pins differ")
                    registration = stores.runtime_authorities.get_active_for_update(
                        command.workspace_id, runtime.authority_ref)
                    if registration.runtime_kind is not runtime.kind:
                        raise ValueError("cleanup runtime registration differs")
                except (ValueError, TypeError, KeyError, AttributeError):
                    raise ExecutionAdmissionConflict("cleanup execution evidence is unavailable") from None
            if rotation_subject is not None:
                _require_gateway_rotation_child_authorization(
                    stores,
                    workspace=workspace,
                    plan=plan,
                    approval=approval,
                    decision=decision,
                    current=current,
                    desired=desired,
                )
            _require_authority_use_scopes(command.actor_scopes, current, desired)
            delivery_admissions = None
            delivery_denied = False
            try:
                for activity in plan.plan.activities:
                    if not isinstance(activity.operation, (StartNode, ReconcileNode)):
                        continue
                    node = desired.nodes[activity.operation.target.node_id]
                    if not node.runtime_authority_deliveries:
                        continue
                    if delivery_admissions is None:
                        delivery_admissions = stores.runtime_authority_deliveries.list_active(command.workspace_id)
                    _admitted_runtime_authority_deliveries(
                        node.runtime_authority_deliveries, delivery_admissions,
                        workspace_id=command.workspace_id,
                        authority_ref=desired.runtimes[node.runtime_id].authority_ref,
                    )
            except (KeyError, RuntimeAuthorityRegistrationError):
                delivery_denied = True
            if delivery_denied:
                raise ExecutionAdmissionDenied("planned process authority is not admitted")
            required = _readiness_required(plan.plan.activities, current, desired)
            supplied = {item.activity_id for item in command.readiness}
            unexpected = supplied - required
            if unexpected:
                raise ExecutionAdmissionConflict(
                    "readiness evidence does not apply to activities: "
                    + ", ".join(sorted(unexpected))
                )
            missing = required - supplied
            if missing:
                raise ExecutionReadinessRequired(
                    "external readiness evidence is required for activities: "
                    + ", ".join(sorted(missing))
                )

            ordinal = history.next_action_ordinal(command.session_id)
            requested_at = self._clock()
            request = stores.execution._admit_request(
                ExecutionRequestRecord(
                    identity=ExecutionRequestIdentity(
                        request_id=self._id_factory(),
                        workspace_id=command.workspace_id,
                        session_id=command.session_id,
                        plan_id=command.plan_id,
                    ),
                    status=ExecutionRequestStatus.QUEUED,
                    requested_by=command.actor_id,
                    requested_at=requested_at,
                    approval_request_id=approval.request_id,
                    approval_decision_id=decision.decision_id,
                    idempotency=ExecutionIdempotency(
                        command.idempotency_key.value,
                        fingerprint,
                    ),
                ),
                lifecycle_guard=lifecycle_guard,
            )
            action = history.add_action(
                OperationActionRecord(
                    action_id=self._id_factory(),
                    session_id=command.session_id,
                    ordinal=ordinal,
                    action_type=LifecycleOperationKind.ADMIT_EXECUTION,
                    actor_id=command.actor_id,
                    payload={
                        "execution_request_id": request.identity.request_id,
                        "plan_id": command.plan_id,
                        "approval_request_id": approval.request_id,
                        "approval_decision_id": decision.decision_id,
                        "base_graph_id": plan.base_graph_id,
                        "desired_graph_id": plan.desired_graph_id,
                        "base_realized_projection_id": base_projection_id,
                        "desired_realized_projection_id": desired_projection_id,
                        "desired_graph_revision": plan_revision,
                        "readiness": [item.descriptor() for item in command.readiness],
                    },
                    created_at=requested_at,
                    idempotency_key=command.idempotency_key.value,
                    intent_fingerprint=fingerprint,
                )
            )
            _require_receiver_execution_provenance(stores, workspace,
                plan.base_graph_id, base_projection_id, plan.desired_graph_id, desired_projection_id)
            unit_of_work.commit()
            return ExecutionAdmissionResult(request, action)

    def _require_registered_plan_support(self, stores, workspace_id, plan, current, desired,
                                         base_projection_id, desired_projection_id):
        """Fence selected registrations in the same transaction as request creation."""
        from control_plane_kit_operations.http_sample_execution import requires_http_sample_execution
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile

        explicit = bool(current.management_edges or desired.management_edges)
        edge_lifecycle = explicit and plan.derivation_profile in (
            PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1, PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1,
            PlanDerivationProfile.MANAGED_HTTP_SAMPLE_BOOTSTRAP_V1, PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1)
        # Recheck the recorded transport even when an unrelated graph has no
        # edges. Absence of the required gateway must prevent request creation.
        edge_update = (plan.derivation_profile is PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1
            or (explicit and plan.derivation_profile in (
                PlanDerivationProfile.MANAGED_UPDATE_V1, PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1)))
        if edge_lifecycle or edge_update or plan.derivation_profile in (PlanDerivationProfile.MANAGED_HTTP_SAMPLE_BOOTSTRAP_V1,
                PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1,
                PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
                PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1):
            from control_plane_kit_operations.http_sample_execution import require_http_sample_plan_support
            from control_plane_kit_operations.managed_verification_execution import require_managed_verification_plan_support
            from control_plane_kit_operations.runtime_management_admission import (
                retained_image_has_pull_authority, runtime_management_execution_is_unsupported,
            )
            try:
                from control_plane_kit_operations.graph_authoring import product_references_in_graph
                references = sorted(set(product_references_in_graph(current)) | set(product_references_in_graph(desired)),
                    key=lambda reference: reference.descriptor_sha256.value)
                products = tuple(stores.registered_products.get_for_update(workspace_id, reference)
                    for reference in references)
                if any(product.status.value != "active" for product in products):
                    raise ValueError
                # Desired is empty for a teardown. Lock shared registrations
                # only once and in stable order across both snapshots.
                graphs = (current, desired) if edge_lifecycle else (desired,)
                runtimes = [runtime for graph in graphs for runtime in graph.runtimes.values()]
                runtime_refs = sorted({runtime.authority_ref for runtime in runtimes
                    if runtime.authority_ref is not None}, key=lambda reference: reference.reference_id)
                authorities = tuple(stores.runtime_authorities.get_active_for_update(workspace_id, reference)
                    for reference in runtime_refs)
                if runtime_management_execution_is_unsupported(current, desired, plan.plan,
                        registered_products=products, derivation_profile=plan.derivation_profile):
                    raise ValueError
                if edge_lifecycle:
                    kinds = {item.authority_ref: item.runtime_kind for item in authorities}
                    if any(kinds.get(runtime.authority_ref) is not runtime.kind for runtime in runtimes):
                        raise ValueError
                    # Lifecycle plans allocate or remove the complete ingress set.
                    # Resource ownership and generated token custody stay with dispatch.
                    targets = {(item.authority_ref, item.hostname)
                               for graph in graphs for item in graph.public_ingresses}
                    for ref, hostname in sorted(targets, key=lambda item: (item[0].reference_id, item[1])):
                        stores.ingress_authorities.require_active_for_hostname(
                            workspace_id, ref, hostname, for_update=True)
                first_binding = (PlanDerivationProfile.is_managed_update(plan.derivation_profile)
                    and plan.plan.ready_for_execution and current.management_edges != desired.management_edges)
                if ((first_binding or plan.derivation_profile in (PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
                        PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1))
                        and retained_image_has_pull_authority(stores.image_pull_authorities,
                            workspace_id, plan.plan, desired, products, first_binding=first_binding)):
                    raise ExecutionAdmissionDenied("retained image replacement requires no image pull authority")
                mixed = plan.derivation_profile is PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1
                if mixed or requires_http_sample_execution(plan):
                    require_support = require_managed_verification_plan_support if mixed else require_http_sample_plan_support
                    require_support(workspace_id=workspace_id, plan=plan,
                        current=stores.realized_graphs.get(base_projection_id),
                        desired=stores.realized_graphs.get(desired_projection_id), products=products,
                        runtime_authorities=authorities,
                        support=self._managed_verification_support if mixed else self._http_sample_support)
            except ExecutionAdmissionDenied:
                raise
            except Exception:
                if edge_lifecycle or edge_update:
                    raise ExecutionAdmissionDenied("management edge execution admission is unavailable") from None
                message = ("managed verification execution admission is unavailable" if
                    plan.derivation_profile is PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1
                    else "HTTP sample execution admission is unavailable")
                raise ExecutionAdmissionDenied(message) from None


def _require_receiver_execution_provenance(stores, workspace, base_id, base_projection,
                                          desired_id, desired_projection):
    from control_plane_kit_operations.receiver_lifecycle import _validate_receiver_reference
    try:
        if stores.workspaces.get(workspace.workspace_id) != workspace:
            raise ValueError("receiver workspace changed")
        _validate_receiver_reference(stores, workspace, base_id, base_projection)
        _validate_receiver_reference(stores, workspace, desired_id, desired_projection)
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    else:
        return
    raise ExecutionAdmissionConflict("receiver execution provenance is unavailable")


def _require_gateway_rotation_child_authorization(
    stores: Any,
    *,
    workspace: WorkspaceRecord,
    plan: ActivityPlanRecord,
    approval: ApprovalRequestRecord,
    decision: ApprovalDecisionRecord,
    current: DeploymentGraph,
    desired: DeploymentGraph,
) -> None:
    """Authorize one exact child plan under one approved rotation subject."""
    subject = approval.subject
    if not isinstance(subject, GatewayKeyRotationApprovalSubject):
        raise ExecutionAdmissionDenied(
            "gateway rotation child requires rotation approval subject"
        )
    try:
        rotation = stores.gateway_key_rotations.get_for_update(subject.rotation_id)
    except KeyError as error:
        raise ExecutionAdmissionNotFound(
            "gateway key rotation was not found"
        ) from error
    expected_subject = gateway_key_rotation_approval_subject(rotation)
    if subject != expected_subject or subject.review_digest != expected_subject.review_digest:
        raise ExecutionAdmissionDenied(
            "rotation approval subject does not match durable rotation intent"
        )
    if rotation.status is GatewayKeyRotationStatus.KEY_GENERATED:
        phase = GatewayKeyRotationDeploymentPhase.OVERLAP
    elif rotation.status is GatewayKeyRotationStatus.DRAINING_OLD_GRANTS:
        phase = GatewayKeyRotationDeploymentPhase.RETIREMENT
    else:
        raise ExecutionAdmissionConflict(
            "rotation is not ready to authorize a deployment child"
        )
    if rotation.new_key_id is None:
        raise ExecutionAdmissionConflict("rotation lacks replacement key identity")
    from control_plane_kit_operations._gateway_child_association import _require_rotation_approval
    try:
        _require_rotation_approval(stores.activity_history, rotation, approval, decision)
    except ValueError as error:
        raise ExecutionAdmissionDenied(
            "rotation approval evidence does not authorize deployment child"
        ) from error
    if (
        rotation.workspace_id != workspace.workspace_id
        or plan.base_graph_id != plan.desired_graph_id
        or plan.base_graph_id != workspace.current_graph_id
        or plan.desired_graph_id != workspace.desired_graph_id
        or plan.base_realized_projection_id
        != workspace.current_realized_projection_id
        or plan.desired_realized_projection_id
        != workspace.desired_realized_projection_id
        or plan.desired_graph_revision != workspace.desired_graph_revision
    ):
        raise ExecutionAdmissionConflict(
            "rotation child plan does not match exact workspace projection lineage"
        )
    try:
        authored_record = stores.graphs.get(plan.base_graph_id)
        desired_record = stores.realized_graphs.get(
            plan.desired_realized_projection_id
        )
        authored = DEFAULT_GRAPH_CODEC.decode(authored_record.graph_descriptor)
        expected_desired = derive_gateway_key_rotation_projection_graph(
            stores,
            rotation,
            authored,
            current,
            phase=phase,
        )
    except (
        GatewayKeyRotationProjectionConflict,
        GraphDescriptorError,
        KeyError,
        ValueError,
    ) as error:
        raise ExecutionAdmissionConflict(
            "rotation child graph truth is unavailable or invalid"
        ) from error
    suffix = phase.value
    if (
        authored_record.workspace_id != workspace.workspace_id
        or desired_record.projection_id
        != f"gateway-rotation-{rotation.rotation_id}-{suffix}"
        or desired_record.projection_kind
        is not RealizedGraphProjectionKind.DELEGATION_VERIFIER
        or desired_record.projection_key
        != f"gateway-rotation:{rotation.rotation_id}:{suffix}"
        or DEFAULT_GRAPH_CODEC.encode(expected_desired)
        != DEFAULT_GRAPH_CODEC.encode(desired)
    ):
        raise ExecutionAdmissionConflict(
            "desired projection is not the exact approved rotation child"
        )
    _require_rotation_publication_action(
        stores.activity_history,
        rotation=rotation,
        plan=plan,
        phase=phase,
    )
    derivation_invalid = False
    try:
        validated_current = validate_graph(current)
        validated_current.require_valid()
        validated_desired = validate_graph(desired)
        validated_desired.require_valid()
        canonical_plan = derive_activity_plan(
            Deploy(validated_current, validated_desired), profile=plan.derivation_profile,
        )
    except GraphValidationError as error:
        raise ExecutionAdmissionConflict(
            "rotation child graph cannot enter canonical planning"
        ) from error
    except (PlanDerivationError, ManagementObservationError):
        derivation_invalid = True
    if derivation_invalid:
        raise ExecutionAdmissionConflict("rotation child plan derivation is invalid")
    if plan.plan != canonical_plan:
        raise ExecutionAdmissionConflict(
            "rotation child plan differs from canonical realized projection diff"
        )


def _require_rotation_publication_action(
    history: Any,
    *,
    rotation: GatewayKeyRotation,
    plan: ActivityPlanRecord,
    phase: GatewayKeyRotationDeploymentPhase,
) -> None:
    from control_plane_kit_operations._gateway_child_association import _rotation_publication_version
    try:
        version = _rotation_publication_version(history, rotation, plan)
        if version != rotation.version:
            raise ValueError("publication version changed")
    except ValueError as error:
        raise ExecutionAdmissionDenied(
            f"rotation {phase.value} publication evidence does not match child lineage"
        ) from error


def _require_authority_use_scopes(
    actor_scopes: tuple[PolicyScope, ...],
    current: DeploymentGraph,
    desired: DeploymentGraph,
) -> None:
    runtimes = (*current.runtimes.values(), *desired.runtimes.values())
    if (
        any(runtime.authority_ref is not None for runtime in runtimes)
        and PolicyScope.RUNTIME_AUTHORITY_USE not in actor_scopes
    ):
        raise ExecutionAdmissionDenied("scope runtime-authority:use is missing")
    if (
        (current.public_ingresses or desired.public_ingresses)
        and PolicyScope.INGRESS_AUTHORITY_USE not in actor_scopes
    ):
        raise ExecutionAdmissionDenied("scope ingress-authority:use is missing")


def _graph(
    store: Any,
    projection_id: str,
    authored_graph_id: str,
    workspace_id: str,
) -> DeploymentGraph:
    try:
        record = store.get(projection_id)
        graph = DEFAULT_GRAPH_CODEC.decode(record.graph_descriptor)
    except (KeyError, GraphDescriptorError) as error:
        raise ExecutionAdmissionConflict(
            f"realized graph {projection_id!r} is unavailable or invalid"
        ) from error
    if (
        record.workspace_id != workspace_id
        or record.source_authored_graph_id != authored_graph_id
    ):
        raise ExecutionAdmissionConflict(
            "plan realized graph does not match workspace authored truth"
        )
    return graph


def _readiness_required(
    activities: tuple[PlannedActivity, ...],
    current: DeploymentGraph,
    desired: DeploymentGraph,
) -> set[str]:
    required: set[str] = set()
    for activity in activities:
        match activity.operation:
            case SwitchSocketConnection(target=target):
                edges = (
                    current.edges.get(target.edge_id),
                    desired.edges.get(target.edge_id),
                )
                if any(
                    edge is not None and edge.protocol == Protocol.POSTGRES
                    for edge in edges
                ):
                    required.add(activity.activity_id.value)
            case ReconcileNode(target=target):
                if _changes_startup_postgres_endpoint(target.node_id, current, desired):
                    required.add(activity.activity_id.value)
    return required


def _changes_startup_postgres_endpoint(
    consumer_id: str,
    current: DeploymentGraph,
    desired: DeploymentGraph,
) -> bool:
    for edge_id in set(current.edges) | set(desired.edges):
        before = current.edges.get(edge_id)
        after = desired.edges.get(edge_id)
        if before == after:
            continue
        for edge in (before, after):
            if (
                edge is not None
                and edge.consumer_role == consumer_id
                and edge.protocol == Protocol.POSTGRES
                and edge.binding is SocketBinding.ENVIRONMENT
            ):
                return True
    return False


def _replay(
    history: Any,
    request: ExecutionRequestRecord,
    fingerprint: str,
) -> ExecutionAdmissionResult:
    if request.idempotency.intent_fingerprint != fingerprint:
        raise ExecutionAdmissionIdempotencyConflict(
            "idempotency key was used for different execution intent"
        )
    action = history.action_for_idempotency(
        request.identity.session_id,
        request.idempotency.key,
    )
    if action is None or action.action_type is not LifecycleOperationKind.ADMIT_EXECUTION:
        raise ExecutionAdmissionError("execution request is missing action evidence")
    if action.intent_fingerprint != fingerprint:
        raise ExecutionAdmissionError(
            "execution request evidence fingerprint is inconsistent"
        )
    return ExecutionAdmissionResult(request, action, replayed=True)


def _fingerprint(command: RequestPlanExecution) -> str:
    return _hash(
        {
            "command": LifecycleOperationKind.ADMIT_EXECUTION.value,
            "workspace_id": command.workspace_id,
            "session_id": command.session_id,
            "plan_id": command.plan_id,
            "approval_request_id": command.approval_request_id,
            "actor_id": command.actor_id,
            "readiness": [item.descriptor() for item in command.readiness],
        }
    )


def _hash(value: dict[str, object]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _scopes(values: Iterable[PolicyScope]) -> tuple[PolicyScope, ...]:
    if isinstance(values, (str, bytes)):
        raise InvalidOperationCommand(
            "actor_scopes must be an iterable of PolicyScope"
        )
    scopes = tuple(sorted(set(values), key=lambda scope: scope.value))
    if not all(isinstance(scope, PolicyScope) for scope in scopes):
        raise InvalidOperationCommand("actor_scopes must contain only PolicyScope")
    return scopes


def _require_idempotency_key(value: IdempotencyKey) -> None:
    if not isinstance(value, IdempotencyKey):
        raise InvalidOperationCommand("idempotency_key must be IdempotencyKey")


def _required_text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise InvalidOperationCommand(f"{field} must not be empty")


def _require_activity_id(value: object) -> None:
    try:
        ActivityId(value)  # type: ignore[arg-type]
    except ValueError:
        pass
    else:
        return
    raise InvalidOperationCommand("activity_id is malformed")


_EVIDENCE_REFERENCE = re.compile(
    r"[a-z][a-z0-9-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63})+"
)
