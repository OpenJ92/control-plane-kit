"""Explicit successor wrapper configuration for a logical receiver target."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
import json

from control_plane_kit_core._node_control_public_wire import canonical_json_bytes
from control_plane_kit_core.configuration import ConfigurationArtifact, ConfigurationArtifactRequirement
from control_plane_kit_core.environment import PublicStaticEnvironmentBinding, SocketDerivedEnvironmentBinding
from control_plane_kit_core.node_control import (
    NodeHealthReadKind, WorkloadNodeControlSurfaceDescriptor, WorkloadNodeControlSurfaceDescriptorCodec,
)
from control_plane_kit_core.node_control_surface_reads import (
    WorkloadNodeControlSurfaceDeclaration, WorkloadNodeControlSurfaceDeclarationCodec,
    WorkloadNodeControlSurfaceDeclarationProfile,
)
from control_plane_kit_core.receiver_identity import NodeControlReceiverTarget, NodeControlReceiverTargetCodec
from control_plane_kit_core.wrapper_configuration import (
    MAX_WRAPPER_CONFIGURATION_BYTES, WrapperConfigurationError, NodeControlVerificationConfiguration,
    _decode_family, _INPUT_ERRORS, _object, _reject_constant, _require,
    _select_wrapper_configuration_slot, _unique_object, _validated_declaration_verifiers,
)

_PROFILE = "workload-node-control-configuration.v2"
_ERROR = "wrapper configuration is invalid"


def _document(configuration: ReceiverNodeControlConfiguration) -> dict:
    return {
        "profile": _PROFILE,
        "target": configuration.target.descriptor(),
        "declaration": configuration.declaration.descriptor(),
        "verifiers": [{
            "purpose": family.purpose.value, "issuer": family.issuer,
            "public_keys": [{"key_id": key.key_id, "algorithm": key.algorithm.value,
                             "public_key_pem": key.public_key_pem} for key in family.public_keys],
        } for family in configuration.verifiers],
    }


@dataclass(frozen=True, slots=True, repr=False)
class ReceiverNodeControlConfiguration:
    """Installed scope/declaration/public trust, without changing graph authority."""

    target: NodeControlReceiverTarget
    declaration: WorkloadNodeControlSurfaceDeclaration
    verifiers: tuple[NodeControlVerificationConfiguration, ...]

    def __post_init__(self) -> None:
        try:
            NodeControlReceiverTargetCodec().encode(self.target)
            object.__setattr__(self, "verifiers", _validated_declaration_verifiers(
                self.target.provider_socket_name, self.declaration, self.verifiers))
            _require(len(canonical_json_bytes(_document(self))) <= MAX_WRAPPER_CONFIGURATION_BYTES)
            return
        except _INPUT_ERRORS:
            failure = WrapperConfigurationError(_ERROR)
        raise failure


@dataclass(slots=True)
class _ReceiverDecodes:
    workspace: str
    max_entries: int
    remaining_bytes: int
    entries: dict[tuple[type, bytes], object] = field(default_factory=dict, repr=False)


_DECODES: ContextVar[_ReceiverDecodes | None] = ContextVar("receiver_decodes", default=None)


@contextmanager
def receiver_decode_scope(workspace_id: str, *, max_entries: int = 32, max_bytes: int = 524288):
    """Reuse successful public wire parses within one synchronous workspace transaction."""
    if (type(workspace_id) is not str or not workspace_id
            or type(max_entries) is not int or not 0 <= max_entries <= 32
            or type(max_bytes) is not int or not 0 <= max_bytes <= 524288):
        raise ValueError("invalid receiver decode scope")
    scope = _ReceiverDecodes(workspace_id, max_entries, max_bytes)
    token = _DECODES.set(scope)
    try:
        yield
    finally:
        # A copied context must not keep the transaction's documents alive.
        scope.max_entries = 0
        scope.entries.clear()
        _DECODES.reset(token)


def _decode_receiver_bytes(codec, expected, raw, target_attribute, maximum):
    scope = _DECODES.get()
    if (scope is None or type(codec) is not expected or type(raw) is not bytes
            or not 1 <= len(raw) <= maximum or not scope.max_entries):
        return codec._decode_bytes(raw)
    key = (expected, raw)
    if key in scope.entries:
        return deepcopy(scope.entries[key])
    value = codec._decode_bytes(raw)
    if (len(scope.entries) < scope.max_entries and len(raw) <= scope.remaining_bytes
            and getattr(value, target_attribute).workspace_id.value == scope.workspace):
        scope.entries[key] = deepcopy(value)
        scope.remaining_bytes -= len(raw)
    return value


class ReceiverNodeControlConfigurationCodec:
    """Closed V2 decoding only; never fall back to the historical profile."""

    def encode(self, configuration: ReceiverNodeControlConfiguration) -> dict[str, object]:
        try:
            _require(type(configuration) is ReceiverNodeControlConfiguration)
            return _document(replace(configuration))
        except _INPUT_ERRORS:
            failure = WrapperConfigurationError(_ERROR)
        raise failure

    def decode(self, document: object) -> ReceiverNodeControlConfiguration:
        try:
            value = _object(document, {"profile", "target", "declaration", "verifiers"})
            _require(type(value["profile"]) is str and value["profile"] == _PROFILE)
            _require(type(value["verifiers"]) is list and 1 <= len(value["verifiers"]) <= 3)
            return ReceiverNodeControlConfiguration(
                NodeControlReceiverTargetCodec().decode(value["target"]),
                WorkloadNodeControlSurfaceDeclarationCodec().decode(value["declaration"]),
                tuple(_decode_family(family) for family in value["verifiers"]),
            )
        except _INPUT_ERRORS:
            failure = WrapperConfigurationError(_ERROR)
        raise failure

    def encode_bytes(self, configuration: ReceiverNodeControlConfiguration) -> bytes:
        return canonical_json_bytes(self.encode(configuration))

    def decode_bytes(self, raw: bytes) -> ReceiverNodeControlConfiguration:
        return _decode_receiver_bytes(self, ReceiverNodeControlConfigurationCodec,
            raw, "target", MAX_WRAPPER_CONFIGURATION_BYTES)

    def _decode_bytes(self, raw: bytes) -> ReceiverNodeControlConfiguration:
        try:
            _require(type(raw) is bytes and 1 <= len(raw) <= MAX_WRAPPER_CONFIGURATION_BYTES)
            return self.decode(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                                          parse_constant=_reject_constant))
        except _INPUT_ERRORS:
            failure = WrapperConfigurationError(_ERROR)
        raise failure


def select_receiver_node_control_configuration_slot(
    *, artifacts: tuple[ConfigurationArtifact, ...],
    environment: tuple[PublicStaticEnvironmentBinding | SocketDerivedEnvironmentBinding, ...],
    control_surfaces: tuple[WorkloadNodeControlSurfaceDescriptor, ...],
    requirements: tuple[ConfigurationArtifactRequirement, ...] = (),
) -> ConfigurationArtifact | ConfigurationArtifactRequirement:
    """Select declared structure, never receiver identity or verifier authority.

    Concrete payload retains artifact integrity but need not be receiver
    configuration. A requirement has no payload. Actual material requires V2.
    """
    try:
        artifact = _select_wrapper_configuration_slot(
            artifacts=artifacts, requirements=requirements,
            environment=environment, control_surfaces=control_surfaces)
        surface = control_surfaces[0]
        codec = WorkloadNodeControlSurfaceDescriptorCodec()
        _require(codec.decode(codec.encode(surface)) == surface)
        return artifact
    except _INPUT_ERRORS:
        failure = WrapperConfigurationError(_ERROR)
    raise failure


def select_receiver_node_control_configuration_artifact(
    *, artifacts: tuple[ConfigurationArtifact, ...],
    environment: tuple[PublicStaticEnvironmentBinding | SocketDerivedEnvironmentBinding, ...],
    control_surfaces: tuple[WorkloadNodeControlSurfaceDescriptor, ...],
) -> ConfigurationArtifact:
    """Select exact V2 material; the caller owns provenance, admission and I/O."""
    try:
        artifact = _select_wrapper_configuration_slot(
            artifacts=artifacts, environment=environment, control_surfaces=control_surfaces)
        configuration = ReceiverNodeControlConfigurationCodec().decode_bytes(artifact.content.encode("utf-8"))
        _require(configuration.declaration.surface == control_surfaces[0])
        return artifact
    except _INPUT_ERRORS:
        failure = WrapperConfigurationError(_ERROR)
    raise failure


def _receiver_health_declaration_successor(original, updated):
    """Pure installed configuration relation; no registration or execution authority."""
    return (original.target == updated.target and original.verifiers == updated.verifiers
            and original.declaration != updated.declaration
            and all(value.profile is WorkloadNodeControlSurfaceDeclarationProfile.V2
                and not value.surface.variables and NodeHealthReadKind.READINESS in value.surface.health_reads
                for value in (original.declaration, updated.declaration))
            and replace(updated.declaration.surface, health_reads=original.declaration.surface.health_reads)
                == original.declaration.surface)


__all__ = [
    "ReceiverNodeControlConfiguration", "ReceiverNodeControlConfigurationCodec",
    "receiver_decode_scope",
    "select_receiver_node_control_configuration_slot",
    "select_receiver_node_control_configuration_artifact",
]
