"""Operator approval for transfer of one original, undispatched replacement."""

from __future__ import annotations

from hashlib import sha256
import re

from control_plane_kit_core.identity import IdentityContractError, PrincipalIdentity, PrincipalKind, TrustedCommandContext
from control_plane_kit_core.operations.lifecycle import LifecycleOperationKind
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations._execution_lease_recovery_support import locked_recovery_approval
from control_plane_kit_operations.execution_invocations import ExecutionInvocationKind, HANDOFF_PROFILES
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.prepared_runtime_invocations import handoff_dispatch_command_key
from control_plane_kit_operations.records import OperationActionRecord
from control_plane_kit_operations.workspace_permissions import (
    WorkspacePermissionDenied, current_workspace_context, permission_fingerprint,
)


_HISTORY_KIND = LifecycleOperationKind.RECORD_RECOVERY_DECISION
_ORIGINAL_BINDINGS = (
    "request_id", "plan_id", "session_id", "original_worker_id", "original_generation",
    "original_command_fingerprint", "original_request_fingerprint",
    "target_fingerprint", "original_event_id", "runtime_registration_id",
    "base_graph_id", "desired_graph_id", "desired_revision",
)


def _handoff_id(dispatch_id):
    if type(dispatch_id) is not str or re.fullmatch("[0-9a-f]{64}", dispatch_id) is None:
        raise ValueError("invalid original dispatch identity")
    return "prepared-handoff:" + dispatch_id


def load_handoff(stores, dispatch_id):
    """Load the original committed decision, which grants no runtime permit."""
    handoff_id = _handoff_id(dispatch_id)
    row = stores.activity_history.prepared_handoff_action(handoff_id)
    if row is None:
        return None
    payload = row.payload
    actor = payload.get("approved_by")
    if (row.action_type is not _HISTORY_KIND or payload.get("profile") not in HANDOFF_PROFILES.values()
            or payload.get("handoff_id") != handoff_id or payload.get("original_dispatch_id") != dispatch_id
            or payload.get("session_id") != row.session_id or row.idempotency_key is None
            or payload.get("idempotency_key_digest") != sha256(row.idempotency_key.encode()).hexdigest()
            or type(actor) is not dict or actor.get("subject_id") != row.actor_id
            or actor.get("kind") != PrincipalKind.OPERATOR.value
            or row.intent_fingerprint != permission_fingerprint(dict(payload))):
        raise ValueError("persisted handoff disagrees with its decision")
    return dict(payload)


def _require_permission(stores, installation, workspace, identity, scope, original=None):
    record = stores.workspace_permissions.get(installation, workspace, identity, for_update=True)
    try:
        current = current_workspace_context(identity, workspace, record, original)
    except IdentityContractError:
        raise WorkspacePermissionDenied("current workspace permission is required for handoff") from None
    if scope not in current.granted_scopes:
        raise WorkspacePermissionDenied("current workspace permission is required for handoff")
    return record.revision


class PreparedReplacementHandoffApprovalService:
    """Record separate approval and atomically transfer the request's expired fence."""

    def __init__(self, unit_of_work, *, installation_id=None):
        self._unit_of_work = unit_of_work
        self._installation_id = installation_id

    def approve(self, context, *, run_id, activity_id, attempt, dispatch_id,
                next_worker, proposal_fingerprint, idempotency_key, lease_duration_seconds=600):
        from control_plane_kit_operations.prepared_replacement_handoff import inspect_handoff

        handoff_id = _handoff_id(dispatch_id)
        if (type(context) is not TrustedCommandContext or context.principal.identity.kind is not PrincipalKind.OPERATOR
                or type(next_worker) is not PrincipalIdentity or next_worker.kind is not PrincipalKind.WORKER
                or type(attempt) is not int or attempt < 1
                or type(lease_duration_seconds) is not int or not 1 <= lease_duration_seconds <= 3600
                or type(proposal_fingerprint) is not str or re.fullmatch("[0-9a-f]{64}", proposal_fingerprint) is None
                or type(idempotency_key) is not str or not 1 <= len(idempotency_key) <= 200
                or any(ord(ch) < 32 for ch in idempotency_key)):
            raise ValueError("invalid replacement handoff approval")
        workspace = context.workspace_id
        actor = context.principal.identity
        intent = dict(handoff_id=handoff_id, workspace_id=workspace,
            run_id=run_id, activity_id=activity_id, attempt=attempt,
            original_dispatch_id=dispatch_id, next_worker_id=next_worker.subject_id,
            next_worker_identity=next_worker.descriptor(), approved_by=actor.descriptor(),
            proposal_fingerprint=proposal_fingerprint, idempotency_key_digest=sha256(idempotency_key.encode()).hexdigest(),
            lease_duration_seconds=lease_duration_seconds)

        with self._unit_of_work() as uow:
            stores = uow.stores
            enrollment = stores.workspace_permissions.installation_receipt()
            if enrollment is None or (self._installation_id is not None
                                      and self._installation_id != enrollment.installation_id):
                raise WorkspacePermissionDenied("workspace permission installation is unavailable")
            installation_id = enrollment.installation_id
            intent["installation_id"] = installation_id
            original_command = stores.execution.prepared_handoff_command(
                workspace, run_id, activity_id, attempt, dispatch_id)
            if original_command is None:
                raise ValueError("original prepared dispatch was not found")
            command_key, kind = original_command
            intent["profile"] = HANDOFF_PROFILES[kind]
            successor_key = handoff_dispatch_command_key(handoff_id)
            if command_key == successor_key:
                raise ValueError("successor execution identity is already occupied")
            stores.execution.lock_command_idempotency(run_id, command_key)
            stores.execution.lock_command_idempotency(run_id, successor_key)
            # Ordinary recovery locks its session/key before the workspace lifecycle.
            # Use only immutable locators until both owners have been serialized.
            run = stores.execution.get_run(run_id)
            locator = stores.execution.get_request(run.admission.request_id)
            stores.activity_history.lock_action_idempotency(locator.identity.session_id, idempotency_key)
            guard = stores.graphs.lock_receiver_lifecycle(workspace)
            request = stores.execution.get_request_for_update(run.admission.request_id)
            run = stores.execution.get_run_for_request_for_update(request.identity.request_id, run_id)
            stores.activity_history.get_session_for_update(request.identity.session_id)
            approval, _, _ = locked_recovery_approval(stores, request)
            if request.identity.workspace_id != workspace:
                raise ValueError("original replacement belongs to another workspace")
            session_id = request.identity.session_id
            approval_revision = _require_permission(stores, installation_id, workspace,
                actor, approval.required_scope, context.granted_scopes)
            existing = load_handoff(stores, dispatch_id)
            if existing is not None:
                if any(existing.get(key) != value for key, value in intent.items()):
                    raise ValueError("another handoff already owns this dispatch")
                return existing
            if stores.execution.command_receipt_for_idempotency(run_id, successor_key) is not None:
                raise ValueError("successor execution identity is already occupied")
            if stores.activity_history.action_for_idempotency(session_id, idempotency_key) is not None:
                raise ValueError("handoff command identity is already in use")
            worker_revision = _require_permission(stores, installation_id, workspace,
                next_worker, PolicyScope.EXECUTION_OPERATE)
            proposal = inspect_handoff(stores, workspace, run_id, activity_id, attempt, dispatch_id,
                next_worker.subject_id, lock_runtime=True, receiver_guard=guard)
            if (proposal["status"] != "approval-required" or proposal["proposal_fingerprint"] != proposal_fingerprint
                    or proposal["original_command_key"] != command_key or proposal["session_id"] != session_id
                    or proposal["request_id"] != request.identity.request_id or proposal["plan_id"] != run.plan_id
                    or proposal["next_worker_identity"] != next_worker.descriptor()
                    or proposal["original_worker_id"] == next_worker.subject_id):
                raise ValueError("replacement handoff proposal changed")
            prior = ExecutionLeaseFence(proposal["original_worker_id"], proposal["original_generation"])
            successor = ExecutionLeaseFence(next_worker.subject_id, prior.generation + 1)
            if request.claim is None or request.claim.fence != prior:
                raise ValueError("original replacement fence changed")
            if worker_revision != proposal["permission_revision"]:
                raise ValueError("successor workspace permission changed")
            observation = stores.execution.observe_request_lease_for_update(request.identity.request_id)
            if not observation.expired or observation.request != request:
                raise ValueError("original worker lease is active")
            claimed = stores.execution._rotate_request_claim(request.identity.request_id, expected_fence=prior,
                replacement_fence=successor, observed_at=observation.observed_at,
                lease_duration_seconds=lease_duration_seconds)
            if claimed is None or claimed.claim is None or claimed.claim.fence != successor:
                raise ValueError("original replacement fence changed")
            selection_keys = (("route_fingerprint",) if kind is ExecutionInvocationKind.ORDINARY_VERIFICATION_ACQUISITION
                              else ("configuration_fingerprint", "material_registration_fingerprint"))
            receipt = dict(intent, **{key: proposal[key] for key in (*_ORIGINAL_BINDINGS, *selection_keys)},
                original_command_key_digest=sha256(command_key.encode()).hexdigest(),
                next_generation=successor.generation, approval_request_id=approval.request_id,
                approval_decision_id=request.approval_decision_id, approved_at=observation.observed_at,
                approval_permission_revision=approval_revision, successor_permission_revision=worker_revision)
            stores.activity_history.add_action(OperationActionRecord(handoff_id, session_id,
                stores.activity_history.next_action_ordinal(session_id), _HISTORY_KIND, actor.subject_id,
                receipt, observation.observed_at, idempotency_key, permission_fingerprint(receipt)))
            uow.commit()
            return receipt
