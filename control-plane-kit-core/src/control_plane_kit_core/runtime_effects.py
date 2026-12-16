"""Pure runtime-effect request and result language.

This module describes the value boundary between durable operations and concrete
runtime interpreters. It never imports Docker, stores, cpk-server process code,
or interpreter packages.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
from enum import StrEnum
import re
from typing import Mapping
from urllib.parse import urlsplit

import rfc8785

from control_plane_kit_core.configuration import single_file_content_edit
from control_plane_kit_core.configuration_instances import (
    ConfigurationCleanupOutcomeSet, ConfigurationCleanupOutcomeSetCodec,
    ConfigurationCleanupStatus, ConfigurationInstanceSelection,
    ConfigurationInstanceSelectionCodec, _maximum_cleanup_outcomes,
)

from control_plane_kit_core.environment import (
    PublicStaticEnvironmentBinding,
    SocketDerivedEnvironmentBinding,
    environment_binding_from_descriptor,
)
from control_plane_kit_core.operations.execution import EffectResultKind
from control_plane_kit_core.operations.run_identity import RunId
from control_plane_kit_core.planning import (
    ActivityId, ActivityOperation, CleanupConfigurationInstances, NodeTarget, ReconcileNode, ReviewChange, StartNode,
)
from control_plane_kit_core.planning.codec import (
    ActivityPlanDescriptorError,
    activity_operation_descriptor,
)
from control_plane_kit_core.probe_intents import RuntimeEndpointObservation
from control_plane_kit_core.products import (
    ContainerServerProduct,
    ContainerServerProductCodec,
    OciImageReference,
    ProductReference,
    ProductReferenceCodec,
)
from control_plane_kit_core.runtime_authority import (
    RuntimeAuthorityAccessDelivery,
    RuntimeAuthorityAccessDeliveryCodec,
    RuntimeAuthorityAccessDeliveryKind,
    RuntimeAuthorityDeliverySecretReference,
    RuntimeAuthorityDeliverySecretReferenceCodec,
    RuntimeAuthorityReference,
    RuntimeAuthorityReferenceCodec,
    RuntimeEffectContractError,
    normalize_runtime_authority_deliveries,
)
from control_plane_kit_core.lifecycle import OWNED_EPHEMERAL, ResourceLifecycle
from control_plane_kit_core.secrets import (
    CredentialReference,
    SecretResolutionError,
    SecretResolutionGrant,
    SecretFileDelivery,
)
from control_plane_kit_core.secret_selections import (
    SecretSelection, SecretVersionSelection, normalize_secret_selections,
    secret_selections_from_descriptor, single_access_file_rotation, paired_access_input_rotation,
)
from control_plane_kit_core.secret_version_grants import (
    ResolutionGrant, SecretVersionResolutionGrant, resolution_grant_key,
    secret_material_commitment, request_intent_commitment,
)
from control_plane_kit_core.types import Protocol, RuntimeKind
from control_plane_kit_core.verification import (
    VerificationCompleted,
    VerificationOutcome,
)


_MAX_TEXT = 512
_MAX_EVIDENCE_FIELDS = 32
_MAX_EVIDENCE_DEPTH = 4
_MAX_EVIDENCE_ITEMS = 32
_REGISTRY = re.compile(r"^[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?$")
_REPOSITORY_PART = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_MAX_REPOSITORY_LENGTH = 255
_GATEWAY_TARGET_PART = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_GATEWAY_ENVIRONMENT_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_GATEWAY_HOST = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


class RuntimeEffectKind(StrEnum):
    """Closed runtime-effect intents interpreters can execute."""

    REALIZE_ACTIVITY = "realize-activity"
    CONFIGURATION_ACTIVITY_V1 = "configuration-activity.v1"


class ConfigurationCleanupCapacityError(RuntimeEffectContractError):
    """A valid whole cleanup selection cannot fit every durable result."""


@dataclass(frozen=True, order=True)
class ImagePullAuthority:
    """Secret-free authority reference for pulling an OCI image."""

    registry: str
    repository: str | None
    credential_reference: CredentialReference

    def __post_init__(self) -> None:
        _validate_registry_scope(self.registry)
        if self.repository is not None:
            _validate_repository_scope(self.repository)
        reference = self.credential_reference
        if isinstance(reference, str):
            try:
                reference = CredentialReference(reference)
            except SecretResolutionError as error:
                raise RuntimeEffectContractError(
                    "image pull authority credential_reference is malformed"
                ) from error
        if not isinstance(reference, CredentialReference):
            raise RuntimeEffectContractError(
                "image pull authority credential_reference must be CredentialReference"
            )
        object.__setattr__(self, "credential_reference", reference)

    def permits(self, image: OciImageReference) -> bool:
        """Return whether this authority scope covers an immutable image reference."""

        if not isinstance(image, OciImageReference):
            raise RuntimeEffectContractError("image pull authority requires OCI image")
        if image.registry != self.registry:
            return False
        if self.repository is None:
            return True
        return image.repository == self.repository or image.repository.startswith(
            f"{self.repository}/"
        )

    def descriptor(self) -> dict[str, object]:
        return {
            "registry": self.registry,
            "repository": self.repository,
            "credential_reference": self.credential_reference.reference_id,
        }


class ImagePullAuthorityCodec:
    """Strict codec for secret-free image pull authority references."""

    def encode(self, authority: ImagePullAuthority) -> dict[str, object]:
        if not isinstance(authority, ImagePullAuthority):
            raise RuntimeEffectContractError("encode requires ImagePullAuthority")
        return authority.descriptor()

    def decode(self, descriptor: Mapping[str, object]) -> ImagePullAuthority:
        mapping = _authority_mapping(descriptor, "image pull authority")
        _require_authority_keys(mapping, _IMAGE_PULL_AUTHORITY_KEYS)
        credential = mapping.get("credential_reference")
        if not isinstance(credential, str):
            raise RuntimeEffectContractError("credential_reference must be text")
        return ImagePullAuthority(
            registry=_authority_text(mapping, "registry"),
            repository=_authority_optional_text(mapping, "repository"),
            credential_reference=CredentialReference(credential),
        )


@dataclass(frozen=True)
class RuntimeEffectSource:
    """Pinned durable source identities for one runtime effect."""

    workspace_id: str
    request_id: str
    run_id: RunId
    plan_id: str
    base_graph_id: str
    desired_graph_id: str
    intent_event_id: str

    def __post_init__(self) -> None:
        for value, name in (
            (self.workspace_id, "workspace_id"),
            (self.request_id, "request_id"),
            (self.plan_id, "plan_id"),
            (self.base_graph_id, "base_graph_id"),
            (self.desired_graph_id, "desired_graph_id"),
            (self.intent_event_id, "intent_event_id"),
        ):
            _required_text(value, name)
        if type(self.run_id) is not RunId:
            raise RuntimeEffectContractError("run_id must be RunId")

    def descriptor(self) -> dict[str, str]:
        return {
            "workspace_id": self.workspace_id,
            "request_id": self.request_id,
            "run_id": self.run_id.value,
            "plan_id": self.plan_id,
            "base_graph_id": self.base_graph_id,
            "desired_graph_id": self.desired_graph_id,
            "intent_event_id": self.intent_event_id,
        }

    @classmethod
    def from_descriptor(cls, value: Mapping[str, object]) -> "RuntimeEffectSource":
        _require_keys(value, _SOURCE_KEYS, "runtime effect source")
        run_id_text = _text(value, "run_id")
        try:
            run_id = RunId(run_id_text)
        except ValueError:
            run_id = None
        if run_id is None:
            raise RuntimeEffectContractError("run_id is malformed")
        return cls(
            workspace_id=_text(value, "workspace_id"),
            request_id=_text(value, "request_id"),
            run_id=run_id,
            plan_id=_text(value, "plan_id"),
            base_graph_id=_text(value, "base_graph_id"),
            desired_graph_id=_text(value, "desired_graph_id"),
            intent_event_id=_text(value, "intent_event_id"),
        )


@dataclass(frozen=True)
class RuntimeProductMaterial:
    """Pure product material selected from registered descriptor truth."""

    node_id: str
    runtime_id: str
    reference: ProductReference
    product: ContainerServerProduct
    public_environment: tuple[PublicStaticEnvironmentBinding, ...] = ()
    socket_environment: tuple[SocketDerivedEnvironmentBinding, ...] = ()
    pull_authority: ImagePullAuthority | None = None
    runtime_authority_deliveries: tuple[RuntimeAuthorityAccessDelivery, ...] = ()
    secret_selections: tuple[SecretSelection, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "runtime_authority_deliveries",
                           normalize_runtime_authority_deliveries(self.runtime_authority_deliveries))
        _required_text(self.node_id, "node_id")
        _required_text(self.runtime_id, "runtime_id")
        if not isinstance(self.reference, ProductReference):
            raise RuntimeEffectContractError("product reference must be ProductReference")
        if not isinstance(self.product, ContainerServerProduct):
            raise RuntimeEffectContractError("product must be ContainerServerProduct")
        if self.reference.identity != self.product.identity:
            raise RuntimeEffectContractError("product material identity mismatch")
        if self.product.runtime_contract.configuration_requirements:
            raise RuntimeEffectContractError("product material has unresolved configuration requirements")
        object.__setattr__(self, "secret_selections", normalize_secret_selections(
            self.product.runtime_contract.secret_deliveries, self.secret_selections))
        public_environment = tuple(sorted(self.public_environment))
        if not all(
            isinstance(value, PublicStaticEnvironmentBinding)
            for value in public_environment
        ):
            raise RuntimeEffectContractError(
                "runtime product public environment must use public-static bindings"
            )
        public_names = tuple(value.name for value in public_environment)
        if len(set(public_names)) != len(public_names):
            raise RuntimeEffectContractError(
                "runtime product public environment names must be unique"
            )
        socket_environment = tuple(sorted(self.socket_environment))
        if not all(
            isinstance(value, SocketDerivedEnvironmentBinding)
            for value in socket_environment
        ):
            raise RuntimeEffectContractError(
                "runtime product socket environment must use socket-derived bindings"
            )
        names = tuple(value.name for value in socket_environment)
        if len(set(names)) != len(names):
            raise RuntimeEffectContractError(
                "runtime product socket environment names must be unique"
            )
        if self.pull_authority is not None and not isinstance(
            self.pull_authority,
            ImagePullAuthority,
        ):
            raise RuntimeEffectContractError(
                "runtime product pull_authority must be ImagePullAuthority"
            )
        object.__setattr__(self, "public_environment", public_environment)
        object.__setattr__(self, "socket_environment", socket_environment)

    def descriptor(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "runtime_id": self.runtime_id,
            "secret_selections": [value.descriptor() for value in normalize_secret_selections(
                self.product.runtime_contract.secret_deliveries, self.secret_selections)],
            **({"runtime_authority_deliveries": [value.descriptor()
                 for value in self.runtime_authority_deliveries]}
               if self.runtime_authority_deliveries else {}),
            "reference": ProductReferenceCodec().encode(self.reference),
            "product": ContainerServerProductCodec().encode(self.product),
            "public_environment": [
                value.descriptor() for value in self.public_environment
            ],
            "socket_environment": [
                value.descriptor() for value in self.socket_environment
            ],
            "pull_authority": None
            if self.pull_authority is None
            else ImagePullAuthorityCodec().encode(self.pull_authority),
        }

    @classmethod
    def from_descriptor(cls, value: Mapping[str, object]) -> "RuntimeProductMaterial":
        expected_keys = _PRODUCT_MATERIAL_KEYS | {"secret_selections"} | (
            {"runtime_authority_deliveries"} if "runtime_authority_deliveries" in value else set()
        )
        _require_keys(value, expected_keys, "runtime product material")
        deliveries = value.get("runtime_authority_deliveries", [])
        if not isinstance(deliveries, list):
            raise RuntimeEffectContractError("process deliveries must be a list")
        return cls(
            node_id=_text(value, "node_id"),
            runtime_id=_text(value, "runtime_id"),
            secret_selections=secret_selections_from_descriptor(value.get("secret_selections")),
            reference=ProductReferenceCodec().decode(
                _mapping(value, "reference", "runtime product material")
            ),
            product=ContainerServerProductCodec().decode(
                _mapping(value, "product", "runtime product material")
            ),
            public_environment=_public_environment(
                value.get("public_environment"),
                "runtime product material",
            ),
            socket_environment=_socket_environment(
                value.get("socket_environment"),
                "runtime product material",
            ),
            pull_authority=_pull_authority(value.get("pull_authority")),
            runtime_authority_deliveries=tuple(
                RuntimeAuthorityAccessDeliveryCodec().decode(delivery) for delivery in deliveries
            ),
        )


_RETAINED_IMAGE_PROFILE = "docker.retained-image-predecessor.v1"
_RETAINED_IMAGE_FIELDS = frozenset({
    "profile", "prior_reference", "prior_image_digest", "prior_request_fingerprint",
    "current_realization_fingerprint", "binding_fingerprint",
})


@dataclass(frozen=True)
class RetainedImagePredecessor:
    """Correlate an approved image pair with prior installed evidence. Grants no authority."""

    prior_reference: ProductReference
    prior_image_digest: str
    prior_request_fingerprint: str
    current_realization_fingerprint: str
    binding_fingerprint: str

    def __post_init__(self):
        if (type(self.prior_reference) is not ProductReference or type(self.prior_image_digest) is not str
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.prior_image_digest)
                or any(type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value) for value in (
                    self.prior_request_fingerprint, self.current_realization_fingerprint, self.binding_fingerprint))):
            raise RuntimeEffectContractError("retained image predecessor is malformed")

    def descriptor(self):
        self.__post_init__()
        return {
            "profile": _RETAINED_IMAGE_PROFILE,
            "prior_reference": self.prior_reference.descriptor(),
            "prior_image_digest": self.prior_image_digest,
            "prior_request_fingerprint": self.prior_request_fingerprint,
            "current_realization_fingerprint": self.current_realization_fingerprint,
            "binding_fingerprint": self.binding_fingerprint,
        }

    @classmethod
    def from_descriptor(cls, value):
        _require_keys(value, _RETAINED_IMAGE_FIELDS, "retained image predecessor")
        if type(value["profile"]) is not str or value["profile"] != _RETAINED_IMAGE_PROFILE:
            raise RuntimeEffectContractError("retained image predecessor profile is malformed")
        try:
            prior = ProductReferenceCodec().decode(_mapping(value, "prior_reference", "retained image predecessor"))
        except (TypeError, ValueError, KeyError):
            prior = None
        if prior is None:
            raise RuntimeEffectContractError("retained image predecessor reference is malformed")
        return cls(prior, value["prior_image_digest"], value["prior_request_fingerprint"],
            value["current_realization_fingerprint"], value["binding_fingerprint"])

    @classmethod
    def for_materials(cls, *, workspace_id, plan_id, base_graph_id, desired_graph_id, authority_ref,
                      previous, desired, prior_request_fingerprint, current_realization_fingerprint):
        if type(previous) is not RuntimeProductMaterial or type(desired) is not RuntimeProductMaterial:
            raise RuntimeEffectContractError("retained image predecessor requires exact materials")
        old_product, new_product = previous.product, desired.product
        # Preserve tag, platforms, concrete runtime configuration, selected secrets,
        # process access, and instance environment. Build provenance follows the image.
        changed_image = replace(old_product.image, digest=new_product.image.digest,
            provenance=new_product.image.provenance)
        changed_product = replace(old_product, identity=new_product.identity, image=changed_image)
        if replace(previous, reference=desired.reference, product=changed_product) != desired:
            raise RuntimeEffectContractError("retained image predecessor material changed")
        digest = _retained_image_binding(workspace_id, plan_id, base_graph_id, desired_graph_id,
            authority_ref, desired, previous.reference, old_product.image.digest,
            prior_request_fingerprint, current_realization_fingerprint)
        return cls(previous.reference, old_product.image.digest, prior_request_fingerprint,
            current_realization_fingerprint, digest)


def _retained_image_binding(workspace_id, plan_id, base_graph_id, desired_graph_id,
                            authority_ref, desired, prior_reference, prior_image_digest,
                            prior_request_fingerprint, current_realization_fingerprint):
    if any(type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value)
           for value in (prior_request_fingerprint, current_realization_fingerprint)):
        raise RuntimeEffectContractError("retained image predecessor receipt is malformed")
    for value in (workspace_id, plan_id, base_graph_id, desired_graph_id):
        _required_text(value, "retained image plan coordinate")
    old, new = prior_reference.identity, desired.reference.identity
    if (type(authority_ref) is not RuntimeAuthorityReference or base_graph_id == desired_graph_id
            or (old.namespace, old.name) != (new.namespace, new.name)
            or old.contract_revision == new.contract_revision
            or prior_reference.descriptor_sha256 == desired.reference.descriptor_sha256
            or prior_image_digest == desired.product.image.digest
            or any(access.authority_ref != authority_ref for access in desired.runtime_authority_deliveries)
            or any(type(selection) is not SecretVersionSelection for selection in desired.secret_selections)):
        raise RuntimeEffectContractError("retained image pair or authority does not match")
    # The material is an input to a commitment. Its file contents, references,
    # and environment are never included in the predecessor descriptor.
    body = {
        "profile": _RETAINED_IMAGE_PROFILE, "workspace_id": workspace_id, "plan_id": plan_id,
        "base_graph_id": base_graph_id, "desired_graph_id": desired_graph_id,
        "authority_ref": authority_ref.descriptor(), "desired_material": desired.descriptor(),
        "prior_reference": prior_reference.descriptor(), "prior_image_digest": prior_image_digest,
        "prior_request_fingerprint": prior_request_fingerprint,
        "current_realization_fingerprint": current_realization_fingerprint,
    }
    return sha256(rfc8785.dumps(body)).hexdigest()


def _validate_retained_image_predecessor(effect):
    binding = effect.retained_image_predecessor
    if binding is None:
        return
    if (type(binding) is not RetainedImagePredecessor or effect.kind is not RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1
            or effect.runtime_kind is not RuntimeKind.DOCKER
            or type(effect.operation) is not ReconcileNode or len(effect.products) != 1
            or effect.operation.target.node_id != effect.products[0].node_id):
        raise RuntimeEffectContractError("retained image predecessor requires an exact Docker reconciliation")
    binding.__post_init__()
    source = effect.source
    expected = _retained_image_binding(source.workspace_id, source.plan_id, source.base_graph_id,
        source.desired_graph_id, effect.authority_ref, effect.products[0],
        binding.prior_reference, binding.prior_image_digest,
        binding.prior_request_fingerprint, binding.current_realization_fingerprint)
    if expected != binding.binding_fingerprint:
        raise RuntimeEffectContractError("retained image predecessor does not match the approved pair")


_CONFIGURATION_PREDECESSOR_PROFILE = "docker.configuration-predecessor.v1"


@dataclass(frozen=True)
class ConfigurationPredecessor:
    """The accepted incumbent and its allocations. Carries no resolution grants."""

    previous: RuntimeProductMaterial
    previous_instances: ConfigurationInstanceSelection
    prior_request_fingerprint: str
    current_realization_fingerprint: str
    binding_fingerprint: str

    def __post_init__(self):
        if type(self.previous) is not RuntimeProductMaterial or type(self.previous_instances) is not ConfigurationInstanceSelection:
            raise RuntimeEffectContractError("configuration predecessor requires exact incumbent material")
        for digest in (self.prior_request_fingerprint, self.current_realization_fingerprint, self.binding_fingerprint):
            if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise RuntimeEffectContractError("configuration predecessor fingerprint is malformed")

    def descriptor(self):
        return {
            "profile": _CONFIGURATION_PREDECESSOR_PROFILE,
            "previous": self.previous.descriptor(),
            "previous_instances": ConfigurationInstanceSelectionCodec().encode(self.previous_instances),
            "prior_request_fingerprint": self.prior_request_fingerprint,
            "current_realization_fingerprint": self.current_realization_fingerprint,
            "binding_fingerprint": self.binding_fingerprint,
        }

    @classmethod
    def from_descriptor(cls, value):
        _require_keys(value, {"profile", "previous", "previous_instances", "prior_request_fingerprint",
                              "current_realization_fingerprint", "binding_fingerprint"}, "configuration predecessor")
        if value["profile"] == _FIRST_BINDING_PROFILE:
            return FirstBindingPredecessor.from_descriptor(value)
        if value["profile"] != _CONFIGURATION_PREDECESSOR_PROFILE:
            raise RuntimeEffectContractError("unknown configuration predecessor profile")
        return cls(RuntimeProductMaterial.from_descriptor(_mapping(value, "previous", "configuration predecessor")),
                   ConfigurationInstanceSelectionCodec().decode(value["previous_instances"]),
                   value["prior_request_fingerprint"], value["current_realization_fingerprint"], value["binding_fingerprint"])

    @classmethod
    def for_materials(cls, *, workspace_id, plan_id, base_graph_id, desired_graph_id, authority_ref,
                      previous, desired, previous_instances, desired_instances,
                      prior_request_fingerprint, current_realization_fingerprint):
        if (type(previous) is not RuntimeProductMaterial or type(desired) is not RuntimeProductMaterial
                or type(authority_ref) is not RuntimeAuthorityReference or base_graph_id == desired_graph_id):
            raise RuntimeEffectContractError("configuration predecessor has no approved graph pair")
        for text in (workspace_id, plan_id, base_graph_id, desired_graph_id):
            _required_text(text, "configuration predecessor source")
        edited = _require_configuration_successor(previous, desired)
        for material, instances in ((previous, previous_instances), (desired, desired_instances)):
            _validate_configuration_effect(RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1,
                ReconcileNode(NodeTarget(material.node_id)), workspace_id, (material,),
                material.runtime_authority_deliveries, instances)
            if any(access.authority_ref != authority_ref for access in material.runtime_authority_deliveries):
                raise RuntimeEffectContractError("configuration predecessor runtime authority changed")
        if edited is not None:
            # The material checks above already bind every slot and digest.
            # Only the edited slot can acquire a fresh allocation.
            for old_ref, new_ref in zip(previous_instances.instances, desired_instances.instances, strict=True):
                if old_ref.artifact_id == edited.artifact_id:
                    if old_ref.allocation_id == new_ref.allocation_id:
                        raise RuntimeEffectContractError("updated configuration needs a fresh allocation")
                elif old_ref != new_ref:
                    raise RuntimeEffectContractError("unchanged configuration must retain its allocation")
        elif previous.product.runtime_contract.lifecycle.data or previous.product == desired.product:
            if previous_instances != desired_instances:
                raise RuntimeEffectContractError("credential rotation cannot change file allocations")
        elif not set(previous_instances.instances) < set(desired_instances.instances):
            raise RuntimeEffectContractError("configuration replacement must preserve all accepted file allocations")
        document = {
            "profile": _CONFIGURATION_PREDECESSOR_PROFILE,
            "workspace_id": workspace_id, "plan_id": plan_id, "base_graph_id": base_graph_id,
            "desired_graph_id": desired_graph_id, "authority_ref": authority_ref.descriptor(),
            "previous": previous.descriptor(), "desired": desired.descriptor(),
            "previous_instances": ConfigurationInstanceSelectionCodec().encode(previous_instances),
            "desired_instances": ConfigurationInstanceSelectionCodec().encode(desired_instances),
            "prior_request_fingerprint": prior_request_fingerprint,
            "current_realization_fingerprint": current_realization_fingerprint,
        }
        return cls(previous, previous_instances, prior_request_fingerprint, current_realization_fingerprint,
                   sha256(rfc8785.dumps(document)).hexdigest())


def _require_configuration_successor(previous, desired):
    old, new = previous.product, desired.product
    left, right = old.runtime_contract, new.runtime_contract
    if left.lifecycle.data or right.lifecycle.data:
        retained_ids = {mount.resource_id for mount in left.retained_data_mounts}
        if (not retained_ids
                or left.lifecycle != ResourceLifecycle.owned_with_retained_data(*retained_ids)
                or replace(previous, secret_selections=desired.secret_selections) != desired
                or not single_access_file_rotation(left.secret_deliveries, previous.secret_selections, desired.secret_selections)):
            raise RuntimeEffectContractError("retained data replacement requires the same mounts and a single credential change")
        return
    if (replace(previous, secret_selections=desired.secret_selections) == desired
            and paired_access_input_rotation(left.secret_deliveries, previous.secret_selections, desired.secret_selections)):
        return
    edit = single_file_content_edit(left.configuration_artifacts, right.configuration_artifacts)
    if edit is not None:
        from control_plane_kit_core.http_verification_sample_installation import HTTP_VERIFICATION_SAMPLES_CONFIGURATION_ENVIRONMENT
        from control_plane_kit_core.wrapper_configuration import WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT
        unchanged = replace(right, configuration_artifacts=left.configuration_artifacts)
        protected = {WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT, HTTP_VERIFICATION_SAMPLES_CONFIGURATION_ENVIRONMENT}
        if (left.lifecycle != OWNED_EPHEMERAL or left.gateway_transit is not None
                or replace(desired, product=replace(new, runtime_contract=unchanged)) != previous
                or any(v.name in protected and v.value == edit.target_path
                       for v in previous.public_environment + previous.socket_environment)):
            raise RuntimeEffectContractError("file edit changes protected or unrelated material")
        return edit
    if previous.reference != desired.reference:
        if (old.identity.namespace != new.identity.namespace or old.identity.name != new.identity.name
                or old.identity.contract_revision >= new.identity.contract_revision
                or previous.reference.descriptor_sha256 == desired.reference.descriptor_sha256):
            raise RuntimeEffectContractError("configuration successor is not a revision of the same product")
    if (not set(left.configuration_artifacts).issubset(right.configuration_artifacts)
            or len(right.configuration_artifacts) != len(left.configuration_artifacts) + 1
            or not set(previous.public_environment).issubset(desired.public_environment)
            or not set(left.public_environment).issubset(right.public_environment)):
        raise RuntimeEffectContractError("configuration successor must preserve existing files and public bindings")
    allowed_contract = replace(left, configuration_artifacts=right.configuration_artifacts,
                               public_environment=right.public_environment)
    allowed_product = replace(old, identity=new.identity, runtime_contract=allowed_contract)
    if replace(previous, reference=desired.reference, product=allowed_product,
               public_environment=desired.public_environment, secret_selections=desired.secret_selections) != desired:
        raise RuntimeEffectContractError("configuration successor changes unrelated runtime material")
    rotated = [(a, b) for a, b in zip(previous.secret_selections, desired.secret_selections) if a != b]
    if (len(previous.secret_selections) != len(desired.secret_selections)
            or any(type(s) is not SecretVersionSelection for s in (*previous.secret_selections, *desired.secret_selections))
            or len(rotated) > 1):
        raise RuntimeEffectContractError("configuration replacement requires stable pinned deliveries")
    for old_selection, new_selection in rotated:
        uses = [d for d in left.secret_deliveries
                if (d.reference, getattr(d, "intent", None)) == (old_selection.reference, old_selection.intent)]
        if (replace(old_selection, version_id=new_selection.version_id) != new_selection
                or len(uses) != 1 or type(uses[0]) is not SecretFileDelivery):
            raise RuntimeEffectContractError("configuration replacement may rotate only the same pinned file")


@dataclass(frozen=True)
class FirstBindingPredecessor:
    """Evidence for one side of the approved first-receiver pair."""

    previous: RuntimeProductMaterial
    previous_instances: ConfigurationInstanceSelection | None
    prior_request_fingerprint: str
    current_realization_fingerprint: str
    binding_fingerprint: str

    def __post_init__(self):
        if type(self.previous) is not RuntimeProductMaterial:
            raise RuntimeEffectContractError("missing first binding predecessor")
        configured = bool(self.previous.product.runtime_contract.configuration_artifacts)
        if (configured and type(self.previous_instances) is not ConfigurationInstanceSelection
                or not configured and self.previous_instances is not None):
            raise RuntimeEffectContractError("first binding predecessor selection mismatch")
        for digest in (self.prior_request_fingerprint, self.current_realization_fingerprint, self.binding_fingerprint):
            if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise RuntimeEffectContractError("first binding fingerprint is malformed")

    def descriptor(self):
        return {"profile": _FIRST_BINDING_PROFILE, "previous": self.previous.descriptor(),
                "previous_instances": _optional_selection(self.previous_instances),
                "prior_request_fingerprint": self.prior_request_fingerprint,
                "current_realization_fingerprint": self.current_realization_fingerprint,
                "binding_fingerprint": self.binding_fingerprint}

    @classmethod
    def from_descriptor(cls, value):
        _require_keys(value, {"profile", "previous", "previous_instances", "prior_request_fingerprint",
                              "current_realization_fingerprint", "binding_fingerprint"}, "first binding")
        if value["profile"] != _FIRST_BINDING_PROFILE:
            raise RuntimeEffectContractError("unknown first binding profile")
        selection = value["previous_instances"]
        return cls(RuntimeProductMaterial.from_descriptor(_mapping(value, "previous", "first binding")),
                   None if selection is None else ConfigurationInstanceSelectionCodec().decode(selection),
                   value["prior_request_fingerprint"], value["current_realization_fingerprint"], value["binding_fingerprint"])

    @classmethod
    def for_materials(cls, *, workspace_id, plan_id, base_graph_id, desired_graph_id, authority_ref,
                      previous, desired, previous_instances, desired_instances,
                      prior_request_fingerprint, current_realization_fingerprint):
        if (type(previous) is not RuntimeProductMaterial or type(desired) is not RuntimeProductMaterial
                or type(authority_ref) is not RuntimeAuthorityReference or base_graph_id == desired_graph_id):
            raise RuntimeEffectContractError("first binding needs the approved graph pair")
        for text in (workspace_id, plan_id, base_graph_id, desired_graph_id):
            _required_text(text, "first binding source")
        for material, selection in ((previous, previous_instances), (desired, desired_instances)):
            contract = material.product.runtime_contract
            if (material.runtime_authority_deliveries or contract.secret_deliveries or material.secret_selections
                    or contract.lifecycle != OWNED_EPHEMERAL or contract.retained_data_mounts):
                raise RuntimeEffectContractError("unexpected first binding access")
            if material is previous and selection is None and not contract.configuration_artifacts:
                continue
            _validate_configuration_effect(RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1,
                ReconcileNode(NodeTarget(material.node_id)), workspace_id, (material,), (), selection)
        try:
            valid = _first_binding_change(workspace_id, previous, desired, previous_instances, desired_instances)
        except (AttributeError, KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise RuntimeEffectContractError("invalid first binding transition")
        document = {"profile": _FIRST_BINDING_PROFILE,
            "workspace_id": workspace_id, "plan_id": plan_id, "base_graph_id": base_graph_id,
            "desired_graph_id": desired_graph_id, "authority_ref": authority_ref.descriptor(),
            "previous": previous.descriptor(), "desired": desired.descriptor(),
            "previous_instances": _optional_selection(previous_instances),
            "desired_instances": _optional_selection(desired_instances),
            "prior_request_fingerprint": prior_request_fingerprint,
            "current_realization_fingerprint": current_realization_fingerprint}
        return cls(previous, previous_instances, prior_request_fingerprint, current_realization_fingerprint,
                   sha256(rfc8785.dumps(document)).hexdigest())


_FIRST_BINDING_PROFILE = "docker.first-binding-predecessor.v1"


def _optional_selection(selection):
    return None if selection is None else ConfigurationInstanceSelectionCodec().encode(selection)


def _first_binding_change(workspace_id, previous, desired, accepted, proposed):
    from control_plane_kit_core.receiver_configuration import ReceiverNodeControlConfigurationCodec
    from control_plane_kit_core.receiver_management_routes import ReceiverManagementRoutesCodec
    from control_plane_kit_core.wrapper_configuration import WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT as key

    from control_plane_kit_core.capabilities import CapabilityName
    from control_plane_kit_core.node_control import NodeHealthReadKind

    old, new = previous.product, desired.product
    left, right = old.runtime_contract, new.runtime_contract
    scope = workspace_id, previous.runtime_id, previous.node_id
    if ((old.identity.namespace, old.identity.name, old.image.registry, old.image.repository, old.product_family)
            != (new.identity.namespace, new.identity.name, new.image.registry, new.image.repository, new.product_family)
            or new.identity.contract_revision < old.identity.contract_revision):
        return False
    if accepted is not None:
        edited = single_file_content_edit(left.configuration_artifacts, right.configuration_artifacts)
        if (previous.reference != desired.reference or old.image != new.image or edited is None or left.gateway_transit is None
                or replace(right, configuration_artifacts=left.configuration_artifacts) != left
                or replace(desired, product=replace(new, runtime_contract=left)) != previous):
            return False
        original, = (f for f in left.configuration_artifacts if f.artifact_id == edited.artifact_id)
        codec = ReceiverManagementRoutesCodec()
        before, after = (codec.decode_bytes(f.content.encode()) for f in (original, edited))
        gateway = before.gateway_target
        extra, = (r for r in after.targets if r not in before.targets)
        unchanged = lambda refs: tuple(r for r in refs.instances if r.artifact_id != edited.artifact_id)
        return ((gateway.workspace_id.value, gateway.runtime_id.value, gateway.node_id.value) == scope
                and gateway == after.gateway_target
                and tuple(r for r in after.targets if r != extra) == before.targets
                and all(r.target.node_id != extra.target.node_id for r in before.targets)
                and unchanged(accepted) == unchanged(proposed)
                and not ({r.allocation_id for r in accepted.instances}
                         & {r.allocation_id for r in proposed.instances if r.artifact_id == edited.artifact_id}))
    artifact, = right.configuration_artifacts
    receiver = ReceiverNodeControlConfigurationCodec().decode_bytes(artifact.content.encode())
    target = receiver.target
    remaining = tuple(item for item in desired.public_environment if item.name != key)
    return ((target.workspace_id.value, target.runtime_id.value, target.node_id.value) == scope
            and not receiver.declaration.surface.variables
            and set(receiver.declaration.surface.health_reads) == {NodeHealthReadKind.LIVENESS, NodeHealthReadKind.READINESS}
            and target.provider_socket_name == receiver.declaration.surface.provider_socket_name
            and set(right.capabilities) == set(left.capabilities) | {CapabilityName.HEALTH_CHECKABLE, CapabilityName.NODE_CONTROLLABLE}
            and not right.verification.checks and old.image.platforms == new.image.platforms
            and tuple(item for item in right.public_environment if item.name != key) == left.public_environment
            and not left.configuration_artifacts and not left.control_surfaces and left.gateway_transit is None
            and right.control_surfaces == (receiver.declaration.surface,)
            and [item.value for item in desired.public_environment if item.name == key] == [artifact.target_path]
            and replace(right, public_environment=left.public_environment, configuration_artifacts=(),
                        control_surfaces=(), verification=left.verification, capabilities=left.capabilities) == left
            and replace(desired, public_environment=remaining, product=old, reference=previous.reference) == previous
            and new.identity.contract_revision > old.identity.contract_revision and old.image.digest != new.image.digest)


def _validate_configuration_predecessor(effect):
    binding = effect.configuration_predecessor
    if binding is None:
        return
    if (type(binding) not in (ConfigurationPredecessor, FirstBindingPredecessor) or effect.retained_image_predecessor is not None
            or effect.kind is not RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1 or effect.runtime_kind is not RuntimeKind.DOCKER
            or type(effect.operation) is not ReconcileNode or len(effect.products) != 1
            or effect.operation.target.node_id != effect.products[0].node_id):
        raise RuntimeEffectContractError("configuration predecessor requires a single Docker reconciliation")
    source = effect.source
    expected = type(binding).for_materials(workspace_id=source.workspace_id, plan_id=source.plan_id,
        base_graph_id=source.base_graph_id, desired_graph_id=source.desired_graph_id, authority_ref=effect.authority_ref,
        previous=binding.previous, desired=effect.products[0], previous_instances=binding.previous_instances,
        desired_instances=effect.configuration_instances, prior_request_fingerprint=binding.prior_request_fingerprint,
        current_realization_fingerprint=binding.current_realization_fingerprint)
    if binding != expected:
        raise RuntimeEffectContractError("configuration predecessor does not match the approved pair")


@dataclass(frozen=True, order=True)
class GatewayTargetId:
    """Stable target identity derived from node id x provider socket."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value:
            raise RuntimeEffectContractError("gateway target id must be text")
        _reject_gateway_secret_text(self.value, "gateway target id")
        parts = self.value.split(".")
        if len(parts) != 2 or any(
            not _GATEWAY_TARGET_PART.fullmatch(part) for part in parts
        ):
            raise RuntimeEffectContractError(
                "gateway target id must be node_id.provider_socket"
            )


@dataclass(frozen=True)
class GatewayHttpTarget:
    """Secret-free runtime-private HTTP target for gateway probe dispatch."""

    target_id: GatewayTargetId
    node_id: str
    provider_socket: str
    url: str
    source_edges: tuple[str, ...] = ()
    protocol: Protocol = Protocol.HTTP

    def __post_init__(self) -> None:
        _validate_gateway_identity(self.node_id, "gateway target node id")
        _validate_gateway_identity(
            self.provider_socket,
            "gateway target provider socket",
        )
        _validate_gateway_target_id(self.target_id, self.node_id, self.provider_socket)
        if self.protocol != Protocol.HTTP:
            raise RuntimeEffectContractError("gateway HTTP target protocol is invalid")
        _validate_gateway_url(self.url)
        source_edges = _gateway_source_edges(self.source_edges)
        object.__setattr__(self, "source_edges", source_edges)

    def descriptor(self) -> dict[str, object]:
        return {
            "kind": "http",
            "target_id": self.target_id.value,
            "node_id": self.node_id,
            "provider_socket": self.provider_socket,
            "protocol": self.protocol.descriptor(),
            "url": self.url,
            "source_edges": list(self.source_edges),
        }


@dataclass(frozen=True)
class GatewayPostgresTarget:
    """Secret-free runtime-private Postgres target for semantic probes."""

    target_id: GatewayTargetId
    node_id: str
    provider_socket: str
    host: str
    port: int
    database: str | None = None
    username: str | None = None
    password_environment: str | None = None
    source_edges: tuple[str, ...] = ()
    protocol: Protocol = Protocol.POSTGRES

    def __post_init__(self) -> None:
        _validate_gateway_identity(self.node_id, "gateway target node id")
        _validate_gateway_identity(
            self.provider_socket,
            "gateway target provider socket",
        )
        _validate_gateway_target_id(self.target_id, self.node_id, self.provider_socket)
        if self.protocol != Protocol.POSTGRES:
            raise RuntimeEffectContractError(
                "gateway Postgres target protocol is invalid"
            )
        _validate_gateway_host(self.host)
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise RuntimeEffectContractError("gateway target port is invalid")
        if self.database is not None:
            _validate_gateway_identity(self.database, "gateway target database")
        if self.username is not None:
            _validate_gateway_identity(self.username, "gateway target username")
        if self.password_environment is not None:
            _validate_gateway_environment_name(
                self.password_environment,
                "gateway target password environment",
            )
        source_edges = _gateway_source_edges(self.source_edges)
        object.__setattr__(self, "source_edges", source_edges)

    def descriptor(self) -> dict[str, object]:
        return {
            "kind": "postgres",
            "target_id": self.target_id.value,
            "node_id": self.node_id,
            "provider_socket": self.provider_socket,
            "protocol": self.protocol.descriptor(),
            "host": self.host,
            "port": self.port,
            "database": self.database,
            "username": self.username,
            "password_environment": self.password_environment,
            "source_edges": list(self.source_edges),
        }


GatewayTarget = GatewayHttpTarget | GatewayPostgresTarget


@dataclass(frozen=True)
class GatewayTargetMap:
    """Closed graph-derived target material for a local runtime-island gateway."""

    targets: tuple[GatewayTarget, ...] = ()

    def __post_init__(self) -> None:
        targets = tuple(sorted(self.targets, key=lambda value: value.target_id.value))
        if len(targets) > _MAX_EVIDENCE_ITEMS:
            raise RuntimeEffectContractError("gateway target map has too many targets")
        if not all(
            isinstance(value, (GatewayHttpTarget, GatewayPostgresTarget))
            for value in targets
        ):
            raise RuntimeEffectContractError("gateway target map contains unknown target")
        target_ids = tuple(value.target_id for value in targets)
        if len(set(target_ids)) != len(target_ids):
            raise RuntimeEffectContractError("gateway target ids must be unique")
        object.__setattr__(self, "targets", targets)

    def descriptor(self) -> dict[str, object]:
        return {"targets": [value.descriptor() for value in self.targets]}


class GatewayTargetMapCodec:
    """Strict codec for local gateway target-map material."""

    def encode(self, target_map: GatewayTargetMap) -> dict[str, object]:
        if not isinstance(target_map, GatewayTargetMap):
            raise RuntimeEffectContractError("encode requires GatewayTargetMap")
        return target_map.descriptor()

    def decode(self, descriptor: Mapping[str, object]) -> GatewayTargetMap:
        _require_keys(descriptor, _GATEWAY_TARGET_MAP_KEYS, "gateway target map")
        targets = descriptor["targets"]
        if not isinstance(targets, list):
            raise RuntimeEffectContractError("gateway target map targets must be a list")
        return GatewayTargetMap(
            tuple(_gateway_target_from_descriptor(item) for item in targets)
        )


@dataclass(frozen=True)
class RuntimeEffectRequest:
    """Pure request operations hands to a runtime interpreter."""

    effect_id: str
    kind: RuntimeEffectKind
    runtime_kind: RuntimeKind
    source: RuntimeEffectSource
    activity_id: ActivityId
    operation: ActivityOperation
    authority_ref: RuntimeAuthorityReference | None = None
    authority_deliveries: tuple[RuntimeAuthorityAccessDelivery, ...] = ()
    secret_resolution_grants: tuple[ResolutionGrant, ...] = field(
        default=(),
        repr=False,
    )
    products: tuple[RuntimeProductMaterial, ...] = ()
    configuration_instances: ConfigurationInstanceSelection | None = None
    retained_image_predecessor: RetainedImagePredecessor | None = None
    configuration_predecessor: ConfigurationPredecessor | FirstBindingPredecessor | None = None

    def __post_init__(self) -> None:
        _required_text(self.effect_id, "effect_id")
        if not isinstance(self.source, RuntimeEffectSource):
            raise RuntimeEffectContractError("runtime effect source is malformed")
        if (
            type(self.effect_id) is not str
            or type(self.source.intent_event_id) is not str
            or self.effect_id != self.source.intent_event_id
            or "\x00" in self.effect_id
        ):
            raise RuntimeEffectContractError(
                "runtime effect identity must match intent event identity"
            )
        if any(
            0xD800 <= ord(character) <= 0xDFFF
            for character in self.effect_id
        ):
            raise RuntimeEffectContractError(
                "runtime effect identity must match intent event identity"
            )
        if not isinstance(self.kind, RuntimeEffectKind):
            raise RuntimeEffectContractError("runtime effect kind must be closed")
        if not isinstance(self.runtime_kind, RuntimeKind):
            raise RuntimeEffectContractError("runtime kind must be RuntimeKind")
        if self.authority_ref is not None and not isinstance(
            self.authority_ref,
            RuntimeAuthorityReference,
        ):
            raise RuntimeEffectContractError(
                "runtime authority reference must be RuntimeAuthorityReference"
            )
        authority_deliveries = tuple(sorted(self.authority_deliveries))
        if not all(
            isinstance(value, RuntimeAuthorityAccessDelivery)
            for value in authority_deliveries
        ):
            raise RuntimeEffectContractError(
                "runtime authority deliveries must be RuntimeAuthorityAccessDelivery"
            )
        authority_refs = tuple(
            value.authority_ref for value in authority_deliveries
        )
        if len(set(authority_refs)) != len(authority_refs):
            raise RuntimeEffectContractError(
                "runtime authority deliveries must be unique by authority reference"
            )
        if self.authority_ref is None and authority_deliveries:
            raise RuntimeEffectContractError(
                "runtime authority deliveries require runtime authority reference"
            )
        if self.authority_ref is not None:
            for delivery in authority_deliveries:
                if delivery.authority_ref != self.authority_ref:
                    raise RuntimeEffectContractError(
                        "runtime authority delivery reference must match request authority"
                    )
        object.__setattr__(self, "authority_deliveries", authority_deliveries)
        if not isinstance(self.activity_id, ActivityId):
            raise RuntimeEffectContractError("activity_id must be ActivityId")
        if isinstance(self.operation, ReviewChange):
            raise RuntimeEffectContractError(
                "review work cannot cross the runtime effect boundary"
            )
        try:
            activity_operation_descriptor(self.operation)
        except Exception as error:
            raise RuntimeEffectContractError("activity operation is malformed") from error
        products = tuple(sorted(self.products, key=lambda value: value.node_id))
        if not all(isinstance(value, RuntimeProductMaterial) for value in products):
            raise RuntimeEffectContractError(
                "runtime products must contain RuntimeProductMaterial"
            )
        node_ids = tuple(value.node_id for value in products)
        if len(set(node_ids)) != len(node_ids):
            raise RuntimeEffectContractError("runtime product node ids must be unique")
        object.__setattr__(self, "products", products)
        _validate_runtime_authority_recipient(
            self.operation, self.authority_ref, self.authority_deliveries, products
        )
        _validate_configuration_effect(
            self.kind, self.operation, self.source.workspace_id, products,
            self.authority_deliveries, self.configuration_instances,
        )
        _validate_selected_target_material(self.operation, self.products)
        _validate_retained_image_predecessor(self)
        _validate_configuration_predecessor(self)
        _validate_resolution_grants(self)

    def descriptor(self) -> dict[str, object]:
        _validate_selected_target_material(self.operation, self.products)
        _validate_retained_image_predecessor(self)
        _validate_configuration_predecessor(self)
        return {
            "effect_id": self.effect_id,
            **({"configuration_predecessor": self.configuration_predecessor.descriptor()}
               if self.configuration_predecessor is not None else {}),
            **({"retained_image_predecessor": self.retained_image_predecessor.descriptor()}
               if self.retained_image_predecessor is not None else {}),
            **({"configuration_instances": ConfigurationInstanceSelectionCodec().encode(self.configuration_instances)}
               if self.configuration_instances is not None else {}),
            "kind": self.kind.value,
            "runtime_kind": self.runtime_kind.value,
            "authority_ref": None
            if self.authority_ref is None
            else self.authority_ref.descriptor(),
            "authority_deliveries": [
                value.descriptor() for value in self.authority_deliveries
            ],
            "source": self.source.descriptor(),
            "activity_id": self.activity_id.value,
            "operation": activity_operation_descriptor(self.operation),
            "products": [value.descriptor() for value in self.products],
        }


def _validate_resolution_grants(request):
    valid = False
    try:
        grants = request.secret_resolution_grants
        if type(grants) is not tuple:
            raise ValueError
        keys = tuple(resolution_grant_key(grant) for grant in grants)
        if len(keys) != len(set(keys)):
            raise RuntimeEffectContractError("runtime secret resolution grants must be unique by role and use")
        consumers = tuple(grant for grant in grants if type(grant) is SecretVersionResolutionGrant)
        if consumers:
            if type(request.operation) not in (StartNode, ReconcileNode) or len(request.products) != 1:
                raise ValueError
            material = request.products[0]
            request_fingerprint = request_intent_commitment(request.descriptor())
            desired_commitment = secret_material_commitment(request.source.workspace_id, material)
            commitments = dict.fromkeys(material.secret_selections, desired_commitment)
            if request.configuration_predecessor is not None:
                if len({grant.authorization_id for grant in consumers}) != len(consumers):
                    raise RuntimeEffectContractError("configuration replacement requires separate version authorizations")
                previous = request.configuration_predecessor.previous
                prior_commitment = secret_material_commitment(request.source.workspace_id, previous)
                for selection in previous.secret_selections:
                    commitments.setdefault(selection, prior_commitment)
            for grant in consumers:
                if (grant.selection not in commitments
                        or grant.operation_id != request.source.request_id
                        or grant.run_id != request.source.run_id.value
                        or grant.activity_id != request.activity_id.value
                        or grant.effect_id != request.effect_id
                        or grant.request_fingerprint != request_fingerprint
                        or grant.selection_fingerprint != commitments[grant.selection]):
                    raise ValueError
        for grant in grants:
            if (grant.workspace_id != request.source.workspace_id
                    or (grant.effect_id is not None and grant.effect_id != request.effect_id)):
                raise ValueError
        valid = True
    except RuntimeEffectContractError:
        raise
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        valid = False
    if not valid:
        raise RuntimeEffectContractError("runtime secret resolution grant is not admitted")
    object.__setattr__(request, "secret_resolution_grants", tuple(sorted(grants, key=resolution_grant_key)))


def _validate_selected_target_material(operation, products):
    """All current byte-delivery requests have one exact, completely selected target."""
    if isinstance(operation, (StartNode, ReconcileNode)) and type(operation) not in (StartNode, ReconcileNode):
        raise RuntimeEffectContractError("runtime target operation must use the exact current variant")
    if type(operation) not in (StartNode, ReconcileNode):
        return
    if len(products) != 1 or type(products[0]) is not RuntimeProductMaterial:
        raise RuntimeEffectContractError("runtime target material is incomplete")
    material = products[0]
    if material.node_id != operation.target.node_id:
        raise RuntimeEffectContractError("runtime target material does not match operation")
    valid = True
    try:
        RuntimeProductMaterial.__post_init__(material)
        valid = all(type(value) is SecretVersionSelection for value in material.secret_selections)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise RuntimeEffectContractError("runtime target requires complete exact secret versions")


def _validate_runtime_authority_recipient(
    operation: object,
    authority_ref: RuntimeAuthorityReference | None,
    deliveries: tuple[RuntimeAuthorityAccessDelivery, ...],
    products: tuple[RuntimeProductMaterial, ...],
) -> None:
    """Bind selected process access to exactly one declared recipient."""
    if not isinstance(operation, (StartNode, ReconcileNode)):
        if deliveries:
            raise RuntimeEffectContractError("operation cannot deliver process authority")
        return
    if not deliveries and not any(product.runtime_authority_deliveries for product in products):
        return
    if len(products) != 1 or products[0].node_id != operation.target.node_id:
        raise RuntimeEffectContractError("process authority requires exact target material")
    if deliveries != products[0].runtime_authority_deliveries:
        raise RuntimeEffectContractError("process authority must match target declaration")
    if authority_ref is None or any(delivery.authority_ref != authority_ref for delivery in deliveries):
        raise RuntimeEffectContractError("process authority must match runtime authority")


@dataclass(frozen=True)
class RuntimeEffectFailure:
    """Bounded interpreter failure evidence with no secret values."""

    code: str
    message: str
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _required_text(self.code, "failure code")
        _bounded_text(self.message, "failure message")
        details = _evidence_mapping(self.details, "failure details")
        object.__setattr__(self, "details", details)

    def descriptor(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class RuntimeEffectResult:
    """Pure result a runtime interpreter returns to operations."""

    effect_id: str
    kind: EffectResultKind
    evidence: Mapping[str, object] = field(default_factory=dict)
    failure: RuntimeEffectFailure | None = None
    observations: tuple[
        RuntimeEndpointObservation | VerificationCompleted, ...
    ] = ()

    @classmethod
    def succeeded(
        cls,
        effect_id: str,
        *,
        evidence: Mapping[str, object] | None = None,
        observations: tuple[
            RuntimeEndpointObservation | VerificationCompleted, ...
        ] = (),
    ) -> "RuntimeEffectResult":
        return cls(
            effect_id,
            EffectResultKind.SUCCEEDED,
            {} if evidence is None else evidence,
            observations=observations,
        )

    @classmethod
    def failed(
        cls,
        effect_id: str,
        failure: RuntimeEffectFailure,
        *,
        observations: tuple[
            RuntimeEndpointObservation | VerificationCompleted, ...
        ] = (),
    ) -> "RuntimeEffectResult":
        return cls(
            effect_id,
            EffectResultKind.FAILED,
            failure=failure,
            observations=observations,
        )

    @classmethod
    def unsupported(
        cls,
        effect_id: str,
        failure: RuntimeEffectFailure,
        *,
        observations: tuple[
            RuntimeEndpointObservation | VerificationCompleted, ...
        ] = (),
    ) -> "RuntimeEffectResult":
        return cls(
            effect_id,
            EffectResultKind.UNSUPPORTED,
            failure=failure,
            observations=observations,
        )

    @classmethod
    def uncertain(
        cls,
        effect_id: str,
        failure: RuntimeEffectFailure,
        *,
        observations: tuple[
            RuntimeEndpointObservation | VerificationCompleted, ...
        ] = (),
    ) -> "RuntimeEffectResult":
        return cls(
            effect_id,
            EffectResultKind.UNCERTAIN,
            failure=failure,
            observations=observations,
        )

    def __post_init__(self) -> None:
        _required_text(self.effect_id, "effect_id")
        if not isinstance(self.kind, EffectResultKind):
            raise RuntimeEffectContractError("runtime effect result kind is malformed")
        if self.kind not in {
            EffectResultKind.SUCCEEDED,
            EffectResultKind.FAILED,
            EffectResultKind.UNSUPPORTED,
            EffectResultKind.UNCERTAIN,
        }:
            raise RuntimeEffectContractError("runtime effect result kind is not executable")
        evidence = _evidence_mapping(self.evidence, "runtime effect evidence")
        object.__setattr__(self, "evidence", evidence)
        if self.failure is not None and not isinstance(self.failure, RuntimeEffectFailure):
            raise RuntimeEffectContractError("runtime effect failure is malformed")
        if type(self.observations) is not tuple or not all(
            type(value) in (RuntimeEndpointObservation, VerificationCompleted)
            for value in self.observations
        ):
            raise RuntimeEffectContractError(
                "runtime effect observations must be RuntimeEndpointObservation"
            )
        if self.kind is EffectResultKind.SUCCEEDED and any(
            type(value) is VerificationCompleted
            and value.outcome is not VerificationOutcome.PASSED
            for value in self.observations
        ):
            raise RuntimeEffectContractError(
                "successful runtime effect cannot carry failed verification"
            )
        if self.kind is EffectResultKind.SUCCEEDED and self.failure is not None:
            raise RuntimeEffectContractError("successful runtime effect cannot fail")
        if self.kind is not EffectResultKind.SUCCEEDED and self.failure is None:
            raise RuntimeEffectContractError("non-success runtime effect requires failure")

    def descriptor(self) -> dict[str, object]:
        return {
            "effect_id": self.effect_id,
            "kind": self.kind.value,
            "evidence": dict(self.evidence),
            "failure": None if self.failure is None else self.failure.descriptor(),
            "observations": [value.descriptor() for value in self.observations],
        }


_SOURCE_KEYS = frozenset(
    {
        "workspace_id",
        "request_id",
        "run_id",
        "plan_id",
        "base_graph_id",
        "desired_graph_id",
        "intent_event_id",
    }
)
_PRODUCT_MATERIAL_KEYS = frozenset(
    {
        "node_id",
        "runtime_id",
        "reference",
        "product",
        "public_environment",
        "socket_environment",
        "pull_authority",
    }
)
_IMAGE_PULL_AUTHORITY_KEYS = frozenset(
    {"registry", "repository", "credential_reference"}
)
_GATEWAY_TARGET_MAP_KEYS = frozenset({"targets"})
_GATEWAY_HTTP_TARGET_KEYS = frozenset(
    {
        "kind",
        "target_id",
        "node_id",
        "provider_socket",
        "protocol",
        "url",
        "source_edges",
    }
)
_GATEWAY_POSTGRES_TARGET_KEYS = frozenset(
    {
        "kind",
        "target_id",
        "node_id",
        "provider_socket",
        "protocol",
        "host",
        "port",
        "database",
        "username",
        "password_environment",
        "source_edges",
    }
)


def _require_keys(
    value: Mapping[str, object],
    expected: frozenset[str],
    label: str,
) -> None:
    if not isinstance(value, Mapping) or set(value) != expected:
        raise RuntimeEffectContractError(f"{label} descriptor is malformed")


def _mapping(
    value: Mapping[str, object],
    key: str,
    label: str,
) -> Mapping[str, object]:
    item = value.get(key)
    if not isinstance(item, Mapping):
        raise RuntimeEffectContractError(f"{label} {key} must be a mapping")
    return item


def _text(value: Mapping[str, object], key: str) -> str:
    item = value.get(key)
    if not isinstance(item, str):
        raise RuntimeEffectContractError(f"{key} must be text")
    return item


def _optional_text(value: Mapping[str, object], key: str) -> str | None:
    item = value.get(key)
    if item is None:
        return None
    if not isinstance(item, str):
        raise RuntimeEffectContractError(f"{key} must be text")
    return item


def _socket_environment(
    value: object,
    label: str,
) -> tuple[SocketDerivedEnvironmentBinding, ...]:
    if not isinstance(value, list):
        raise RuntimeEffectContractError(f"{label} socket_environment must be a list")
    if len(value) > _MAX_EVIDENCE_ITEMS:
        raise RuntimeEffectContractError(
            f"{label} socket_environment has too many bindings"
        )
    bindings: list[SocketDerivedEnvironmentBinding] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise RuntimeEffectContractError(
                f"{label} socket_environment binding is malformed"
            )
        try:
            binding = environment_binding_from_descriptor(item)
        except ValueError as error:
            raise RuntimeEffectContractError(
                f"{label} socket_environment binding is malformed"
            ) from error
        if not isinstance(binding, SocketDerivedEnvironmentBinding):
            raise RuntimeEffectContractError(
                f"{label} socket_environment must be socket-derived"
            )
        bindings.append(binding)
    return tuple(bindings)


def _public_environment(
    value: object,
    label: str,
) -> tuple[PublicStaticEnvironmentBinding, ...]:
    if not isinstance(value, list):
        raise RuntimeEffectContractError(f"{label} public_environment must be a list")
    if len(value) > _MAX_EVIDENCE_ITEMS:
        raise RuntimeEffectContractError(
            f"{label} public_environment has too many bindings"
        )
    bindings: list[PublicStaticEnvironmentBinding] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise RuntimeEffectContractError(
                f"{label} public_environment binding is malformed"
            )
        try:
            binding = environment_binding_from_descriptor(item)
        except ValueError as error:
            raise RuntimeEffectContractError(
                f"{label} public_environment binding is malformed"
            ) from error
        if not isinstance(binding, PublicStaticEnvironmentBinding):
            raise RuntimeEffectContractError(
                f"{label} public_environment must be public-static"
            )
        bindings.append(binding)
    return tuple(bindings)


def _pull_authority(value: object) -> ImagePullAuthority | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise RuntimeEffectContractError(
            "runtime product material pull_authority must be a mapping or null"
        )
    return ImagePullAuthorityCodec().decode(value)


def _required_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_TEXT:
        raise RuntimeEffectContractError(f"{name} must be bounded nonempty text")
    _reject_secret_text(value, name)


def _bounded_text(value: str, name: str) -> None:
    if not isinstance(value, str) or "\x00" in value or len(value) > _MAX_TEXT:
        raise RuntimeEffectContractError(f"{name} must be bounded text")
    _reject_secret_text(value, name)


def _evidence_mapping(value: Mapping[str, object], label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise RuntimeEffectContractError(f"{label} must be a mapping")
    if len(value) > _MAX_EVIDENCE_FIELDS:
        raise RuntimeEffectContractError(f"{label} has too many fields")
    result = {
        _evidence_key(key, label): _evidence_value(item, label, depth=0)
        for key, item in value.items()
    }
    return dict(sorted(result.items()))


def _evidence_key(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT:
        raise RuntimeEffectContractError(f"{label} keys must be bounded text")
    _reject_secret_text(value, label)
    return value


def _evidence_value(value: object, label: str, *, depth: int) -> object:
    if depth > _MAX_EVIDENCE_DEPTH:
        raise RuntimeEffectContractError(f"{label} is too deeply nested")
    if value is None or type(value) in {bool, int, float}:
        return value
    if isinstance(value, str):
        _bounded_text(value, label)
        return value
    if isinstance(value, list):
        if len(value) > _MAX_EVIDENCE_ITEMS:
            raise RuntimeEffectContractError(f"{label} has too many items")
        return [_evidence_value(item, label, depth=depth + 1) for item in value]
    if isinstance(value, Mapping):
        if len(value) > _MAX_EVIDENCE_FIELDS:
            raise RuntimeEffectContractError(f"{label} has too many fields")
        result = {
            _evidence_key(key, label): _evidence_value(item, label, depth=depth + 1)
            for key, item in value.items()
        }
        return dict(sorted(result.items()))
    raise RuntimeEffectContractError(
        f"{label} contains unsupported value {type(value).__name__}"
    )


def _reject_secret_text(value: str, name: str) -> None:
    lowered = value.lower()
    if any(marker in lowered for marker in ("password=", "token=", "secret=")):
        raise RuntimeEffectContractError(f"{name} contains secret-shaped text")


def _gateway_target_from_descriptor(value: object) -> GatewayTarget:
    if not isinstance(value, Mapping):
        raise RuntimeEffectContractError("gateway target descriptor must be a mapping")
    kind = value.get("kind")
    if kind == "http":
        _require_gateway_keys(value, _GATEWAY_HTTP_TARGET_KEYS, "gateway HTTP target")
        protocol = _gateway_protocol(value, Protocol.HTTP)
        return GatewayHttpTarget(
            target_id=GatewayTargetId(_text(value, "target_id")),
            node_id=_text(value, "node_id"),
            provider_socket=_text(value, "provider_socket"),
            protocol=protocol,
            url=_text(value, "url"),
            source_edges=_source_edges_from_descriptor(value.get("source_edges")),
        )
    if kind == "postgres":
        _require_gateway_keys(
            value,
            _GATEWAY_POSTGRES_TARGET_KEYS,
            "gateway Postgres target",
        )
        protocol = _gateway_protocol(value, Protocol.POSTGRES)
        port = value.get("port")
        if type(port) is not int:
            raise RuntimeEffectContractError("gateway target port is invalid")
        return GatewayPostgresTarget(
            target_id=GatewayTargetId(_text(value, "target_id")),
            node_id=_text(value, "node_id"),
            provider_socket=_text(value, "provider_socket"),
            protocol=protocol,
            host=_text(value, "host"),
            port=port,
            database=_optional_text(value, "database"),
            username=_optional_text(value, "username"),
            password_environment=_optional_text(value, "password_environment"),
            source_edges=_source_edges_from_descriptor(value.get("source_edges")),
        )
    raise RuntimeEffectContractError("gateway target kind is unsupported")


def _require_gateway_keys(
    mapping: Mapping[str, object],
    expected: frozenset[str],
    label: str,
) -> None:
    keys = frozenset(mapping)
    if keys == expected:
        return
    extra = sorted(keys - expected)
    missing = sorted(expected - keys)
    details: list[str] = []
    if extra:
        details.append(f"unknown keys: {', '.join(extra)}")
    if missing:
        details.append(f"missing keys: {', '.join(missing)}")
    raise RuntimeEffectContractError(f"invalid {label}; " + "; ".join(details))


def _gateway_protocol(
    value: Mapping[str, object],
    expected: Protocol,
) -> Protocol:
    protocol_descriptor = value.get("protocol")
    if not isinstance(protocol_descriptor, Mapping):
        raise RuntimeEffectContractError("gateway target protocol is malformed")
    try:
        protocol = Protocol.from_descriptor(protocol_descriptor)
    except ValueError as error:
        raise RuntimeEffectContractError("gateway target protocol is malformed") from error
    if protocol != expected:
        raise RuntimeEffectContractError("gateway target protocol is unsupported")
    return protocol


def _source_edges_from_descriptor(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise RuntimeEffectContractError("gateway target source_edges must be a list")
    return tuple(value)


def _validate_gateway_target_id(
    target_id: GatewayTargetId,
    node_id: str,
    provider_socket: str,
) -> None:
    if not isinstance(target_id, GatewayTargetId):
        raise RuntimeEffectContractError("gateway target id must be GatewayTargetId")
    if target_id.value != f"{node_id}.{provider_socket}":
        raise RuntimeEffectContractError(
            "gateway target id must match node id and provider socket"
        )


def _validate_gateway_identity(value: str, label: str) -> None:
    if not isinstance(value, str) or not _GATEWAY_TARGET_PART.fullmatch(value):
        raise RuntimeEffectContractError(f"{label} is invalid")
    _reject_gateway_secret_text(value, label)


def _gateway_source_edges(value: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, tuple) or len(value) > _MAX_EVIDENCE_ITEMS:
        raise RuntimeEffectContractError("gateway target source edges are malformed")
    edges: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or len(item) > _MAX_TEXT:
            raise RuntimeEffectContractError("gateway target source edge is invalid")
        _reject_gateway_secret_text(item, "gateway target source edge")
        edges.append(item)
    if len(set(edges)) != len(edges):
        raise RuntimeEffectContractError("gateway target source edges must be unique")
    return tuple(sorted(edges))


def _validate_gateway_url(value: str) -> None:
    if not isinstance(value, str) or not value:
        raise RuntimeEffectContractError("gateway HTTP target url must be text")
    _reject_gateway_secret_text(value, "gateway HTTP target url")
    if len(value) > _MAX_TEXT:
        raise RuntimeEffectContractError("gateway HTTP target url is too long")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeEffectContractError("gateway HTTP target url is invalid")
    if parsed.username is not None or parsed.password is not None:
        raise RuntimeEffectContractError(
            "gateway HTTP target url must not contain credentials"
        )
    if parsed.query or parsed.fragment:
        raise RuntimeEffectContractError(
            "gateway HTTP target url must not contain query or fragment"
        )


def _validate_gateway_host(value: str) -> None:
    if not isinstance(value, str):
        raise RuntimeEffectContractError("gateway target host must be text")
    _reject_gateway_secret_text(value, "gateway target host")
    if len(value) > _MAX_TEXT or not _GATEWAY_HOST.fullmatch(value):
        raise RuntimeEffectContractError("gateway target host is invalid")


def _validate_gateway_environment_name(value: str, label: str) -> None:
    if not isinstance(value, str) or not _GATEWAY_ENVIRONMENT_NAME.fullmatch(value):
        raise RuntimeEffectContractError(f"{label} is invalid")
    _reject_gateway_secret_text(value, label)


def _reject_gateway_secret_text(value: str, name: str) -> None:
    lowered = value.lower()
    secret_markers = (
        "password=",
        "token=",
        "secret=",
        "credential=",
        "secret://",
        "begin-private-key",
        "private key",
    )
    if any(marker in lowered for marker in secret_markers):
        raise RuntimeEffectContractError(f"{name} contains secret-shaped text")


def _authority_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise RuntimeEffectContractError(f"{label} descriptor must be a mapping")
    return value


def _require_authority_keys(
    mapping: Mapping[str, object],
    expected: frozenset[str],
) -> None:
    keys = frozenset(mapping)
    if keys == expected:
        return
    extra = sorted(keys - expected)
    missing = sorted(expected - keys)
    details: list[str] = []
    if extra:
        details.append(f"unknown keys: {', '.join(extra)}")
    if missing:
        details.append(f"missing keys: {', '.join(missing)}")
    raise RuntimeEffectContractError(
        "invalid image pull authority descriptor; " + "; ".join(details)
    )


def _authority_text(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise RuntimeEffectContractError(f"{key} must be text")
    return value


def _authority_optional_text(mapping: Mapping[str, object], key: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise RuntimeEffectContractError(f"{key} must be text or null")
    return value


def _validate_registry_scope(value: str) -> None:
    if not isinstance(value, str):
        raise RuntimeEffectContractError("registry must be text")
    if "@" in value:
        raise RuntimeEffectContractError("registry must not contain credentials")
    if not _REGISTRY.fullmatch(value):
        raise RuntimeEffectContractError("registry must be a bounded OCI registry host")


def _validate_repository_scope(value: str) -> None:
    if not isinstance(value, str):
        raise RuntimeEffectContractError("repository must be text or null")
    if len(value) > _MAX_REPOSITORY_LENGTH:
        raise RuntimeEffectContractError("repository is too long")
    parts = value.split("/")
    if not parts or any(not _REPOSITORY_PART.fullmatch(part) for part in parts):
        raise RuntimeEffectContractError(
            "repository must be a bounded lowercase OCI path"
        )


# Full RuntimeEffectResult capacity, shared with the existing fingerprint/store
# contract. This is distinct from read-only observation evidence capacity.
_CONFIGURATION_RESULT_MAX_BYTES = 8_192


def _validate_configuration_effect(
    kind: RuntimeEffectKind,
    operation: object,
    workspace_id: str,
    products: tuple[RuntimeProductMaterial, ...],
    deliveries: tuple[RuntimeAuthorityAccessDelivery, ...],
    selection: ConfigurationInstanceSelection | None,
) -> None:
    if kind is RuntimeEffectKind.REALIZE_ACTIVITY:
        if selection is not None or isinstance(operation, CleanupConfigurationInstances):
            raise RuntimeEffectContractError("configuration material requires configuration-activity.v1")
        return
    if kind is not RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1:
        raise RuntimeEffectContractError("configuration effect kind is malformed")
    if type(operation) is CleanupConfigurationInstances:
        if selection is not None or products or deliveries:
            raise RuntimeEffectContractError("configuration cleanup has one candidate source")
        require_configuration_cleanup_capacity(operation)
        if any(ref.workspace_id != workspace_id for ref in operation.instances):
            raise RuntimeEffectContractError("configuration cleanup workspace must match source")
        return
    if type(operation) not in (StartNode, ReconcileNode):
        raise RuntimeEffectContractError("operation does not support configuration instances")
    if type(selection) is not ConfigurationInstanceSelection:
        raise RuntimeEffectContractError("configuration effect requires exact selection")
    invalid = False
    try:
        ConfigurationInstanceSelectionCodec().encode(selection)
    except (TypeError, ValueError):
        invalid = True
    if invalid:
        raise RuntimeEffectContractError("configuration effect selection is malformed")
    if len(products) != 1 or products[0].node_id != operation.target.node_id:
        raise RuntimeEffectContractError("configuration effect requires exact target material")
    material = products[0]
    if any((ref.workspace_id, ref.runtime_id, ref.node_id) !=
           (workspace_id, material.runtime_id, material.node_id) for ref in selection.instances):
        raise RuntimeEffectContractError("configuration selection scope must match target")
    selected = {(ref.artifact_id, ref.target_path, ref.media_type, ref.file_mode, ref.content_digest)
                for ref in selection.instances}
    artifacts = material.product.runtime_contract.configuration_artifacts
    expected = {(artifact.artifact_id, artifact.target_path, artifact.media_type,
                 artifact.file_mode, artifact.content_digest) for artifact in artifacts}
    if len(selection.instances) != len(artifacts) or selected != expected:
        raise RuntimeEffectContractError("configuration selection must match all selected artifacts")


def _cleanup_result_envelope(
    effect_id: str, outcomes: ConfigurationCleanupOutcomeSet, kind: EffectResultKind,
) -> RuntimeEffectResult:
    """One actual envelope constructor for capacity and conserved results."""
    failure = None
    if kind is EffectResultKind.UNCERTAIN:
        failure = RuntimeEffectFailure("configuration.cleanup-uncertain",
            "Configuration cleanup outcome is uncertain.")
    elif kind is EffectResultKind.FAILED:
        failure = RuntimeEffectFailure("configuration.cleanup-incomplete",
            "Configuration cleanup is incomplete.")
    return RuntimeEffectResult(effect_id=effect_id, kind=kind,
        evidence={"configuration_cleanup": ConfigurationCleanupOutcomeSetCodec().encode(outcomes)},
        failure=failure, observations=())


def _require_cleanup_result_size(result: RuntimeEffectResult) -> None:
    document = b""
    try:
        document = rfc8785.dumps(result.descriptor())
    except (TypeError, ValueError, RecursionError):
        pass
    if not document:
        raise RuntimeEffectContractError("configuration cleanup result is malformed")
    if len(document) > _CONFIGURATION_RESULT_MAX_BYTES:
        raise ConfigurationCleanupCapacityError("configuration cleanup result exceeds durable capacity")


def require_configuration_cleanup_capacity(operation: CleanupConfigurationInstances) -> None:
    """Require representability of every total result before allocating IDs.

    Malformed inputs remain contract errors. Only a structurally valid whole
    selection exceeding the durable result bound is a capacity refusal.
    """
    if type(operation) is not CleanupConfigurationInstances:
        raise RuntimeEffectContractError("configuration cleanup requires exact operation")
    valid = True
    try:
        CleanupConfigurationInstances.__post_init__(operation)
    except (TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise RuntimeEffectContractError("configuration cleanup operation is malformed")
    # Preserve every full original ref. The longest legal row and every outer
    # aggregate deliberately overestimate, including maximal event-id escaping.
    outcomes = _maximum_cleanup_outcomes(operation.instances)
    for kind in (EffectResultKind.SUCCEEDED, EffectResultKind.FAILED, EffectResultKind.UNCERTAIN):
        _require_cleanup_result_size(_cleanup_result_envelope("\x01" * 512, outcomes, kind))


def configuration_cleanup_result(
    request: RuntimeEffectRequest, outcomes: ConfigurationCleanupOutcomeSet,
) -> RuntimeEffectResult:
    """Conserve original candidates and derive correlation and aggregate truth.

    This validates reported structure, not ownership or provider deletion.
    """
    if (type(request) is not RuntimeEffectRequest
            or type(request.operation) is not CleanupConfigurationInstances
            or request.kind is not RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1):
        raise RuntimeEffectContractError("configuration cleanup requires exact request")
    RuntimeEffectRequest.__post_init__(request)
    if type(outcomes) is not ConfigurationCleanupOutcomeSet:
        raise RuntimeEffectContractError("configuration cleanup outcomes are malformed")
    ConfigurationCleanupOutcomeSetCodec().encode(outcomes)
    if tuple(row.ref for row in outcomes.outcomes) != request.operation.instances:
        raise RuntimeEffectContractError("configuration cleanup outcomes must conserve candidates")
    statuses = {row.status for row in outcomes.outcomes}
    if ConfigurationCleanupStatus.UNKNOWN in statuses:
        kind = EffectResultKind.UNCERTAIN
    elif statuses <= {ConfigurationCleanupStatus.REMOVED, ConfigurationCleanupStatus.ALREADY_ABSENT}:
        kind = EffectResultKind.SUCCEEDED
    else:
        kind = EffectResultKind.FAILED
    result = _cleanup_result_envelope(request.effect_id, outcomes, kind)
    _require_cleanup_result_size(result)
    return result


def configuration_cleanup_outcomes(
    request: RuntimeEffectRequest, result: RuntimeEffectResult,
) -> ConfigurationCleanupOutcomeSet:
    """Read only an exact total outcome set correlated to the original request."""
    if type(result) is not RuntimeEffectResult:
        raise RuntimeEffectContractError("configuration cleanup result is malformed")
    RuntimeEffectResult.__post_init__(result)
    if set(result.evidence) != {"configuration_cleanup"}:
        raise RuntimeEffectContractError("configuration cleanup evidence is malformed")
    outcomes = ConfigurationCleanupOutcomeSetCodec().decode(result.evidence["configuration_cleanup"])
    expected = configuration_cleanup_result(request, outcomes)
    if result.descriptor() != expected.descriptor():
        raise RuntimeEffectContractError("configuration cleanup result does not match conserved outcomes")
    _require_cleanup_result_size(result)
    return outcomes
