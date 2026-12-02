"""Retire one observation-only competitor in favor of one original replacement."""

from hashlib import sha256

from control_plane_kit_core.approval_subjects import ActivityPlanApprovalSubject
from control_plane_kit_core.identity import IdentityContractError, PrincipalKind, TrustedCommandContext
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.operations.lifecycle import ActivityRunStatus, LifecycleOperationKind
from control_plane_kit_core.planning.management_observations import ObserveManagementBootstrap, ObserveNodeHealth
from control_plane_kit_operations._execution_lease_recovery_support import locked_recovery_approval
from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
from control_plane_kit_operations.postgres.temporal import encode_postgres_timestamp
from control_plane_kit_operations.records import ActivityPlanStatus, OperationActionRecord, OperationSessionStatus
from control_plane_kit_operations.workspace_permissions import (
    WorkspacePermissionDenied, current_workspace_context, permission_fingerprint,
)


_PROFILE = "retire-competing-prepared-replacement-v1"
_KIND = LifecycleOperationKind.RECORD_RECOVERY_DECISION
_BINDING = {"request_id", "plan_id", "approval_request_id", "run_id"}


def _operator_grant(stores, context, installation_id, *, required=(), lock=False):
    actor = context.principal.identity
    grant = stores.workspace_permissions.get(installation_id, context.workspace_id, actor, for_update=lock)
    try:
        current = current_workspace_context(actor, context.workspace_id, grant, context.granted_scopes)
    except IdentityContractError:
        raise WorkspacePermissionDenied("current workspace approval permission is required") from None
    scopes = set(current.granted_scopes)
    if not {PolicyScope.PLAN_APPROVE, PolicyScope.PLAN_APPROVE_DESTRUCTIVE} & scopes or not scopes.issuperset(required):
        raise WorkspacePermissionDenied("current workspace approval permission is required")
    return grant.revision


def _canonical_binding(value):
    if (type(value) is not dict or set(value) != _BINDING
            or any(type(v) is not str or not 1 <= len(v) <= 200 for v in value.values())):
        raise ValueError("invalid execution binding")
    return dict(value)


def _action_id(approval_request_id):
    return "retired-execution:" + sha256(approval_request_id.encode()).hexdigest()


def load_retirement(stores, approval_request_id):
    row = stores.activity_history.prepared_handoff_action(_action_id(approval_request_id))
    if row is None:
        return None
    receipt = dict(row.payload)
    if (row.action_type is not _KIND or receipt.get("profile") != _PROFILE
            or _canonical_binding(receipt.get("later"))["approval_request_id"] != approval_request_id
            or receipt.get("session_id") != row.session_id or row.idempotency_key is None
            or receipt.get("idempotency_key_digest") != sha256(row.idempotency_key.encode()).hexdigest()
            or receipt.get("retired_by", {}).get("subject_id") != row.actor_id
            or receipt["retired_by"].get("kind") != PrincipalKind.OPERATOR.value
            or permission_fingerprint(receipt) != row.intent_fingerprint):
        raise ValueError("retirement decision is inconsistent")
    return receipt


def _plan_pins(plan):
    return (plan.base_graph_id, plan.base_realized_projection_id, plan.desired_graph_id,
            plan.desired_realized_projection_id, plan.desired_graph_revision)


def _bind(stores, binding, workspace_id):
    request = stores.execution.get_request_for_update(binding["request_id"])
    if request.identity.workspace_id != workspace_id:
        raise KeyError("execution")
    run = stores.execution.get_latest_run_for_request_for_update(binding["request_id"])
    if (run.run_id != binding["run_id"] or run.plan_id != binding["plan_id"]
            or request.approval_request_id != binding["approval_request_id"]):
        raise ValueError("execution binding changed")
    approval, decision, plan = locked_recovery_approval(stores, request)
    if (type(approval.subject) is not ActivityPlanApprovalSubject
            or plan.derivation_profile is not PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1
            or plan.plan_id != binding["plan_id"] or request.identity.plan_id != plan.plan_id):
        raise ValueError("execution is not an approved retained-image replacement")
    return request, run, approval, decision, plan


class CompetingExecutionRetirementService:
    def __init__(self, unit_of_work_factory):
        self._unit_of_work = unit_of_work_factory

    def retire(self, context, *, original, later, idempotency_key):
        if type(context) is not TrustedCommandContext or context.principal.identity.kind is not PrincipalKind.OPERATOR:
            raise WorkspacePermissionDenied("retirement requires a workspace operator")
        original, later = _canonical_binding(original), _canonical_binding(later)
        if (any(original[key] == later[key] for key in _BINDING)
                or type(idempotency_key) is not str or not 1 <= len(idempotency_key) <= 200):
            raise ValueError("invalid retirement identities")
        workspace_id = context.workspace_id
        actor = context.principal.identity
        intent = dict(profile=_PROFILE, workspace_id=workspace_id, original=original, later=later,
                      retired_by=actor.descriptor(), idempotency_key_digest=sha256(idempotency_key.encode()).hexdigest())
        with self._unit_of_work() as uow:
            stores = uow.stores
            # Do not use a caller-supplied run as an oracle for expired grants.
            # The permission is checked again under lock for both actual scopes.
            installation = stores.workspace_permissions.installation_receipt()
            if installation is None:
                raise WorkspacePermissionDenied("workspace authority is unavailable")
            _operator_grant(stores, context, installation.installation_id)
            locator = stores.execution.get_request(later["request_id"])
            if locator.identity.workspace_id != workspace_id:
                raise KeyError("execution")
            session_id = locator.identity.session_id
            history = stores.activity_history
            history.lock_action_idempotency(session_id, idempotency_key)
            stores.graphs.lock_receiver_lifecycle(workspace_id)
            first, first_run, first_approval, first_decision, first_plan = _bind(stores, original, workspace_id)
            second, second_run, second_approval, second_decision, second_plan = _bind(stores, later, workspace_id)
            session = history.get_session_for_update(session_id)
            first_session = history.get_session_for_update(first.identity.session_id)
            workspace = stores.workspaces.get_for_update(workspace_id)
            revision = _operator_grant(stores, context, installation.installation_id,
                required=(first_approval.required_scope, second_approval.required_scope), lock=True)
            receipt = load_retirement(stores, later["approval_request_id"])
            if receipt is not None:
                if any(receipt.get(k) != value for k, value in intent.items()):
                    raise ValueError("another retirement owns the approved execution")
                return receipt
            if history.action_for_idempotency(session_id, idempotency_key) is not None:
                raise ValueError("retirement key is already in use")
            if (session.status is not OperationSessionStatus.OPEN or first_session.status is not OperationSessionStatus.OPEN
                    or session.workspace_id != workspace_id or first_session.workspace_id != workspace_id
                    or second.identity.session_id != session_id
                    or first_run.status is not ActivityRunStatus.RUNNING or second_run.status is not ActivityRunStatus.RUNNING
                    or first_plan.status is not ActivityPlanStatus.PLANNED or second_plan.status is not ActivityPlanStatus.PLANNED
                    or encode_postgres_timestamp(first_decision.decided_at) >= encode_postgres_timestamp(second_decision.decided_at)
                    or encode_postgres_timestamp(first.requested_at) >= encode_postgres_timestamp(second.requested_at)
                    or _plan_pins(first_plan) != _plan_pins(second_plan) or first_plan.plan != second_plan.plan
                    or _plan_pins(first_plan) != (workspace.current_graph_id, workspace.current_realized_projection_id,
                                                  workspace.desired_graph_id, workspace.desired_realized_projection_id,
                                                  workspace.desired_graph_revision)):
                raise ValueError("approved replacement target or execution changed")
            observation = stores.execution.observe_request_lease_for_update(second.identity.request_id)
            original_observation = stores.execution.observe_request_lease_for_update(first.identity.request_id)
            if (second.claim is None or observation.request != second or not observation.expired
                    or first.claim is None or original_observation.request != first or not original_observation.expired):
                raise ValueError("execution worker is active or its lease changed")
            allowed = [item.activity_id.value for item in second_plan.plan.activities
                       if type(item.operation) in (ObserveManagementBootstrap, ObserveNodeHealth)]
            from control_plane_kit_operations.postgres.competing_execution import validate_retirement_evidence
            validate_retirement_evidence(stores.connection, original, later, allowed)
            prior = second.claim.fence
            result = stores.execution.abandon_request_claim(later["request_id"], expected_fence=prior,
                                                            observed_at=observation.observed_at)
            if result is None:
                raise ValueError("execution fence changed")
            receipt = dict(intent, session_id=session_id, installation_id=installation.installation_id,
                           original_decision_id=first_decision.decision_id, later_decision_id=second_decision.decision_id,
                           retired_worker_id=prior.worker_id, retired_generation=prior.generation,
                           retired_at=observation.observed_at, permission_revision=revision)
            history.add_action(OperationActionRecord(_action_id(second_approval.request_id), session_id,
                history.next_action_ordinal(session_id), _KIND, actor.subject_id, receipt, observation.observed_at,
                idempotency_key, permission_fingerprint(receipt)))
            uow.commit()
            return receipt
