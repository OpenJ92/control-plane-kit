"""Pure, closed original-target profile for prepared runtime invocation history."""

from dataclasses import dataclass
import hashlib
import re
import rfc8785

from control_plane_kit_core.planning import (
    NodeTarget, ReconcileRuntime, RemoveNodeResource, RemoveRuntimeResource,
    RuntimeTarget, StartRuntime, StopNode, StopRuntime, StartNode, ReconcileNode,
)
from control_plane_kit_core.runtime_effects import RuntimeEffectKind, RuntimeProductMaterial
from control_plane_kit_core.runtime_effect_observation import (
    RuntimeEffectIntent, runtime_effect_intent_fingerprint, runtime_effect_request_for_intent,
)
from control_plane_kit_core.types import RuntimeKind
from control_plane_kit_operations.runtime_authorities import (
    RegisteredRuntimeAuthority, RemoteDockerTlsAuthority, LocalDockerSocketAuthority, runtime_authority_registration_id_for,
)
from control_plane_kit_operations.runtime_secret_uses import required_prepared_runtime_secret_uses, _secret_use_key


@dataclass(frozen=True, slots=True)
class PreparedRuntimeInvocationProfile:
    runtime_registration_id: str
    required_uses: tuple
    target_fingerprint: str


def _workload_shape(intent):
    return (type(intent) is RuntimeEffectIntent and intent.runtime_kind is RuntimeKind.DOCKER
        and type(intent.operation) in (StartNode, ReconcileNode)
        and intent.kind in (RuntimeEffectKind.REALIZE_ACTIVITY, RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1))


def workload_preparation_candidate(intent):
    """Actual workload/pull preparation, independently of runtime registration."""
    if not _workload_shape(intent):
        return False
    if (type(intent.operation.target) is not NodeTarget or len(intent.products) != 1
            or type(intent.products[0]) is not RuntimeProductMaterial
            or intent.products[0].node_id != intent.operation.target.node_id):
        raise ValueError("prepared workload node material is invalid")
    request = runtime_effect_request_for_intent(intent,
        effect_id="prepared-runtime-candidate", secret_resolution_grants=())
    return bool(required_prepared_runtime_secret_uses(request, None))


def runtime_preparation_candidate(intent):
    if _workload_shape(intent):
        preparation = workload_preparation_candidate(intent)
        return intent.authority_ref is not None or preparation
    return (type(intent) is RuntimeEffectIntent and intent.kind is RuntimeEffectKind.REALIZE_ACTIVITY
        and type(intent.operation) in (StartRuntime, ReconcileRuntime, StopRuntime,
            RemoveRuntimeResource, StopNode, RemoveNodeResource) and intent.runtime_kind is RuntimeKind.DOCKER
        and intent.authority_ref is not None)


def prepared_runtime_observation_supported(intent):
    """Closed selected-observer support; this grants no observation authority."""
    return (type(intent) is RuntimeEffectIntent and intent.kind is RuntimeEffectKind.REALIZE_ACTIVITY
        and intent.runtime_kind is RuntimeKind.DOCKER and intent.authority_ref is not None
        and type(intent.operation) in (StartRuntime, ReconcileRuntime, RemoveRuntimeResource,
            StopNode, RemoveNodeResource))


def prepared_runtime_dispatch_supported(intent, runtime_authority):
    """Registered local dispatch needs admission even with no secret preparation."""
    return (runtime_preparation_candidate(intent)
        and type(runtime_authority) is RegisteredRuntimeAuthority
        and type(runtime_authority.authority) in (LocalDockerSocketAuthority, RemoteDockerTlsAuthority))


def prepared_runtime_invocation_profile(intent, *, original_event_id, runtime_authority):
    if (not prepared_runtime_dispatch_supported(intent, runtime_authority)
            or runtime_authority.workspace_id != intent.source.workspace_id
            or runtime_authority.authority_ref != intent.authority_ref
            or runtime_authority.runtime_kind is not intent.runtime_kind):
        raise ValueError("prepared runtime target is invalid")
    runtime_authority.__post_init__()
    if runtime_authority.registration_id != runtime_authority_registration_id_for(
            runtime_authority.workspace_id, runtime_authority.authority_ref,
            runtime_authority.runtime_kind, runtime_authority.authority):
        raise ValueError("prepared runtime registration is incongruent")
    if type(intent.operation) in (StartNode, ReconcileNode, StopNode, RemoveNodeResource):
        if (type(intent.operation.target) is not NodeTarget or len(intent.products) != 1
                or type(intent.products[0]) is not RuntimeProductMaterial):
            raise ValueError("prepared runtime node material is invalid")
        material = intent.products[0]
        material.__post_init__()
        if material.node_id != intent.operation.target.node_id:
            raise ValueError("prepared runtime node material is incongruent")
        runtime_id = material.runtime_id
    else:
        # Preserve historical StartRuntime acceptance and its exact target recipe.
        if type(intent.operation) is not StartRuntime and (
                type(intent.operation.target) is not RuntimeTarget or intent.products):
            raise ValueError("prepared runtime material is invalid")
        runtime_id = intent.operation.target.runtime_id
    request = runtime_effect_request_for_intent(intent,
        effect_id=original_event_id, secret_resolution_grants=())
    uses = required_prepared_runtime_secret_uses(request, runtime_authority)
    if not uses and type(runtime_authority.authority) is not LocalDockerSocketAuthority:
        raise ValueError("prepared runtime target has no preparation")
    target = dict(domain="cpk.prepared-runtime-final-target.v1", kind="prepared-runtime-dispatch",
        request_fingerprint=runtime_effect_intent_fingerprint(intent), workspace_id=intent.source.workspace_id,
        runtime_id=runtime_id, runtime_kind=intent.runtime_kind.value,
        authority_ref=intent.authority_ref.reference_id, runtime_registration_id=runtime_authority.registration_id,
        required_uses=[list(_secret_use_key(use)) for use in uses])
    return PreparedRuntimeInvocationProfile(runtime_authority.registration_id, uses,
        hashlib.sha256(rfc8785.dumps(target)).hexdigest())


def prepared_runtime_reconciliation_target_fingerprint(*, original_invocation_id,
        original_target_fingerprint, original_request_fingerprint, runtime_registration_id):
    if (any(type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None
            for value in (original_invocation_id, original_target_fingerprint, original_request_fingerprint))
            or type(runtime_registration_id) is not str or not 1 <= len(runtime_registration_id) <= 512
            or any(ord(character) < 32 for character in runtime_registration_id)):
        raise ValueError("prepared reconciliation target is invalid")
    target = dict(domain="cpk.prepared-runtime-reconciliation-target.v1", kind="reconciliation-observation",
        original_invocation_id=original_invocation_id, original_target_fingerprint=original_target_fingerprint,
        original_request_fingerprint=original_request_fingerprint, runtime_registration_id=runtime_registration_id)
    return hashlib.sha256(rfc8785.dumps(target)).hexdigest()


def prepared_replacement_handoff_candidate(intent):
    """Only a replacement with a proven incumbent can transfer its planned dispatch."""
    from control_plane_kit_core.runtime_effects import ConfigurationPredecessor
    return (_workload_shape(intent) and type(intent.operation) is ReconcileNode
        and intent.configuration_instances is not None
        and (intent.retained_image_predecessor is not None or type(intent.configuration_predecessor) is ConfigurationPredecessor))


def require_handoff_version_pins(profile):
    from control_plane_kit_core.secret_selections import SecretVersionSelection
    if any(type(use) is not SecretVersionSelection for use in profile.required_uses):
        raise ValueError("successor material requires an exact selected version")


def handoff_dispatch_command_key(handoff_id):
    """One successor execution command per approved handoff, across client retries."""
    match = re.fullmatch(r"prepared-handoff:([0-9a-f]{64})", handoff_id)
    if match is None:
        raise ValueError("invalid replacement handoff identity")
    return "handoff-" + match.group(1)


def require_handoff_worker(link, *, handoff_id, marker, request_id, plan_id,
                           original_fence, next_fence, subject, command_key):
    """Join the authenticated successor to an immutable original invocation."""
    from .execution_invocations import HANDOFF_PROFILES
    if marker.kind not in HANDOFF_PROFILES:
        raise ValueError("unsupported handoff invocation")
    expected = dict(profile=HANDOFF_PROFILES[marker.kind], handoff_id=handoff_id, original_dispatch_id=marker.invocation_id,
        original_command_key_digest=hashlib.sha256(marker.command.idempotency_key.encode("utf-8")).hexdigest(),
        original_command_fingerprint=marker.command.intent_fingerprint, original_request_fingerprint=marker.request_fingerprint,
        target_fingerprint=marker.target_fingerprint, workspace_id=marker.workspace_id,
        request_id=request_id, plan_id=plan_id, run_id=marker.command.run_id, activity_id=marker.activity_id,
        attempt=marker.attempt, original_worker_id=original_fence.worker_id,
        original_generation=original_fence.generation, next_worker_id=next_fence.worker_id,
        next_generation=next_fence.generation, next_worker_identity=subject.descriptor())
    if (type(link) is not dict or any(link.get(key) != value for key, value in expected.items())
            or next_fence.generation != original_fence.generation + 1
            or handoff_id != "prepared-handoff:" + marker.invocation_id
            or next_fence.worker_id == original_fence.worker_id or subject.subject_id != next_fence.worker_id
            or subject.kind.value != "worker" or command_key != handoff_dispatch_command_key(handoff_id)
            or command_key == marker.command.idempotency_key):
        raise ValueError("successor does not own this approved handoff")
