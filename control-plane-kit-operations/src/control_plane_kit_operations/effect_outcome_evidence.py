"""Pure durable evidence for direct runtime-effect outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import hashlib
import re

import rfc8785

from control_plane_kit_core.configuration_installation import (
    ConfigurationInstallationDisposition, configuration_installation_receipt_for_observation,
)
from control_plane_kit_core.configuration_invocation import ConfigurationInvocationCorrelation
from control_plane_kit_core.planning import ActivityId, ReconcileNode
from control_plane_kit_core.operations import (
    EffectAttemptIdentity,
    EffectAttemptStatus,
    EffectAttemptTransition,
    EffectAttemptTransitionKind,
    EffectResultKind,
    FailureCategory,
    RunId,
)
from control_plane_kit_core.receiver_health_read_results import ReceiverHealthReadResultProfile
from control_plane_kit_core.probe_intents import (
    EndpointContext,
    LiteralEndpointMaterial,
    RuntimeEndpointObservation,
    SecretEndpointMaterial,
)
from control_plane_kit_core.runtime_effect_observation import (
    RuntimeEffectObservationEvidence,
    RuntimeEffectObservationFailure,
    RuntimeEffectObservationResult,
    RuntimeEffectObservedAbsent,
    RuntimeEffectObservedConflict,
    RuntimeEffectObservedFailed,
    RuntimeEffectObservedIndeterminate,
    RuntimeEffectObservedSucceeded,
    RuntimeEffectObserverUnsupported,
    runtime_effect_observation_fingerprint,
    runtime_effect_request_for_intent,
    runtime_effect_result_fingerprint,
)
from control_plane_kit_core.secret_installation import (
    secret_installation_receipt_for_observation,
    secret_installation_receipt_for_result,
)
from control_plane_kit_core.runtime_effects import (
    RuntimeEffectContractError,
    RuntimeEffectKind,
    RuntimeEffectResult,
)
from control_plane_kit_core.types import Protocol
from control_plane_kit_core.verification import (
    HttpCheck,
    HttpVerificationEvidence,
    VerificationCapability,
    VerificationCompleted,
    VerificationOutcome,
)

from control_plane_kit_operations.effect_attempt_intent_evidence import (
    EffectAttemptIntentRecord,
)
from control_plane_kit_operations.effect_attempts import EffectAttemptRecord
from control_plane_kit_operations.records import (
    ActivityPlanRecord,
    ActivityPlanStatus,
    BoundedEvidence,
    FailureEvidence,
    ExecutionRequestRecord,
    ObservationFreshness,
    ObservationRecord,
    ObservationStatus,
    OperationsRecordError,
    ProbeKind,
    ProbeOutcome,
    _validate_text,
)
from control_plane_kit_operations.plan_derivation import PlanDerivationProfile


class EffectOutcomeProfile(StrEnum):
    """Closed provenance for one direct effect-attempt outcome."""

    EXECUTION_RESULT = "execution-result"
    PROVIDER_OBSERVATION = "provider-observation"
    NATIVE_CONNECTION = "native-connection"


class _OutcomeError(StrEnum):
    EVIDENCE = "effect outcome evidence is invalid"
    RECORD = "effect outcome record is invalid"
    OBSERVATION = "effect outcome observation projection is invalid"

    @property
    def raised(self) -> None:
        raise OperationsRecordError(self.value)


_EXECUTION_ROWS = {
    EffectResultKind.SUCCEEDED: (
        EffectAttemptStatus.SUCCEEDED,
        EffectAttemptTransitionKind.SUCCEEDED,
        None,
    ),
    EffectResultKind.FAILED: (
        EffectAttemptStatus.FAILED,
        EffectAttemptTransitionKind.FAILED,
        (
            FailureCategory.TERMINAL,
            "runtime.effect-failed",
            "runtime effect reported failure",
        ),
    ),
    EffectResultKind.UNSUPPORTED: (
        EffectAttemptStatus.UNSUPPORTED,
        EffectAttemptTransitionKind.UNSUPPORTED,
        (
            FailureCategory.OPERATOR_REVIEW,
            "runtime.effect-unsupported",
            "runtime effect is unsupported",
        ),
    ),
    EffectResultKind.UNCERTAIN: (
        EffectAttemptStatus.UNCERTAIN,
        EffectAttemptTransitionKind.UNCERTAIN,
        (
            FailureCategory.UNCERTAIN,
            "runtime.effect-uncertain",
            "runtime effect outcome is uncertain",
        ),
    ),
}

_OBSERVATION_ROWS = {
    RuntimeEffectObservedSucceeded: (
        EffectAttemptStatus.SUCCEEDED,
        EffectAttemptTransitionKind.SUCCEEDED,
        None,
    ),
    RuntimeEffectObservedFailed: (
        EffectAttemptStatus.FAILED,
        EffectAttemptTransitionKind.FAILED,
        (
            FailureCategory.TERMINAL,
            "runtime.effect-observed-failed",
            "runtime observer confirmed failure",
        ),
    ),
    RuntimeEffectObservedAbsent: (
        EffectAttemptStatus.UNCERTAIN,
        EffectAttemptTransitionKind.UNCERTAIN,
        (
            FailureCategory.UNCERTAIN,
            "runtime.effect-observed-absent",
            "runtime observer found no matching effect",
        ),
    ),
    RuntimeEffectObservedConflict: (
        EffectAttemptStatus.UNCERTAIN,
        EffectAttemptTransitionKind.UNCERTAIN,
        (
            FailureCategory.UNCERTAIN,
            "runtime.effect-observed-conflict",
            "runtime observer found conflicting effect truth",
        ),
    ),
    RuntimeEffectObservedIndeterminate: (
        EffectAttemptStatus.UNCERTAIN,
        EffectAttemptTransitionKind.UNCERTAIN,
        (
            FailureCategory.UNCERTAIN,
            "runtime.effect-observed-indeterminate",
            "runtime observer could not determine effect truth",
        ),
    ),
    RuntimeEffectObserverUnsupported: (
        EffectAttemptStatus.UNCERTAIN,
        EffectAttemptTransitionKind.UNCERTAIN,
        (
            FailureCategory.OPERATOR_REVIEW,
            "runtime.effect-observer-unsupported",
            "runtime observer does not support this effect",
        ),
    ),
}

_HTTP_VERIFICATION_ROWS = {
    VerificationOutcome.PASSED: (
        ObservationStatus.VERIFIED,
        ProbeOutcome.HEALTHY,
    ),
    VerificationOutcome.FAILED: (
        ObservationStatus.VERIFICATION_FAILED,
        ProbeOutcome.UNHEALTHY,
    ),
    VerificationOutcome.TIMED_OUT: (
        ObservationStatus.TIMED_OUT,
        ProbeOutcome.TIMED_OUT,
    ),
    VerificationOutcome.MALFORMED: (
        ObservationStatus.MALFORMED,
        ProbeOutcome.MALFORMED,
    ),
    VerificationOutcome.REJECTED: (
        ObservationStatus.REJECTED,
        ProbeOutcome.UNKNOWN,
    ),
}

_FIXED_HTTP_VERIFICATION_CATEGORIES = {
    VerificationOutcome.TIMED_OUT: "policy-exhausted",
    VerificationOutcome.MALFORMED: "response-oversized",
    VerificationOutcome.REJECTED: "response-rejected",
}


def _validated_attempt(
    value: object,
    error: _OutcomeError,
) -> EffectAttemptRecord:
    if value.__class__ is not EffectAttemptRecord:
        error.raised
    validated = None
    try:
        validated = EffectAttemptRecord(
            value.state,
            value.original_start_event,
            value.latest_transition_event,
        )
    except OperationsRecordError:
        pass
    if validated is None:
        error.raised
    return validated


def _legacy_effect_outcome_failure(
    outcome: EffectAttemptOutcome,
) -> FailureEvidence | None:
    row = outcome.failure_row
    if row is None:
        return None
    return FailureEvidence(
        category=row[0],
        code=row[1],
        message=row[2],
        details=BoundedEvidence.from_mapping(
            {
                "effect_outcome": {
                    "profile": outcome.profile.value,
                    "outcome_fingerprint": outcome.outcome_fingerprint,
                }
            }
        ),
    )


class _EffectOutcomeValue:
    @property
    def profile(self) -> EffectOutcomeProfile:
        if self.__class__ is ExecutionEffectOutcome:
            return EffectOutcomeProfile.EXECUTION_RESULT
        return EffectOutcomeProfile.PROVIDER_OBSERVATION

    @property
    def effect_id(self) -> str:
        if self.__class__ is ExecutionEffectOutcome:
            return self.result.effect_id
        return self.observation.effect_id

    @property
    def outcome_fingerprint(self) -> str:
        if self.__class__ is ExecutionEffectOutcome:
            return runtime_effect_result_fingerprint(self.result)
        return runtime_effect_observation_fingerprint(self.observation)

    @property
    def endpoint_observations(self) -> tuple:
        if self.__class__ is ExecutionEffectOutcome:
            return self.result.observations
        return self.observation.observations

    @property
    def status(self) -> EffectAttemptStatus:
        if self.__class__ is ExecutionEffectOutcome:
            return _EXECUTION_ROWS[self.result.kind][0]
        return _OBSERVATION_ROWS[self.observation.__class__][0]

    @property
    def transition_kind(self) -> EffectAttemptTransitionKind:
        if self.__class__ is ExecutionEffectOutcome:
            return _EXECUTION_ROWS[self.result.kind][1]
        return _OBSERVATION_ROWS[self.observation.__class__][1]

    @property
    def failure_row(self) -> tuple | None:
        if self.__class__ is ExecutionEffectOutcome:
            return _EXECUTION_ROWS[self.result.kind][2]
        return _OBSERVATION_ROWS[self.observation.__class__][2]

    @property
    def observation_count(self) -> int:
        count = 0
        for _ in self.endpoint_observations:
            count += 1
        return count

    @property
    def _descriptor(self) -> dict[str, object]:
        identity = self.identity
        return {
            "profile": self.profile.value,
            "identity": {
                "run_id": identity.run_id.value,
                "activity_id": identity.activity_id,
                "attempt": identity.attempt,
            },
            "effect_id": self.effect_id,
            "request_fingerprint": self.request_fingerprint,
            "outcome_fingerprint": self.outcome_fingerprint,
            "transition_kind": self.transition_kind.value,
            "observation_count": self.observation_count,
        }

    @property
    def _bounded_evidence(self) -> list[BoundedEvidence]:
        effect_outcome = {
            "profile": self.profile.value,
            "outcome_fingerprint": self.outcome_fingerprint,
        }
        if (
            self.__class__ is ExecutionEffectOutcome
            and self.result.kind is EffectResultKind.FAILED
        ):
            category = self.result.failure.code
            category_admitted = (
                category.__class__ is str and category != "" and not category[128:]
            )
            namespace_seen = False
            segment_start = True
            previous_hyphen = False
            for character in category if category_admitted else ():
                if "a" <= character <= "z":
                    segment_start = False
                    previous_hyphen = False
                elif "0" <= character <= "9" and not segment_start:
                    previous_hyphen = False
                elif character == "-" and not segment_start and not previous_hyphen:
                    previous_hyphen = True
                elif character == "." and not segment_start and not previous_hyphen:
                    namespace_seen = True
                    segment_start = True
                else:
                    category_admitted = False
            if segment_start or previous_hyphen or not namespace_seen:
                category_admitted = False
            if category_admitted:
                effect_outcome["runtime_failure_code"] = category

        mappings = [
            {
                "effect_outcome": effect_outcome,
            }
        ]
        for observation in self.endpoint_observations:
            if type(observation) is RuntimeEndpointObservation:
                mappings.append({"runtime_endpoint": observation.descriptor()})
            else:
                mappings.append(
                    {"verification_completion": observation.descriptor()}
                )
        return [BoundedEvidence.from_mapping(value) for value in mappings]

    @property
    def _admitted(self) -> bool:
        if self.__class__ not in (ExecutionEffectOutcome, ObservedEffectOutcome):
            return False
        if self.identity.__class__ is not EffectAttemptIdentity:
            return False
        identity = self.identity
        if (
            identity.run_id.__class__ is not RunId
            or identity.run_id.value.__class__ is not str
            or identity.activity_id.__class__ is not str
            or identity.attempt.__class__ is not int
            or not 1 <= identity.attempt <= 2_147_483_647
        ):
            return False

        if self.__class__ is ExecutionEffectOutcome:
            if (
                self.result.__class__ is not RuntimeEffectResult
                or self.result.kind.__class__ is not EffectResultKind
                or self.result.kind not in _EXECUTION_ROWS
                or self.result.observations.__class__ is not tuple
                or self.request_fingerprint.__class__ is not str
            ):
                return False
        else:
            if (
                self.observation.__class__ not in _OBSERVATION_ROWS
                or self.observation.evidence.__class__
                is not RuntimeEffectObservationEvidence
                or self.observation.observations.__class__ is not tuple
            ):
                return False

        texts = [
            (identity.run_id.value, 200, "identity"),
            (identity.activity_id, 200, "identity"),
            (self.effect_id, 512, "text"),
            (self.request_fingerprint, 64, "fingerprint"),
        ]
        if self.__class__ is ObservedEffectOutcome:
            failure = self.observation.failure
            if failure is not None:
                if failure.__class__ is not RuntimeEffectObservationFailure:
                    return False
                texts += [(failure.code, 512, "text"), (failure.message, 512, "text")]
                if failure.details is not None and (
                    failure.details.__class__
                    is not RuntimeEffectObservationEvidence
                ):
                    return False
            requires_failure = self.observation.__class__ in (
                RuntimeEffectObservedFailed,
                RuntimeEffectObservedConflict,
                RuntimeEffectObservedIndeterminate,
                RuntimeEffectObserverUnsupported,
            )
            if requires_failure != (failure is not None):
                return False
            if self.observation.__class__ in (
                RuntimeEffectObservedAbsent,
                RuntimeEffectObserverUnsupported,
            ) and self.endpoint_observations:
                return False

        for observation in self.endpoint_observations:
            if type(observation) is RuntimeEndpointObservation:
                if (
                    observation.protocol.__class__ is not Protocol
                    or observation.context.__class__ is not EndpointContext
                ):
                    return False
                address_class = observation.address.__class__
                if address_class not in (
                    LiteralEndpointMaterial,
                    SecretEndpointMaterial,
                ):
                    return False
                texts += [
                    (observation.subject_id, 512, "text"),
                    (observation.socket_name, 512, "text"),
                    (observation.graph_id, 512, "text"),
                    (
                        observation.address.value
                        if address_class is LiteralEndpointMaterial
                        else observation.address.reference_id,
                        512,
                        "text",
                    ),
                ]
            elif type(observation) is not VerificationCompleted:
                return False

        for value, maximum, grammar in texts:
            if (
                type(value) is not str
                or not value
                or len(value) > maximum
                or any(ord(character) < 32 for character in value)
            ):
                return False
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return False
            if grammar == "fingerprint":
                if not value[63:] or value[64:]:
                    return False
                for character in value:
                    if character not in "0123456789abcdef":
                        return False
            if grammar == "identity":
                first = value[0]
                if not (
                    "A" <= first <= "Z"
                    or "a" <= first <= "z"
                    or "0" <= first <= "9"
                ):
                    return False
                for character in value[1:]:
                    if not (
                        "A" <= character <= "Z"
                        or "a" <= character <= "z"
                        or "0" <= character <= "9"
                        or character in "._:-"
                    ):
                        return False

        for endpoint in self.endpoint_observations:
            if type(endpoint) is VerificationCompleted:
                continue
            admitted = True
            try:
                material = endpoint.address
                if material.__class__ is SecretEndpointMaterial:
                    material = SecretEndpointMaterial(material.reference_id)
                protocol = Protocol(
                    endpoint.protocol.transport,
                    endpoint.protocol.application,
                )
                RuntimeEndpointObservation(
                    endpoint.subject_id,
                    endpoint.socket_name,
                    endpoint.graph_id,
                    protocol,
                    endpoint.context,
                    material,
                )
            except (TypeError, ValueError):
                admitted = False
            if not admitted:
                return False

        accepted = True
        try:
            self.outcome_fingerprint
            self._bounded_evidence
        except (RuntimeEffectContractError, OperationsRecordError):
            accepted = False
        return accepted


@dataclass(frozen=True)
class ExecutionEffectOutcome(_EffectOutcomeValue):
    """One exact live execution result and its direct-attempt coordinates."""

    identity: EffectAttemptIdentity
    request_fingerprint: str
    result: RuntimeEffectResult = field(repr=False)

    def __post_init__(self) -> None:
        if not self._admitted:
            _OutcomeError.EVIDENCE.raised

    def descriptor(self) -> dict[str, object]:
        return self._descriptor


@dataclass(frozen=True)
class ObservedEffectOutcome(_EffectOutcomeValue):
    """One exact inspect-only observation and its direct-attempt coordinates."""

    identity: EffectAttemptIdentity
    observation: RuntimeEffectObservationResult = field(repr=False)

    def __post_init__(self) -> None:
        if not self._admitted:
            _OutcomeError.EVIDENCE.raised

    @property
    def request_fingerprint(self) -> str:
        return self.observation.request_fingerprint

    def descriptor(self) -> dict[str, object]:
        return self._descriptor


class NativeConnectionOutcome(StrEnum):
    """A completed correlated read; selector refusal is a different result."""

    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NativeConnectionRefused:
    """The native reader cannot select this request; no completed sample."""


@dataclass(frozen=True)
class NativeConnectionReadFailure:
    """The read boundary failed without a correlated sample; no error payload."""


def _native_timestamp_ns(value: object) -> int:
    # Preserve the reader's nanoseconds. datetime's microsecond conversion must
    # not round a sample across the ten-second acceptance boundary.
    if type(value) is not str:
        raise OperationsRecordError("native sample timestamp is invalid")
    matched = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:\.([0-9]{1,9}))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value)
    if matched is None:
        raise OperationsRecordError("native sample timestamp is invalid")
    local, fraction, offset = matched.groups()
    parsed = datetime.fromisoformat(local)
    offset_seconds = 0 if offset == "Z" else (int(offset[1:3]) * 60 + int(offset[4:])) * 60
    if offset[0] == "-":
        offset_seconds = -offset_seconds
    return ((parsed.toordinal() * 86400 + parsed.hour * 3600 + parsed.minute * 60 + parsed.second)
        * 1_000_000_000 + int((fraction or "").ljust(9, "0")) - offset_seconds * 1_000_000_000)


class NativeConnectionDiagnostic(StrEnum):
    """Fixed rejection stage, never provider text or an assertion of root cause."""

    INITIAL_EVIDENCE_UNAVAILABLE = "initial-evidence-unavailable"
    CONTAINER_STATE_INELIGIBLE = "container-state-ineligible"
    SAMPLE_MISSING = "sample-missing"
    BINDING_MISMATCH = "binding-mismatch"
    FRESHNESS_REJECTED = "freshness-rejected"
    IMAGE_EVIDENCE_UNAVAILABLE = "image-evidence-unavailable"
    IMAGE_OR_MOUNT_MISMATCH = "image-or-mount-mismatch"
    CONFIGURATION_EVIDENCE_REJECTED = "configuration-evidence-rejected"
    FINAL_EVIDENCE_UNAVAILABLE = "final-evidence-unavailable"
    SNAPSHOT_CHANGED = "snapshot-changed"
    SAMPLE_INVALID = "sample-invalid"


@dataclass(frozen=True)
class NativeConnectionObservation:
    """Bounded original passive evidence with no provider body or token."""

    outcome: NativeConnectionOutcome
    effect_id: str
    activity_id: str
    container_id: str | None = None
    sample_start: str | None = None
    sample_end: str | None = None
    ready_connections: int | None = None
    connector_id: str | None = None
    diagnostic: NativeConnectionDiagnostic | None = None

    def __post_init__(self):
        if type(self.outcome) is not NativeConnectionOutcome:
            raise OperationsRecordError("native observation disposition is invalid")
        for value, bound in ((self.effect_id, 512), (self.activity_id, 200)):
            _validate_text(value, "native observation correlation")
            if (type(value) is not str or len(value) > bound
                    or any(0xD800 <= ord(character) <= 0xDFFF for character in value)):
                raise OperationsRecordError("native observation correlation is invalid")
        if self.container_id is not None and (type(self.container_id) is not str
                or re.fullmatch(r"[0-9a-f]{64}", self.container_id) is None):
            raise OperationsRecordError("native observation container identity is invalid")
        if self.connector_id is not None and (type(self.connector_id) is not str
                or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", self.connector_id) is None
                or self.connector_id == "00000000-0000-0000-0000-000000000000"):
            raise OperationsRecordError("native observation connector identity is invalid")
        if self.ready_connections is not None and (type(self.ready_connections) is not int
                or not 0 <= self.ready_connections <= 2**64 - 1):
            raise OperationsRecordError("native observation ready count is invalid")
        samples = (self.container_id, self.sample_start, self.sample_end)
        if any(value is not None for value in samples):
            if any(value is None for value in samples):
                raise OperationsRecordError("native observation sample is incomplete")
            if _native_timestamp_ns(self.sample_start) > _native_timestamp_ns(self.sample_end):
                raise OperationsRecordError("native observation sample order is invalid")
        if self.outcome is NativeConnectionOutcome.CONNECTED and (
                self.sample_end is None or self.connector_id is None
                or self.ready_connections is None or self.ready_connections < 1):
            raise OperationsRecordError("connected native observation is incomplete")
        if self.outcome is NativeConnectionOutcome.DISCONNECTED and (
                self.sample_end is None or self.ready_connections != 0 or self.connector_id is None):
            raise OperationsRecordError("disconnected native observation is contradictory")
        if self.outcome is NativeConnectionOutcome.UNKNOWN and (
                self.ready_connections is not None or self.connector_id is not None):
            raise OperationsRecordError("unknown native observation is contradictory")
        if self.diagnostic is not None and (
                type(self.diagnostic) is not NativeConnectionDiagnostic
                or self.outcome is not NativeConnectionOutcome.UNKNOWN
                or any(value is not None for value in (*samples, self.ready_connections, self.connector_id))):
            raise OperationsRecordError("native diagnostic observation is invalid")

    def descriptor(self):
        value = {"effect_id": self.effect_id, "activity_id": self.activity_id,
            "container_id": self.container_id, "sample_start": self.sample_start, "sample_end": self.sample_end,
            # Reader-v1 uses uint64; JCS numeric values cannot preserve its full
            # domain. Keep the actual value typed and fingerprint exact decimal.
            "ready_connections": None if self.ready_connections is None else str(self.ready_connections),
            "connector_id": self.connector_id, "outcome": self.outcome.value}
        # Omission preserves historical canonical bytes and their commitments.
        if self.diagnostic is not None:
            value["diagnostic"] = self.diagnostic.value
        return value


def _native_acceptance_reason(observation, accepted_at):
    if type(observation) is not NativeConnectionObservation:
        raise OperationsRecordError("native observation must be typed")
    observation.__post_init__()
    accepted = _native_timestamp_ns(accepted_at)
    if observation.sample_end is not None:
        age = accepted - _native_timestamp_ns(observation.sample_end)
        if age < 0:
            raise OperationsRecordError("native sample is in the acceptance future")
        if age > 10_000_000_000:
            return "stale-at-acceptance"
    return observation.outcome.value


@dataclass(frozen=True)
class NativeConnectionEffectOutcome(_EffectOutcomeValue):
    """Original sample and the immutable decision made at database acceptance."""

    identity: EffectAttemptIdentity
    request_fingerprint: str
    observation: NativeConnectionObservation = field(repr=False)
    accepted_at: str
    acceptance_reason: str

    def __post_init__(self):
        if not self._admitted:
            _OutcomeError.EVIDENCE.raised

    @classmethod
    def from_observation(cls, *, identity, request_fingerprint, observation, accepted_at):
        return cls(identity, request_fingerprint, observation, accepted_at,
            _native_acceptance_reason(observation, accepted_at))

    @property
    def _admitted(self):
        try:
            if (type(self) is not NativeConnectionEffectOutcome or type(self.identity) is not EffectAttemptIdentity
                    or type(self.observation) is not NativeConnectionObservation
                    or type(self.acceptance_reason) is not str):
                return False
            self.identity.__post_init__()
            return (type(self.request_fingerprint) is str
                and re.fullmatch(r"[0-9a-f]{64}", self.request_fingerprint) is not None
                and self.observation.activity_id == self.identity.activity_id
                and self.acceptance_reason == _native_acceptance_reason(self.observation, self.accepted_at))
        except (ValueError, TypeError, AttributeError, OverflowError):
            return False

    @property
    def profile(self):
        return EffectOutcomeProfile.NATIVE_CONNECTION

    @property
    def outcome_fingerprint(self):
        return hashlib.sha256(b"control-plane-kit.native-connection-acceptance.v1\0"
            + rfc8785.dumps(self.acceptance_descriptor())).hexdigest()

    def acceptance_descriptor(self):
        return {"observation": self.observation.descriptor(), "accepted_at": self.accepted_at,
            "acceptance_reason": self.acceptance_reason}

    @property
    def endpoint_observations(self):
        return ()

    @property
    def status(self):
        return EffectAttemptStatus.SUCCEEDED if self.acceptance_reason == "connected" else EffectAttemptStatus.NOT_READY

    @property
    def transition_kind(self):
        return EffectAttemptTransitionKind.SUCCEEDED if self.acceptance_reason == "connected" else EffectAttemptTransitionKind.NOT_READY

    @property
    def failure_row(self):
        return None

    def descriptor(self):
        return self._descriptor | {"accepted_at": self.accepted_at, "acceptance_reason": self.acceptance_reason}


# Native record representation does not widen generic mutation-fold admission.
EffectAttemptOutcome = ExecutionEffectOutcome | ObservedEffectOutcome | NativeConnectionEffectOutcome


def _observed_configuration_candidate(original):
    """The original operation selects plan validation, never receipt presence."""
    return (original.intent.kind is RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1
        and type(original.intent.operation) is ReconcileNode)


def _require_original_observation_plan(original, plan, *, request=None):
    """Verify supplied immutable plan correspondence without discovering current truth."""
    try:
        if type(original) is not EffectAttemptIntentRecord or type(plan) is not ActivityPlanRecord:
            raise ValueError
        EffectAttemptIntentRecord.__post_init__(original)
        ActivityPlanRecord.__post_init__(plan)
        source = original.intent.source
        if (plan.status is not ActivityPlanStatus.PLANNED
                or (plan.plan_id, plan.base_graph_id, plan.desired_graph_id) !=
                    (source.plan_id, source.base_graph_id, source.desired_graph_id)
                or plan.plan.activity(ActivityId(original.identity.activity_id)).operation != original.intent.operation):
            raise ValueError
        if request is not None:
            if (type(request) is not ExecutionRequestRecord
                    or (request.identity.workspace_id, request.identity.request_id,
                        request.identity.plan_id, request.identity.session_id) !=
                        (original.workspace_id, original.request_id, plan.plan_id, plan.session_id)):
                raise ValueError
        return plan.derivation_profile in (
            PlanDerivationProfile.MANAGED_UPDATE_V1,
            PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1,
            PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1,
            PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
            PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1)
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        pass
    raise OperationsRecordError("effect outcome original plan is invalid") from None


def _require_replaced_installation(plan, material, receipt):
    """Validate the configuration receipt against the approved predecessor when required.

    The Core secret receipt reader independently requires the same disposition
    and both incarnation fingerprints when the node has selected secrets.
    """
    from control_plane_kit_core.runtime_effects import FirstBindingPredecessor
    if receipt is None or receipt.disposition is not ConfigurationInstallationDisposition.REPLACED:
        raise ValueError
    if type(material.configuration_predecessor) is FirstBindingPredecessor:
        if (plan.derivation_profile is not PlanDerivationProfile.MANAGED_UPDATE_V1
                and plan.derivation_profile is not PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1):
            raise ValueError
        if receipt.prior_realization_fingerprint != material.configuration_predecessor.current_realization_fingerprint:
            raise ValueError
    if plan.derivation_profile in (PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
            PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1):
        predecessor = (material.configuration_predecessor
            if plan.derivation_profile is PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1
            else material.retained_image_predecessor)
        if predecessor is None or receipt.prior_realization_fingerprint != predecessor.current_realization_fingerprint:
            raise ValueError


def _require_observed_configuration_receipt(original, observation, *, original_plan=None, request=None):
    """Keep optional configuration syntax separate from managed replacement policy."""
    try:
        required = False
        if (_observed_configuration_candidate(original)
                and type(observation) is RuntimeEffectObservedSucceeded):
            required = _require_original_observation_plan(original, original_plan, request=request)
        receipt = None
        if required or "configuration_installation_receipt" in observation.evidence.descriptor():
            intent = original.intent
            correlation = ConfigurationInvocationCorrelation(original.request_fingerprint,
                original.original_start_event.event_id, intent.kind, intent.source,
                intent.operation, intent.configuration_instances)
            receipt = configuration_installation_receipt_for_observation(correlation, observation)
        if required:
            _require_replaced_installation(original_plan, original.intent, receipt)
        return receipt
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        pass
    raise OperationsRecordError("effect outcome observed configuration proof is invalid") from None


def _require_original_installation_outcome(original, attempt, outcome, *, original_plan=None, request=None):
    """Bind actual runtime evidence to durable original material, without IO."""
    valid = False
    receipt = None
    try:
        if (type(original) is not EffectAttemptIntentRecord
                or type(attempt) is not EffectAttemptRecord
                or type(outcome) not in (ExecutionEffectOutcome, ObservedEffectOutcome,
                    NativeConnectionEffectOutcome)):
            raise ValueError
        EffectAttemptIntentRecord.__post_init__(original)
        EffectAttemptRecord.__post_init__(attempt)
        type(outcome).__post_init__(outcome)
        if (original.identity != attempt.state.identity
                or outcome.identity != original.identity
                or original.original_start_event != attempt.original_start_event
                or original.request_fingerprint != attempt.state.request_fingerprint
                or outcome.request_fingerprint != original.request_fingerprint
                or outcome.effect_id != original.original_start_event.event_id):
            raise ValueError
        # Native connection evidence retains its independent membership owner.
        if type(outcome) is not NativeConnectionEffectOutcome:
            runtime_request = runtime_effect_request_for_intent(original.intent,
                effect_id=original.original_start_event.event_id)
            receipt = (secret_installation_receipt_for_result(runtime_request, outcome.result)
                if type(outcome) is ExecutionEffectOutcome else
                secret_installation_receipt_for_observation(runtime_request, outcome.observation))
            if type(outcome) is ObservedEffectOutcome:
                _require_observed_configuration_receipt(original, outcome.observation,
                    original_plan=original_plan, request=request)
        valid = True
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        pass
    if not valid:
        raise OperationsRecordError("effect outcome original installation evidence is invalid") from None
    return receipt


def _signed_path_result(outcome):
    # The store binds this shape to the approved request and decodes its exact reply.
    if (outcome.identity.attempt != 2 or outcome.status is not EffectAttemptStatus.SUCCEEDED
            or outcome.endpoint_observations):
        return False
    evidence = outcome.result.evidence
    if type(evidence) is not dict or len(evidence) != 1:
        return False
    (key, reply), = evidence.items()
    if type(key) is not str or key != "health" or type(reply) is not dict:
        return False
    for name, value in reply.items():
        if type(name) is not str or type(value) is not str:
            return False
    return reply.get("profile") == ReceiverHealthReadResultProfile.V2.value


def _require_correlated_outcome(workspace_id, outcome, attempt_value):
    """Validate complete result and original/direct history, independently of projection memberships."""
    valid = (
        workspace_id.__class__ is str
        and workspace_id
        and not workspace_id[512:]
        and outcome.__class__
        in (ExecutionEffectOutcome, ObservedEffectOutcome, NativeConnectionEffectOutcome)
        and outcome._admitted
    )
    for character in workspace_id if valid else ():
        if character < " " or "\ud800" <= character <= "\udfff":
            valid = False

    attempt = None
    if valid:
        attempt = _validated_attempt(attempt_value, _OutcomeError.RECORD)
        state = attempt.state
        original = attempt.original_start_event
        latest = attempt.latest_transition_event
        valid = (
            state.identity == outcome.identity
            and state.request_fingerprint == outcome.request_fingerprint
            and state.status is outcome.status
            and state.outcome_fingerprint == outcome.outcome_fingerprint
            and state.recovery_decision is None
            and original.event_id == outcome.effect_id
            and original.event_id != latest.event_id
            and original.run_id == state.identity.run_id.value
            and latest.run_id == state.identity.run_id.value
            and original.activity_id == state.identity.activity_id
            and latest.activity_id == state.identity.activity_id
            and 1 <= original.ordinal < latest.ordinal <= 2_147_483_647
            and original.failure is None
            and original.recovery is None
            and latest.recovery is None
        )

    if valid:
        start_kind = original.kind.value
        compensation = start_kind == "step_compensation_started"
        native = outcome.__class__ is NativeConnectionEffectOutcome
        if native:
            expected_start = "step_started" if state.identity.attempt == 1 else "step_observation_restarted"
            valid = start_kind == expected_start and outcome.accepted_at == latest.occurred_at
        else:
            valid = (start_kind in ("step_started", "step_compensation_started")
                or (start_kind == "step_observation_restarted"
                    and outcome.__class__ is ExecutionEffectOutcome
                    and ((outcome.status in (EffectAttemptStatus.UNSUPPORTED, EffectAttemptStatus.UNCERTAIN)
                          and not outcome.endpoint_observations)
                         or _signed_path_result(outcome)
                         or (state.identity.attempt == 2 and outcome.endpoint_observations
                             and all(type(item) is VerificationCompleted
                                     and item.capability is VerificationCapability.HTTP
                                     for item in outcome.endpoint_observations)))))
        expected_latest_kind = (
            "step_compensation_" if compensation else "step_"
        ) + outcome.status.value
        if native and outcome.status is EffectAttemptStatus.NOT_READY:
            expected_latest_kind = "step_observation_not_ready"
        valid = valid and latest.kind.value == expected_latest_kind

    if valid:
        for value in (
            original.event_id,
            latest.event_id,
            original.run_id,
            latest.run_id,
            original.occurred_at,
            latest.occurred_at,
            original.activity_id,
            latest.activity_id,
        ):
            if value.__class__ is not str or not value or value[512:]:
                valid = False
                break
            for character in value:
                if character < " " or "\ud800" <= character <= "\udfff":
                    valid = False
                    break
            if not valid:
                break

    if valid:
        failure = latest.failure
        row = outcome.failure_row
        if row is None:
            valid = failure is None
        else:
            current_failure = effect_outcome_failure(outcome)
            legacy_failure = _legacy_effect_outcome_failure(outcome)
            valid = (
                failure.__class__ is FailureEvidence
                and failure.details.__class__ is BoundedEvidence
                and failure.details.canonical_json.__class__ is str
                and failure in (current_failure, legacy_failure)
            )

    if not valid:
        _OutcomeError.RECORD.raised
    return attempt


@dataclass(frozen=True)
class EffectAttemptOutcomeRecord:
    """A direct outcome bound to its exact historical attempt snapshot."""

    workspace_id: str
    outcome: EffectAttemptOutcome = field(repr=False)
    attempt: EffectAttemptRecord = field(repr=False)
    endpoint_observations: tuple[ObservationRecord, ...] = field(repr=False)

    def __post_init__(self) -> None:
        attempt = _require_correlated_outcome(self.workspace_id, self.outcome, self.attempt)
        latest = attempt.latest_transition_event
        valid = self.endpoint_observations.__class__ is tuple

        if valid:
            endpoints = self.outcome.endpoint_observations
            evidence = self.outcome._bounded_evidence
            endpoint_count = 0
            row_count = 0
            for _ in endpoints:
                endpoint_count += 1
            for _ in self.endpoint_observations:
                row_count += 1
            valid = endpoint_count == row_count

        if valid:
            index = 0
            seen_ids: dict[str, None] = {}
            for record in self.endpoint_observations:
                observation = endpoints[index]
                valid = (
                    record.__class__ is ObservationRecord
                    and record.observation_id.__class__ is str
                    and record.observation_id
                    and not record.observation_id[512:]
                    and record.observation_id not in seen_ids
                    and record.workspace_id.__class__ is str
                    and record.workspace_id == self.workspace_id
                    and record.subject_id.__class__ is str
                    and record.observed_at.__class__ is str
                    and record.observed_at == latest.occurred_at
                    and record.evidence.__class__ is BoundedEvidence
                    and record.evidence.canonical_json.__class__ is str
                    and record.freshness is ObservationFreshness.FRESH
                    and record.graph_id.__class__ is str
                )
                if valid and type(observation) is RuntimeEndpointObservation:
                    valid = (
                        record.subject_id == observation.subject_id
                        and record.status is ObservationStatus.UNKNOWN
                        and record.evidence == evidence[index + 1]
                        and record.graph_id == observation.graph_id
                        and record.probe_kind is ProbeKind.TRANSPORT
                        and record.probe_outcome is ProbeOutcome.UNKNOWN
                        and record.endpoint_context is observation.context
                    )
                elif valid and type(observation) is VerificationCompleted:
                    valid = _verification_record_matches(
                        record,
                        observation,
                        self.outcome,
                    )
                else:
                    valid = False
                if not valid:
                    break
                for value in (
                    record.observation_id,
                    record.workspace_id,
                    record.subject_id,
                    record.observed_at,
                    record.graph_id,
                ):
                    for character in value:
                        if character < " " or "\ud800" <= character <= "\udfff":
                            valid = False
                            break
                    if not valid:
                        break
                if not valid:
                    break
                seen_ids[record.observation_id] = None
                index += 1

        if not valid:
            _OutcomeError.RECORD.raised

    def descriptor(self) -> dict[str, object]:
        event = self.attempt.latest_transition_event
        return {
            "workspace_id": self.workspace_id,
            "outcome": self.outcome._descriptor,
            "transition_event": {
                "event_id": event.event_id,
                "run_id": event.run_id,
                "ordinal": event.ordinal,
            },
            "observation_count": self.outcome.observation_count,
        }


def effect_outcome_transition(
    outcome: EffectAttemptOutcome,
) -> EffectAttemptTransition:
    if (
        outcome.__class__ not in (ExecutionEffectOutcome, ObservedEffectOutcome, NativeConnectionEffectOutcome)
        or not outcome._admitted
    ):
        _OutcomeError.EVIDENCE.raised
    return EffectAttemptTransition(
        kind=outcome.transition_kind,
        identity=outcome.identity,
        outcome_fingerprint=outcome.outcome_fingerprint,
    )


def effect_outcome_failure(
    outcome: EffectAttemptOutcome,
) -> FailureEvidence | None:
    if (
        outcome.__class__ not in (ExecutionEffectOutcome, ObservedEffectOutcome, NativeConnectionEffectOutcome)
        or not outcome._admitted
    ):
        _OutcomeError.EVIDENCE.raised
    row = outcome.failure_row
    if row is None:
        return None
    return FailureEvidence(
        category=row[0],
        code=row[1],
        message=row[2],
        details=outcome._bounded_evidence[0],
    )


def effect_outcome_observation_records(
    outcome: EffectAttemptOutcome,
    attempt: EffectAttemptRecord,
    *,
    workspace_id: str,
    observation_ids: tuple[str, ...],
    intent_record: EffectAttemptIntentRecord | None = None,
) -> tuple[ObservationRecord, ...]:
    valid = (
        outcome.__class__ in (ExecutionEffectOutcome, ObservedEffectOutcome, NativeConnectionEffectOutcome)
        and outcome._admitted
        and workspace_id.__class__ is str
        and workspace_id
        and not workspace_id[512:]
        and observation_ids.__class__ is tuple
    )
    validated_attempt = None
    if valid:
        validated_attempt = _validated_attempt(
            attempt,
            _OutcomeError.OBSERVATION,
        )
        valid = (
            validated_attempt.state.identity == outcome.identity
            and validated_attempt.state.request_fingerprint
            == outcome.request_fingerprint
            and validated_attempt.state.status is outcome.status
            and validated_attempt.state.outcome_fingerprint
            == outcome.outcome_fingerprint
            and validated_attempt.state.recovery_decision is None
            and validated_attempt.original_start_event.event_id
            == outcome.effect_id
        )
    endpoint_count = 0
    id_count = 0
    for _ in outcome.endpoint_observations if valid else ():
        endpoint_count += 1
    for observation_id in observation_ids if valid else ():
        id_count += 1
        if observation_id.__class__ is not str or not observation_id or observation_id[512:]:
            valid = False
            break
        for character in observation_id:
            if character < " " or "\ud800" <= character <= "\udfff":
                valid = False
                break
    for character in workspace_id if valid else ():
        if character < " " or "\ud800" <= character <= "\udfff":
            valid = False
    identities = set(observation_ids) if valid else {}
    unique_count = 0
    for _ in identities:
        unique_count += 1
    if endpoint_count != id_count or unique_count != id_count:
        valid = False
    if not valid:
        _OutcomeError.OBSERVATION.raised

    occurred_at = validated_attempt.latest_transition_event.occurred_at
    records = []
    for index, (observation_id, observation) in enumerate(
        zip(observation_ids, outcome.endpoint_observations, strict=True)
    ):
        if type(observation) is RuntimeEndpointObservation:
            record = ObservationRecord(
                observation_id=observation_id,
                workspace_id=workspace_id,
                subject_id=observation.subject_id,
                status=ObservationStatus.UNKNOWN,
                observed_at=occurred_at,
                evidence=outcome._bounded_evidence[index + 1],
                freshness=ObservationFreshness.FRESH,
                graph_id=observation.graph_id,
                probe_kind=ProbeKind.TRANSPORT,
                probe_outcome=ProbeOutcome.UNKNOWN,
                endpoint_context=observation.context,
            )
        elif type(observation) is VerificationCompleted:
            check = _authoritative_http_check(
                intent_record,
                validated_attempt,
                outcome,
                observation,
            )
            record = _http_verification_record(
                observation_id,
                workspace_id,
                occurred_at,
                outcome,
                observation,
                check,
            )
        else:
            _OutcomeError.OBSERVATION.raised
        records.append(record)
    return tuple(records)


def _authoritative_http_check(
    intent_record: EffectAttemptIntentRecord | None,
    attempt: EffectAttemptRecord,
    outcome: EffectAttemptOutcome,
    completion: VerificationCompleted,
) -> HttpCheck:
    valid = (
        type(intent_record) is EffectAttemptIntentRecord
        and intent_record.identity == attempt.state.identity
        and intent_record.original_start_event == attempt.original_start_event
        and intent_record.request_fingerprint == outcome.request_fingerprint
        and intent_record.intent.source.desired_graph_id
        == completion.identity.graph_id
        and completion.capability is VerificationCapability.HTTP
    )
    materials = (
        tuple(
            material
            for material in intent_record.intent.products
            if material.node_id == completion.identity.node_id
        )
        if valid
        else ()
    )
    valid = valid and len(materials) == 1
    checks = (
        tuple(
            check
            for check in materials[0].product.runtime_contract.verification.checks
            if check.check_id == completion.identity.check_id
        )
        if valid
        else ()
    )
    valid = valid and len(checks) == 1 and type(checks[0]) is HttpCheck
    if not valid:
        _OutcomeError.OBSERVATION.raised
    check = checks[0]
    require_declared_http_verdict(completion, check)
    return check


def require_declared_http_verdict(completion: VerificationCompleted, check: HttpCheck) -> None:
    if completion.attempts > check.policy.maximum_attempts:
        _OutcomeError.OBSERVATION.raised
    evidence = completion.evidence
    if evidence is not None and type(evidence) is not HttpVerificationEvidence:
        _OutcomeError.OBSERVATION.raised
    if evidence is not None and (
        evidence.response_bytes > check.policy.maximum_evidence_bytes
        or evidence.expected_body_sha256 != check.expected_body_sha256
        or (
            check.expected_body_sha256 is None
            and evidence.body_sha256_matches is not None
        )
    ):
        _OutcomeError.OBSERVATION.raised
    if completion.outcome is VerificationOutcome.PASSED and (
        evidence is None
        or evidence.status_code not in check.expected_statuses
        or (
            check.expected_body_sha256 is not None
            and evidence.body_sha256_matches is not True
        )
    ):
        _OutcomeError.OBSERVATION.raised
    _http_verification_category(completion, check)


def _http_verification_record(
    observation_id: str,
    workspace_id: str,
    occurred_at: str,
    outcome: EffectAttemptOutcome,
    completion: VerificationCompleted,
    check: HttpCheck,
) -> ObservationRecord:
    evidence = completion.evidence
    row = _HTTP_VERIFICATION_ROWS[completion.outcome]
    category = _http_verification_category(completion, check)
    payload = {
        "run_id": outcome.identity.run_id.value,
        "activity_id": outcome.identity.activity_id,
        "attempt": outcome.identity.attempt,
        "effect_id": outcome.effect_id,
        "node_id": completion.identity.node_id,
        "check_id": completion.identity.check_id,
        "provider_socket": check.provider_socket,
        "path": check.path,
        "http_status": None if evidence is None else evidence.status_code,
        "response_bytes": None if evidence is None else evidence.response_bytes,
        "expected_body_sha256": check.expected_body_sha256,
        "body_sha256_matches": (
            None if evidence is None else evidence.body_sha256_matches
        ),
    }
    if category is not None:
        payload.update({"stage": "http-verification", "category": category})
    return ObservationRecord(
        observation_id=observation_id,
        workspace_id=workspace_id,
        subject_id=_verification_subject(completion),
        status=row[0],
        observed_at=occurred_at,
        evidence=BoundedEvidence.from_mapping({"http_verification": payload}),
        freshness=ObservationFreshness.FRESH,
        graph_id=completion.identity.graph_id,
        probe_kind=ProbeKind.APPLICATION_HEALTH,
        probe_outcome=row[1],
        endpoint_context=EndpointContext.RUNTIME_PRIVATE,
    )


def _http_verification_category(
    completion: VerificationCompleted,
    check: HttpCheck,
) -> str | None:
    if completion.outcome is VerificationOutcome.PASSED:
        return None
    if completion.outcome is not VerificationOutcome.FAILED:
        return _FIXED_HTTP_VERIFICATION_CATEGORIES[completion.outcome]
    evidence = completion.evidence
    if evidence is None:
        return "transport-unavailable"
    if evidence.status_code not in check.expected_statuses:
        return "status-mismatch"
    if (
        check.expected_body_sha256 is not None
        and evidence.expected_body_sha256 == check.expected_body_sha256
        and evidence.body_sha256_matches is False
    ):
        return "body-mismatch"
    _OutcomeError.OBSERVATION.raised


def _verification_subject(completion: VerificationCompleted) -> str:
    document = {
        "check_id": completion.identity.check_id,
        "node_id": completion.identity.node_id,
        "schema": "cpk.verification-subject.v1",
    }
    return "verification:" + hashlib.sha256(rfc8785.dumps(document)).hexdigest()


def _verification_record_matches(
    record: ObservationRecord,
    completion: VerificationCompleted,
    outcome: EffectAttemptOutcome,
) -> bool:
    row = _HTTP_VERIFICATION_ROWS.get(completion.outcome)
    if row is None or completion.capability is not VerificationCapability.HTTP:
        return False
    payloads = record.evidence.descriptor()
    if set(payloads) != {"http_verification"}:
        return False
    payload = payloads["http_verification"]
    category = None
    if completion.outcome is VerificationOutcome.FAILED:
        if completion.evidence is None:
            category = "transport-unavailable"
        else:
            admitted = {"status-mismatch"}
            if (
                completion.evidence.expected_body_sha256 is not None
                and completion.evidence.body_sha256_matches is False
            ):
                admitted.add("body-mismatch")
            candidate = payload.get("category") if type(payload) is dict else None
            if candidate in admitted:
                category = candidate
    elif completion.outcome is not VerificationOutcome.PASSED:
        category = _FIXED_HTTP_VERIFICATION_CATEGORIES[completion.outcome]
    keys = {
        "run_id",
        "activity_id",
        "attempt",
        "effect_id",
        "node_id",
        "check_id",
        "provider_socket",
        "path",
        "http_status",
        "response_bytes",
        "expected_body_sha256",
        "body_sha256_matches",
    }
    if category is not None:
        keys |= {"stage", "category"}
    evidence = completion.evidence
    return (
        type(payload) is dict
        and set(payload) == keys
        and payload["run_id"] == outcome.identity.run_id.value
        and payload["activity_id"] == outcome.identity.activity_id
        and payload["attempt"] == outcome.identity.attempt
        and payload["effect_id"] == outcome.effect_id
        and payload["node_id"] == completion.identity.node_id
        and payload["check_id"] == completion.identity.check_id
        and type(payload["provider_socket"]) is str
        and bool(payload["provider_socket"])
        and type(payload["path"]) is str
        and payload["path"].startswith("/")
        and payload["http_status"]
        == (None if evidence is None else evidence.status_code)
        and payload["response_bytes"]
        == (None if evidence is None else evidence.response_bytes)
        and (
            (
                evidence is not None
                and payload["expected_body_sha256"]
                == evidence.expected_body_sha256
            )
            or (
                evidence is None
                and (
                    payload["expected_body_sha256"] is None
                    or (
                        type(payload["expected_body_sha256"]) is str
                        and len(payload["expected_body_sha256"]) == 64
                        and all(
                            character in "0123456789abcdef"
                            for character in payload["expected_body_sha256"]
                        )
                    )
                )
            )
        )
        and payload["body_sha256_matches"]
        == (None if evidence is None else evidence.body_sha256_matches)
        and (category is None or payload["stage"] == "http-verification")
        and (category is None or payload["category"] == category)
        and record.subject_id == _verification_subject(completion)
        and record.status is row[0]
        and record.graph_id == completion.identity.graph_id
        and record.probe_kind is ProbeKind.APPLICATION_HEALTH
        and record.probe_outcome is row[1]
        and record.endpoint_context is EndpointContext.RUNTIME_PRIVATE
    )


__all__ = (
    "EffectAttemptOutcome",
    "EffectAttemptOutcomeRecord",
    "EffectOutcomeProfile",
    "ExecutionEffectOutcome",
    "NativeConnectionEffectOutcome",
    "NativeConnectionObservation",
    "NativeConnectionDiagnostic",
    "NativeConnectionRefused",
    "NativeConnectionReadFailure",
    "NativeConnectionOutcome",
    "ObservedEffectOutcome",
    "effect_outcome_failure",
    "effect_outcome_observation_records",
    "effect_outcome_transition",
)
