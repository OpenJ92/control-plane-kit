"""Durable provider-neutral secret admission for operations."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from enum import StrEnum
from hashlib import sha256
import json
import math
import re
from types import MappingProxyType
from typing import Any, Mapping, Protocol

from control_plane_kit_core.operations import RunId
from control_plane_kit_core.planning import ActivityId
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.secrets import (
    SecretCustodyGrant,
    SecretCustodyReceipt,
    SecretProviderEndpointReference,
    SecretProviderId,
    SecretReference,
    SecretResolutionGrant,
    SecretUseIntent,
)
from control_plane_kit_core.secret_selections import SecretVersionSelection
from control_plane_kit_core.secret_version_grants import SecretVersionResolutionGrant, validate_resolution_grant
from control_plane_kit_operations._temporal import (
    validate_canonical_utc_timestamp,
)


_IDENTIFIER = re.compile(r"^[a-z][a-z0-9._-]{0,127}$")
_CORRELATION_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_SECRET_REFERENCE_PREFIX = re.compile(
    r"^secret://[a-z][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+$"
)
_SECRET_SHAPED_METADATA_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "api_token",
        "ciphertext",
        "credential",
        "credential_value",
        "master_key",
        "password",
        "plaintext",
        "private_key",
        "secret",
        "secret_value",
        "token",
    }
)
_SECRET_VALUE_MARKERS = (
    "://",
    "bearer ",
    "-----begin",
    "ciphertext",
    "plaintext",
)


class SecretProviderRegistrationError(ValueError):
    """Raised when provider or reference admission is malformed."""


class SecretProviderRegistrationConflict(SecretProviderRegistrationError):
    """Raised when replacement lacks exact supersession evidence."""


class SecretProviderAuthorizationDenied(SecretProviderRegistrationError):
    """Raised when an actor lacks a focused provider admission scope."""


class SecretProviderNotFound(SecretProviderRegistrationError):
    """Raised when provider or reference admission cannot be selected."""


class SecretUseAuthorizationConflict(SecretProviderRegistrationConflict):
    """Raised when one correlation id is reused for different secret use."""


class SecretUseResolutionAuthorizer(Protocol):
    """Commit one exact use and return its reference-only interpreter grant."""

    def authorize_resolution(
        self,
        command: "AuthorizeSecretUse",
    ) -> SecretResolutionGrant: ...

    def authorize_version_resolution(
        self, command: "AuthorizeSecretVersionUse",
    ) -> SecretVersionResolutionGrant: ...


class SecretProviderKind(StrEnum):
    """Closed provider implementations currently admitted by operations."""

    CONTROL_PLANE_KIT_SECRETS = "control-plane-kit-secrets"


class RegisteredSecretProviderStatus(StrEnum):
    """Durable provider registration lifecycle."""

    ACTIVE = "active"
    REVOKED = "revoked"
    SUPERSEDED = "superseded"


class RegisteredSecretReferenceStatus(StrEnum):
    """Durable pre-existing provider-handle lifecycle."""

    ACTIVE = "active"
    REVOKED = "revoked"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class RegisteredSecretProvider:
    """One workspace's admitted provider metadata, never provider material."""

    registration_id: str
    workspace_id: str
    provider_id: SecretProviderId
    provider_kind: SecretProviderKind
    display_name: str
    endpoint_reference: SecretProviderEndpointReference
    credential_reference: SecretReference
    allowed_reference_prefixes: tuple[SecretReference, ...]
    allowed_intents: tuple[SecretUseIntent, ...]
    admitted_by: str
    admitted_at: str
    status: RegisteredSecretProviderStatus = RegisteredSecretProviderStatus.ACTIVE
    supersedes_registration_id: str | None = None
    revoked_by: str | None = None
    revoked_at: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_identifier(self.registration_id, "registration_id")
        _require_identifier(self.workspace_id, "workspace_id")
        if not isinstance(self.provider_id, SecretProviderId):
            raise SecretProviderRegistrationError(
                "registered provider requires SecretProviderId"
            )
        if not isinstance(self.provider_kind, SecretProviderKind):
            raise SecretProviderRegistrationError(
                "registered provider kind is unsupported"
            )
        _require_public_text(self.display_name, "display_name", maximum=128)
        if not isinstance(
            self.endpoint_reference,
            SecretProviderEndpointReference,
        ):
            raise SecretProviderRegistrationError(
                "registered provider requires endpoint reference"
            )
        _require_secret_reference(
            self.credential_reference,
            "credential_reference",
        )
        prefixes = _reference_prefixes(
            self.allowed_reference_prefixes,
            self.provider_id,
        )
        intents = _intents(self.allowed_intents)
        _require_identifier(self.admitted_by, "admitted_by")
        _require_bounded_text(self.admitted_at, "admitted_at", maximum=128)
        if not isinstance(self.status, RegisteredSecretProviderStatus):
            raise SecretProviderRegistrationError(
                "registered provider status is unsupported"
            )
        if self.supersedes_registration_id is not None:
            _require_identifier(
                self.supersedes_registration_id,
                "supersedes_registration_id",
            )
            if self.supersedes_registration_id == self.registration_id:
                raise SecretProviderRegistrationError(
                    "provider registration cannot supersede itself"
                )
        _validate_revocation_evidence(
            self.status is RegisteredSecretProviderStatus.REVOKED,
            self.revoked_by,
            self.revoked_at,
        )
        metadata = _metadata(self.metadata)
        object.__setattr__(self, "allowed_reference_prefixes", prefixes)
        object.__setattr__(self, "allowed_intents", intents)
        object.__setattr__(self, "metadata", MappingProxyType(metadata))

    def descriptor(self) -> dict[str, object]:
        return {
            "registration_id": self.registration_id,
            "workspace_id": self.workspace_id,
            "provider_id": self.provider_id.value,
            "provider_kind": self.provider_kind.value,
            "display_name": self.display_name,
            "endpoint_reference": self.endpoint_reference.reference_id,
            "credential_reference": self.credential_reference.reference_id,
            "allowed_reference_prefixes": [
                reference.reference_id
                for reference in self.allowed_reference_prefixes
            ],
            "allowed_intents": [intent.value for intent in self.allowed_intents],
            "admitted_by": self.admitted_by,
            "admitted_at": self.admitted_at,
            "status": self.status.value,
            "supersedes_registration_id": self.supersedes_registration_id,
            "revoked_by": self.revoked_by,
            "revoked_at": self.revoked_at,
            "metadata": dict(self.metadata),
        }

    def same_admission_as(self, other: "RegisteredSecretProvider") -> bool:
        return _provider_semantics(self) == _provider_semantics(other)


@dataclass(frozen=True)
class RegisteredSecretReference:
    """One pre-existing provider handle admitted for bounded use."""

    registration_id: str
    workspace_id: str
    reference: SecretReference
    provider_registration_id: str
    allowed_intents: tuple[SecretUseIntent, ...]
    admitted_by: str
    admitted_at: str
    status: RegisteredSecretReferenceStatus = RegisteredSecretReferenceStatus.ACTIVE
    supersedes_registration_id: str | None = None
    revoked_by: str | None = None
    revoked_at: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_identifier(self.registration_id, "registration_id")
        _require_identifier(self.workspace_id, "workspace_id")
        _require_secret_reference(self.reference, "reference")
        _require_identifier(
            self.provider_registration_id,
            "provider_registration_id",
        )
        intents = _intents(self.allowed_intents)
        _require_identifier(self.admitted_by, "admitted_by")
        _require_bounded_text(self.admitted_at, "admitted_at", maximum=128)
        if not isinstance(self.status, RegisteredSecretReferenceStatus):
            raise SecretProviderRegistrationError(
                "registered secret reference status is unsupported"
            )
        if self.supersedes_registration_id is not None:
            _require_identifier(
                self.supersedes_registration_id,
                "supersedes_registration_id",
            )
            if self.supersedes_registration_id == self.registration_id:
                raise SecretProviderRegistrationError(
                    "secret reference registration cannot supersede itself"
                )
        _validate_revocation_evidence(
            self.status is RegisteredSecretReferenceStatus.REVOKED,
            self.revoked_by,
            self.revoked_at,
        )
        metadata = _metadata(self.metadata)
        object.__setattr__(self, "allowed_intents", intents)
        object.__setattr__(self, "metadata", MappingProxyType(metadata))

    def descriptor(self) -> dict[str, object]:
        return {
            "registration_id": self.registration_id,
            "workspace_id": self.workspace_id,
            "reference_id": self.reference.reference_id,
            "provider_registration_id": self.provider_registration_id,
            "allowed_intents": [intent.value for intent in self.allowed_intents],
            "admitted_by": self.admitted_by,
            "admitted_at": self.admitted_at,
            "status": self.status.value,
            "supersedes_registration_id": self.supersedes_registration_id,
            "revoked_by": self.revoked_by,
            "revoked_at": self.revoked_at,
            "metadata": dict(self.metadata),
        }

    def same_admission_as(self, other: "RegisteredSecretReference") -> bool:
        return _reference_semantics(self) == _reference_semantics(other)


@dataclass(frozen=True)
class RegisterSecretProviderCommand:
    workspace_id: str
    provider_id: SecretProviderId
    provider_kind: SecretProviderKind
    display_name: str
    endpoint_reference: SecretProviderEndpointReference
    credential_reference: SecretReference
    allowed_reference_prefixes: tuple[SecretReference, ...]
    allowed_intents: tuple[SecretUseIntent, ...]
    admitted_by: str
    admitted_at: str
    actor_scopes: tuple[PolicyScope, ...]
    supersedes_registration_id: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor_scopes", _scopes(self.actor_scopes))
        self.candidate()

    def candidate(self) -> RegisteredSecretProvider:
        registration_id = secret_provider_registration_id_for(
            workspace_id=self.workspace_id,
            provider_id=self.provider_id,
            provider_kind=self.provider_kind,
            display_name=self.display_name,
            endpoint_reference=self.endpoint_reference,
            credential_reference=self.credential_reference,
            allowed_reference_prefixes=self.allowed_reference_prefixes,
            allowed_intents=self.allowed_intents,
            supersedes_registration_id=self.supersedes_registration_id,
            metadata=self.metadata,
        )
        return RegisteredSecretProvider(
            registration_id=registration_id,
            workspace_id=self.workspace_id,
            provider_id=self.provider_id,
            provider_kind=self.provider_kind,
            display_name=self.display_name,
            endpoint_reference=self.endpoint_reference,
            credential_reference=self.credential_reference,
            allowed_reference_prefixes=self.allowed_reference_prefixes,
            allowed_intents=self.allowed_intents,
            admitted_by=self.admitted_by,
            admitted_at=self.admitted_at,
            supersedes_registration_id=self.supersedes_registration_id,
            metadata=self.metadata,
        )


@dataclass(frozen=True)
class RegisterSecretReferenceCommand:
    workspace_id: str
    reference: SecretReference
    provider_registration_id: str
    allowed_intents: tuple[SecretUseIntent, ...]
    admitted_by: str
    admitted_at: str
    actor_scopes: tuple[PolicyScope, ...]
    supersedes_registration_id: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor_scopes", _scopes(self.actor_scopes))
        self.candidate()

    def candidate(self) -> RegisteredSecretReference:
        registration_id = secret_reference_registration_id_for(
            workspace_id=self.workspace_id,
            reference=self.reference,
            provider_registration_id=self.provider_registration_id,
            allowed_intents=self.allowed_intents,
            supersedes_registration_id=self.supersedes_registration_id,
            metadata=self.metadata,
        )
        return RegisteredSecretReference(
            registration_id=registration_id,
            workspace_id=self.workspace_id,
            reference=self.reference,
            provider_registration_id=self.provider_registration_id,
            allowed_intents=self.allowed_intents,
            admitted_by=self.admitted_by,
            admitted_at=self.admitted_at,
            supersedes_registration_id=self.supersedes_registration_id,
            metadata=self.metadata,
        )


@dataclass(frozen=True)
class RevokeSecretProviderCommand:
    workspace_id: str
    provider_id: SecretProviderId
    revoked_by: str
    revoked_at: str
    actor_scopes: tuple[PolicyScope, ...]

    def __post_init__(self) -> None:
        _require_identifier(self.workspace_id, "workspace_id")
        if not isinstance(self.provider_id, SecretProviderId):
            raise SecretProviderRegistrationError(
                "provider revocation requires SecretProviderId"
            )
        _require_identifier(self.revoked_by, "revoked_by")
        _require_bounded_text(self.revoked_at, "revoked_at", maximum=128)
        object.__setattr__(self, "actor_scopes", _scopes(self.actor_scopes))


@dataclass(frozen=True)
class RevokeSecretReferenceCommand:
    workspace_id: str
    registration_id: str
    revoked_by: str
    revoked_at: str
    actor_scopes: tuple[PolicyScope, ...]

    def __post_init__(self) -> None:
        _require_identifier(self.workspace_id, "workspace_id")
        _require_identifier(self.registration_id, "registration_id")
        _require_identifier(self.revoked_by, "revoked_by")
        _require_bounded_text(self.revoked_at, "revoked_at", maximum=128)
        object.__setattr__(self, "actor_scopes", _scopes(self.actor_scopes))


@dataclass(frozen=True)
class AuthorizeSecretUse:
    """Request one exact, workspace-admitted secret use before provider IO."""

    workspace_id: str
    reference: SecretReference
    intent: SecretUseIntent
    actor_subject: str
    correlation_id: str
    requested_at: str
    actor_scopes: tuple[PolicyScope, ...]
    operation_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    activity_id: str | None = None
    effect_id: str | None = None
    probe_id: str | None = None

    def __post_init__(self) -> None:
        _require_identifier(self.workspace_id, "workspace_id")
        _require_secret_reference(self.reference, "reference")
        if not isinstance(self.intent, SecretUseIntent):
            raise SecretProviderRegistrationError(
                "secret use requires SecretUseIntent"
            )
        _require_identifier(self.actor_subject, "actor_subject")
        _require_correlation_identifier(
            self.correlation_id,
            "correlation_id",
        )
        _require_bounded_text(self.requested_at, "requested_at", maximum=128)
        object.__setattr__(self, "actor_scopes", _scopes(self.actor_scopes))
        for field_name in (
            "operation_id",
            "session_id",
            "effect_id",
            "probe_id",
        ):
            _require_optional_correlation_identifier(
                getattr(self, field_name),
                field_name,
            )
        _require_optional_run_id(self.run_id)
        _require_optional_activity_id(self.activity_id)


@dataclass(frozen=True)
class AuthorizedSecretUse:
    """Durable operations evidence for one bounded use, never secret material."""

    authorization_id: str
    workspace_id: str
    reference_registration_id: str
    provider_registration_id: str
    reference: SecretReference
    intent: SecretUseIntent
    actor_subject: str
    correlation_id: str
    requested_at: str
    intent_fingerprint: str
    operation_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    activity_id: str | None = None
    effect_id: str | None = None
    probe_id: str | None = None

    def __post_init__(self) -> None:
        _require_identifier(self.authorization_id, "authorization_id")
        _require_identifier(self.workspace_id, "workspace_id")
        _require_identifier(
            self.reference_registration_id,
            "reference_registration_id",
        )
        _require_identifier(
            self.provider_registration_id,
            "provider_registration_id",
        )
        _require_secret_reference(self.reference, "reference")
        if not isinstance(self.intent, SecretUseIntent):
            raise SecretProviderRegistrationError(
                "authorized use requires SecretUseIntent"
            )
        _require_identifier(self.actor_subject, "actor_subject")
        _require_correlation_identifier(
            self.correlation_id,
            "correlation_id",
        )
        _require_bounded_text(self.requested_at, "requested_at", maximum=128)
        if (
            not isinstance(self.intent_fingerprint, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.intent_fingerprint)
        ):
            raise SecretProviderRegistrationError(
                "intent_fingerprint must be sha256"
            )
        for field_name in (
            "operation_id",
            "session_id",
            "effect_id",
            "probe_id",
        ):
            _require_optional_correlation_identifier(
                getattr(self, field_name),
                field_name,
            )
        _require_optional_run_id(self.run_id)
        _require_optional_activity_id(self.activity_id)

    def descriptor(self) -> dict[str, object]:
        return {
            "authorization_id": self.authorization_id,
            "workspace_id": self.workspace_id,
            "reference_registration_id": self.reference_registration_id,
            "provider_registration_id": self.provider_registration_id,
            "reference_id": self.reference.reference_id,
            "intent": self.intent.value,
            "actor_subject": self.actor_subject,
            "correlation_id": self.correlation_id,
            "requested_at": self.requested_at,
            "operation_id": self.operation_id,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "activity_id": self.activity_id,
            "effect_id": self.effect_id,
            "probe_id": self.probe_id,
        }


@dataclass(frozen=True)
class AuthorizeSecretVersionUse:
    """One consumer version for one original effect; not operational authority."""

    workspace_id: str
    selection: SecretVersionSelection
    actor_subject: str
    correlation_id: str
    requested_at: str
    actor_scopes: tuple[PolicyScope, ...]
    operation_id: str
    run_id: str
    activity_id: str
    effect_id: str
    request_fingerprint: str
    selection_fingerprint: str
    session_id: str | None = None

    def __post_init__(self):
        _version_use_semantics(self.workspace_id, self.selection, self.actor_subject,
            self.operation_id, self.run_id, self.activity_id, self.effect_id,
            self.request_fingerprint, self.selection_fingerprint, self.session_id)
        _require_correlation_identifier(self.correlation_id, "correlation_id")
        _require_bounded_text(self.requested_at, "requested_at", maximum=128)
        object.__setattr__(self, "actor_scopes", _scopes(self.actor_scopes))


@dataclass(frozen=True)
class AuthorizedSecretVersionUse:
    """Immutable consumer authorization; the version is not evidence of installation."""

    authorization_id: str
    workspace_id: str
    reference_registration_id: str
    provider_registration_id: str
    selection: SecretVersionSelection
    actor_subject: str
    correlation_id: str
    requested_at: str
    intent_fingerprint: str
    operation_id: str
    run_id: str
    activity_id: str
    effect_id: str
    request_fingerprint: str
    selection_fingerprint: str
    session_id: str | None = None

    def __post_init__(self):
        for name in ("authorization_id", "reference_registration_id", "provider_registration_id"):
            _require_identifier(getattr(self, name), name)
        _version_use_semantics(self.workspace_id, self.selection, self.actor_subject,
            self.operation_id, self.run_id, self.activity_id, self.effect_id,
            self.request_fingerprint, self.selection_fingerprint, self.session_id)
        _require_correlation_identifier(self.correlation_id, "correlation_id")
        _require_bounded_text(self.requested_at, "requested_at", maximum=128)
        if type(self.intent_fingerprint) is not str or not re.fullmatch(r"[0-9a-f]{64}", self.intent_fingerprint):
            raise SecretProviderRegistrationError("secret version authorization fingerprint is malformed")

    def descriptor(self):
        AuthorizedSecretVersionUse.__post_init__(self)
        return {"authorization_kind": "consumer-version", **{
            item.name: self.selection.descriptor() if item.name == "selection" else getattr(self, item.name)
            for item in fields(self)}}


def _version_use_semantics(workspace_id, selection, actor_subject, operation_id,
        run_id, activity_id, effect_id, request_fingerprint, selection_fingerprint, session_id=None):
    _require_identifier(workspace_id, "workspace_id")
    _require_identifier(actor_subject, "actor_subject")
    if type(selection) is not SecretVersionSelection:
        raise SecretProviderRegistrationError("secret version selection is malformed")
    SecretVersionSelection.__post_init__(selection)
    for value, label in ((operation_id, "operation_id"), (effect_id, "effect_id"),
                         (run_id, "run_id"), (activity_id, "activity_id")):
        _require_correlation_identifier(value, label)
    _require_optional_run_id(run_id)
    _require_optional_activity_id(activity_id)
    _require_optional_correlation_identifier(session_id, "session_id")
    for value in (request_fingerprint, selection_fingerprint):
        if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise SecretProviderRegistrationError("secret version commitment is malformed")
    return dict(authorization_kind="consumer-version", workspace_id=workspace_id,
        selection=selection.descriptor(), actor_subject=actor_subject, operation_id=operation_id,
        session_id=session_id, run_id=run_id, activity_id=activity_id, effect_id=effect_id,
        request_fingerprint=request_fingerprint, selection_fingerprint=selection_fingerprint)


def secret_version_use_correlation_for(*, workspace_id, selection, actor_subject,
        operation_id, run_id, activity_id, effect_id, request_fingerprint,
        selection_fingerprint, session_id=None):
    semantics = _version_use_semantics(workspace_id, selection, actor_subject, operation_id,
        run_id, activity_id, effect_id, request_fingerprint, selection_fingerprint, session_id)
    return "secret-version-use:" + _digest(semantics)


def _version_authorization_fingerprint(value, reference_registration_id, provider_registration_id):
    semantics = _version_use_semantics(value.workspace_id, value.selection, value.actor_subject,
        value.operation_id, value.run_id, value.activity_id, value.effect_id,
        value.request_fingerprint, value.selection_fingerprint, value.session_id)
    return _digest({**semantics, "correlation_id": value.correlation_id,
        "reference_registration_id": reference_registration_id,
        "provider_registration_id": provider_registration_id})


def validate_authorized_secret_use(value):
    """Validate the exact stored role and its original authorization identity recipe."""
    if type(value) not in (AuthorizedSecretUse, AuthorizedSecretVersionUse):
        raise SecretProviderRegistrationError("authorized secret use role is malformed")
    type(value).__post_init__(value)
    if type(value) is AuthorizedSecretVersionUse:
        expected = _version_authorization_fingerprint(value,
            value.reference_registration_id, value.provider_registration_id)
    else:
        names = ("workspace_id", "reference_registration_id", "provider_registration_id", "reference", "intent",
            "actor_subject", "correlation_id", "operation_id", "session_id", "run_id", "activity_id", "effect_id", "probe_id")
        expected = _secret_use_fingerprint_for(**{name: getattr(value, name) for name in names})
    if value.intent_fingerprint != expected or value.authorization_id != "suse_" + expected:
        raise SecretProviderRegistrationError("authorized secret use identity is inconsistent")


def authorize_runtime_secret_command(authorizer, command):
    """Invoke the exact role and admit every original coordinate in the returned grant."""
    consumer = type(command) is AuthorizeSecretVersionUse
    if not consumer and type(command) is not AuthorizeSecretUse:
        raise SecretProviderRegistrationError("runtime secret authorization command is malformed")
    method = getattr(authorizer, "authorize_version_resolution" if consumer else "authorize_resolution", None)
    if not callable(method):
        raise SecretProviderRegistrationError("runtime secret authorization role is unsupported")
    grant = method(command)
    valid = False
    try:
        expected_type = SecretVersionResolutionGrant if consumer else SecretResolutionGrant
        if type(grant) is not expected_type:
            raise ValueError
        validate_resolution_grant(grant)
        names = ("workspace_id", "actor_subject", "correlation_id", "operation_id",
            "session_id", "run_id", "activity_id", "effect_id")
        names += ("selection", "request_fingerprint", "selection_fingerprint") if consumer else ("reference", "intent", "probe_id")
        valid = all(getattr(grant, name) == getattr(command, name) for name in names)
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise SecretProviderRegistrationError("runtime secret authorization grant is incongruent")
    return grant


class SecretProviderRegistrationService:
    """Own provider/reference admission transaction boundaries."""

    def __init__(self, unit_of_work_factory: Any) -> None:
        self._unit_of_work_factory = unit_of_work_factory

    def register_provider(
        self,
        command: RegisterSecretProviderCommand,
    ) -> RegisteredSecretProvider:
        _require_command(command, RegisterSecretProviderCommand)
        _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_REGISTER)
        with self._unit_of_work_factory() as unit_of_work:
            registered = unit_of_work.stores.secret_providers.register(
                command.candidate()
            )
            unit_of_work.commit()
            return registered

    def revoke_provider(
        self,
        command: RevokeSecretProviderCommand,
    ) -> RegisteredSecretProvider:
        _require_command(command, RevokeSecretProviderCommand)
        _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_REVOKE)
        with self._unit_of_work_factory() as unit_of_work:
            revoked = unit_of_work.stores.secret_providers.revoke_active(
                command.workspace_id,
                command.provider_id,
                revoked_by=command.revoked_by,
                revoked_at=command.revoked_at,
            )
            unit_of_work.commit()
            return revoked

    def register_reference(
        self,
        command: RegisterSecretReferenceCommand,
    ) -> RegisteredSecretReference:
        _require_command(command, RegisterSecretReferenceCommand)
        _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_REGISTER)
        with self._unit_of_work_factory() as unit_of_work:
            provider = unit_of_work.stores.secret_providers.require_active_registration(
                command.workspace_id,
                command.provider_registration_id,
            )
            candidate = command.candidate()
            _validate_reference_admission(candidate, provider)
            registered = unit_of_work.stores.secret_references.register(candidate)
            unit_of_work.commit()
            return registered

    def revoke_reference(
        self,
        command: RevokeSecretReferenceCommand,
    ) -> RegisteredSecretReference:
        _require_command(command, RevokeSecretReferenceCommand)
        _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_REVOKE)
        with self._unit_of_work_factory() as unit_of_work:
            revoked = unit_of_work.stores.secret_references.revoke(
                command.workspace_id,
                command.registration_id,
                revoked_by=command.revoked_by,
                revoked_at=command.revoked_at,
            )
            unit_of_work.commit()
            return revoked


def secret_version_resolution_grant_for(authorized, *, provider):
    """Project the exact authorized version and its registered provider into an IO grant."""
    if (type(authorized) is not AuthorizedSecretVersionUse or type(provider) is not RegisteredSecretProvider
            or authorized.workspace_id != provider.workspace_id or authorized.provider_registration_id != provider.registration_id):
        raise SecretProviderRegistrationError("version authorization provider changed")
    return SecretVersionResolutionGrant(endpoint_reference=provider.endpoint_reference,
        credential_reference=provider.credential_reference,
        **{item.name: getattr(authorized, item.name) for item in fields(authorized) if item.name != "requested_at"})


class SecretUseAuthorizationService:
    """Authorize one admitted use without crossing the provider IO boundary."""

    def __init__(self, unit_of_work_factory: Any) -> None:
        self._unit_of_work_factory = unit_of_work_factory

    def authorize_version_resolution(self, command: AuthorizeSecretVersionUse) -> SecretVersionResolutionGrant:
        if type(command) is not AuthorizeSecretVersionUse:
            raise SecretProviderRegistrationError("version authorization requires exact command")
        AuthorizeSecretVersionUse.__post_init__(command)
        _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_USE)
        validate_canonical_utc_timestamp(command.requested_at)
        with self._unit_of_work_factory() as unit:
            authorized, provider = authorize_secret_version_use_in_unit_of_work(unit, command)
            grant = secret_version_resolution_grant_for(authorized, provider=provider)
            unit.commit()
            return grant

    def authorize(self, command: AuthorizeSecretUse) -> AuthorizedSecretUse:
        _require_command(command, AuthorizeSecretUse)
        _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_USE)
        validate_canonical_utc_timestamp(command.requested_at)
        with self._unit_of_work_factory() as unit_of_work:
            authorized, _ = authorize_secret_use_in_unit_of_work(
                unit_of_work,
                command,
            )
            unit_of_work.commit()
            return authorized

    def authorize_resolution(
        self,
        command: AuthorizeSecretUse,
    ) -> SecretResolutionGrant:
        """Commit one exact use and return only its pinned IO routing references."""

        _require_command(command, AuthorizeSecretUse)
        _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_USE)
        validate_canonical_utc_timestamp(command.requested_at)
        with self._unit_of_work_factory() as unit_of_work:
            authorized, provider = authorize_secret_use_in_unit_of_work(
                unit_of_work,
                command,
            )
            grant = secret_resolution_grant_for(
                authorized,
                provider=provider,
            )
            unit_of_work.commit()
            return grant


def authorize_secret_version_use_in_unit_of_work(
    unit: Any, command: AuthorizeSecretVersionUse,
) -> tuple[AuthorizedSecretVersionUse, RegisteredSecretProvider]:
    """Authorize the exact selected version in the caller's transaction."""
    if type(command) is not AuthorizeSecretVersionUse:
        raise SecretProviderRegistrationError("version authorization requires exact command")
    AuthorizeSecretVersionUse.__post_init__(command)
    _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_USE)
    validate_canonical_utc_timestamp(command.requested_at)
    store = unit.stores.secret_use_authorizations
    store.lock_correlation(command.workspace_id, command.correlation_id)
    reference = unit.stores.secret_references.get_active_for_update(command.workspace_id, command.selection.reference)
    provider = unit.stores.secret_providers.require_active_registration_for_update(
        command.workspace_id, reference.provider_registration_id)
    _validate_reference_admission(reference, provider)
    if command.selection.intent not in reference.allowed_intents:
        raise SecretProviderRegistrationError("secret use intent is outside reference admission")
    fingerprint = _version_authorization_fingerprint(command, reference.registration_id, provider.registration_id)
    candidate = AuthorizedSecretVersionUse(
        authorization_id="suse_" + fingerprint, reference_registration_id=reference.registration_id,
        provider_registration_id=provider.registration_id, intent_fingerprint=fingerprint,
        **{item.name: getattr(command, item.name) for item in fields(command) if item.name != "actor_scopes"})
    existing = store.for_correlation(command.workspace_id, command.correlation_id)
    if existing is not None:
        if type(existing) is not AuthorizedSecretVersionUse or existing.intent_fingerprint != fingerprint:
            raise SecretUseAuthorizationConflict("secret use correlation was reused with different intent")
        authorized = existing
    else:
        store.add(candidate)
        authorized = candidate
    return authorized, provider


def authorize_secret_use_in_unit_of_work(
    unit_of_work: Any,
    command: AuthorizeSecretUse,
) -> tuple[AuthorizedSecretUse, RegisteredSecretProvider]:
    """Authorize one use inside a caller-owned transaction without committing."""

    _require_command(command, AuthorizeSecretUse)
    _require_scope(command.actor_scopes, PolicyScope.SECRET_PROVIDER_USE)
    validate_canonical_utc_timestamp(command.requested_at)
    store = unit_of_work.stores.secret_use_authorizations
    store.lock_correlation(
        command.workspace_id,
        command.correlation_id,
    )
    reference = unit_of_work.stores.secret_references.get_active_for_update(
        command.workspace_id,
        command.reference,
    )
    provider = (
        unit_of_work.stores.secret_providers.require_active_registration_for_update(
            command.workspace_id,
            reference.provider_registration_id,
        )
    )
    _validate_reference_admission(reference, provider)
    if command.intent not in reference.allowed_intents:
        raise SecretProviderRegistrationError(
            "secret use intent is outside reference admission"
        )

    candidate = authorized_secret_use_for(
        command,
        reference=reference,
        provider=provider,
    )
    existing = store.for_correlation(
        command.workspace_id,
        command.correlation_id,
    )
    if existing is not None:
        if type(existing) is not AuthorizedSecretUse or existing.intent_fingerprint != candidate.intent_fingerprint:
            raise SecretUseAuthorizationConflict(
                "secret use correlation was reused with different intent"
            )
        return existing, provider

    store.add(candidate)
    return candidate, provider


def authorized_secret_use_for(
    command: AuthorizeSecretUse,
    *,
    reference: RegisteredSecretReference,
    provider: RegisteredSecretProvider,
) -> AuthorizedSecretUse:
    """Build deterministic evidence from current admitted operational truth."""

    _require_command(command, AuthorizeSecretUse)
    fingerprint = _secret_use_fingerprint_for(
        workspace_id=command.workspace_id,
        reference_registration_id=reference.registration_id,
        provider_registration_id=provider.registration_id,
        reference=command.reference, intent=command.intent,
        actor_subject=command.actor_subject, correlation_id=command.correlation_id,
        operation_id=command.operation_id, session_id=command.session_id,
        run_id=command.run_id, activity_id=command.activity_id,
        effect_id=command.effect_id, probe_id=command.probe_id,
    )
    return AuthorizedSecretUse(
        authorization_id=f"suse_{fingerprint}",
        workspace_id=command.workspace_id,
        reference_registration_id=reference.registration_id,
        provider_registration_id=provider.registration_id,
        reference=command.reference,
        intent=command.intent,
        actor_subject=command.actor_subject,
        correlation_id=command.correlation_id,
        requested_at=command.requested_at,
        intent_fingerprint=fingerprint,
        operation_id=command.operation_id,
        session_id=command.session_id,
        run_id=command.run_id,
        activity_id=command.activity_id,
        effect_id=command.effect_id,
        probe_id=command.probe_id,
    )


def _secret_use_fingerprint_for(
    *,
    workspace_id: str,
    reference_registration_id: str,
    provider_registration_id: str,
    reference: SecretReference,
    intent: SecretUseIntent,
    actor_subject: str,
    correlation_id: str,
    operation_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    activity_id: str | None = None,
    effect_id: str | None = None,
    probe_id: str | None = None,
) -> str:
    """The existing identity recipe, shared only by validated pure callers."""
    return _digest({
        "workspace_id": workspace_id,
        "reference_registration_id": reference_registration_id,
        "provider_registration_id": provider_registration_id,
        "reference_id": reference.reference_id,
        "intent": intent.value,
        "actor_subject": actor_subject,
        "correlation_id": correlation_id,
        "operation_id": operation_id,
        "session_id": session_id,
        "run_id": run_id,
        "activity_id": activity_id,
        "effect_id": effect_id,
        "probe_id": probe_id,
    })


def secret_resolution_grant_for(
    authorized: AuthorizedSecretUse,
    *,
    provider: RegisteredSecretProvider,
) -> SecretResolutionGrant:
    """Project committed operations evidence into the pure interpreter grant."""

    if not isinstance(authorized, AuthorizedSecretUse):
        raise SecretProviderRegistrationError(
            "secret resolution grant requires AuthorizedSecretUse"
        )
    if not isinstance(provider, RegisteredSecretProvider):
        raise SecretProviderRegistrationError(
            "secret resolution grant requires RegisteredSecretProvider"
        )
    if (
        authorized.workspace_id != provider.workspace_id
        or authorized.provider_registration_id != provider.registration_id
    ):
        raise SecretProviderRegistrationError(
            "secret resolution grant provider identity does not match authorization"
        )
    return SecretResolutionGrant(
        authorization_id=authorized.authorization_id,
        workspace_id=authorized.workspace_id,
        reference_registration_id=authorized.reference_registration_id,
        provider_registration_id=authorized.provider_registration_id,
        endpoint_reference=provider.endpoint_reference,
        credential_reference=provider.credential_reference,
        reference=authorized.reference,
        intent=authorized.intent,
        actor_subject=authorized.actor_subject,
        correlation_id=authorized.correlation_id,
        intent_fingerprint=authorized.intent_fingerprint,
        operation_id=authorized.operation_id,
        session_id=authorized.session_id,
        run_id=authorized.run_id,
        activity_id=authorized.activity_id,
        effect_id=authorized.effect_id,
        probe_id=authorized.probe_id,
    )


def secret_custody_grant_for(
    *,
    provider: RegisteredSecretProvider,
    workspace_id: str,
    reference: SecretReference,
    intent: SecretUseIntent,
    actor_subject: str,
    actor_scopes: tuple[PolicyScope, ...],
    correlation_id: str,
    operation_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    activity_id: str | None = None,
    effect_id: str | None = None,
    required_scope: PolicyScope = PolicyScope.SECRET_PROVIDER_USE,
) -> SecretCustodyGrant:
    """Authorize one deterministic generated reference under admitted provider truth."""

    if not isinstance(provider, RegisteredSecretProvider):
        raise SecretProviderRegistrationError(
            "secret custody requires RegisteredSecretProvider"
        )
    if not isinstance(required_scope, PolicyScope):
        raise SecretProviderRegistrationError(
            "secret custody required scope is unsupported"
        )
    _require_scope(actor_scopes, required_scope)
    _require_identifier(workspace_id, "workspace_id")
    _require_secret_reference(reference, "reference")
    if not isinstance(intent, SecretUseIntent):
        raise SecretProviderRegistrationError(
            "secret custody requires SecretUseIntent"
        )
    _require_identifier(actor_subject, "actor_subject")
    _require_correlation_identifier(correlation_id, "correlation_id")
    if provider.workspace_id != workspace_id:
        raise SecretProviderRegistrationError(
            "secret custody provider belongs to a different workspace"
        )
    candidate = RegisteredSecretReference(
        registration_id="sref_candidate",
        workspace_id=workspace_id,
        reference=reference,
        provider_registration_id=provider.registration_id,
        allowed_intents=(intent,),
        admitted_by=actor_subject,
        admitted_at="candidate",
    )
    _validate_reference_admission(candidate, provider)
    semantics = {
        "workspace_id": workspace_id,
        "provider_registration_id": provider.registration_id,
        "reference_id": reference.reference_id,
        "intent": intent.value,
        "actor_subject": actor_subject,
        "correlation_id": correlation_id,
        "operation_id": operation_id,
        "session_id": session_id,
        "run_id": run_id,
        "activity_id": activity_id,
        "effect_id": effect_id,
    }
    fingerprint = _digest(semantics)
    custody_identity = _digest(
        {
            "workspace_id": workspace_id,
            "provider_registration_id": provider.registration_id,
            "reference_id": reference.reference_id,
            "intent": intent.value,
        }
    )
    return SecretCustodyGrant(
        custody_id=f"scust_{custody_identity}",
        workspace_id=workspace_id,
        provider_registration_id=provider.registration_id,
        endpoint_reference=provider.endpoint_reference,
        credential_reference=provider.credential_reference,
        reference=reference,
        intent=intent,
        actor_subject=actor_subject,
        correlation_id=correlation_id,
        custody_fingerprint=fingerprint,
        operation_id=operation_id,
        session_id=session_id,
        run_id=run_id,
        activity_id=activity_id,
        effect_id=effect_id,
    )


def generated_secret_reference_candidate(
    *,
    grant: SecretCustodyGrant,
    receipt: SecretCustodyReceipt,
    admitted_at: str,
) -> RegisteredSecretReference:
    """Build operations admission from an exact provider custody receipt."""

    if not isinstance(grant, SecretCustodyGrant) or not isinstance(
        receipt,
        SecretCustodyReceipt,
    ):
        raise SecretProviderRegistrationError(
            "generated secret admission requires custody grant and receipt"
        )
    if not receipt.matches(grant):
        raise SecretProviderRegistrationError(
            "secret custody receipt does not match its grant"
        )
    metadata = {
        "custody_id": receipt.custody_id,
        "provider_version_id": receipt.version_id,
        "provider_version_number": receipt.version_number,
    }
    return RegisterSecretReferenceCommand(
        workspace_id=grant.workspace_id,
        reference=grant.reference,
        provider_registration_id=grant.provider_registration_id,
        allowed_intents=(grant.intent,),
        admitted_by=grant.actor_subject,
        admitted_at=admitted_at,
        actor_scopes=(PolicyScope.SECRET_PROVIDER_REGISTER,),
        metadata=metadata,
    ).candidate()


def secret_custody_correlation_for(
    *,
    workspace_id: str,
    provider_registration_id: str,
    reference: SecretReference,
    intent: SecretUseIntent,
    actor_subject: str,
    operation_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    activity_id: str | None = None,
    effect_id: str | None = None,
) -> str:
    """Derive retry-stable correlation for one generated-secret custody write."""

    _require_identifier(workspace_id, "workspace_id")
    _require_identifier(
        provider_registration_id,
        "provider_registration_id",
    )
    _require_secret_reference(reference, "reference")
    if not isinstance(intent, SecretUseIntent):
        raise SecretProviderRegistrationError(
            "secret custody correlation requires SecretUseIntent"
        )
    _require_identifier(actor_subject, "actor_subject")
    _require_optional_run_id(run_id)
    semantics = {
        "workspace_id": workspace_id,
        "provider_registration_id": provider_registration_id,
        "reference_id": reference.reference_id,
        "intent": intent.value,
        "actor_subject": actor_subject,
        "operation_id": operation_id,
        "session_id": session_id,
        "run_id": run_id,
        "activity_id": activity_id,
        "effect_id": effect_id,
    }
    return f"secret-custody:{_digest(semantics)}"


def secret_use_correlation_for(
    *,
    workspace_id: str,
    reference: SecretReference,
    intent: SecretUseIntent,
    actor_subject: str,
    operation_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    activity_id: str | None = None,
    effect_id: str | None = None,
    probe_id: str | None = None,
) -> str:
    """Derive retry-stable correlation for one exact secret use."""

    _require_identifier(workspace_id, "workspace_id")
    _require_secret_reference(reference, "reference")
    if not isinstance(intent, SecretUseIntent):
        raise SecretProviderRegistrationError(
            "secret use correlation requires SecretUseIntent"
        )
    _require_identifier(actor_subject, "actor_subject")
    _require_optional_run_id(run_id)
    semantics = {
        "workspace_id": workspace_id,
        "reference_id": reference.reference_id,
        "intent": intent.value,
        "actor_subject": actor_subject,
        "operation_id": operation_id,
        "session_id": session_id,
        "run_id": run_id,
        "activity_id": activity_id,
        "effect_id": effect_id,
        "probe_id": probe_id,
    }
    return f"secret-use:{_digest(semantics)}"


def secret_provider_registration_id_for(
    *,
    workspace_id: str,
    provider_id: SecretProviderId,
    provider_kind: SecretProviderKind,
    display_name: str,
    endpoint_reference: SecretProviderEndpointReference,
    credential_reference: SecretReference,
    allowed_reference_prefixes: tuple[SecretReference, ...],
    allowed_intents: tuple[SecretUseIntent, ...],
    supersedes_registration_id: str | None,
    metadata: Mapping[str, object],
) -> str:
    provisional = RegisteredSecretProvider(
        registration_id="sprov_candidate",
        workspace_id=workspace_id,
        provider_id=provider_id,
        provider_kind=provider_kind,
        display_name=display_name,
        endpoint_reference=endpoint_reference,
        credential_reference=credential_reference,
        allowed_reference_prefixes=allowed_reference_prefixes,
        allowed_intents=allowed_intents,
        admitted_by="candidate",
        admitted_at="candidate",
        supersedes_registration_id=supersedes_registration_id,
        metadata=metadata,
    )
    digest = _digest(_provider_semantics(provisional))
    return f"sprov_{digest}"


def secret_reference_registration_id_for(
    *,
    workspace_id: str,
    reference: SecretReference,
    provider_registration_id: str,
    allowed_intents: tuple[SecretUseIntent, ...],
    supersedes_registration_id: str | None,
    metadata: Mapping[str, object],
) -> str:
    provisional = RegisteredSecretReference(
        registration_id="sref_candidate",
        workspace_id=workspace_id,
        reference=reference,
        provider_registration_id=provider_registration_id,
        allowed_intents=allowed_intents,
        admitted_by="candidate",
        admitted_at="candidate",
        supersedes_registration_id=supersedes_registration_id,
        metadata=metadata,
    )
    digest = _digest(_reference_semantics(provisional))
    return f"sref_{digest}"


def _validate_reference_admission(
    candidate: RegisteredSecretReference,
    provider: RegisteredSecretProvider,
) -> None:
    if candidate.workspace_id != provider.workspace_id:
        raise SecretProviderRegistrationError(
            "secret reference provider must belong to the same workspace"
        )
    if candidate.reference.provider_id != provider.provider_id:
        raise SecretProviderRegistrationError(
            "secret reference provider identity does not match registration"
        )
    if not set(candidate.allowed_intents).issubset(provider.allowed_intents):
        raise SecretProviderRegistrationError(
            "secret reference intents exceed provider admission"
        )
    if not any(
        _reference_is_within(candidate.reference, prefix)
        for prefix in provider.allowed_reference_prefixes
    ):
        raise SecretProviderRegistrationError(
            "secret reference is outside provider admission prefixes"
        )


def _reference_is_within(
    reference: SecretReference,
    prefix: SecretReference,
) -> bool:
    return (
        reference.provider_id == prefix.provider_id
        and reference.path[: len(prefix.path)] == prefix.path
    )


def _provider_semantics(provider: RegisteredSecretProvider) -> dict[str, object]:
    return {
        "workspace_id": provider.workspace_id,
        "provider_id": provider.provider_id.value,
        "provider_kind": provider.provider_kind.value,
        "display_name": provider.display_name,
        "endpoint_reference": provider.endpoint_reference.reference_id,
        "credential_reference": provider.credential_reference.reference_id,
        "allowed_reference_prefixes": [
            reference.reference_id
            for reference in provider.allowed_reference_prefixes
        ],
        "allowed_intents": [intent.value for intent in provider.allowed_intents],
        "supersedes_registration_id": provider.supersedes_registration_id,
        "metadata": dict(provider.metadata),
    }


def _reference_semantics(reference: RegisteredSecretReference) -> dict[str, object]:
    return {
        "workspace_id": reference.workspace_id,
        "reference_id": reference.reference.reference_id,
        "provider_registration_id": reference.provider_registration_id,
        "allowed_intents": [intent.value for intent in reference.allowed_intents],
        "supersedes_registration_id": reference.supersedes_registration_id,
        "metadata": dict(reference.metadata),
    }


def _digest(value: Mapping[str, object]) -> str:
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _reference_prefixes(
    values: tuple[SecretReference, ...],
    provider_id: SecretProviderId,
) -> tuple[SecretReference, ...]:
    if not isinstance(values, tuple) or not values:
        raise SecretProviderRegistrationError(
            "allowed_reference_prefixes must be a nonempty tuple"
        )
    if not all(isinstance(value, SecretReference) for value in values):
        raise SecretProviderRegistrationError(
            "allowed_reference_prefixes must contain SecretReference"
        )
    ordered = tuple(sorted(set(values), key=lambda item: item.reference_id))
    if any(value.provider_id != provider_id for value in ordered):
        raise SecretProviderRegistrationError(
            "provider prefix identity does not match provider_id"
        )
    return ordered


def _intents(values: tuple[SecretUseIntent, ...]) -> tuple[SecretUseIntent, ...]:
    if not isinstance(values, tuple) or not values:
        raise SecretProviderRegistrationError(
            "allowed_intents must be a nonempty tuple"
        )
    if not all(isinstance(value, SecretUseIntent) for value in values):
        raise SecretProviderRegistrationError(
            "allowed_intents must contain SecretUseIntent"
        )
    return tuple(sorted(set(values), key=lambda item: item.value))


def _metadata(value: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(value, Mapping) or len(value) > 32:
        raise SecretProviderRegistrationError(
            "metadata must be a bounded mapping"
        )
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _IDENTIFIER.fullmatch(key):
            raise SecretProviderRegistrationError("metadata key is malformed")
        normalized = key.lower().replace("-", "_")
        if normalized in _SECRET_SHAPED_METADATA_KEYS:
            raise SecretProviderRegistrationError(
                "metadata must not contain secret-bearing fields"
            )
        if not isinstance(item, (str, int, float, bool)) and item is not None:
            raise SecretProviderRegistrationError(
                "metadata values must be bounded scalars"
            )
        if isinstance(item, float) and not math.isfinite(item):
            raise SecretProviderRegistrationError(
                "metadata numeric values must be finite"
            )
        if isinstance(item, str):
            _require_bounded_text(item, f"metadata.{key}", maximum=512)
            lowered = item.lower()
            if any(marker in lowered for marker in _SECRET_VALUE_MARKERS):
                raise SecretProviderRegistrationError(
                    "metadata must not contain endpoint or secret material"
                )
        result[key] = item
    return result


def _require_command(command: object, expected: type[object]) -> None:
    if not isinstance(command, expected):
        raise SecretProviderRegistrationError(
            f"command must be {expected.__name__}"
        )


def _require_scope(
    scopes: tuple[PolicyScope, ...],
    required: PolicyScope,
) -> None:
    if required not in scopes:
        raise SecretProviderAuthorizationDenied(
            f"secret provider operation requires {required.value}"
        )


def _scopes(value: tuple[PolicyScope, ...]) -> tuple[PolicyScope, ...]:
    if not isinstance(value, tuple) or not all(
        isinstance(scope, PolicyScope) for scope in value
    ):
        raise SecretProviderRegistrationError(
            "actor_scopes must be a tuple of PolicyScope"
        )
    return tuple(dict.fromkeys(value))


def _require_secret_reference(value: object, field_name: str) -> None:
    if not isinstance(value, SecretReference):
        raise SecretProviderRegistrationError(
            f"{field_name} requires SecretReference"
        )
    if not _SECRET_REFERENCE_PREFIX.fullmatch(value.reference_id):
        raise SecretProviderRegistrationError(
            f"{field_name} is malformed"
        )


def _require_identifier(value: object, field_name: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise SecretProviderRegistrationError(f"{field_name} is malformed")


def _require_correlation_identifier(value: object, field_name: str) -> None:
    if not isinstance(value, str) or not _CORRELATION_IDENTIFIER.fullmatch(value):
        raise SecretProviderRegistrationError(f"{field_name} is malformed")


def _require_optional_correlation_identifier(
    value: object,
    field_name: str,
) -> None:
    if value is not None:
        _require_correlation_identifier(value, field_name)


def _require_optional_run_id(value: object) -> None:
    if value is None:
        return
    try:
        RunId(value)  # type: ignore[arg-type]
    except ValueError:
        valid = False
    else:
        valid = True
    if not valid:
        raise SecretProviderRegistrationError("run_id is malformed")


def _require_optional_activity_id(value: object) -> None:
    if value is None:
        return
    try:
        ActivityId(value)  # type: ignore[arg-type]
    except ValueError:
        pass
    else:
        return
    raise SecretProviderRegistrationError("activity_id is malformed")


def _require_bounded_text(
    value: object,
    field_name: str,
    *,
    maximum: int,
) -> None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > maximum
        or any(ord(character) < 32 for character in value)
    ):
        raise SecretProviderRegistrationError(
            f"{field_name} must be nonempty bounded text"
        )


def _require_public_text(
    value: object,
    field_name: str,
    *,
    maximum: int,
) -> None:
    _require_bounded_text(value, field_name, maximum=maximum)
    lowered = str(value).lower()
    if any(marker in lowered for marker in _SECRET_VALUE_MARKERS):
        raise SecretProviderRegistrationError(
            f"{field_name} must not contain endpoint or secret material"
        )


def _validate_revocation_evidence(
    revoked: bool,
    revoked_by: str | None,
    revoked_at: str | None,
) -> None:
    if revoked:
        _require_identifier(revoked_by, "revoked_by")
        _require_bounded_text(revoked_at, "revoked_at", maximum=128)
        return
    if revoked_by is not None or revoked_at is not None:
        raise SecretProviderRegistrationError(
            "revocation evidence requires revoked status"
        )
