"""Pure immutable configuration artifacts retained in deployment graphs."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
import hashlib
import json
from pathlib import PurePosixPath
import re
import tomllib
from typing import Mapping



MAX_CONFIGURATION_BYTES = 262_144
_ARTIFACT_ID = re.compile(r"[a-z][a-z0-9-]{0,62}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TARGET_SEGMENT = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_SECRET_ASSIGNMENT = re.compile(
    r"(?im)^\s*(?:password|secret|token|credential|private_key|api_key)\s*[:=]"
)
_SECRET_KEYS = ("password", "secret", "token", "credential", "private_key", "api_key")
_FORBIDDEN_ROOTS = ("/dev", "/proc", "/run/secrets", "/sys", "/var/run/docker.sock")


class ConfigurationMediaType(StrEnum):
    TEXT = "text/plain"
    JSON = "application/json"
    YAML = "application/yaml"
    TOML = "application/toml"


class ConfigurationFileMode(StrEnum):
    OWNER_READ_ONLY = "0400"
    READ_ONLY = "0444"


class ConfigurationArtifactError(ValueError):
    """A configuration artifact cannot enter durable topology."""


@dataclass(frozen=True, order=True)
class ConfigurationArtifactRequirement:
    """One declared configuration file slot, without an instance payload."""

    artifact_id: str
    target_path: str
    media_type: ConfigurationMediaType
    file_mode: ConfigurationFileMode = ConfigurationFileMode.READ_ONLY

    def __post_init__(self) -> None:
        if type(self.artifact_id) is not str or type(self.target_path) is not str:
            raise ConfigurationArtifactError("configuration requirement fields are malformed")
        _validate_configuration_slot(self.artifact_id, self.target_path, self.media_type, self.file_mode)

    def descriptor(self) -> dict[str, str]:
        if type(self) is not ConfigurationArtifactRequirement:
            raise ConfigurationArtifactError("configuration requirement is malformed")
        checked = replace(self)
        return {
            "artifact_id": checked.artifact_id,
            "target_path": checked.target_path,
            "media_type": checked.media_type.value,
            "file_mode": checked.file_mode.value,
        }

    @classmethod
    def from_descriptor(cls, value: Mapping[str, object]) -> "ConfigurationArtifactRequirement":
        expected = {"artifact_id", "target_path", "media_type", "file_mode"}
        try:
            if (cls is not ConfigurationArtifactRequirement or not isinstance(value, Mapping)
                    or set(value) != expected or any(type(value[name]) is not str for name in expected)):
                raise ValueError
            return cls(value["artifact_id"], value["target_path"],
                       ConfigurationMediaType(value["media_type"]), ConfigurationFileMode(value["file_mode"]))
        except (TypeError, ValueError, KeyError, AttributeError):
            failure = ConfigurationArtifactError("configuration requirement descriptor is malformed")
        raise failure


def _validate_configuration_slot(artifact_id, target_path, media_type, file_mode) -> None:
    """Shared field grammar for declared slots and concrete artifacts."""
    if not isinstance(artifact_id, str) or not _ARTIFACT_ID.fullmatch(artifact_id):
        raise ConfigurationArtifactError("configuration artifact identity is invalid")
    validate_configuration_target_path(target_path)
    if not isinstance(media_type, ConfigurationMediaType):
        raise TypeError("configuration media type must be ConfigurationMediaType")
    if not isinstance(file_mode, ConfigurationFileMode):
        raise TypeError("configuration file mode must be ConfigurationFileMode")


@dataclass(frozen=True, order=True)
class ConfigurationArtifact:
    """One bounded, secret-free file intended for a container path."""

    artifact_id: str
    target_path: str
    media_type: ConfigurationMediaType
    content: str = field(compare=False, repr=False)
    file_mode: ConfigurationFileMode = ConfigurationFileMode.READ_ONLY
    source_digest: str | None = field(default=None, repr=False)
    content_digest: str = field(init=False)

    def __post_init__(self) -> None:
        _validate_configuration_slot(self.artifact_id, self.target_path, self.media_type, self.file_mode)
        if not isinstance(self.content, str):
            raise TypeError("configuration content must be text")
        encoded = self.content.encode("utf-8")
        if not encoded or len(encoded) > MAX_CONFIGURATION_BYTES or "\x00" in self.content:
            raise ConfigurationArtifactError("configuration content is empty or exceeds its bound")
        _validate_configuration_content(self.content, self.media_type)
        content_digest = hashlib.sha256(encoded).hexdigest()
        object.__setattr__(self, "content_digest", content_digest)
        if self.source_digest is None:
            object.__setattr__(self, "source_digest", content_digest)
        elif not isinstance(self.source_digest, str) or not _DIGEST.fullmatch(
            self.source_digest
        ):
            raise ConfigurationArtifactError("configuration source digest is invalid")

    def descriptor(self) -> dict[str, str]:
        return {
            "artifact_id": self.artifact_id,
            "target_path": self.target_path,
            "media_type": self.media_type.value,
            "content": self.content,
            "content_digest": self.content_digest,
            "file_mode": self.file_mode.value,
            "source_digest": self.source_digest,
        }

    @classmethod
    def from_descriptor(cls, value: Mapping[str, object]) -> "ConfigurationArtifact":
        expected = {
            "artifact_id",
            "target_path",
            "media_type",
            "content",
            "content_digest",
            "file_mode",
            "source_digest",
        }
        if set(value) != expected or not all(
            isinstance(value[name], str) for name in expected
        ):
            raise ConfigurationArtifactError("configuration artifact descriptor is malformed")
        try:
            artifact = cls(
                artifact_id=value["artifact_id"],
                target_path=value["target_path"],
                media_type=ConfigurationMediaType(value["media_type"]),
                content=value["content"],
                file_mode=ConfigurationFileMode(value["file_mode"]),
                source_digest=value["source_digest"],
            )
        except (TypeError, ValueError) as error:
            raise ConfigurationArtifactError(
                "configuration artifact descriptor is malformed"
            ) from error
        if artifact.content_digest != value["content_digest"]:
            raise ConfigurationArtifactError("configuration artifact digest does not match content")
        return artifact


def single_file_content_edit(before, after) -> ConfigurationArtifact | None:
    """Return the edited artifact if only one existing slot changes content."""
    removed = set(before) - set(after)
    added = set(after) - set(before)
    if len(removed) != 1 or len(added) != 1:
        return None
    original, = removed
    updated, = added
    if (original.content_digest != updated.content_digest
            and replace(updated, content=original.content, source_digest=original.source_digest) == original):
        return updated
    return None


def validate_configuration_target_path(value: str) -> None:
    """Reject paths that cannot safely become container file targets."""

    if not isinstance(value, str) or not value.startswith("/") or value.endswith("/"):
        raise ConfigurationArtifactError("configuration target must be an absolute file path")
    path = PurePosixPath(value)
    if str(path) != value or ".." in path.parts or value == "/":
        raise ConfigurationArtifactError("configuration target path is not normalized")
    if any(not _TARGET_SEGMENT.fullmatch(part) for part in path.parts[1:]):
        raise ConfigurationArtifactError("configuration target path contains unsafe characters")
    if any(value == root or value.startswith(f"{root}/") for root in _FORBIDDEN_ROOTS):
        raise ConfigurationArtifactError("configuration target path is reserved")


def _validate_configuration_content(
    content: str,
    media_type: ConfigurationMediaType,
) -> None:
    if "-----BEGIN PRIVATE KEY-----" in content or re.search(r"://[^/@\s]+:[^/@\s]+@", content):
        raise ConfigurationArtifactError("configuration content contains secret-shaped data")
    parsed: object | None = None
    if media_type is ConfigurationMediaType.JSON:
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as error:
            raise ConfigurationArtifactError("JSON configuration content is malformed") from error
    elif media_type is ConfigurationMediaType.TOML:
        try:
            parsed = tomllib.loads(content)
        except tomllib.TOMLDecodeError as error:
            raise ConfigurationArtifactError("TOML configuration content is malformed") from error
    elif media_type is ConfigurationMediaType.YAML:
        try:
            import yaml
        except ModuleNotFoundError as error:
            raise ConfigurationArtifactError(
                "YAML configuration validation requires PyYAML"
            ) from error
        try:
            parsed = yaml.safe_load(content)
        except yaml.YAMLError as error:
            raise ConfigurationArtifactError("YAML configuration content is malformed") from error
    if parsed is not None and _contains_secret_key(parsed):
        raise ConfigurationArtifactError("configuration content contains secret-shaped data")
    if media_type is ConfigurationMediaType.TEXT and _SECRET_ASSIGNMENT.search(content):
        raise ConfigurationArtifactError("configuration content contains secret-shaped data")


def _contains_secret_key(value: object, seen: set[int] | None = None) -> bool:
    seen = set() if seen is None else seen
    if isinstance(value, (dict, list, tuple)):
        identity = id(value)
        if identity in seen:
            return False
        seen.add(identity)
    if isinstance(value, dict):
        return any(
            any(marker in str(key).lower() for marker in _SECRET_KEYS)
            or _contains_secret_key(item, seen)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_secret_key(item, seen) for item in value)
    return False
