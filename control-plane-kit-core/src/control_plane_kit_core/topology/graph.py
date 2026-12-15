"""Compiled graph values."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
import re
from typing import Mapping
from urllib.parse import urlsplit

from control_plane_kit_core.algebra import BlockSockets, BlockSpec, RequirementSocket
from control_plane_kit_core.configuration import ConfigurationArtifact
from control_plane_kit_core.secret_selections import (
    SecretSelection, normalize_secret_selections, author_secret_selections,
)
from control_plane_kit_core.delegation_authority import (
    DelegationAuthorityBinding,
    DelegationVerifierProjection,
)
from control_plane_kit_core.environment import (
    PublicStaticEnvironmentBinding,
    SocketDerivedEnvironmentBinding,
    validate_socket_environment_value,
)
from control_plane_kit_core.secrets import (
    SecretDelivery,
    SecretEnvironmentDelivery,
    SecretFileDelivery,
    SecretReferenceEnvironmentDelivery,
    SecretReference,
    secret_delivery_sort_key,
)
from control_plane_kit_core.lifecycle import OWNED_EPHEMERAL, ResourceLifecycle
from control_plane_kit_core.node_control import NodeHealthReadKind
from control_plane_kit_core.public_ingress import NamedPublicIngress
from control_plane_kit_core.runtime_management import RuntimeManagement
from control_plane_kit_core.runtime_authority import (
    RuntimeAuthorityReference, RuntimeAuthorityAccessDelivery,
    normalize_runtime_authority_deliveries,
)
from control_plane_kit_core.types import (
    BlockFamily,
    EndpointScope,
    Protocol,
    RuntimeKind,
    SocketBinding,
)


@dataclass(frozen=True)
class LiteralAddress:
    """Non-secret provider address safe to retain in durable topology."""

    value: str

    def __post_init__(self) -> None:
        if not self.value.strip():
            raise ValueError("literal address must not be empty")
        parsed = urlsplit(self.value)
        if parsed.password is not None:
            raise ValueError("literal address must not contain credentials; use a secret reference")

    def descriptor(self) -> dict[str, str]:
        return {"kind": "literal", "value": self.value}


@dataclass(frozen=True)
class SecretReferenceAddress:
    """Stable reference to an address resolved only by a runtime interpreter."""

    secret_ref: str

    def __post_init__(self) -> None:
        SecretReference(self.secret_ref)

    def descriptor(self) -> dict[str, str]:
        return {"kind": "secret-reference", "secret_ref": self.secret_ref}


EndpointAddress = LiteralAddress | SecretReferenceAddress


@dataclass(frozen=True)
class Endpoint:
    """Typed address provided by a compiled provider socket."""

    address: EndpointAddress
    protocol: Protocol
    scope: EndpointScope = EndpointScope.PRIVATE

    @property
    def url(self) -> str:
        """Return a literal address or unresolved secret-reference token."""

        match self.address:
            case LiteralAddress(value=value):
                return value
            case SecretReferenceAddress(secret_ref=secret_ref):
                return secret_ref

    def descriptor(self) -> dict[str, object]:
        return {
            "address": self.address.descriptor(),
            "protocol": self.protocol.descriptor(),
            "scope": self.scope.value,
        }


@dataclass(frozen=True)
class Node:
    """Compiled deployable node."""

    node_id: str
    block_family: BlockFamily
    block_spec: BlockSpec
    kind: str
    runtime_id: str
    sockets: BlockSockets
    endpoints: Mapping[str, Endpoint] = field(default_factory=dict)
    public_environment: tuple[PublicStaticEnvironmentBinding, ...] = ()
    socket_environment: tuple[SocketDerivedEnvironmentBinding, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    lifecycle: ResourceLifecycle = OWNED_EPHEMERAL
    configuration_artifacts: tuple[ConfigurationArtifact, ...] = ()
    secret_deliveries: tuple[SecretDelivery, ...] = ()
    secret_selections: tuple[SecretSelection, ...] = ()
    delegation_verifier_projection: DelegationVerifierProjection | None = None
    runtime_authority_deliveries: tuple[RuntimeAuthorityAccessDelivery, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "runtime_authority_deliveries",
                           normalize_runtime_authority_deliveries(self.runtime_authority_deliveries))
        if "environment" in self.metadata:
            raise ValueError("node metadata must not contain environment values")
        if not isinstance(self.public_environment, tuple) or not all(
            isinstance(value, PublicStaticEnvironmentBinding)
            for value in self.public_environment
        ):
            raise TypeError("node public environment must use typed bindings")
        if not isinstance(self.socket_environment, tuple) or not all(
            isinstance(value, SocketDerivedEnvironmentBinding)
            for value in self.socket_environment
        ):
            raise TypeError("node socket environment must use typed bindings")
        environment_names = tuple(
            value.name for value in self.public_environment + self.socket_environment
        )
        if not isinstance(self.configuration_artifacts, tuple) or not all(
            isinstance(value, ConfigurationArtifact)
            for value in self.configuration_artifacts
        ):
            raise TypeError(
                "node configuration artifacts must be ConfigurationArtifact values"
            )
        identities = tuple(value.artifact_id for value in self.configuration_artifacts)
        paths = tuple(value.target_path for value in self.configuration_artifacts)
        if len(set(identities)) != len(identities):
            raise ValueError("node configuration artifact identities must be unique")
        if len(set(paths)) != len(paths):
            raise ValueError("node configuration artifact target paths must be unique")
        if not isinstance(self.secret_deliveries, tuple) or not all(
            isinstance(
                value,
                (
                    SecretEnvironmentDelivery,
                    SecretReferenceEnvironmentDelivery,
                    SecretFileDelivery,
                ),
            )
            for value in self.secret_deliveries
        ):
            raise TypeError("node secret deliveries must be a tuple")
        if len(set(self.secret_deliveries)) != len(self.secret_deliveries):
            raise ValueError("node secret deliveries must be unique")
        if self.delegation_verifier_projection is not None and not isinstance(
            self.delegation_verifier_projection,
            DelegationVerifierProjection,
        ):
            raise TypeError(
                "node delegation verifier projection must be typed public material"
            )
        secret_environment_names: list[str] = []
        for delivery in self.secret_deliveries:
            match delivery:
                case SecretEnvironmentDelivery(environment_name=name):
                    secret_environment_names.append(name)
                case SecretReferenceEnvironmentDelivery(environment_name=name):
                    secret_environment_names.append(name)
                case SecretFileDelivery(path_binding=path_binding) if path_binding is not None:
                    secret_environment_names.append(path_binding.environment_name)
        all_environment_names = environment_names + tuple(secret_environment_names)
        if len(set(all_environment_names)) != len(all_environment_names):
            raise ValueError("node environment binding names must be unique across sources")
        object.__setattr__(self, "secret_selections",
                           normalize_secret_selections(self.secret_deliveries, self.secret_selections))

    def requirement_socket(self, name: str):
        return self.sockets.requirement(name)

    def provider_socket(self, name: str):
        return self.sockets.provider(name)

    def endpoint(self, name: str) -> Endpoint:
        try:
            return self.endpoints[name]
        except KeyError as exc:
            available = ", ".join(sorted(self.endpoints)) or "<none>"
            raise KeyError(f"node {self.node_id!r} has no endpoint {name!r}; available: {available}") from exc

    def with_connection_material(
        self,
        environment: tuple[SocketDerivedEnvironmentBinding, ...],
        secret_deliveries: tuple[SecretDelivery, ...],
    ) -> Node:
        return replace(
            self,
            socket_environment=self.socket_environment + environment,
            secret_deliveries=self.secret_deliveries + secret_deliveries,
            secret_selections=author_secret_selections(
                self.secret_deliveries + secret_deliveries, self.secret_selections),
        )

    def non_secret_environment(self) -> dict[str, str]:
        """Interpret public and socket-derived bindings as process literals."""

        return {
            binding.name: binding.value
            for binding in self.public_environment + self.socket_environment
        }

    def descriptor(self) -> dict[str, object]:
        block_spec_descriptor: dict[str, object] = {
            "variant": "block",
            "role_id": self.block_spec.role_id,
            "display_name": self.block_spec.display_name,
            "health_path": self.block_spec.health_path,
            "capabilities": [value.value for value in self.block_spec.capabilities],
            "verification": self.block_spec.verification.descriptor(),
            "metadata": dict(sorted(self.block_spec.metadata.items())),
        }
        if self.block_spec.control_surfaces:
            block_spec_descriptor["control_surfaces"] = [
                surface.descriptor()
                for surface in self.block_spec.control_surfaces
            ]
        if self.block_spec.gateway_transit is not None:
            block_spec_descriptor["gateway_transit"] = self.block_spec.gateway_transit.descriptor()
        descriptor: dict[str, object] = {
            "node_id": self.node_id,
            "block_family": self.block_family.value,
            "block_spec": block_spec_descriptor,
            "kind": self.kind,
            "runtime_id": self.runtime_id,
            "endpoints": {key: value.descriptor() for key, value in sorted(self.endpoints.items())},
            "environment_bindings": [
                value.descriptor()
                for value in sorted(
                    self.public_environment + self.socket_environment,
                    key=lambda binding: (binding.name, binding.descriptor()["kind"]),
                )
            ],
            "requirements": {
                socket.name: _requirement_socket_descriptor(socket)
                for socket in self.sockets.requirements
            },
            "providers": {
                socket.name: {"protocol": socket.protocol.descriptor()}
                for socket in self.sockets.providers
            },
            "metadata": dict(self.metadata),
            "lifecycle": self.lifecycle.descriptor(),
            "configuration_artifacts": [
                value.descriptor() for value in sorted(self.configuration_artifacts)
            ],
            "secret_deliveries": [
                value.descriptor()
                for value in sorted(
                    self.secret_deliveries,
                    key=secret_delivery_sort_key,
                )
            ],
            "secret_selections": [value.descriptor() for value in
                normalize_secret_selections(self.secret_deliveries, self.secret_selections)],
        }
        if self.delegation_verifier_projection is not None:
            descriptor["delegation_verifier_projection"] = (
                self.delegation_verifier_projection.descriptor()
            )
        if self.runtime_authority_deliveries:
            descriptor["runtime_authority_deliveries"] = [
                delivery.descriptor() for delivery in self.runtime_authority_deliveries
            ]
        return descriptor


def _requirement_socket_descriptor(
    socket: RequirementSocket,
) -> dict[str, object]:
    descriptor: dict[str, object] = {
        "protocol": socket.protocol.descriptor(),
        "binding": socket.binding.value,
        "env_bindings": list(socket.env_bindings),
        "required": socket.required,
    }
    if socket.secret_deliveries:
        descriptor["secret_deliveries"] = [
            value.descriptor() for value in socket.secret_deliveries
        ]
    return descriptor


@dataclass(frozen=True)
class Edge:
    """Compiled provider-to-requirement socket connection."""

    edge_id: str
    provider_role: str
    provider_socket: str
    consumer_role: str
    requirement_socket: str
    protocol: Protocol
    binding: SocketBinding
    env_assignments: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.env_assignments, Mapping) or not all(
            isinstance(name, str) and isinstance(value, str)
            for name, value in self.env_assignments.items()
        ):
            raise TypeError("edge environment assignments must map strings to strings")
        for value in self.env_assignments.values():
            validate_socket_environment_value(value)

    def descriptor(self) -> dict[str, object]:
        return {
            "edge_id": self.edge_id,
            "provider": {"role": self.provider_role, "socket": self.provider_socket},
            "consumer": {"role": self.consumer_role, "requirement": self.requirement_socket},
            "protocol": self.protocol.descriptor(),
            "binding": self.binding.value,
            "env_assignments": dict(sorted(self.env_assignments.items())),
        }


@dataclass(frozen=True)
class RuntimeRecord:
    """Compiled runtime context."""

    runtime_id: str
    kind: RuntimeKind
    children: tuple[str, ...] = ()
    metadata: Mapping[str, str] = field(default_factory=dict)
    lifecycle: ResourceLifecycle = OWNED_EPHEMERAL
    authority_ref: RuntimeAuthorityReference | None = None
    management: RuntimeManagement | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.management is not None and not isinstance(self.management, RuntimeManagement):
            raise TypeError("runtime management must be a typed selection")

    def descriptor(self) -> dict[str, object]:
        descriptor = {
            "kind": self.kind.value,
            "children": list(self.children),
            "authority_ref": None
            if self.authority_ref is None
            else self.authority_ref.descriptor(),
            "metadata": dict(self.metadata),
            "lifecycle": self.lifecycle.descriptor(),
        }
        if self.management is not None:
            descriptor["management"] = self.management.descriptor()
        return descriptor


class GraphConstructionCode(StrEnum):
    DUPLICATE_IDENTITY = "duplicate-identity"


class GraphIdentityKind(StrEnum):
    NODE = "node"
    EDGE = "edge"
    RUNTIME = "runtime"
    PUBLIC_INGRESS = "public-ingress"
    DELEGATION_AUTHORITY = "delegation-authority"


class GraphConstructionError(ValueError):
    """Closed failure emitted when pure graph construction breaks identity laws."""

    def __init__(
        self,
        code: GraphConstructionCode,
        identity_kind: GraphIdentityKind,
        identity: str,
    ) -> None:
        self.code = code
        self.identity_kind = identity_kind
        self.identity = identity
        super().__init__(
            f"cannot add duplicate {identity_kind.value} identity {identity!r}"
        )


@dataclass(frozen=True)
class ManagementEdge:
    """An authored relationship. A membership without a socket cannot be called."""

    edge_id: str
    gateway: str
    member: str
    socket: str | None = None
    check: NodeHealthReadKind | None = None

    def __post_init__(self) -> None:
        if type(self.edge_id) is not str or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", self.edge_id):
            raise ValueError("invalid management edge id")
        if not all(type(value) is str and value.strip() for value in (self.gateway, self.member)):
            raise ValueError("management edge needs a gateway and member")
        if self.socket is None and self.check is None:
            return
        if type(self.socket) is not str or not self.socket.strip() or type(self.check) is not NodeHealthReadKind:
            raise ValueError("management binding needs an exact socket and check")

    def descriptor(self) -> dict[str, str]:
        fields = {"gateway": self.gateway, "member": self.member}
        if self.socket is not None:
            fields.update(socket=self.socket, check=self.check.value)
        return fields


@dataclass(frozen=True)
class DeploymentGraph:
    """Pure compiled topology."""

    name: str
    nodes: Mapping[str, Node] = field(default_factory=dict)
    edges: Mapping[str, Edge] = field(default_factory=dict)
    runtimes: Mapping[str, RuntimeRecord] = field(default_factory=dict)
    public_ingresses: tuple[NamedPublicIngress, ...] = ()
    delegation_authorities: tuple[DelegationAuthorityBinding, ...] = ()
    management_edges: tuple[ManagementEdge, ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        if type(self.management_edges) is not tuple or any(
            type(edge) is not ManagementEdge for edge in self.management_edges
        ):
            raise TypeError("management edges must be typed bindings")
        if len({edge.edge_id for edge in self.management_edges}) != len(self.management_edges):
            raise ValueError("duplicate management edge id")
        if len({(edge.gateway, edge.member, edge.socket) for edge in self.management_edges}) != len(self.management_edges):
            raise ValueError("duplicate management relationship")
        object.__setattr__(self, "management_edges", tuple(sorted(self.management_edges, key=lambda edge: edge.edge_id)))
        identities = tuple(ingress.ingress_id for ingress in self.public_ingresses)
        if len(set(identities)) != len(identities):
            duplicate = next(
                identity for identity in identities if identities.count(identity) > 1
            )
            raise GraphConstructionError(
                GraphConstructionCode.DUPLICATE_IDENTITY,
                GraphIdentityKind.PUBLIC_INGRESS,
                duplicate,
            )
        if not isinstance(self.delegation_authorities, tuple) or not all(
            isinstance(value, DelegationAuthorityBinding)
            for value in self.delegation_authorities
        ):
            raise TypeError("delegation authorities must be typed bindings")
        bindings = tuple(
            sorted(
                self.delegation_authorities,
                key=lambda value: (
                    value.delegate_node_id,
                    value.purpose.value,
                    value.issuer,
                ),
            )
        )
        binding_identities = tuple(value.identity for value in bindings)
        if len(set(binding_identities)) != len(binding_identities):
            duplicate_binding = next(
                identity
                for identity in binding_identities
                if binding_identities.count(identity) > 1
            )
            raise GraphConstructionError(
                GraphConstructionCode.DUPLICATE_IDENTITY,
                GraphIdentityKind.DELEGATION_AUTHORITY,
                f"{duplicate_binding[0]}:{duplicate_binding[1].value}",
            )
        object.__setattr__(self, "delegation_authorities", bindings)

    def node(self, node_id: str) -> Node:
        try:
            return self.nodes[node_id]
        except KeyError as exc:
            available = ", ".join(sorted(self.nodes)) or "<none>"
            raise KeyError(f"missing node {node_id!r}; available: {available}") from exc

    def add_node(self, node: Node) -> DeploymentGraph:
        if node.node_id in self.nodes:
            raise GraphConstructionError(
                GraphConstructionCode.DUPLICATE_IDENTITY,
                GraphIdentityKind.NODE,
                node.node_id,
            )
        return replace(self, nodes={**self.nodes, node.node_id: node})

    def add_edge(self, edge: Edge) -> DeploymentGraph:
        if edge.edge_id in self.edges:
            raise GraphConstructionError(
                GraphConstructionCode.DUPLICATE_IDENTITY,
                GraphIdentityKind.EDGE,
                edge.edge_id,
            )
        return replace(self, edges={**self.edges, edge.edge_id: edge})

    def add_runtime(self, runtime: RuntimeRecord) -> DeploymentGraph:
        if runtime.runtime_id in self.runtimes:
            raise GraphConstructionError(
                GraphConstructionCode.DUPLICATE_IDENTITY,
                GraphIdentityKind.RUNTIME,
                runtime.runtime_id,
            )
        return replace(self, runtimes={**self.runtimes, runtime.runtime_id: runtime})

    def add_public_ingress(self, ingress: NamedPublicIngress) -> DeploymentGraph:
        if ingress.ingress_id in {
            value.ingress_id for value in self.public_ingresses
        }:
            raise GraphConstructionError(
                GraphConstructionCode.DUPLICATE_IDENTITY,
                GraphIdentityKind.PUBLIC_INGRESS,
                ingress.ingress_id,
            )
        return replace(
            self,
            public_ingresses=tuple(
                sorted(
                    (*self.public_ingresses, ingress),
                    key=lambda value: value.ingress_id,
                )
            ),
        )

    def update_node(self, node: Node) -> DeploymentGraph:
        if node.node_id not in self.nodes:
            raise KeyError(f"cannot update missing node {node.node_id!r}")
        return replace(self, nodes={**self.nodes, node.node_id: node})

    def descriptor(self) -> dict[str, object]:
        from control_plane_kit_core.topology.codec import DEFAULT_GRAPH_CODEC

        return DEFAULT_GRAPH_CODEC.encode(self)
