"""Pure graph-pair management planning and pinned request resolution.

Requests describe required observations. They neither grant authority nor prove
readiness, successful transport, or freshness of an execution attempt.
"""
from dataclasses import dataclass, replace
from enum import Enum
import hashlib
import re

from control_plane_kit_core.capabilities import CapabilityName, capability_named
from control_plane_kit_core.configuration import ConfigurationMediaType, ConfigurationFileMode, single_file_content_edit
from control_plane_kit_core.environment import PublicStaticEnvironmentBinding
from control_plane_kit_core.http_verification_sample_installation import (
    HTTP_VERIFICATION_SAMPLES_CONFIGURATION_ENVIRONMENT,
    HttpVerificationSampleCheckBinding, HttpVerificationSampleReceiverConfigurationCodec,
)
from control_plane_kit_core.http_verification_samples import http_verification_check_digest
from control_plane_kit_core.lifecycle import OWNED_EPHEMERAL, ResourceOwnership, ResourcePersistence
from control_plane_kit_core.node_control import NodeHealthReadKind, WorkloadNodeControlSurfaceDescriptor
from control_plane_kit_core.planning.activity_plan import (
    ActivityDependency, ActivityId, ActivityPlan, AllocatePublicIngress,
    ChangeTarget, InvalidActivityPlan, PlannedActivity, ReconcileNode, RemoveNodeResource, ReviewChange,
    ReviewReason, RiskLevel, StartNode, StartRuntime, StopNode, WaitForHealthy,
)
from control_plane_kit_core.planning.codec import activity_operation_descriptor
from control_plane_kit_core.planning.compiler import compile_activity_plan
from control_plane_kit_core.planning.management_observations import (
    ManagementBootstrapStage, ManagementObservationError, ManagementObservationTarget,
    ObserveManagementBootstrap, ObserveNodeHealth, PlanGraphSide, _bounded_wire,
)
from control_plane_kit_core.public_ingress import NamedPublicIngress, PublicIngressLifecycle
from control_plane_kit_core.products import OciImageReference, ProductDescriptorDigest, ProductIdentity
from control_plane_kit_core.receiver_configuration import (
    _receiver_health_declaration_successor,
    ReceiverNodeControlConfigurationCodec, select_receiver_node_control_configuration_artifact,
)
from control_plane_kit_core.receiver_management_routes import ReceiverManagementRoutesCodec, ReceiverManagementRoutesError
from control_plane_kit_core.secret_selections import SecretVersionSelection, normalize_secret_selections, paired_access_input_rotation, single_access_file_rotation
from control_plane_kit_core.secrets import SecretFileDelivery, SecretUseIntent
from control_plane_kit_core.topology.changes import (
    AddedChange, FieldSubject, ModifiedChange, RemovedChange, StructuralField,
)
from control_plane_kit_core.topology.codec import _management_ingress
from control_plane_kit_core.topology.diff import diff_graphs
from control_plane_kit_core.topology.graph import DeploymentGraph, Node
from control_plane_kit_core.topology.validation import (
    GraphSubject, NodeSubject, RuntimeSubject, ValidatedGraph, management_ingress_for_health_read,
)
from control_plane_kit_core.wrapper_configuration import WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT
from control_plane_kit_core.types import Protocol, RuntimeKind
from control_plane_kit_core.verification import HttpCheck, PostgresQueryCheck, PostgresPasswordAuthentication, PostgresVerificationOperation


_GRAPH_DOMAIN = b"control-plane-kit.management-graph.v1\0"
_RELATION_DOMAIN = b"control-plane-kit.management-relation.v1\0"
_ACTIVITY_DOMAIN = b"control-plane-kit.management-activity.v1\0"
_REVIEW_DOMAIN = b"control-plane-kit.management-review.v1\0"


@dataclass(frozen=True)
class ResolvedManagementBootstrap:
    operation: ObserveManagementBootstrap
    selected_graph: ValidatedGraph
    gateway_node: Node
    connector_node: Node
    ingress: NamedPublicIngress
    gateway_readiness_socket: str


@dataclass(frozen=True)
class ResolvedNodeHealth:
    operation: ObserveNodeHealth
    selected_graph: ValidatedGraph
    gateway_node: Node
    connector_node: Node
    ingress: NamedPublicIngress
    workload_node: Node
    workload_surface: WorkloadNodeControlSurfaceDescriptor


@dataclass(frozen=True)
class _ManagedUpdateShape:
    mode: str
    runtime_id: str
    gateway_id: str
    connector_id: str
    retained_node_id: str
    changed_node_id: str


def _require_pair(current, desired):
    if (not isinstance(current, ValidatedGraph) or not isinstance(desired, ValidatedGraph)
            or not current.valid or not desired.valid):
        raise ManagementObservationError("management planning requires two valid graphs")


def _selected_surface(node, *, gateway=False):
    eligible = tuple(value for value in node.block_spec.control_surfaces
                     if (NodeHealthReadKind.READINESS in value.health_reads if gateway else bool(value.health_reads)))
    if len(eligible) != 1:
        return None, (ReviewReason.AMBIGUOUS_CHANGE if eligible else ReviewReason.UNSUPPORTED_CHANGE)
    return eligible[0], None


def _health_kind(surface):
    return NodeHealthReadKind.READINESS if NodeHealthReadKind.READINESS in surface.health_reads else NodeHealthReadKind.LIVENESS


def _graph_digest(snapshot):
    material = snapshot.codec.encode(snapshot.graph)
    return hashlib.sha256(_GRAPH_DOMAIN + _bounded_wire(material, 1_048_576)).hexdigest()


def _pin_path(snapshot, runtime_id, side):
    """Re-derive every target from the selected snapshot's own codec/material."""
    graph = snapshot.graph
    ingress = _management_ingress(graph, runtime_id)
    runtime = graph.runtimes[runtime_id]
    gateway = graph.nodes[runtime.management.gateway_node_id]
    connector = graph.nodes[ingress.connector_node_id]
    readiness, _ = _selected_surface(gateway, gateway=True)
    if readiness is None:
        raise ManagementObservationError("gateway local readiness selection is unavailable")
    socket = readiness.provider_socket_name.value
    relation = {"runtime_id": runtime_id, "management": runtime.management.descriptor(),
                "ingress": ingress.descriptor(), "gateway_transit": gateway.block_spec.gateway_transit.descriptor(),
                "gateway_readiness": {"provider_socket_name": socket, "health_kind": "readiness"}}
    target = ManagementObservationTarget(runtime_id, side, _graph_digest(snapshot),
        hashlib.sha256(_RELATION_DOMAIN + _bounded_wire(relation, 4096)).hexdigest())
    return target, gateway, connector, ingress, socket


def resolve_management_observation(candidate, current, desired, *, expected_operation):
    """Resolve semantics against an independently selected accepted plan operation.

The caller supplies expected_operation from its pinned plan, never from a result
or credential. Equality is not authorization or proof of execution freshness.
"""
    result = None
    try:
        _require_pair(current, desired)
        if (type(candidate) not in (ObserveManagementBootstrap, ObserveNodeHealth)
                or type(expected_operation) is not type(candidate)
                or candidate != expected_operation
                or not current.codec.supports_same_block_specs_as(desired.codec)):
            raise ManagementObservationError("management observation context does not match")
        candidate.__post_init__()
        snapshot = current if candidate.target.graph_side is PlanGraphSide.BASE_GRAPH else desired
        target, gateway, connector, ingress, socket = _pin_path(snapshot, candidate.target.runtime_id, candidate.target.graph_side)
        if target != candidate.target:
            raise ManagementObservationError("management observation pins do not match")
        if type(candidate) is ObserveManagementBootstrap:
            result = ResolvedManagementBootstrap(candidate, snapshot, gateway, connector, ingress, socket)
        else:
            workload = snapshot.graph.nodes[candidate.node_id]
            surface, _ = _selected_surface(workload)
            if (surface is None or workload.runtime_id != target.runtime_id
                    or surface.provider_socket_name.value != candidate.provider_socket_name
                    or _health_kind(surface) is not candidate.health_kind):
                raise ManagementObservationError("node health observation selection does not match")
            selected_ingress = management_ingress_for_health_read(snapshot, candidate.node_id,
                candidate.provider_socket_name, candidate.health_kind)
            if selected_ingress != ingress:
                raise ManagementObservationError("node health management relation does not match")
            result = ResolvedNodeHealth(candidate, snapshot, gateway, connector, ingress, workload, surface)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        pass
    if result is None:
        raise ManagementObservationError("management observation does not match pinned graph context")
    return result


def _observation_activity(operation, dependencies=()):
    identity = "observe:" + hashlib.sha256(_ACTIVITY_DOMAIN + _bounded_wire(operation.descriptor(), 1024)).hexdigest()
    return PlannedActivity(ActivityId(identity), operation,
                           tuple(ActivityDependency(value) for value in dependencies), risk=RiskLevel.MEDIUM)


def _review_activity(subject, reason):
    operation = ReviewChange(ChangeTarget(subject), reason)
    identity = "review-management:" + hashlib.sha256(
        _REVIEW_DOMAIN + _bounded_wire(activity_operation_descriptor(operation), 1024)).hexdigest()
    return PlannedActivity(ActivityId(identity), operation, risk=RiskLevel.HIGH)


def _independent_verification(node):
    return bool(node.block_spec.verification.checks) or node.block_spec.health_path is not None


def _managed_update_shape(current, desired, diff):
    """Recognize one generic retained-path workload add/remove graph relation."""
    added = [value.subject.node_id for value in diff.changes
             if isinstance(value, AddedChange) and isinstance(value.subject, NodeSubject)]
    removed = [value.subject.node_id for value in diff.changes
               if isinstance(value, RemovedChange) and isinstance(value.subject, NodeSubject)]
    configurations = [value.subject.owner.node_id for value in diff.changes
                      if isinstance(value, ModifiedChange)
                      and isinstance(value.subject, FieldSubject)
                      and value.subject.field is StructuralField.CONFIGURATION_ARTIFACTS
                      and isinstance(value.subject.owner, NodeSubject)]
    containments = [value.subject.owner.runtime_id for value in diff.changes
                    if isinstance(value, ModifiedChange)
                    and isinstance(value.subject, FieldSubject)
                    and value.subject.field is StructuralField.RUNTIME_CONTAINMENT
                    and isinstance(value.subject.owner, RuntimeSubject)]
    if (len(diff.changes) != 3 or len(configurations) != 1 or len(containments) != 1
            or (len(added), len(removed)) not in ((1, 0), (0, 1))):
        return None
    mode = "add" if added else "remove"
    changed_node_id = (added or removed)[0]
    runtime_id = containments[0]
    if (set(current.graph.runtimes) != set(desired.graph.runtimes)
            or runtime_id not in current.graph.runtimes):
        return None
    current_runtime = current.graph.runtimes[runtime_id]
    desired_runtime = desired.graph.runtimes[runtime_id]
    if (current_runtime.management is None
            or current_runtime.management != desired_runtime.management):
        return None
    gateway_id = current_runtime.management.gateway_node_id
    if configurations[0] != gateway_id:
        return None
    try:
        ingress = _management_ingress(desired.graph, runtime_id)
        connector_id = ingress.connector_node_id
        current_gateway = current.graph.nodes[gateway_id]
        desired_gateway = desired.graph.nodes[gateway_id]
        connector = desired.graph.nodes[connector_id]
        changed = (desired.graph if mode == "add" else current.graph).nodes[changed_node_id]
    except (KeyError, ValueError, AttributeError):
        return None
    if (changed.runtime_id != runtime_id or current_gateway.runtime_id != runtime_id
            or desired_gateway.runtime_id != runtime_id or connector.runtime_id != runtime_id
            or _independent_verification(changed) or _independent_verification(desired_gateway)):
        return None
    changed_surface, _ = _selected_surface(changed)
    gateway_surface, _ = _selected_surface(desired_gateway, gateway=True)
    if (changed_surface is None or gateway_surface is None
            or NodeHealthReadKind.READINESS not in changed_surface.health_reads
            or changed.lifecycle.ownership is not ResourceOwnership.OWNED
            or changed.lifecycle.compute is not ResourcePersistence.EPHEMERAL):
        return None
    current_nodes = {key for key, value in current.graph.nodes.items() if value.runtime_id == runtime_id}
    desired_nodes = {key for key, value in desired.graph.nodes.items() if value.runtime_id == runtime_id}
    retained = sorted((current_nodes & desired_nodes) - {gateway_id, connector_id})
    if len(retained) != 1:
        return None
    retained_id = retained[0]
    retained_node = desired.graph.nodes[retained_id]
    retained_surface, _ = _selected_surface(retained_node)
    if (_independent_verification(retained_node) or retained_surface is None
            or NodeHealthReadKind.READINESS not in retained_surface.health_reads
            or current.graph.nodes[retained_id] != retained_node):
        return None
    if mode == "add":
        if current_nodes != {gateway_id, connector_id, retained_id}:
            return None
        if desired_nodes != current_nodes | {changed_node_id}:
            return None
        if (changed_node_id in current_runtime.children
                or desired_runtime.children.count(changed_node_id) != 1
                or tuple(value for value in desired_runtime.children if value != changed_node_id)
                != current_runtime.children):
            return None
    else:
        if desired_nodes != {gateway_id, connector_id, retained_id}:
            return None
        if current_nodes != desired_nodes | {changed_node_id}:
            return None
        if (changed_node_id in desired_runtime.children
                or current_runtime.children.count(changed_node_id) != 1
                or tuple(value for value in current_runtime.children if value != changed_node_id)
                != desired_runtime.children):
            return None
    return _ManagedUpdateShape(
        mode, runtime_id, gateway_id, connector_id, retained_id, changed_node_id,
    )


def _retained_update_eligible(before, after, *, declared_checks=False, allow_retained_data=False):
    """Shared replacement posture; relation owners separately constrain changes."""
    # Compiled Node.secret_deliveries includes active socket-derived deliveries.
    if before.secret_deliveries != after.secret_deliveries:
        return False
    try:
        for node in (before, after):
            if ((not declared_checks and (_independent_verification(node) or node.runtime_authority_deliveries))
                    or node.lifecycle.ownership is not ResourceOwnership.OWNED
                    or node.lifecycle.compute is not ResourcePersistence.EPHEMERAL
                    or (node.lifecycle.data and not allow_retained_data)):
                return False
            selections = normalize_secret_selections(node.secret_deliveries, node.secret_selections)
            if any(type(value) is not SecretVersionSelection for value in selections):
                return False
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False
    return True


def _retained_update_wrapper(current, desired, node_id, *, declared_checks=False, allow_retained_data=False):
    """Select the exact receiver for an eligible retained workload update."""
    before, after = current.graph.nodes[node_id], desired.graph.nodes[node_id]
    runtime = desired.graph.runtimes[after.runtime_id]
    surface, _ = _selected_surface(after)
    if (runtime.management is None or surface is None
            or (not declared_checks and NodeHealthReadKind.READINESS not in surface.health_reads)
            or not _retained_update_eligible(before, after, declared_checks=declared_checks, allow_retained_data=allow_retained_data)):
        return None
    try:
        _, gateway, connector, _, _ = _pin_path(desired, after.runtime_id, PlanGraphSide.DESIRED_GRAPH)
        if node_id in (gateway.node_id, connector.node_id):
            return None
        wrapper = select_receiver_node_control_configuration_artifact(
            artifacts=before.configuration_artifacts,
            environment=before.public_environment + before.socket_environment,
            control_surfaces=before.block_spec.control_surfaces,
        )
        configuration = ReceiverNodeControlConfigurationCodec().decode_bytes(wrapper.content.encode("utf-8"))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return None
    if (configuration.target.node_id.value != node_id
            or configuration.target.runtime_id.value != after.runtime_id
            or configuration.target.provider_socket_name.value != surface.provider_socket_name.value):
        return None
    return wrapper


def _managed_configuration_update_shape(current, desired, diff):
    """Recognize one public app-file content change, preserving all other values."""
    if len(diff.changes) != 1:
        return False
    change = diff.changes[0]
    if (not isinstance(change, ModifiedChange)
            or not isinstance(change.subject, FieldSubject)
            or change.subject.field is not StructuralField.CONFIGURATION_ARTIFACTS
            or not isinstance(change.subject.owner, NodeSubject)):
        return False
    node_id = change.subject.owner.node_id
    before, after = current.graph.nodes[node_id], desired.graph.nodes[node_id]
    # Restore only the allowed field: every other graph value must still agree.
    restored = replace(after, configuration_artifacts=before.configuration_artifacts)
    if desired.graph.update_node(restored) != current.graph:
        return False
    wrapper = _retained_update_wrapper(current, desired, node_id)
    if wrapper is None:
        return False
    edit = single_file_content_edit(before.configuration_artifacts, after.configuration_artifacts)
    return edit is not None and edit.media_type is ConfigurationMediaType.JSON and edit.artifact_id != wrapper.artifact_id


def _managed_verifier_refresh_shape(current, desired, diff):
    """One exact receiver changes only its structurally valid public verifiers."""
    if len(diff.changes) != 1:
        return False
    change = diff.changes[0]
    if (not isinstance(change, ModifiedChange)
            or not isinstance(change.subject, FieldSubject)
            or change.subject.field is not StructuralField.CONFIGURATION_ARTIFACTS
            or not isinstance(change.subject.owner, NodeSubject)):
        return False
    node_id = change.subject.owner.node_id
    before, after = current.graph.nodes[node_id], desired.graph.nodes[node_id]
    if desired.graph.update_node(replace(after, configuration_artifacts=before.configuration_artifacts)) != current.graph:
        return False
    wrapper = _retained_update_wrapper(current, desired, node_id)
    if wrapper is None:
        return False
    old = {value.artifact_id: value for value in before.configuration_artifacts}
    new = {value.artifact_id: value for value in after.configuration_artifacts}
    if old.keys() != new.keys() or [key for key in old if old[key] != new[key]] != [wrapper.artifact_id]:
        return False
    successor = new[wrapper.artifact_id]
    if replace(successor, content=wrapper.content, source_digest=wrapper.source_digest) != wrapper:
        return False
    try:
        selected = select_receiver_node_control_configuration_artifact(
            artifacts=after.configuration_artifacts,
            environment=after.public_environment + after.socket_environment,
            control_surfaces=after.block_spec.control_surfaces,
        )
        codec = ReceiverNodeControlConfigurationCodec()
        original = codec.decode_bytes(wrapper.content.encode("utf-8"))
        refreshed = codec.decode_bytes(selected.content.encode("utf-8"))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False
    # Full target equality includes workspace and receiver identity, not only placement.
    # Current signer/issuer authority remains an Operations admission obligation.
    return (original.target == refreshed.target
            and original.declaration == refreshed.declaration
            and original.verifiers != refreshed.verifiers)


def _managed_image_update_shape(current, desired, diff, *, declared_checks=False):
    """Recognize a pinned image transition; registered contract truth is external."""
    if len(diff.changes) != 1:
        return False
    change = diff.changes[0]
    if (not isinstance(change, ModifiedChange)
            or not isinstance(change.subject, FieldSubject)
            or change.subject.field is not StructuralField.NODE_METADATA
            or not isinstance(change.subject.owner, NodeSubject)):
        return False
    node_id = change.subject.owner.node_id
    before, after = current.graph.nodes[node_id], desired.graph.nodes[node_id]
    keys = {"product_identity", "product_descriptor_digest", "oci_image"}
    if (before.metadata.keys() != after.metadata.keys()
            or not keys <= before.metadata.keys()
            or any(before.metadata[key] == after.metadata[key] for key in keys)):
        return False
    restored = replace(after, metadata={**after.metadata,
        **{key: before.metadata[key] for key in keys}})
    if desired.graph.update_node(restored) != current.graph:
        return False
    references = []
    try:
        for node in (before, after):
            namespace, name, revision = node.metadata["product_identity"].split("/")
            identity = ProductIdentity(namespace, name, int(revision))
            ProductDescriptorDigest(node.metadata["product_descriptor_digest"])
            registry, path = node.metadata["oci_image"].split("/", 1)
            repository, digest = path.split("@")
            image = OciImageReference(registry, repository, digest)
            if (identity.key != node.metadata["product_identity"]
                    or image.execution_reference != node.metadata["oci_image"]):
                return False
            references.append((identity, image))
    except (ValueError, TypeError, AttributeError, OverflowError):
        return False
    (old_identity, old_image), (new_identity, new_image) = references
    if ((old_identity.namespace, old_identity.name) != (new_identity.namespace, new_identity.name)
            or (old_image.registry, old_image.repository) != (new_image.registry, new_image.repository)
            or old_image.digest == new_image.digest):
        return False
    return _retained_update_wrapper(current, desired, node_id, declared_checks=declared_checks) is not None


def _managed_secret_selection_update_shape(current, desired, diff):
    """One existing selected use changes version; all other graph values agree."""
    if len(diff.changes) != 1:
        return False
    change = diff.changes[0]
    if (not isinstance(change, ModifiedChange)
            or not isinstance(change.subject, FieldSubject)
            or change.subject.field is not StructuralField.SECRET_SELECTIONS
            or not isinstance(change.subject.owner, NodeSubject)):
        return False
    node_id = change.subject.owner.node_id
    before, after = current.graph.nodes[node_id], desired.graph.nodes[node_id]
    if desired.graph.update_node(replace(after, secret_selections=before.secret_selections)) != current.graph:
        return False
    if _retained_update_wrapper(current, desired, node_id) is None:
        return False
    # Canonical total coverage and equal deliveries fix the use keys and order.
    return sum(left != right for left, right in zip(
        before.secret_selections, after.secret_selections, strict=True)) == 1


def _pinned_product_identity(node):
    namespace, name, revision = node.metadata["product_identity"].split("/")
    identity = ProductIdentity(namespace, name, int(revision))
    ProductDescriptorDigest(node.metadata["product_descriptor_digest"])
    registry, path = node.metadata["oci_image"].split("/", 1)
    repository, digest = path.split("@")
    image = OciImageReference(registry, repository, digest)
    if identity.key != node.metadata["product_identity"] or image.execution_reference != node.metadata["oci_image"]:
        raise ValueError("noncanonical product pin")
    return identity


def _same_image_product_successor(before, after, *, configuration_update=False):
    """Canonical references only; registered contract authority is external."""
    try:
        old, new = _pinned_product_identity(before), _pinned_product_identity(after)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return False
    if configuration_update and before.metadata == after.metadata:
        return True
    keys = ("product_identity", "product_descriptor_digest")
    return (all(before.metadata[key] != after.metadata[key] for key in keys)
        and {**after.metadata, **{key: before.metadata[key] for key in keys}} == before.metadata
        and (old.namespace, old.name) == (new.namespace, new.name)
        and (not configuration_update or new.contract_revision > old.contract_revision))


def _unique_receiver_routes(node):
    """Count every strict route candidate, including unchanged decoys."""
    candidates = []
    for artifact in node.configuration_artifacts:
        try:
            routes = ReceiverManagementRoutesCodec().decode_bytes(artifact.content.encode("utf-8"))
        except ReceiverManagementRoutesError:
            continue
        candidates.append((artifact, routes))
    if len(candidates) != 1 or candidates[0][0].media_type is not ConfigurationMediaType.JSON:
        return None
    return candidates[0]


def _retained_configuration_target(current, desired, diff):
    """Recognize a bounded file or protected-input update on one owned node."""
    changes = diff.changes
    if not changes or not all(isinstance(change, ModifiedChange)
            and isinstance(change.subject, FieldSubject)
            and isinstance(change.subject.owner, NodeSubject) for change in changes):
        return None
    targets = {change.subject.owner.node_id for change in changes}
    if len(targets) != 1:
        return None
    node_id, = targets
    before, after = current.graph.node(node_id), desired.graph.node(node_id)
    if before.lifecycle.data:
        if (len(changes) != 1 or changes[0].subject.field is not StructuralField.SECRET_SELECTIONS
                or any(data.persistence is not ResourcePersistence.RETAINED for data in before.lifecycle.data)
                or desired.graph.update_node(replace(after, secret_selections=before.secret_selections)) != current.graph
                or not _same_image_product_successor(before, after, configuration_update=True)
                or not single_access_file_rotation(before.secret_deliveries, before.secret_selections, after.secret_selections)):
            return None
        wrapper = _retained_update_wrapper(current, desired, node_id, declared_checks=True, allow_retained_data=True)
        return node_id if wrapper is not None else None
    if len(changes) == 1 and changes[0].subject.field is StructuralField.SECRET_SELECTIONS:
        if (replace(after, secret_selections=before.secret_selections) != before
                or not paired_access_input_rotation(before.secret_deliveries, before.secret_selections, after.secret_selections)
                or _retained_update_wrapper(current, desired, node_id, declared_checks=True) is None):
            return None
        return node_id
    restored = replace(after, public_environment=before.public_environment,
        configuration_artifacts=before.configuration_artifacts, secret_selections=before.secret_selections,
        metadata=before.metadata)
    if desired.graph.update_node(restored) != current.graph:
        return None
    if not _same_image_product_successor(before, after, configuration_update=True):
        return None
    if len(changes) == 1 and changes[0].subject.field is StructuralField.CONFIGURATION_ARTIFACTS:
        # Keep the original profile for graph pairs it can already realize.
        if before.block_spec.gateway_transit is not None or _managed_configuration_update_shape(current, desired, diff):
            return None
        wrapper = _retained_update_wrapper(current, desired, node_id, declared_checks=True)
        edit = single_file_content_edit(before.configuration_artifacts, after.configuration_artifacts)
        if wrapper is None or edit is None or edit.artifact_id == wrapper.artifact_id:
            return None
        if any(v.name == HTTP_VERIFICATION_SAMPLES_CONFIGURATION_ENVIRONMENT and v.value == edit.target_path
               for v in before.public_environment + before.socket_environment):
            return None
        return node_id
    if (not set(before.public_environment) < set(after.public_environment)
            or not set(before.configuration_artifacts) < set(after.configuration_artifacts)
            or len(after.configuration_artifacts) != len(before.configuration_artifacts) + 1):
        return None
    added_names = {v.name for v in after.public_environment} - {v.name for v in before.public_environment}
    if added_names & {HTTP_VERIFICATION_SAMPLES_CONFIGURATION_ENVIRONMENT, WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT}:
        return None
    if _retained_update_wrapper(current, desired, node_id, declared_checks=True) is None:
        return None
    # Both graphs have complete selected uses and the deliveries are identical.
    old_selections = {(v.reference, v.intent): v for v in before.secret_selections}
    changed = [v for v in after.secret_selections if old_selections.get((v.reference, v.intent)) != v]
    if changed:
        if len(changed) != 1:
            return None
        chosen, = changed
        uses = [delivery for delivery in after.secret_deliveries
            if (delivery.reference, getattr(delivery, "intent", None)) == (chosen.reference, chosen.intent)]
        if len(uses) != 1 or type(uses[0]) is not SecretFileDelivery:
            return None
    return node_id


def _first_receiver_shape(current, desired):
    """One new callable binding. Every other installed route must survive."""
    old, new = current.graph, desired.graph
    if not new.management_edges or not set(old.management_edges) < set(new.management_edges):
        return None
    added = [edge for edge in new.management_edges if edge not in old.management_edges]
    gateways = {edge.gateway for edge in added}
    if len(gateways) != 1 or any(edge.socket is None for edge in added):
        return None
    gateway_id, = gateways
    if any(edge.gateway == gateway_id for edge in old.management_edges) and len(added) != 1:
        return None
    if gateway_id not in old.nodes:
        return None
    left, right = old.nodes[gateway_id], new.nodes[gateway_id]
    prior, successor = _unique_receiver_routes(left), _unique_receiver_routes(right)
    if not prior or not successor or not _retained_update_eligible(left, right):
        return None
    original_file, original = prior
    changed_file, changed = successor
    # The graph codec has independently re-rendered the new routes from the
    # explicit edges. Only an exact old target can count as a legacy match.
    extra = [route for route in changed.targets if route not in original.targets]
    if (len(extra) != 1 or original.gateway_target != changed.gateway_target
            or tuple(route for route in changed.targets if route != extra[0]) != original.targets
            or replace(changed_file, content=original_file.content, source_digest=original_file.source_digest)
                != original_file):
        return None
    # A legacy route stores the complete surface, not the health kind that
    # planning selected. Preserve that choice when making the edge explicit.
    if not any(edge.gateway == gateway_id for edge in old.management_edges):
        selected = {item.edge_id: item.check for item in added}
        if any(selected.get(target.target_id) is not _health_kind(target.declaration.surface)
               for target in original.targets):
            return None
    route, = extra
    node_id = route.target.node_id.value
    edge = next((item for item in added if item.edge_id == route.target_id), None)
    if (not edge or edge.check is not NodeHealthReadKind.READINESS or node_id not in old.nodes
            or any(item.target.node_id.value == node_id for item in original.targets)):
        return None
    before, after = old.nodes[node_id], new.nodes[node_id]
    runtime_id = after.runtime_id
    if (node_id in (gateway_id, _management_ingress(new, runtime_id).connector_node_id)
            or new.runtimes[runtime_id].kind is not RuntimeKind.DOCKER
            or not _retained_update_eligible(before, after, declared_checks=True)
            or before.runtime_authority_deliveries or after.runtime_authority_deliveries
            or before.block_spec.control_surfaces or before.configuration_artifacts
            or before.block_spec.gateway_transit or after.block_spec.gateway_transit
            or before.block_spec.health_path or _independent_verification(after)
            or not _ordinary_health_pair(before, edge.socket)
            or route.declaration.surface.variables
            or set(route.declaration.surface.health_reads) != {NodeHealthReadKind.LIVENESS, NodeHealthReadKind.READINESS}
            or len(after.configuration_artifacts) != 1
            or after.block_spec.control_surfaces != (route.declaration.surface,)):
        return None
    try:
        previous, following = _pinned_product_identity(before), _pinned_product_identity(after)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None
    pins = ("product_identity", "product_descriptor_digest", "oci_image")
    if ((previous.namespace, previous.name) != (following.namespace, following.name)
            or following.contract_revision <= previous.contract_revision
            or any(before.metadata[k] == after.metadata[k] for k in pins)
            or before.metadata["oci_image"].partition("@")[0] != after.metadata["oci_image"].partition("@")[0]
            or not _matches_capability_metadata(before) or not _matches_capability_metadata(after)):
        return None
    derived = {*pins, "capabilities"}
    if ({k: v for k, v in before.metadata.items() if k not in derived}
            != {k: v for k, v in after.metadata.items() if k not in derived}):
        return None
    health = {CapabilityName.HEALTH_CHECKABLE, CapabilityName.NODE_CONTROLLABLE}
    if (set(after.block_spec.capabilities) != set(before.block_spec.capabilities) | health
            or replace(after.block_spec, control_surfaces=(), capabilities=before.block_spec.capabilities,
                       verification=before.block_spec.verification) != before.block_spec):
        return None
    env_key = WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT
    remaining = tuple(item for item in after.public_environment if item.name != env_key)
    if remaining != before.public_environment:
        return None
    restored_member = replace(after, block_spec=before.block_spec, metadata=before.metadata,
                              configuration_artifacts=(), public_environment=remaining)
    restored_gateway = replace(right, configuration_artifacts=tuple(
        original_file if item == changed_file else item for item in right.configuration_artifacts))
    restored = new.update_node(restored_gateway).update_node(restored_member)
    if replace(restored, management_edges=old.management_edges) != old:
        return None
    return node_id, gateway_id, runtime_id


def _ordinary_health_pair(node, socket):
    """Only the conventional status probes may transition to a signed receiver."""
    checks = node.block_spec.verification.checks
    return (len(checks) == 2 and all(
        type(item) is HttpCheck and item.provider_socket == socket
        and item.expected_statuses == (200,) and item.expected_body_sha256 is None
        for item in checks
    ) and {(item.check_id, item.path) for item in checks} == {
        ("live", "/health/live"), ("ready", "/health/ready")
    })


def _matches_capability_metadata(node):
    """The public capability list must agree with this revision's declaration."""
    if not node.block_spec.capabilities:
        return "capabilities" not in node.metadata
    return node.metadata.get("capabilities") == [
        capability_named(value).as_descriptor() for value in node.block_spec.capabilities
    ]


def _managed_declaration_update_shape(current, desired, diff):
    """One health-only workload successor and its exact retained gateway route."""
    if len(diff.changes) != 4 or any(not isinstance(change, ModifiedChange)
            or not isinstance(change.subject, FieldSubject)
            or not isinstance(change.subject.owner, NodeSubject) for change in diff.changes):
        return None
    declarations = [change.subject.owner.node_id for change in diff.changes
                    if change.subject.field is StructuralField.BLOCK_SPECIFICATION]
    if len(declarations) != 1:
        return None
    node_id = declarations[0]
    before, after = current.graph.nodes[node_id], desired.graph.nodes[node_id]
    wrapper = _retained_update_wrapper(current, desired, node_id)
    if wrapper is None or not _same_image_product_successor(before, after):
        return None
    gateway_id = desired.graph.runtimes[after.runtime_id].management.gateway_node_id
    if {(change.subject.owner.node_id, change.subject.field) for change in diff.changes} != {
            (node_id, StructuralField.BLOCK_SPECIFICATION), (node_id, StructuralField.NODE_METADATA),
            (node_id, StructuralField.CONFIGURATION_ARTIFACTS),
            (gateway_id, StructuralField.CONFIGURATION_ARTIFACTS)}:
        return None
    old_gateway, new_gateway = current.graph.nodes[gateway_id], desired.graph.nodes[gateway_id]
    if not _retained_update_eligible(old_gateway, new_gateway):
        return None
    codec = ReceiverNodeControlConfigurationCodec()
    try:
        successor = select_receiver_node_control_configuration_artifact(
            artifacts=after.configuration_artifacts,
            environment=after.public_environment + after.socket_environment,
            control_surfaces=after.block_spec.control_surfaces)
        original = codec.decode_bytes(wrapper.content.encode("utf-8"))
        updated = codec.decode_bytes(successor.content.encode("utf-8"))
        gateway_configurations = []
        for gateway in (old_gateway, new_gateway):
            own_wrapper = select_receiver_node_control_configuration_artifact(
                artifacts=gateway.configuration_artifacts,
                environment=gateway.public_environment + gateway.socket_environment,
                control_surfaces=gateway.block_spec.control_surfaces)
            configured = codec.decode_bytes(own_wrapper.content.encode("utf-8"))
            readiness, _ = _selected_surface(gateway, gateway=True)
            if (readiness is None or configured.target.node_id.value != gateway_id
                    or configured.target.runtime_id.value != gateway.runtime_id
                    or configured.target.provider_socket_name != readiness.provider_socket_name):
                return None
            gateway_configurations.append((own_wrapper, configured))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return None
    if (not _receiver_health_declaration_successor(original, updated)
            or replace(after.block_spec, control_surfaces=before.block_spec.control_surfaces) != before.block_spec
            or replace(successor, content=wrapper.content, source_digest=wrapper.source_digest) != wrapper
            or tuple(wrapper if item.artifact_id == successor.artifact_id else item
                for item in after.configuration_artifacts) != before.configuration_artifacts
            or gateway_configurations[0] != gateway_configurations[1]):
        return None
    old_routes, new_routes = _unique_receiver_routes(old_gateway), _unique_receiver_routes(new_gateway)
    if old_routes is None or new_routes is None:
        return None
    old_artifact, old_value = old_routes
    new_artifact, new_value = new_routes
    if (old_value.gateway_target != gateway_configurations[0][1].target
            or new_value.gateway_target != gateway_configurations[1][1].target
            or replace(new_artifact, content=old_artifact.content, source_digest=old_artifact.source_digest) != old_artifact):
        return None
    bindings = [value for value in old_value.targets if value.target == original.target]
    if len(bindings) != 1 or bindings[0].declaration != original.declaration:
        return None
    # Compare existing normalized bindings without constructing a hypothetical
    # aggregate that could exceed the route codec's independent byte bound.
    expected = tuple(replace(value, declaration=updated.declaration) if value == bindings[0] else value
        for value in old_value.targets)
    if new_value.targets != expected:
        return None
    restored_gateway = replace(new_gateway, configuration_artifacts=tuple(
        old_artifact if item.artifact_id == new_artifact.artifact_id else item
        for item in new_gateway.configuration_artifacts))
    restored_workload = replace(after, block_spec=before.block_spec, metadata=before.metadata,
        configuration_artifacts=before.configuration_artifacts)
    if desired.graph.update_node(restored_gateway).update_node(restored_workload) != current.graph:
        return None
    return node_id, gateway_id, after.runtime_id


def _declaration_update_plan(base, shape):
    """Add only workload-install -> gateway-install; preserve every base edge."""
    node_id, gateway_id, runtime_id = shape
    workload = _matching_activity(base, ReconcileNode, lambda value: value.target.node_id == node_id)
    gateway = _matching_activity(base, ReconcileNode, lambda value: value.target.node_id == gateway_id)
    stages = tuple(_matching_activity(base, ObserveManagementBootstrap,
        lambda value: value.target.runtime_id == runtime_id
        and value.target.graph_side is PlanGraphSide.DESIRED_GRAPH and value.stage is stage)
        for stage in (ManagementBootstrapStage.GATEWAY_LOCAL_READY,
            ManagementBootstrapStage.CONNECTOR_CONNECTED, ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH))
    health = _matching_activity(base, ObserveNodeHealth, lambda value: value.node_id == node_id
        and value.target.runtime_id == runtime_id and value.target.graph_side is PlanGraphSide.DESIRED_GRAPH)
    if workload is None or gateway is None or health is None or any(value is None for value in stages):
        return None
    try:
        parents = {value.predecessor for value in gateway.dependencies} | {workload.activity_id}
        ordered = ActivityPlan(tuple(replace(value, dependencies=tuple(ActivityDependency(parent)
            for parent in sorted(parents))) if value == gateway else value for value in base.activities))
    except InvalidActivityPlan:
        return None
    ancestors = {}
    for activity in ordered.activities:
        ancestors[activity.activity_id] = {item.predecessor for item in activity.dependencies}
        for item in activity.dependencies:
            ancestors[activity.activity_id].update(ancestors[item.predecessor])
    chain = (workload, gateway, *stages, health)
    if (health.activity_id in ancestors[gateway.activity_id]
            or any(left.activity_id not in ancestors[right.activity_id] for left, right in zip(chain, chain[1:]))):
        return None
    return ordered


def _review_blocked(plan, diff):
    if not diff.changes:
        return plan
    review = _review_activity(diff.changes[0].subject, ReviewReason.UNSUPPORTED_CHANGE)
    if any(value.activity_id == review.activity_id for value in plan.activities):
        return plan
    return ActivityPlan(plan.activities + (review,))


def _matching_activity(plan, operation_type, predicate):
    matches = [value for value in plan.activities
               if isinstance(value.operation, operation_type) and predicate(value.operation)]
    return matches[0] if len(matches) == 1 else None


def compile_retained_image_ingress_activity_plan(current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Plan an exact image replacement after observing its retained ingress."""
    return _compile_retained_image(current, desired, declared_checks=False)


def compile_retained_image_declared_checks_activity_plan(current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Keep the receiver's declared health observations and unchanged process access."""
    return _compile_retained_image(current, desired, declared_checks=True)


def _compile_retained_image(current, desired, *, declared_checks):
    _require_pair(current, desired)
    diff = diff_graphs(current, desired)
    if not _managed_image_update_shape(current, desired, diff, declared_checks=declared_checks):
        return _review_blocked(_compile_graph_activity_plan(current, desired, diff=diff), diff)

    node_id = diff.changes[0].subject.owner.node_id
    return _compile_retained_reconciliation(current, desired, diff, node_id, declared_checks=declared_checks)


def compile_retained_configuration_declared_checks_activity_plan(
        current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Replace one same-image instance using the approved configuration pair and its declared checks."""
    _require_pair(current, desired)
    diff = diff_graphs(current, desired)
    node_id = _retained_configuration_target(current, desired, diff)
    if node_id is None:
        return _review_blocked(_compile_graph_activity_plan(current, desired, diff=diff), diff)
    return _compile_retained_reconciliation(current, desired, diff, node_id, declared_checks=True)


class RetainedReplacementKind(str, Enum):
    IMAGE = "image"
    CONFIGURATION = "configuration"


@dataclass(frozen=True)
class RetainedReplacementChecks:
    kind: RetainedReplacementKind
    node_id: str
    check_ids: tuple[str, ...]


def match_retained_replacement_checks(
        plan: ActivityPlan, current: ValidatedGraph, desired: ValidatedGraph,
) -> RetainedReplacementChecks | None:
    """Recognize the exact declared-check plan. Recognition grants no dispatch authority."""
    _require_pair(current, desired)
    if not plan.ready_for_execution or not plan.activities:
        return None
    diff = diff_graphs(current, desired)
    if _managed_image_update_shape(current, desired, diff, declared_checks=True):
        kind = RetainedReplacementKind.IMAGE
        node_id = diff.changes[0].subject.owner.node_id
    else:
        node_id = _retained_configuration_target(current, desired, diff)
        if node_id is None:
            return None
        kind = RetainedReplacementKind.CONFIGURATION
    canonical = _compile_retained_reconciliation(current, desired, diff, node_id, declared_checks=True)
    if plan != canonical:
        return None
    checks = desired.graph.node(node_id).block_spec.verification.checks
    return RetainedReplacementChecks(kind, node_id, tuple(check.check_id for check in checks))


def _compile_retained_reconciliation(current, desired, diff, node_id, *, declared_checks):
    base = _compile_graph_activity_plan(current, desired, diff=diff,
        retained_http_sample_node=node_id if declared_checks else None)
    if not base.ready_for_execution:
        return base

    runtime_id = desired.graph.nodes[node_id].runtime_id
    stages = tuple(_matching_activity(base, ObserveManagementBootstrap,
        lambda value, stage=stage: value.target.runtime_id == runtime_id and value.stage is stage)
        for stage in (ManagementBootstrapStage.GATEWAY_LOCAL_READY,
            ManagementBootstrapStage.CONNECTOR_CONNECTED,
            ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH))
    reconcile = _matching_activity(base, ReconcileNode, lambda value: value.target.node_id == node_id)
    health = _matching_activity(base, ObserveNodeHealth, lambda value: value.node_id == node_id)
    if any(value is None for value in (*stages, reconcile, health)):
        return _review_blocked(base, diff)
    local, connected, path = stages
    if (local.operation.target.graph_side is not PlanGraphSide.DESIRED_GRAPH
            or any(value.operation.target != local.operation.target for value in (connected, path, health))
            or local.activity_id not in {value.predecessor for value in connected.dependencies}
            or connected.activity_id not in {value.predecessor for value in path.dependencies}):
        return _review_blocked(base, diff)

    return _through_management_ingress(base, local, connected, path, before=reconcile.activity_id)


def _through_management_ingress(base, local, connected, path, *, before=None):
    """Move the local check's prerequisites to connectivity, then prove the new route.

    An unchanged gateway can be checked before replacing a member. A changed
    gateway must already be installed, so its consumers wait for that proof.
    """
    local_parents = {value.predecessor for value in local.dependencies}
    ingress = _observation_activity(
        ObserveManagementBootstrap(local.operation.target, ManagementBootstrapStage.GATEWAY_INGRESS_READY),
        tuple(sorted(local_parents | {path.activity_id})),
    )
    finished = []
    for activity in base.activities:
        if activity.activity_id == local.activity_id:
            finished.append(ingress)
            continue
        parents = {value.predecessor for value in activity.dependencies}
        if activity.activity_id == connected.activity_id:
            # Retain any prerequisites of the replaced local stage before the
            # new native preflight; never erase independent structural work.
            parents.remove(local.activity_id)
            parents.update(local_parents)
        else:
            parents = {ingress.activity_id if value == local.activity_id else value for value in parents}
        if activity.activity_id == before or (
                before is None and isinstance(activity.operation, ObserveNodeHealth)
                and activity.operation.target == local.operation.target):
            parents.add(ingress.activity_id)
        finished.append(replace(activity, dependencies=tuple(ActivityDependency(value) for value in sorted(parents))))
    # Existing DAG validation refuses cycles; this interpretation never repairs one.
    return ActivityPlan(tuple(finished))


def compile_retained_management_ingress_activity_plan(
    current: ValidatedGraph, desired: ValidatedGraph,
) -> ActivityPlan:
    """Qualify a gateway route update over its retained named management path.

    Start with the closed update algebra. A change of transport cannot make
    an unrecognized diff executable or reinterpret a saved local plan.
    """
    base = compile_managed_update_activity_plan(current, desired)
    if not base.ready_for_execution or not base.activities:
        return base
    diff = diff_graphs(current, desired)
    local_checks = tuple(
        item for item in base.activities
        if isinstance(item.operation, ObserveManagementBootstrap)
        and item.operation.stage is ManagementBootstrapStage.GATEWAY_LOCAL_READY
    )
    if not local_checks:
        return _review_blocked(base, diff)
    result = base
    for local in local_checks:
        target = local.operation.target
        runtime_id = target.runtime_id
        try:
            previous, old_gateway, old_connector, old_ingress, old_socket = _pin_path(
                current, runtime_id, PlanGraphSide.BASE_GRAPH)
            selected, gateway, connector, ingress, socket = _pin_path(
                desired, runtime_id, PlanGraphSide.DESIRED_GRAPH)
            # An advertised readiness socket alone does not grant a callable
            # self-route when the graph explicitly selects management edges.
            for graph, node, endpoint, route in (
                (current, old_gateway, old_socket, old_ingress),
                (desired, gateway, socket, ingress),
            ):
                if management_ingress_for_health_read(
                    graph, node.node_id, endpoint, NodeHealthReadKind.READINESS,
                ) != route:
                    return _review_blocked(base, diff)
            runtime = desired.graph.runtimes[runtime_id]
            original = current.graph.runtimes[runtime_id]
        except (KeyError, ValueError, AttributeError, TypeError):
            return _review_blocked(base, diff)
        if (target != selected or previous.relation_digest != selected.relation_digest
                or replace(original, children=runtime.children) != runtime
                or old_connector != connector or old_ingress != ingress
                or replace(old_gateway, configuration_artifacts=gateway.configuration_artifacts) != gateway):
            return _review_blocked(base, diff)
        install = _matching_activity(result, ReconcileNode,
            lambda op: op.target.node_id == gateway.node_id)
        connected, path = (_matching_activity(result, ObserveManagementBootstrap,
            lambda op, stage=stage: op.target == target and op.stage is stage)
            for stage in (ManagementBootstrapStage.CONNECTOR_CONNECTED,
                          ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH))
        if (install is None or connected is None or path is None
                or install.activity_id not in {edge.predecessor for edge in local.dependencies}
                or local.activity_id not in {edge.predecessor for edge in connected.dependencies}
                or connected.activity_id not in {edge.predecessor for edge in path.dependencies}):
            return _review_blocked(base, diff)
        try:
            result = _through_management_ingress(result, local, connected, path)
        except InvalidActivityPlan:
            return _review_blocked(base, diff)
    return result


def compile_managed_update_activity_plan(current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Derive closed managed updates, including coupled declaration/route changes."""
    _require_pair(current, desired)
    diff = diff_graphs(current, desired)
    if any(isinstance(change.subject, FieldSubject) and change.subject.field is StructuralField.MANAGEMENT_EDGE
           for change in diff.changes):
        shape = _first_receiver_shape(current, desired)
        if shape is None:
            return _review_blocked(compile_graph_activity_plan(current, desired), diff)
        # Management relations constrain the affected operations. They do not
        # introduce ordinary connect/start activities or change snapshot pins.
        effective = replace(diff, changes=tuple(change for change in diff.changes
            if not (isinstance(change.subject, FieldSubject)
                    and change.subject.field is StructuralField.MANAGEMENT_EDGE)))
        base = _compile_graph_activity_plan(current, desired, diff=effective)
        if not base.ready_for_execution:
            return base
        return _declaration_update_plan(base, shape) or _review_blocked(base, diff)
    base = compile_graph_activity_plan(current, desired)
    if (not diff.changes or _managed_configuration_update_shape(current, desired, diff)
            or _managed_image_update_shape(current, desired, diff)
            or _managed_secret_selection_update_shape(current, desired, diff)
            or _managed_verifier_refresh_shape(current, desired, diff)):
        return base
    declaration_shape = _managed_declaration_update_shape(current, desired, diff)
    if declaration_shape is not None:
        if not base.ready_for_execution:
            return base
        return _declaration_update_plan(base, declaration_shape) or _review_blocked(base, diff)
    shape = _managed_update_shape(current, desired, diff)
    if shape is None or not base.ready_for_execution:
        return _review_blocked(base, diff) if shape is None else base

    activities = {value.activity_id: value for value in base.activities}
    dependencies = {
        value.activity_id: {item.predecessor for item in value.dependencies}
        for value in base.activities
    }
    reconcile = _matching_activity(
        base, ReconcileNode, lambda value: value.target.node_id == shape.gateway_id,
    )
    local = _matching_activity(
        base, ObserveManagementBootstrap,
        lambda value: value.target.runtime_id == shape.runtime_id
        and value.stage is ManagementBootstrapStage.GATEWAY_LOCAL_READY,
    )
    if reconcile is None or local is None:
        return _review_blocked(base, diff)

    try:
        target = _pin_path(desired, shape.runtime_id, PlanGraphSide.DESIRED_GRAPH)[0]
        retained = desired.graph.nodes[shape.retained_node_id]
        retained_surface, _ = _selected_surface(retained)
        if retained_surface is None:
            return _review_blocked(base, diff)

        if shape.mode == "add":
            start = _matching_activity(
                base, StartNode,
                lambda value: value.target.node_id == shape.changed_node_id,
            )
            connected = _matching_activity(
                base, ObserveManagementBootstrap,
                lambda value: value.target.runtime_id == shape.runtime_id
                and value.stage is ManagementBootstrapStage.CONNECTOR_CONNECTED,
            )
            path = _matching_activity(
                base, ObserveManagementBootstrap,
                lambda value: value.target.runtime_id == shape.runtime_id
                and value.stage is ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH,
            )
            if start is None or connected is None or path is None:
                return _review_blocked(base, diff)
            dependencies[reconcile.activity_id].add(start.activity_id)
        else:
            stop = _matching_activity(
                base, StopNode,
                lambda value: value.target.node_id == shape.changed_node_id,
            )
            remove = _matching_activity(
                base, RemoveNodeResource,
                lambda value: value.target.node_id == shape.changed_node_id,
            )
            if stop is None or remove is None:
                return _review_blocked(base, diff)
            connected = _observation_activity(
                ObserveManagementBootstrap(target, ManagementBootstrapStage.CONNECTOR_CONNECTED),
                (local.activity_id,),
            )
            path = _observation_activity(
                ObserveManagementBootstrap(target, ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH),
                (connected.activity_id,),
            )
            for activity in (connected, path):
                activities[activity.activity_id] = activity
                dependencies[activity.activity_id] = {
                    item.predecessor for item in activity.dependencies
                }

        retained_health = _observation_activity(
            ObserveNodeHealth(
                target, shape.retained_node_id,
                retained_surface.provider_socket_name.value,
                _health_kind(retained_surface),
            ),
            (path.activity_id,),
        )
        activities[retained_health.activity_id] = retained_health
        dependencies[retained_health.activity_id] = {path.activity_id}
        if shape.mode == "remove":
            dependencies[stop.activity_id].add(retained_health.activity_id)
    except (KeyError, ValueError, TypeError, AttributeError):
        return _review_blocked(base, diff)

    return ActivityPlan(tuple(
        replace(activity, dependencies=tuple(
            ActivityDependency(value) for value in sorted(dependencies[identity])
        ))
        for identity, activity in activities.items()
    ))


def _bootstrap_bindings_match(graph, members):
    """Only the declared receiver checks installed with this infrastructure."""
    gateways = {edge.gateway for edge in graph.management_edges}
    self_ready = set()
    for edge in graph.management_edges:
        if edge.gateway not in members or edge.member not in members:
            return False
        if edge.socket is None:
            continue
        surface, _ = _selected_surface(graph.node(edge.member), gateway=edge.gateway == edge.member)
        if (surface is None or edge.socket != surface.provider_socket_name.value
                or edge.check is not _health_kind(surface)):
            return False
        if edge.gateway == edge.member and edge.check is NodeHealthReadKind.READINESS:
            self_ready.add(edge.gateway)
    # Ingress readiness calls the gateway through its relay. A membership
    # alone cannot carry this request. Legacy gateways have no authored edges.
    return gateways == self_ready


def _without_installed_bindings(diff):
    # Only after the complete graph pair proves the gateway is being created.
    # Its configuration already contains the validated, graph-rendered routes.
    return replace(diff, changes=tuple(change for change in diff.changes
        if not (isinstance(change, AddedChange) and isinstance(change.subject, FieldSubject)
                and change.subject.field is StructuralField.MANAGEMENT_EDGE)))


def _existing_runtime_application_ingress(current, desired):
    """Prove that removing precisely the three new children restores the original graph."""
    if (len(current.runtimes) != 1 or desired.runtimes.keys() != current.runtimes.keys()
            or not current.nodes or current.public_ingresses or len(desired.public_ingresses) != 2):
        return None
    runtime_id, = current.runtimes
    before, after = current.runtimes[runtime_id], desired.runtimes[runtime_id]
    if (before.kind is not RuntimeKind.DOCKER or before.authority_ref is None
            or before.lifecycle != OWNED_EPHEMERAL or before.management is not None or after.management is None):
        return None
    if any(ingress.lifecycle is not PublicIngressLifecycle.EPHEMERAL for ingress in desired.public_ingresses):
        return None
    management = _management_ingress(desired, runtime_id)
    application, = (item for item in desired.public_ingresses if item != management)
    added = {after.management.gateway_node_id, management.connector_node_id, application.connector_node_id}
    if (len(added) != 3 or added & current.nodes.keys() or application.target.node_id not in current.nodes
            or management.hostname == application.hostname or management.authority_ref == application.authority_ref
            or set(after.children) != set(before.children) | added):
        return None
    retained = {key: node for key, node in desired.nodes.items() if key not in added}
    restored = replace(after, children=tuple(key for key in after.children if key not in added), management=None)
    if not _bootstrap_bindings_match(desired, added):
        return None
    if replace(desired, nodes=retained, runtimes={runtime_id: restored},
               public_ingresses=(), management_edges=()) != current:
        return None
    for key in added:
        node = desired.nodes[key]
        surface, _ = _selected_surface(node)
        if (node.runtime_id != runtime_id or node.lifecycle != OWNED_EPHEMERAL or node.runtime_authority_deliveries
                or node.secret_deliveries or node.secret_selections or node.socket_environment
                or _independent_verification(node) or surface is None or NodeHealthReadKind.READINESS not in surface.health_reads):
            return None
    return application


def compile_existing_runtime_bootstrap_activity_plan(current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Install a new management path and application ingress on one retained Docker runtime."""
    _require_pair(current, desired)
    diff = diff_graphs(current, desired)
    application = _existing_runtime_application_ingress(current.graph, desired.graph)
    if application is None:
        return _review_blocked(compile_activity_plan(diff), diff)
    # The equality proof above owns precisely these two logical runtime fields.
    # Neither changes the Docker network. Compile all remaining changes normally.
    additions = replace(diff, changes=tuple(change for change in diff.changes
        if not (isinstance(change.subject, FieldSubject) and isinstance(change.subject.owner, RuntimeSubject)
                and change.subject.field in (StructuralField.RUNTIME_CONTAINMENT, StructuralField.RUNTIME_MANAGEMENT))))
    return _compile_graph_activity_plan(current, desired, bootstrap_application=application,
                                        diff=_without_installed_bindings(additions))


def compile_graph_activity_plan(current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Derive management observation obligations from two complete graph values."""
    _require_pair(current, desired)
    diff = diff_graphs(current, desired)
    before, after = current.graph, desired.graph
    if (before.management_edges and after == DeploymentGraph(after.name)
            and all(runtime.lifecycle == OWNED_EPHEMERAL for runtime in before.runtimes.values())
            and all(node.lifecycle.ownership is ResourceOwnership.OWNED
                    and node.lifecycle.compute is ResourcePersistence.EPHEMERAL
                    and all(data.persistence is ResourcePersistence.RETAINED for data in node.lifecycle.data)
                    for node in before.nodes.values())
            and all(ingress.lifecycle is PublicIngressLifecycle.EPHEMERAL for ingress in before.public_ingresses)):
        # Both endpoints and their routes retire with the owned runtime.
        # Node data outlives the compute. No data removal is implied by an edge.
        # Only the structural compiler input changes. Keep the full graph pair
        # for identity, observation and replay, and all resource dependencies.
        diff = replace(diff, changes=tuple(change for change in diff.changes
            if not (isinstance(change, RemovedChange) and isinstance(change.subject, FieldSubject)
                    and change.subject.field is StructuralField.MANAGEMENT_EDGE)))
    return _compile_graph_activity_plan(current, desired, diff=diff)


def compile_http_sample_bootstrap_activity_plan(current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Explicit fresh interpretation; graph coverage is not execution admission."""
    _require_pair(current, desired)
    # An explicit unsupported selection cannot become a structural/no-op success.
    fresh_owned = (not current.graph.nodes and not current.graph.runtimes and not current.graph.public_ingresses
        and bool(desired.graph.runtimes)
        and all(runtime.management is not None and runtime.lifecycle.ownership is ResourceOwnership.OWNED
            for runtime in desired.graph.runtimes.values())
        and all(node.lifecycle.ownership is ResourceOwnership.OWNED for node in desired.graph.nodes.values()))
    plan = _compile_graph_activity_plan(current, desired, http_samples=fresh_owned)
    covered = fresh_owned and any(_full_http_sample_coverage(node)
        for node in desired.graph.nodes.values()
        if node.node_id not in (
            desired.graph.runtimes[node.runtime_id].management.gateway_node_id,
            next(ingress.connector_node_id for ingress in desired.graph.public_ingresses
                if ingress.ingress_id == desired.graph.runtimes[node.runtime_id].management.management_ingress_id)))
    if not covered:
        review = _review_activity(GraphSubject(), ReviewReason.UNSUPPORTED_CHANGE)
        return ActivityPlan((*plan.activities, review))
    return plan


_HTTP_SAMPLE_PATH = re.compile(r"/(?:[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[0-9A-Fa-f]{2})*")


def compile_managed_verification_bootstrap_activity_plan(current: ValidatedGraph, desired: ValidatedGraph) -> ActivityPlan:
    """Fresh graph coverage; actual product/native/authority coverage is admission."""
    _require_pair(current, desired)
    fresh_owned = (not current.graph.nodes and not current.graph.runtimes and not current.graph.public_ingresses
        and bool(desired.graph.runtimes)
        and all(runtime.management is not None and runtime.lifecycle.ownership is ResourceOwnership.OWNED
            for runtime in desired.graph.runtimes.values())
        and all(node.lifecycle.ownership is ResourceOwnership.OWNED for node in desired.graph.nodes.values()))
    plan = _compile_graph_activity_plan(current, desired, http_samples=fresh_owned, postgres_readiness=fresh_owned)
    if not (fresh_owned and any(desired.graph.runtimes[node.runtime_id].kind is RuntimeKind.DOCKER
            and _full_postgres_readiness_coverage(node) for node in desired.graph.nodes.values())):
        review = _review_activity(GraphSubject(), ReviewReason.UNSUPPORTED_CHANGE)
        if all(activity.activity_id != review.activity_id for activity in plan.activities):
            return ActivityPlan((*plan.activities, review))
    return plan


def _full_postgres_readiness_coverage(node):
    """Authored SQL, selected delivery and V2 readiness facts; no future receipt."""
    checks = node.block_spec.verification.checks
    if (node.lifecycle.ownership is not ResourceOwnership.OWNED or node.block_spec.health_path is not None
            or len(checks) != 1 or type(checks[0]) is not PostgresQueryCheck):
        return False
    check, = checks
    if (type(check.authentication) is not PostgresPasswordAuthentication
            or check.operation is not PostgresVerificationOperation.SELECT_ONE
            or not 0 < check.policy.timeout_seconds <= 5 or check.policy.maximum_attempts != 1):
        return False
    try:
        namespace, name, revision = node.metadata["product_identity"].split("/")
        identity = ProductIdentity(namespace, name, int(revision))
        if identity.key != node.metadata["product_identity"]:
            return False
        ProductDescriptorDigest(node.metadata["product_descriptor_digest"])
        surface, _ = _selected_surface(node)
        if surface is None or NodeHealthReadKind.READINESS not in surface.health_reads:
            return False
        wrapper = select_receiver_node_control_configuration_artifact(artifacts=node.configuration_artifacts,
            environment=node.public_environment + node.socket_environment, control_surfaces=node.block_spec.control_surfaces)
        receiver = ReceiverNodeControlConfigurationCodec().decode_bytes(wrapper.content.encode("utf-8"))
        deliveries = tuple(value for value in node.secret_deliveries if type(value) is SecretFileDelivery
            and value.reference == check.authentication.password_reference and value.intent is SecretUseIntent.POSTGRES_PASSWORD)
        selections = tuple(value for value in node.secret_selections if type(value) is SecretVersionSelection
            and value.reference == check.authentication.password_reference and value.intent is SecretUseIntent.POSTGRES_PASSWORD)
        return (len(deliveries) == len(selections) == 1 and deliveries[0].path_binding is not None
            and not any(value.name == deliveries[0].path_binding.environment_name
                for value in node.public_environment + node.socket_environment)
            and receiver.target.node_id.value == node.node_id and receiver.target.runtime_id.value == node.runtime_id
            and receiver.target.provider_socket_name == surface.provider_socket_name
            and receiver.declaration.surface == surface
            and node.sockets.provider(surface.provider_socket_name.value).protocol == Protocol.HTTP
            and node.sockets.provider(check.provider_socket).protocol == Protocol.POSTGRES
            and node.endpoint(check.provider_socket).protocol == Protocol.POSTGRES)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def _full_http_sample_coverage(node):
    """Graph-declared compatibility only; independent registered slots/ports remain admission facts."""
    checks = node.block_spec.verification.checks
    if (node.lifecycle.ownership is not ResourceOwnership.OWNED or node.block_spec.health_path is not None
            or not checks or any(type(check) is not HttpCheck or check.expected_statuses != (200,)
                or check.expected_body_sha256 is not None or not 0 < check.policy.timeout_seconds <= 5
                or _HTTP_SAMPLE_PATH.fullmatch(check.path) is None or check.path.startswith("//") for check in checks)):
        return False
    try:
        # A pinned descriptor reference is a graph fact, never registry provenance.
        namespace, name, revision = node.metadata["product_identity"].split("/")
        identity = ProductIdentity(namespace, name, int(revision))
        if identity.key != node.metadata["product_identity"]:
            return False
        ProductDescriptorDigest(node.metadata["product_descriptor_digest"])
        surface, _ = _selected_surface(node)
        if surface is None:
            return False
        wrapper = select_receiver_node_control_configuration_artifact(
            artifacts=node.configuration_artifacts, environment=node.public_environment + node.socket_environment,
            control_surfaces=node.block_spec.control_surfaces)
        receiver = ReceiverNodeControlConfigurationCodec().decode_bytes(wrapper.content.encode("utf-8"))
        if (receiver.target.node_id.value != node.node_id or receiver.target.runtime_id.value != node.runtime_id
                or receiver.target.provider_socket_name.value != surface.provider_socket_name.value
                or node.sockets.provider(surface.provider_socket_name.value).protocol is not Protocol.HTTP):
            return False
        environment = tuple(value for value in node.public_environment + node.socket_environment
            if value.name == HTTP_VERIFICATION_SAMPLES_CONFIGURATION_ENVIRONMENT)
        if len(environment) != 1 or type(environment[0]) is not PublicStaticEnvironmentBinding:
            return False
        artifacts = tuple(value for value in node.configuration_artifacts if value.target_path == environment[0].value)
        if len(artifacts) != 1:
            return False
        artifact, = artifacts
        if (artifact == wrapper or artifact.media_type is not ConfigurationMediaType.JSON
                or artifact.file_mode is not ConfigurationFileMode.READ_ONLY):
            return False
        configured = HttpVerificationSampleReceiverConfigurationCodec().decode_canonical_bytes(artifact.content.encode("utf-8"))
        expected = tuple(sorted(HttpVerificationSampleCheckBinding(check.check_id,
            http_verification_check_digest(check)) for check in checks))
        return (configured.target == receiver.target
            and configured.declaration_identity == receiver.declaration.identity().value
            and configured.checks == expected
            and all(node.sockets.provider(check.provider_socket).protocol is Protocol.HTTP
                and node.endpoint(check.provider_socket).protocol is Protocol.HTTP for check in checks))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def _compile_graph_activity_plan(current, desired, *, http_samples=False, postgres_readiness=False,
                                 bootstrap_application=None, retained_http_sample_node=None, diff=None):
    _require_pair(current, desired)
    if diff is None:
        diff = diff_graphs(current, desired)
    graph = desired.graph
    if (graph.management_edges and current.graph == DeploymentGraph(current.graph.name)
            and all(resource.lifecycle.ownership is ResourceOwnership.OWNED
                    for resource in (*graph.runtimes.values(), *graph.nodes.values()))
            and all(ingress.lifecycle is PublicIngressLifecycle.EPHEMERAL for ingress in graph.public_ingresses)
            and _bootstrap_bindings_match(graph, graph.nodes)):
        diff = _without_installed_bindings(diff)
    structural = compile_activity_plan(diff)
    if not structural.activities or all(isinstance(value.operation, ReviewChange) for value in structural.activities):
        return structural
    # A retained-runtime cutover needs its own accepted policy; do not invent one.
    if any(isinstance(value.subject, FieldSubject) and value.subject.field is StructuralField.RUNTIME_MANAGEMENT
           for value in diff.changes):
        return structural
    activities = {value.activity_id: value for value in structural.activities}
    dependencies = {value.activity_id: {item.predecessor for item in value.dependencies} for value in structural.activities}
    replacements = {}
    waits = {value.operation.target.node_id: value for value in structural.activities if isinstance(value.operation, WaitForHealthy)}
    starts = {value.operation.target.node_id: value for value in structural.activities if isinstance(value.operation, (StartNode, ReconcileNode))}
    allocations = {value.operation.target.ingress_id: value for value in structural.activities if isinstance(value.operation, AllocatePublicIngress)}
    runtime_starts = {value.operation.target.runtime_id for value in structural.activities if type(value.operation) is StartRuntime}
    node_starts = {value.operation.target.node_id for value in structural.activities if type(value.operation) is StartNode}
    current_ingresses = {value.ingress_id for value in current.graph.public_ingresses}

    def add(activity):
        activities[activity.activity_id] = activity
        dependencies.setdefault(activity.activity_id, set()).update(value.predecessor for value in activity.dependencies)
        return activity

    def refuse(subject, reason=ReviewReason.UNSUPPORTED_CHANGE):
        return add(_review_activity(subject, reason))

    for runtime_id, runtime in sorted(graph.runtimes.items()):
        if runtime.management is None:
            continue
        gateway_id = runtime.management.gateway_node_id
        ingress = next(value for value in graph.public_ingresses if value.ingress_id == runtime.management.management_ingress_id)
        connector_id = ingress.connector_node_id
        # Freshness is a graph-pair/structural-plan property, never a caller mode
        # or inferred execution result. Reconcile cannot substitute for creation.
        fresh = (runtime_id not in current.graph.runtimes
                 and gateway_id not in current.graph.nodes and connector_id not in current.graph.nodes
                 and ingress.ingress_id not in current_ingresses
                 and runtime_id in runtime_starts and gateway_id in node_starts and connector_id in node_starts
                 and ingress.ingress_id in allocations)
        owned_waits = {key: value for key, value in waits.items() if key in graph.nodes and graph.nodes[key].runtime_id == runtime_id}
        sdk = {}
        for node_id, wait in owned_waits.items():
            node = graph.nodes[node_id]
            sample_requested = (http_samples and fresh and node_id in node_starts) or node_id == retained_http_sample_node
            sample_covered = (sample_requested and node_id not in (gateway_id, connector_id)
                and _full_http_sample_coverage(node))
            sql_covered = (postgres_readiness and fresh and runtime.kind is RuntimeKind.DOCKER and node_id not in (gateway_id, connector_id)
                and node_id in node_starts and _full_postgres_readiness_coverage(node))
            if _independent_verification(node) and not (sample_covered or sql_covered):
                refuse(NodeSubject(node_id))
            if node_id == gateway_id:
                continue
            eligible = any(value.health_reads for value in node.block_spec.control_surfaces)
            if eligible:
                selected, reason = _selected_surface(node)
                if selected is None:
                    refuse(NodeSubject(node_id), reason)
                else:
                    try:
                        management_ingress_for_health_read(desired, node_id,
                            selected.provider_socket_name.value, _health_kind(selected))
                    except ValueError:
                        refuse(NodeSubject(node_id))
                    else:
                        sdk[node_id] = selected
            elif node_id != connector_id:
                # Keep the ordinary obligation, but do not let empty checks or an
                # unimplemented private verification route imply managed success.
                refuse(NodeSubject(node_id))
        path_needed = bool(sdk) or connector_id in owned_waits or ingress.ingress_id in allocations
        local_needed = path_needed or gateway_id in owned_waits
        if not local_needed:
            continue
        readiness, reason = _selected_surface(graph.nodes[gateway_id], gateway=True)
        if readiness is None:
            refuse(NodeSubject(gateway_id), reason)
            continue
        pinned = None
        try:
            pinned = _pin_path(desired, runtime_id, PlanGraphSide.DESIRED_GRAPH)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            pass
        if pinned is None:
            refuse(RuntimeSubject(runtime_id))
            continue
        target = pinned[0]
        gateway_wait = owned_waits.get(gateway_id)
        gateway_dependencies = dependencies[gateway_wait.activity_id].copy() if gateway_wait else set()
        if gateway_id in starts:
            gateway_dependencies.add(starts[gateway_id].activity_id)
        connected = path = None
        bootstrap = fresh or bootstrap_application is not None
        if bootstrap:
            allocation = allocations[ingress.ingress_id]
            if gateway_wait:
                dependencies[allocation.activity_id].discard(gateway_wait.activity_id)
            dependencies[allocation.activity_id].add(starts[gateway_id].activity_id)
            dependencies[starts[connector_id].activity_id].add(allocation.activity_id)
            connection_dependencies = {starts[connector_id].activity_id, allocation.activity_id}
            connected = add(_observation_activity(ObserveManagementBootstrap(target, ManagementBootstrapStage.CONNECTOR_CONNECTED), connection_dependencies))
            path = add(_observation_activity(ObserveManagementBootstrap(target, ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH), connection_dependencies))
            readiness = add(_observation_activity(ObserveManagementBootstrap(target, ManagementBootstrapStage.GATEWAY_INGRESS_READY),
                gateway_dependencies | {path.activity_id}))
        else:
            readiness = add(_observation_activity(ObserveManagementBootstrap(target, ManagementBootstrapStage.GATEWAY_LOCAL_READY), gateway_dependencies))
            if connector_activity := starts.get(connector_id):
                dependencies[connector_activity.activity_id].add(readiness.activity_id)
            if allocation := allocations.get(ingress.ingress_id):
                # Independent checks remain separate, review-blocked obligations.
                if gateway_wait:
                    dependencies[allocation.activity_id].discard(gateway_wait.activity_id)
                dependencies[allocation.activity_id].add(readiness.activity_id)
            if path_needed:
                connection_dependencies = {readiness.activity_id}
                if connector_id in starts:
                    connection_dependencies.add(starts[connector_id].activity_id)
                if ingress.ingress_id in allocations:
                    connection_dependencies.add(allocations[ingress.ingress_id].activity_id)
                connected = add(_observation_activity(ObserveManagementBootstrap(target, ManagementBootstrapStage.CONNECTOR_CONNECTED), connection_dependencies))
                path = add(_observation_activity(ObserveManagementBootstrap(target, ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH), (connected.activity_id,)))
        for node_id, wait in owned_waits.items():
            node = graph.nodes[node_id]
            replacement = None
            if node_id == gateway_id:
                replacement = readiness
            elif node_id in sdk:
                selected = sdk[node_id]
                replacement = add(_observation_activity(ObserveNodeHealth(target, node_id,
                    selected.provider_socket_name.value, _health_kind(selected)),
                    dependencies[wait.activity_id] | ({readiness.activity_id, connected.activity_id} if bootstrap else {path.activity_id})))
            elif node_id == connector_id and not any(value.health_reads for value in node.block_spec.control_surfaces):
                replacement = connected
            if _independent_verification(node):
                if replacement:
                    dependencies[wait.activity_id].add(replacement.activity_id)
                if path:
                    dependencies[wait.activity_id].add(path.activity_id)
            elif replacement is not None:
                replacements[wait.activity_id] = replacement.activity_id
                del activities[wait.activity_id]

        if bootstrap_application is not None:
            # Leave the application hostname untouched until the new management path
            # and the managed connector's own authenticated readiness are proven.
            dependencies[allocations[bootstrap_application.ingress_id].activity_id].update((
                readiness.activity_id, connected.activity_id, replacements[waits[connector_id].activity_id],
            ))

    finished = []
    for identity, activity in activities.items():
        parents = {replacements.get(value, value) for value in dependencies[identity]}
        finished.append(replace(activity, dependencies=tuple(ActivityDependency(value) for value in sorted(parents))))
    return ActivityPlan(tuple(finished))
