"""Evidence required to propose continuing one undispatched replacement."""
import hashlib

import rfc8785

from control_plane_kit_core.configuration_invocation import configuration_invocation_selection_fingerprint
from control_plane_kit_core.identity import PrincipalIdentity, PrincipalKind
from control_plane_kit_core.operations import EffectAttemptFence, EffectAttemptIdentity, EffectAttemptStatus, RunId
from control_plane_kit_core.operations.lifecycle import ActivityRunStatus
from control_plane_kit_core.planning.activity_plan import ReconcileNode
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.runtime_effect_observation import runtime_effect_request_for_intent
from control_plane_kit_operations.runtime_secret_uses import secret_authorization_command
from control_plane_kit_operations.secret_providers import AuthorizedSecretVersionUse, validate_authorized_secret_use
from control_plane_kit_operations._execution_lease_recovery_support import locked_recovery_approval
from control_plane_kit_operations.execution_invocations import ExecutionInvocationDisposition, ExecutionInvocationKind
from control_plane_kit_operations.postgres.configuration_evidence import _composed_read, _joined_read
from control_plane_kit_operations.postgres.configuration_preparation_store import _paired_disposition
from control_plane_kit_operations.prepared_runtime_invocations import prepared_runtime_invocation_profile, require_handoff_version_pins
from control_plane_kit_operations.records import ActivityPlanStatus, ExecutionCommandReceiptStatus, OperationSessionStatus
from control_plane_kit_operations.runtime_authorities import RegisteredRuntimeAuthorityStatus


class HandoffIneligible(ValueError):
    """A bounded reason safe for disclosure to the authorized workspace reader."""

    def __init__(self, reason, *, competing_kind=None, competing_id=None):
        super().__init__(reason)
        self.competing_kind = competing_kind
        self.competing_id = competing_id


def _require(condition, message):
    if not condition:
        raise HandoffIneligible(message)


def _target(stores, read, workspace_id, run_id):
    run = stores.execution.get_run(run_id)
    request = stores.execution.get_request(run.admission.request_id)
    if request.identity.workspace_id != workspace_id:
        raise KeyError("run")
    approval, decision, plan = locked_recovery_approval(stores, request)
    workspace = stores.workspaces.get(workspace_id)
    session = stores.activity_history.get_session(request.identity.session_id)
    latest = stores.execution.get_latest_run_for_request(request.identity.request_id)
    _require(session.workspace_id == workspace_id and session.status is OperationSessionStatus.OPEN
             and run.plan_id == plan.plan_id
             and request.claim is not None and latest.run_id == run_id and run.status is ActivityRunStatus.RUNNING
             and plan.status is ActivityPlanStatus.PLANNED, "run or plan is no longer current")
    pins = (workspace.current_graph_id, workspace.current_realized_projection_id,
            workspace.desired_graph_id, workspace.desired_realized_projection_id, workspace.desired_graph_revision)
    _require(pins == (plan.base_graph_id, plan.base_realized_projection_id, plan.desired_graph_id,
                      plan.desired_realized_projection_id, plan.desired_graph_revision), "graph selection changed")
    # Independent sessions can approve plans against identical graph pins.
    rows = read.query(
        "SELECT kind, CASE WHEN octet_length(id)<=200 AND id ~ '^[a-zA-Z0-9._:-]+$' THEN id END "
        "FROM (SELECT 'request' AS kind, q.request_id AS id, q.requested_at AS at "
        "FROM cpk_execution_requests q WHERE q.workspace_id=%s AND q.request_id<>%s "
        "AND q.requested_at >= %s AND q.status IN ('queued','claimed') UNION ALL "
        "SELECT 'approval', a.request_id, d.decided_at FROM cpk_approval_requests a "
        "JOIN cpk_approval_decisions d ON d.request_id=a.request_id "
        "JOIN cpk_operation_sessions s ON s.session_id=a.session_id WHERE s.workspace_id=%s "
        "AND a.plan_id IS NOT NULL AND a.request_id<>%s AND d.decision='approved' AND d.decided_at >= %s) "
        "AS competitors ORDER BY at DESC, kind DESC, id LIMIT 2",
        (workspace_id, request.identity.request_id, request.requested_at, workspace_id,
         approval.request_id, decision.decided_at), records=2, octets=416, cells=2)
    # A retirement applies to exactly one competing approval. A separately
    # admitted request or approval still blocks, including on identical pins.
    if rows and rows[0][0] == "approval" and rows[0][1] is not None:
        from control_plane_kit_operations.competing_execution_retirement import load_retirement
        receipt = load_retirement(stores, rows[0][1])
        expected = dict(run_id=run_id, request_id=request.identity.request_id,
                        plan_id=plan.plan_id, approval_request_id=approval.request_id)
        if (receipt is not None and receipt["workspace_id"] == workspace_id and receipt["original"] == expected
                and receipt["original_decision_id"] == decision.decision_id):
            retired = stores.execution.get_request(receipt["later"]["request_id"])
            if (retired.status.value == "abandoned" and retired.claim is None
                    and retired.identity.workspace_id == workspace_id and retired.identity.session_id == receipt["session_id"]
                    and retired.approval_request_id == rows[0][1] and retired.approval_decision_id == receipt["later_decision_id"]
                    and retired.identity.plan_id == receipt["later"]["plan_id"]):
                rows = rows[1:]
    if rows:
        kind, competing_id = rows[0]
        raise HandoffIneligible("competing approval or request", competing_kind=kind, competing_id=competing_id)
    return run, request, plan


def verify_handoff_target(stores, workspace_id, run_id):
    with _joined_read(stores.connection) as read:
        _target(stores, read, workspace_id, run_id)


def _material_bindings(stores, marker, profile, *, lock):
    """Bind identities only. Never resolve or retain a material value."""
    require_handoff_version_pins(profile)
    bindings = []
    load_reference = stores.secret_references.get_active_for_update if lock else stores.secret_references.get_active
    load_provider = (stores.secret_providers.require_active_registration_for_update if lock
                     else stores.secret_providers.require_active_registration)
    for selection in profile.required_uses:
        reference = load_reference(marker.workspace_id, selection.reference)
        provider = load_provider(marker.workspace_id, reference.provider_registration_id)
        _require(selection.intent in reference.allowed_intents and selection.intent in provider.allowed_intents,
                 "selected material intent is no longer available")
        bindings.append((selection, reference.registration_id, provider.registration_id))
    return bindings


def _material_fingerprint(bindings):
    return hashlib.sha256(rfc8785.dumps([[use.descriptor(), reference, provider]
        for use, reference, provider in bindings])).hexdigest()


def verify_handoff_material_bindings(stores, marker, profile, link, *, grant=None, lock=False):
    bindings = _material_bindings(stores, marker, profile, lock=lock)
    _require(_material_fingerprint(bindings) == link["material_registration_fingerprint"],
             "selected material registration changed")
    if grant is not None:
        validate_authorized_secret_use(grant)
        _require(type(grant) is AuthorizedSecretVersionUse and grant.workspace_id == marker.workspace_id
                 and (grant.selection, grant.reference_registration_id, grant.provider_registration_id) in bindings,
                 "resolved material differs from approved registration")
    return tuple(bindings)


def _original_material_fingerprint(stores, intent, marker, profile, receipt, session_id, *, lock):
    bindings = _material_bindings(stores, marker, profile, lock=lock)
    effect = runtime_effect_request_for_intent(intent, effect_id=marker.original_event_id, secret_resolution_grants=())
    for use, reference, provider in bindings:
        command = secret_authorization_command(effect, use, actor_subject=receipt.worker_id, requested_at=marker.created_at,
            actor_scopes=receipt.managed_intent.actor_scopes, session_id=session_id)
        granted = stores.secret_use_authorizations.for_correlation(marker.workspace_id, command.correlation_id)
        if granted is not None:
            validate_authorized_secret_use(granted)
            _require(type(granted) is AuthorizedSecretVersionUse and granted.selection == use
                     and granted.reference_registration_id == reference and granted.provider_registration_id == provider,
                     "original material registration changed")
    return _material_fingerprint(bindings)


def inspect_handoff(stores, workspace_id, run_id, activity_id, attempt, dispatch_id, next_worker_id, *, lock_runtime=False, receiver_guard=None):
    with _composed_read(stores.connection) as read:
        run, request, plan = _target(stores, read, workspace_id, run_id)
        identity = EffectAttemptIdentity(RunId(run_id), activity_id, attempt)
        effect = stores.effect_attempts.get(identity)
        original = stores.effect_attempt_intents.get(identity)
        intent = original.intent
        if receiver_guard is not None:
            from control_plane_kit_operations.effect_attempt_start_interpreter import _require_fresh_effect_receiver_permission
            _require_fresh_effect_receiver_permission(stores, request, receiver_guard, intent, compensation=False)
        claim = request.claim
        _require(claim is not None and effect.state.status is EffectAttemptStatus.STARTED
                 and effect.state.recovery_decision is None and effect.state.fence == EffectAttemptFence(claim.worker_id, claim.generation)
                 and original.workspace_id == workspace_id and original.request_id == request.identity.request_id
                 and original.original_start_event == effect.original_start_event
                 and original.request_fingerprint == effect.state.request_fingerprint
                 and intent.source.plan_id == plan.plan_id and intent.source.base_graph_id == plan.base_graph_id
                 and intent.source.desired_graph_id == plan.desired_graph_id
                 and type(intent.operation) is ReconcileNode and intent.retained_image_predecessor is not None
                 and intent.configuration_instances is not None
                 and plan.plan.activity(intent.activity_id).operation == intent.operation, "original replacement changed")
        expired = read.query("SELECT lease_expires_at<=statement_timestamp() FROM cpk_execution_requests "
                             "WHERE request_id=%s", (request.identity.request_id,), records=1, octets=1, cells=1)
        _require(len(expired) == 1 and expired[0][0] is True, "worker lease is still current")
        stores.configuration_preparation._require_original(original, read=read)
        for ref in intent.configuration_instances.instances:
            _paired_disposition(read, (run_id, activity_id, attempt, ref.artifact_id), ref, protective=True)
        marker = stores.execution.original_final_invocation(identity, original_event_id=original.original_start_event.event_id,
            request_fingerprint=original.request_fingerprint, kind=ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH)
        _require(marker is not None and marker.invocation_id == dispatch_id and marker.workspace_id == workspace_id,
                 "original dispatch evidence missing or mismatched")
        _require(marker.disposition is not ExecutionInvocationDisposition.ADMITTED,
                 "dispatch already admitted; provider observation required")
        _require(marker.disposition is not ExecutionInvocationDisposition.DENIED,
                 "dispatch previously denied; review authorization")
        _require(marker.disposition is ExecutionInvocationDisposition.PLANNED and marker.outcome is None,
                 "unknown dispatch disposition")
        load_runtime = (stores.runtime_authorities.get_registration_for_update if lock_runtime
                        else stores.runtime_authorities.get_registration)
        runtime = load_runtime(workspace_id, intent.authority_ref, marker.runtime_registration_id)
        profile = prepared_runtime_invocation_profile(intent, original_event_id=marker.original_event_id, runtime_authority=runtime)
        try:
            require_handoff_version_pins(profile)
        except ValueError:
            raise HandoffIneligible("selected materials lack version pins") from None
        _require(runtime.status is RegisteredRuntimeAuthorityStatus.ACTIVE
                 and marker.target_fingerprint == profile.target_fingerprint, "runtime selection changed")
        receipt = stores.execution.command_receipt_for_idempotency(run_id, marker.command.idempotency_key)
        _require(receipt is not None and receipt.managed_intent is not None
                 and receipt.status is ExecutionCommandReceiptStatus.INCOMPLETE
                 and receipt.intent_fingerprint == marker.command.intent_fingerprint
                 and receipt.claim_generation == claim.generation and receipt.worker_id == claim.worker_id
                 and receipt.managed_intent.actor.subject_id == claim.worker_id
                 and receipt.managed_intent.actor.kind is PrincipalKind.WORKER
                 and next_worker_id != claim.worker_id, "original worker or command changed")
        successor = PrincipalIdentity(receipt.managed_intent.actor.issuer, next_worker_id, PrincipalKind.WORKER)
        installation = stores.workspace_permissions.installation_receipt()
        _require(installation is not None, "workspace authority unavailable")
        binding = stores.workspace_permissions.get(installation.installation_id, workspace_id, successor)
        _require(binding is not None and PolicyScope.EXECUTION_OPERATE in binding.scopes, "worker unavailable")
        material_fingerprint = _original_material_fingerprint(stores, intent, marker, profile, receipt,
            request.identity.session_id, lock=lock_runtime)
        proposal = dict(profile="prepared-replacement-handoff.v1", status="approval-required",
            workspace_id=workspace_id, run_id=run_id, activity_id=activity_id, attempt=attempt,
            original_dispatch_id=dispatch_id, next_worker_id=next_worker_id, next_worker_identity=successor.descriptor(),
            original_worker_id=claim.worker_id, original_generation=claim.generation,
            original_command_key=receipt.idempotency_key, original_command_fingerprint=receipt.intent_fingerprint,
            original_request_fingerprint=original.request_fingerprint, original_event_id=marker.original_event_id,
            target_fingerprint=marker.target_fingerprint, runtime_registration_id=marker.runtime_registration_id,
            request_id=request.identity.request_id, session_id=request.identity.session_id, plan_id=plan.plan_id,
            approval_request_id=request.approval_request_id, approval_decision_id=request.approval_decision_id,
            base_graph_id=plan.base_graph_id, desired_graph_id=plan.desired_graph_id,
            desired_revision=plan.desired_graph_revision, permission_revision=binding.revision,
            material_registration_fingerprint=material_fingerprint,
            configuration_fingerprint=configuration_invocation_selection_fingerprint(intent.configuration_instances))
        proposal["proposal_fingerprint"] = hashlib.sha256(rfc8785.dumps(proposal)).hexdigest()
        return proposal
