"""Pure interpreter from two validated graphs to structural change data."""

from __future__ import annotations

import json

from control_plane_kit_core.algebra import BlockSpec
from control_plane_kit_core.topology.graph import DeploymentGraph, Node
from control_plane_kit_core.topology.changes import (
    SecretSelectionsValue,
    AddedChange,
    AmbiguityReason,
    AmbiguousChange,
    BlockSpecValue,
    EdgeValue,
    EndpointValue,
    ConfigurationArtifactsValue,
    DelegationVerifierProjectionValue,
    SecretDeliveriesValue,
    RuntimeAuthorityDeliveriesValue,
    EnvironmentBindingsValue,
    FieldSubject,
    GraphDiff,
    MetadataValue,
    ModifiedChange,
    NodeValue,
    PublicIngressValue,
    RemovedChange,
    RuntimeValue,
    RuntimeManagementValue,
    SocketContractValue,
    StringTupleValue,
    StructuralChange,
    StructuralField,
    TextValue,
    UnsupportedChange,
    UnsupportedReason,
)
from control_plane_kit_core.topology.codec import GraphDescriptorCodec
from control_plane_kit_core.topology.validation import (
    EdgeSubject,
    GraphSubject,
    NodeSubject,
    PublicIngressSubject,
    RuntimeSubject,
    ValidatedGraph,
)


def diff_graphs(current: ValidatedGraph, desired: ValidatedGraph) -> GraphDiff:
    """Compare two valid typed graphs without persistence or runtime effects."""

    if not isinstance(current, ValidatedGraph) or not isinstance(desired, ValidatedGraph):
        raise TypeError("diff_graphs requires two ValidatedGraph values")
    current_graph = current.require_valid()
    desired_graph = desired.require_valid()
    if not current.codec.supports_same_block_specs_as(desired.codec):
        return GraphDiff(
            current_graph.name,
            desired_graph.name,
            (
                AmbiguousChange(
                    GraphSubject(),
                    AmbiguityReason.BLOCK_SPEC_LANGUAGE_MISMATCH,
                ),
            ),
        )

    changes: list[StructuralChange] = []
    codec = current.codec
    if current_graph.name != desired_graph.name:
        changes.append(
            ModifiedChange(
                FieldSubject(GraphSubject(), StructuralField.GRAPH_NAME),
                TextValue(current_graph.name),
                TextValue(desired_graph.name),
            )
        )
    _diff_runtimes(current_graph, desired_graph, changes)
    _diff_nodes(current_graph, desired_graph, codec, changes)
    _diff_edges(current_graph, desired_graph, changes)
    before = {edge.edge_id: edge for edge in current_graph.management_edges}
    after = {edge.edge_id: edge for edge in desired_graph.management_edges}
    for key in sorted(before.keys() | after.keys()):
        subject = FieldSubject(GraphSubject(), StructuralField.MANAGEMENT_EDGE, key)
        if key not in before:
            changes.append(AddedChange(subject, after[key]))
        elif key not in after:
            changes.append(RemovedChange(subject, before[key]))
        elif before[key] != after[key]:
            changes.append(ModifiedChange(subject, before[key], after[key]))
    _diff_public_ingresses(current_graph, desired_graph, changes)
    _diff_delegation_authorities(current_graph, desired_graph, changes)
    return GraphDiff(
        current_graph.name,
        desired_graph.name,
        tuple(sorted(changes, key=_change_key)),
    )


def _diff_runtimes(
    current: DeploymentGraph,
    desired: DeploymentGraph,
    changes: list[StructuralChange],
) -> None:
    current_ids = set(current.runtimes)
    desired_ids = set(desired.runtimes)
    for runtime_id in sorted(desired_ids - current_ids):
        changes.append(
            AddedChange(
                RuntimeSubject(runtime_id),
                RuntimeValue(desired.runtimes[runtime_id]),
            )
        )
    for runtime_id in sorted(current_ids - desired_ids):
        changes.append(
            RemovedChange(
                RuntimeSubject(runtime_id),
                RuntimeValue(current.runtimes[runtime_id]),
            )
        )
    for runtime_id in sorted(current_ids & desired_ids):
        before = current.runtimes[runtime_id]
        after = desired.runtimes[runtime_id]
        subject = RuntimeSubject(runtime_id)
        if before.kind is not after.kind:
            changes.append(
                UnsupportedChange(
                    FieldSubject(subject, StructuralField.RUNTIME_KIND),
                    TextValue(before.kind.value),
                    TextValue(after.kind.value),
                    UnsupportedReason.RUNTIME_KIND_TRANSITION,
                )
            )
        if before.children != after.children:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.RUNTIME_CONTAINMENT),
                    StringTupleValue(before.children),
                    StringTupleValue(after.children),
                )
            )
        if before.authority_ref != after.authority_ref:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.RUNTIME_AUTHORITY),
                    MetadataValue(_runtime_authority_value(before)),
                    MetadataValue(_runtime_authority_value(after)),
                )
            )
        if before.management != after.management:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.RUNTIME_MANAGEMENT),
                    RuntimeManagementValue(before.management),
                    RuntimeManagementValue(after.management),
                )
            )
        if before.metadata != after.metadata:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.RUNTIME_METADATA),
                    MetadataValue(before.metadata),
                    MetadataValue(after.metadata),
                )
            )
        if before.lifecycle != after.lifecycle:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.RESOURCE_LIFECYCLE),
                    MetadataValue(before.lifecycle.descriptor()),
                    MetadataValue(after.lifecycle.descriptor()),
                )
            )


def _runtime_authority_value(runtime: RuntimeRecord) -> dict[str, object]:
    return {
        "authority_ref": None
        if runtime.authority_ref is None
        else runtime.authority_ref.descriptor()
    }


def _diff_nodes(
    current: DeploymentGraph,
    desired: DeploymentGraph,
    codec: GraphDescriptorCodec,
    changes: list[StructuralChange],
) -> None:
    current_ids = set(current.nodes)
    desired_ids = set(desired.nodes)
    for node_id in sorted(desired_ids - current_ids):
        changes.append(
            AddedChange(NodeSubject(node_id), _node_value(desired.nodes[node_id], codec))
        )
    for node_id in sorted(current_ids - desired_ids):
        changes.append(
            RemovedChange(NodeSubject(node_id), _node_value(current.nodes[node_id], codec))
        )
    for node_id in sorted(current_ids & desired_ids):
        before = current.nodes[node_id]
        after = desired.nodes[node_id]
        subject = NodeSubject(node_id)
        if before.block_family is not after.block_family:
            changes.append(
                AmbiguousChange(
                    subject,
                    AmbiguityReason.NODE_IDENTITY_REUSED,
                    _node_value(before, codec),
                    _node_value(after, codec),
                )
            )
            continue
        if before.kind != after.kind:
            changes.append(
                UnsupportedChange(
                    FieldSubject(subject, StructuralField.IMPLEMENTATION_KIND),
                    TextValue(before.kind),
                    TextValue(after.kind),
                    UnsupportedReason.IMPLEMENTATION_KIND_TRANSITION,
                )
            )
        if before.runtime_id != after.runtime_id:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.RUNTIME_MEMBERSHIP),
                    TextValue(before.runtime_id),
                    TextValue(after.runtime_id),
                )
            )
        if before.block_spec != after.block_spec:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.BLOCK_SPECIFICATION),
                    _block_spec_value(before.block_spec, codec),
                    _block_spec_value(after.block_spec, codec),
                )
            )
        if before.sockets != after.sockets:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.SOCKET_CONTRACT),
                    SocketContractValue(before.sockets),
                    SocketContractValue(after.sockets),
                )
            )
        _diff_endpoints(subject, before, after, changes)
        if before.public_environment != after.public_environment:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.PUBLIC_ENVIRONMENT),
                    EnvironmentBindingsValue(before.public_environment),
                    EnvironmentBindingsValue(after.public_environment),
                )
            )
        if before.socket_environment != after.socket_environment:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.SOCKET_ENVIRONMENT),
                    EnvironmentBindingsValue(before.socket_environment),
                    EnvironmentBindingsValue(after.socket_environment),
                )
            )
        if before.metadata != after.metadata:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.NODE_METADATA),
                    MetadataValue(before.metadata),
                    MetadataValue(after.metadata),
                )
            )
        if before.configuration_artifacts != after.configuration_artifacts:
            changes.append(
                ModifiedChange(
                    FieldSubject(
                        subject,
                        StructuralField.CONFIGURATION_ARTIFACTS,
                    ),
                    ConfigurationArtifactsValue(before.configuration_artifacts),
                    ConfigurationArtifactsValue(after.configuration_artifacts),
                )
            )
        if before.secret_deliveries != after.secret_deliveries:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.SECRET_DELIVERIES),
                    SecretDeliveriesValue(before.secret_deliveries),
                    SecretDeliveriesValue(after.secret_deliveries),
                )
            )
        if before.secret_selections != after.secret_selections:
            changes.append(ModifiedChange(
                FieldSubject(subject, StructuralField.SECRET_SELECTIONS),
                SecretSelectionsValue(before.secret_selections),
                SecretSelectionsValue(after.secret_selections)))
        if before.runtime_authority_deliveries != after.runtime_authority_deliveries:
            changes.append(ModifiedChange(
                FieldSubject(subject, StructuralField.RUNTIME_AUTHORITY_DELIVERIES),
                RuntimeAuthorityDeliveriesValue(before.runtime_authority_deliveries),
                RuntimeAuthorityDeliveriesValue(after.runtime_authority_deliveries),
            ))
        if before.delegation_verifier_projection != after.delegation_verifier_projection:
            changes.append(
                ModifiedChange(
                    FieldSubject(
                        subject,
                        StructuralField.DELEGATION_VERIFIER_PROJECTION,
                    ),
                    DelegationVerifierProjectionValue(
                        before.delegation_verifier_projection
                    ),
                    DelegationVerifierProjectionValue(
                        after.delegation_verifier_projection
                    ),
                )
            )
        if before.lifecycle != after.lifecycle:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.RESOURCE_LIFECYCLE),
                    MetadataValue(before.lifecycle.descriptor()),
                    MetadataValue(after.lifecycle.descriptor()),
                )
            )


def _diff_endpoints(
    subject: NodeSubject,
    before: Node,
    after: Node,
    changes: list[StructuralChange],
) -> None:
    current_names = set(before.endpoints)
    desired_names = set(after.endpoints)
    for name in sorted(desired_names - current_names):
        changes.append(
            AddedChange(
                FieldSubject(subject, StructuralField.ENDPOINT, name),
                EndpointValue(after.endpoints[name]),
            )
        )
    for name in sorted(current_names - desired_names):
        changes.append(
            RemovedChange(
                FieldSubject(subject, StructuralField.ENDPOINT, name),
                EndpointValue(before.endpoints[name]),
            )
        )
    for name in sorted(current_names & desired_names):
        if before.endpoints[name] != after.endpoints[name]:
            changes.append(
                ModifiedChange(
                    FieldSubject(subject, StructuralField.ENDPOINT, name),
                    EndpointValue(before.endpoints[name]),
                    EndpointValue(after.endpoints[name]),
                )
            )


def _diff_edges(
    current: DeploymentGraph,
    desired: DeploymentGraph,
    changes: list[StructuralChange],
) -> None:
    current_ids = set(current.edges)
    desired_ids = set(desired.edges)
    for edge_id in sorted(desired_ids - current_ids):
        changes.append(
            AddedChange(EdgeSubject(edge_id), EdgeValue(desired.edges[edge_id]))
        )
    for edge_id in sorted(current_ids - desired_ids):
        changes.append(
            RemovedChange(EdgeSubject(edge_id), EdgeValue(current.edges[edge_id]))
        )
    for edge_id in sorted(current_ids & desired_ids):
        if current.edges[edge_id] != desired.edges[edge_id]:
            changes.append(
                ModifiedChange(
                    EdgeSubject(edge_id),
                    EdgeValue(current.edges[edge_id]),
                    EdgeValue(desired.edges[edge_id]),
                )
            )


def _diff_public_ingresses(
    current: DeploymentGraph,
    desired: DeploymentGraph,
    changes: list[StructuralChange],
) -> None:
    current_by_id = {ingress.ingress_id: ingress for ingress in current.public_ingresses}
    desired_by_id = {ingress.ingress_id: ingress for ingress in desired.public_ingresses}
    current_ids = set(current_by_id)
    desired_ids = set(desired_by_id)
    for ingress_id in sorted(desired_ids - current_ids):
        changes.append(
            AddedChange(
                PublicIngressSubject(ingress_id),
                PublicIngressValue(desired_by_id[ingress_id]),
            )
        )
    for ingress_id in sorted(current_ids - desired_ids):
        changes.append(
            RemovedChange(
                PublicIngressSubject(ingress_id),
                PublicIngressValue(current_by_id[ingress_id]),
            )
        )
    for ingress_id in sorted(current_ids & desired_ids):
        if current_by_id[ingress_id] != desired_by_id[ingress_id]:
            changes.append(
                ModifiedChange(
                    PublicIngressSubject(ingress_id),
                    PublicIngressValue(current_by_id[ingress_id]),
                    PublicIngressValue(desired_by_id[ingress_id]),
                )
            )


def _diff_delegation_authorities(
    current: DeploymentGraph,
    desired: DeploymentGraph,
    changes: list[StructuralChange],
) -> None:
    if current.delegation_authorities == desired.delegation_authorities:
        return
    changes.append(
        ModifiedChange(
            FieldSubject(
                GraphSubject(),
                StructuralField.DELEGATION_AUTHORITIES,
            ),
            MetadataValue(
                {
                    "bindings": [
                        value.descriptor()
                        for value in current.delegation_authorities
                    ]
                }
            ),
            MetadataValue(
                {
                    "bindings": [
                        value.descriptor()
                        for value in desired.delegation_authorities
                    ]
                }
            ),
        )
    )


def _node_value(node: Node, codec: GraphDescriptorCodec) -> NodeValue:
    return NodeValue(node, _block_spec_value(node.block_spec, codec))


def _block_spec_value(spec: BlockSpec, codec: GraphDescriptorCodec) -> BlockSpecValue:
    return BlockSpecValue(spec, codec.encode_block_spec(spec))


def _change_key(change: StructuralChange) -> tuple[int, str, str]:
    rank = {
        AddedChange: 0,
        ModifiedChange: 1,
        UnsupportedChange: 2,
        AmbiguousChange: 3,
        RemovedChange: 4,
    }[type(change)]
    descriptor = change.descriptor()
    return (
        rank,
        json.dumps(descriptor["subject"], sort_keys=True),
        json.dumps(descriptor, sort_keys=True),
    )
