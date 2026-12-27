"""Durable operations record shapes."""

from __future__ import annotations

from .execution_read_measurement import ExecutionEvidenceReads, with_evidence_reads

import json
import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from typing import Mapping

import rfc8785

from control_plane_kit_core.approval_subjects import (
    ActivityPlanApprovalSubject,
    ApprovalSubject,
    GatewayKeyRotationApprovalSubject,
)
from control_plane_kit_core.identity import (
    AuthenticatedPrincipal, PrincipalIdentity, PrincipalKind, TrustedCommandContext, WorkspaceGrant,
)
from control_plane_kit_core.operations.commands import OperatorCommandKind
from control_plane_kit_core.operations.lifecycle import (
    ActivityEventKind,
    ActivityEventScope,
    ActivityRunStatus,
    ExecutionRequestStatus,
    FailureCategory,
    LifecycleOperationKind,
    RecoveryDecisionKind,
    activity_event_scope,
    canonical_execution_lifecycle_contract_set,
)
from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
from control_plane_kit_core.planning import ActivityId, ActivityPlan, RiskLevel
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.probe_intents import (
    EndpointContext,
    ProbeKind,
    ProbeOutcome,
    probe_outcome_is_valid,
)
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC, DeploymentGraph
from control_plane_kit_core.types import WorkspaceLifecycle
from control_plane_kit_operations._temporal import validate_canonical_utc_timestamp
from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
from control_plane_kit_operations.configuration_cleanup import ConfigurationCleanupProposal, ConfigurationCleanupProposalV2


class OperationsRecordError(ValueError):
    """Raised when a durable operations record is malformed."""


@dataclass(frozen=True)
class SavedPreparationSourceRecord:
    """The immutable saved revision explicitly admitted by one session."""

    session_id: str
    workspace_id: str
    draft_id: str
    revision: int

    def __post_init__(self) -> None:
        for value in (self.session_id, self.workspace_id, self.draft_id):
            if (type(value) is not str or not value.strip() or len(value) > 512
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise OperationsRecordError("saved preparation source identity is malformed")
        if type(self.revision) is not int or not 1 <= self.revision <= 9_223_372_036_854_775_807:
            raise OperationsRecordError("saved preparation source revision is malformed")


_EVENT_KINDS_PERMITTING_FAILURE = frozenset(
    event.kind
    for event in canonical_execution_lifecycle_contract_set().events
    if event.may_carry_failure
)


class OperationSessionStatus(StrEnum):
    """Closed lifecycle vocabulary for grouped operator intent."""

    OPEN = "open"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class ActivityPlanStatus(StrEnum):
    """Closed lifecycle vocabulary for persisted activity plans."""

    PLANNED = "planned"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"


class ApprovalDecisionKind(StrEnum):
    """Closed approval decision vocabulary."""

    APPROVED = "approved"
    REJECTED = "rejected"


class ObservationStatus(StrEnum):
    """Closed observation vocabulary without optimistic health inference."""

    STARTING = "starting"
    PROCESS_STARTED = "process_started"
    REACHABLE = "reachable"
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    TIMED_OUT = "timed_out"
    VERIFIED = "verified"
    VERIFICATION_FAILED = "verification_failed"
    UNSUPPORTED = "unsupported"
    REJECTED = "rejected"
    MALFORMED = "malformed"
    UNKNOWN = "unknown"


class CoordinatorStatus(StrEnum):
    """Closed coordinator result statuses at the durable command boundary."""

    COMPLETED = "completed"
    FAILED = "failed"
    PROGRESSED = "progressed"
    IN_FLIGHT = "in-flight"
    UNCERTAIN = "uncertain"
    UNSUPPORTED = "unsupported"
    BLOCKED = "blocked"
    AUTHORIZATION_DENIED = "authorization-denied"


class ExecutionCommandReceiptStatus(StrEnum):
    """One-way durable state for an admitted execution command."""

    INCOMPLETE = "incomplete"
    COMPLETED = "completed"


class ObservationFreshness(StrEnum):
    """Whether an observation may still describe current runtime state."""

    FRESH = "fresh"
    STALE = "stale"


class ObservationStaleReason(StrEnum):
    """Closed reasons immutable evidence cannot describe current state."""

    RECORDED_STALE = "recorded-stale"
    UNCORRELATED = "uncorrelated"
    GRAPH_CHANGED = "graph-changed"
    EXPIRED = "expired"
    MALFORMED_TIMESTAMP = "malformed-timestamp"
    FUTURE_TIMESTAMP = "future-timestamp"


MAX_EVIDENCE_BYTES = 4096
MAX_EVIDENCE_DEPTH = 4
MAX_EVIDENCE_ITEMS = 32
MAX_EVIDENCE_TEXT = 512


@dataclass(frozen=True)
class WorkspaceRecord:
    """Workspace truth and graph pointers owned by operations."""

    workspace_id: str
    name: str
    lifecycle: WorkspaceLifecycle = WorkspaceLifecycle.CREATED
    current_graph_id: str | None = None
    desired_graph_id: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    current_realized_projection_id: str | None = None
    desired_realized_projection_id: str | None = None
    desired_graph_revision: int = 0

    def __post_init__(self) -> None:
        _validate_text(self.workspace_id, "workspace_id")
        _validate_text(self.name, "name")
        if not isinstance(self.lifecycle, WorkspaceLifecycle):
            raise OperationsRecordError("workspace lifecycle must be WorkspaceLifecycle")
        _validate_optional_text(self.current_graph_id, "current_graph_id")
        _validate_optional_text(self.desired_graph_id, "desired_graph_id")
        if not isinstance(self.metadata, Mapping):
            raise OperationsRecordError("workspace metadata must be mapping")
        _validate_optional_text(
            self.current_realized_projection_id,
            "current_realized_projection_id",
        )
        _validate_optional_text(
            self.desired_realized_projection_id,
            "desired_realized_projection_id",
        )
        if type(self.desired_graph_revision) is not int or self.desired_graph_revision < 0:
            raise OperationsRecordError(
                "workspace desired_graph_revision must be a nonnegative integer"
            )

    @property
    def current_lineage(self) -> "GraphProjectionLineage | None":
        if (
            self.current_graph_id is None
            or self.current_realized_projection_id is None
        ):
            return None
        return GraphProjectionLineage(
            self.current_graph_id,
            self.current_realized_projection_id,
        )

    @property
    def desired_lineage(self) -> "GraphProjectionLineage | None":
        if (
            self.desired_graph_id is None
            or self.desired_realized_projection_id is None
        ):
            return None
        return GraphProjectionLineage(
            self.desired_graph_id,
            self.desired_realized_projection_id,
        )


@dataclass(frozen=True)
class GraphVersionRecord:
    """One immutable graph descriptor version owned by a workspace."""

    graph_id: str
    workspace_id: str
    version: int
    graph_descriptor: Mapping[str, object]
    created_by: str
    created_at: str
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_text(self.graph_id, "graph_id")
        _validate_text(self.workspace_id, "workspace_id")
        if type(self.version) is not int or self.version < 1:
            raise OperationsRecordError("graph version must be a positive integer")
        if not isinstance(self.graph_descriptor, Mapping):
            raise OperationsRecordError("graph_descriptor must be mapping")
        _validate_text(self.created_by, "created_by")
        _validate_text(self.created_at, "created_at")
        if not isinstance(self.metadata, Mapping):
            raise OperationsRecordError("graph metadata must be mapping")

    @classmethod
    def from_graph(
        cls,
        *,
        graph_id: str,
        workspace_id: str,
        version: int,
        graph: DeploymentGraph,
        created_by: str,
        created_at: str,
        metadata: Mapping[str, object] | None = None,
    ) -> "GraphVersionRecord":
        if not isinstance(graph, DeploymentGraph):
            raise OperationsRecordError("graph version requires DeploymentGraph")
        return cls(
            graph_id=graph_id,
            workspace_id=workspace_id,
            version=version,
            graph_descriptor=DEFAULT_GRAPH_CODEC.encode(graph),
            created_by=created_by,
            created_at=created_at,
            metadata={} if metadata is None else metadata,
        )


# Only the pure codec round trip is reusable. No record, decision, or row
# survives a read. These bounds limit retained bytes, never graph admission.
_PROJECTION_WIRES = ContextVar("cpk_projection_wires", default=None)
_MAX_PROJECTION_WIRES = 16
_MAX_PROJECTION_BYTES = 512 * 1024


@contextmanager
def _signed_projection_validation():
    wires = {}
    token = _PROJECTION_WIRES.set(wires)
    try:
        yield
    finally:
        wires.clear()
        _PROJECTION_WIRES.reset(token)


def _plain_json(value):
    # JSON serialization alone aliases tuples with lists and non-string keys
    # with strings. Leave all such values to the unmodified codec path.
    if type(value) is dict:
        return all(type(k) is str and _plain_json(v) for k, v in value.items())
    if type(value) is list:
        return all(_plain_json(v) for v in value)
    return type(value) in (str, int, float, bool, type(None))


def _projection_wire(descriptor):
    try:
        if _plain_json(descriptor):
            wire = json.dumps(descriptor, sort_keys=True, ensure_ascii=False,
                              allow_nan=False, separators=(",", ":")).encode("utf-8")
            if len(wire) <= _MAX_PROJECTION_BYTES:
                return wire
    except (ValueError, RecursionError):
        pass
    return None


def _projection_descriptor(descriptor):
    wires = _PROJECTION_WIRES.get()
    key = _projection_wire(descriptor) if wires is not None else None
    if key is not None and key in wires:
        # Each caller gets its own mutable tree, in codec output order.
        return json.loads(wires[key])
    canonical = DEFAULT_GRAPH_CODEC.encode(DEFAULT_GRAPH_CODEC.decode(descriptor))
    if (key is not None and len(wires) < _MAX_PROJECTION_WIRES
            and _projection_wire(canonical) == key):
        wires[key] = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return canonical


class RealizedGraphProjectionKind(StrEnum):
    """Closed reasons an authored graph has one executable projection."""

    IDENTITY = "identity"
    DELEGATION_VERIFIER = "delegation-verifier"


@dataclass(frozen=True)
class GraphProjectionLineage:
    """One authored graph identity paired with exact executable material."""

    authored_graph_id: str
    realized_projection_id: str

    def __post_init__(self) -> None:
        _validate_text(self.authored_graph_id, "authored_graph_id")
        _validate_text(self.realized_projection_id, "realized_projection_id")


@dataclass(frozen=True)
class RealizedGraphProjectionRecord:
    """One immutable executable projection derived from authored graph truth."""

    projection_id: str
    workspace_id: str
    source_authored_graph_id: str
    projection_kind: RealizedGraphProjectionKind
    projection_key: str
    projection_digest: str
    graph_descriptor: Mapping[str, object]
    created_by: str
    created_at: str

    def __post_init__(self) -> None:
        _validate_text(self.projection_id, "projection_id")
        _validate_text(self.workspace_id, "workspace_id")
        _validate_text(self.source_authored_graph_id, "source_authored_graph_id")
        if not isinstance(self.projection_kind, RealizedGraphProjectionKind):
            raise OperationsRecordError("realized projection kind must be closed")
        _validate_text(self.projection_key, "projection_key")
        if len(self.projection_key) > 256:
            raise OperationsRecordError("projection_key is too long")
        if (
            not isinstance(self.projection_digest, str)
            or len(self.projection_digest) != 64
            or any(value not in "0123456789abcdef" for value in self.projection_digest)
        ):
            raise OperationsRecordError("projection_digest must be lowercase sha256")
        if not isinstance(self.graph_descriptor, Mapping):
            raise OperationsRecordError("projection graph_descriptor must be mapping")
        try:
            canonical = _projection_descriptor(self.graph_descriptor)
        except ValueError as error:
            raise OperationsRecordError(
                "projection graph_descriptor must be canonical"
            ) from error
        if canonical != self.graph_descriptor:
            raise OperationsRecordError(
                "projection graph_descriptor must be canonical"
            )
        expected_digest = _realized_projection_digest(
            workspace_id=self.workspace_id,
            source_authored_graph_id=self.source_authored_graph_id,
            projection_kind=self.projection_kind,
            projection_key=self.projection_key,
            graph_descriptor=canonical,
        )
        if self.projection_digest != expected_digest:
            raise OperationsRecordError(
                "projection_digest does not match realized graph material"
            )
        _validate_text(self.created_by, "created_by")
        _validate_text(self.created_at, "created_at")

    @classmethod
    def from_graph(
        cls,
        *,
        projection_id: str,
        workspace_id: str,
        source_authored_graph_id: str,
        projection_kind: RealizedGraphProjectionKind,
        projection_key: str,
        graph: DeploymentGraph,
        created_by: str,
        created_at: str,
    ) -> "RealizedGraphProjectionRecord":
        if not isinstance(graph, DeploymentGraph):
            raise OperationsRecordError(
                "realized graph projection requires DeploymentGraph"
            )
        descriptor = DEFAULT_GRAPH_CODEC.encode(graph)
        return cls(
            projection_id=projection_id,
            workspace_id=workspace_id,
            source_authored_graph_id=source_authored_graph_id,
            projection_kind=projection_kind,
            projection_key=projection_key,
            projection_digest=_realized_projection_digest(
                workspace_id=workspace_id,
                source_authored_graph_id=source_authored_graph_id,
                projection_kind=projection_kind,
                projection_key=projection_key,
                graph_descriptor=descriptor,
            ),
            graph_descriptor=descriptor,
            created_by=created_by,
            created_at=created_at,
        )

    @classmethod
    def identity_for_authored(
        cls,
        *,
        authored_record: GraphVersionRecord,
    ) -> "RealizedGraphProjectionRecord":
        if not isinstance(authored_record, GraphVersionRecord):
            raise OperationsRecordError(
                "identity projection requires GraphVersionRecord"
            )
        descriptor = _projection_descriptor(authored_record.graph_descriptor)
        digest = _realized_projection_digest(
            workspace_id=authored_record.workspace_id,
            source_authored_graph_id=authored_record.graph_id,
            projection_kind=RealizedGraphProjectionKind.IDENTITY,
            projection_key="identity",
            graph_descriptor=descriptor,
        )
        return cls(
            projection_id=f"projection-{digest}",
            workspace_id=authored_record.workspace_id,
            source_authored_graph_id=authored_record.graph_id,
            projection_kind=RealizedGraphProjectionKind.IDENTITY,
            projection_key="identity",
            projection_digest=digest,
            graph_descriptor=descriptor,
            created_by=authored_record.created_by,
            created_at=authored_record.created_at,
        )


@dataclass(frozen=True)
class OperationSessionRecord:
    """Grouped operator intent before planning or execution."""

    session_id: str
    workspace_id: str
    actor_id: str
    title: str
    status: OperationSessionStatus
    created_at: str
    closed_at: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    idempotency_key: str | None = None
    intent_fingerprint: str | None = None

    def __post_init__(self) -> None:
        _validate_text(self.session_id, "session_id")
        _validate_text(self.workspace_id, "workspace_id")
        _validate_text(self.actor_id, "actor_id")
        _validate_text(self.title, "title")
        if not isinstance(self.status, OperationSessionStatus):
            raise OperationsRecordError(
                "operation session status must be OperationSessionStatus"
            )
        _validate_text(self.created_at, "created_at")
        _validate_optional_text(self.closed_at, "closed_at")
        _validate_optional_text(self.idempotency_key, "idempotency_key")
        _validate_optional_text(self.intent_fingerprint, "intent_fingerprint")
        if not isinstance(self.metadata, Mapping):
            raise OperationsRecordError("operation session metadata must be mapping")
        if self.status is OperationSessionStatus.OPEN and self.closed_at is not None:
            raise OperationsRecordError("open operation sessions must not have closed_at")
        if self.status is not OperationSessionStatus.OPEN and self.closed_at is None:
            raise OperationsRecordError(
                "terminal operation sessions require closed_at"
            )


@dataclass(frozen=True)
class OperationActionRecord:
    """One ordered operator action inside a session."""

    action_id: str
    session_id: str
    ordinal: int
    action_type: OperatorCommandKind | LifecycleOperationKind
    actor_id: str
    payload: Mapping[str, object] = field(default_factory=dict)
    created_at: str = ""
    idempotency_key: str | None = None
    intent_fingerprint: str | None = None

    def __post_init__(self) -> None:
        _validate_text(self.action_id, "action_id")
        _validate_text(self.session_id, "session_id")
        if type(self.ordinal) is not int or self.ordinal < 1:
            raise OperationsRecordError("operation action ordinal must be positive")
        if not isinstance(self.action_type, (OperatorCommandKind, LifecycleOperationKind)):
            raise OperationsRecordError(
                "operation action type must be a closed command or lifecycle kind"
            )
        _validate_text(self.actor_id, "actor_id")
        if not isinstance(self.payload, Mapping):
            raise OperationsRecordError("operation action payload must be mapping")
        _validate_text(self.created_at, "created_at")
        _validate_optional_text(self.idempotency_key, "idempotency_key")
        _validate_optional_text(self.intent_fingerprint, "intent_fingerprint")


@dataclass(frozen=True)
class FailedRunCompensationRecord:
    """Durable admission coordinates for one exact compensation program."""

    program_id: str
    workspace_id: str
    request_id: str
    run_id: str
    plan_id: str
    session_id: str
    action_id: str
    event_id: str
    actor_id: str
    reason: str
    source_failure: FailureEvidence
    authority_reference_fingerprint: str
    command_fingerprint: str
    evidence_fingerprint: str
    program_fingerprint: str
    created_at: str

    def __post_init__(self) -> None:
        for name in (
            "program_id",
            "workspace_id",
            "request_id",
            "run_id",
            "plan_id",
            "session_id",
            "action_id",
            "event_id",
            "actor_id",
            "reason",
            "created_at",
        ):
            _validate_text(getattr(self, name), name)
        if type(self.source_failure) is not FailureEvidence:
            raise OperationsRecordError("source_failure must be FailureEvidence")
        for name in (
            "authority_reference_fingerprint",
            "command_fingerprint",
            "evidence_fingerprint",
            "program_fingerprint",
        ):
            value = getattr(self, name)
            if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise OperationsRecordError(f"{name} must be a lowercase SHA-256")


@dataclass(frozen=True, slots=True)
class FailedRunCompensationAttemptBinding:
    """Immutable relation from one compensation step to its inverse attempt."""

    program_id: str
    position: int
    source_attempt: EffectAttemptIdentity
    inverse_attempt: EffectAttemptIdentity

    def __post_init__(self) -> None:
        _validate_text(self.program_id, "program_id")
        if type(self.position) is not int or self.position < 1:
            raise OperationsRecordError("position must be positive")
        if (
            type(self.source_attempt) is not EffectAttemptIdentity
            or type(self.inverse_attempt) is not EffectAttemptIdentity
            or self.inverse_attempt.run_id != self.source_attempt.run_id
            or self.inverse_attempt.activity_id
            != self.source_attempt.activity_id
            or self.source_attempt.attempt == 2_147_483_647
            or self.inverse_attempt.attempt != self.source_attempt.attempt + 1
        ):
            raise OperationsRecordError(
                "compensation attempt binding identity is invalid"
            )


@dataclass(frozen=True)
class ActivityPlanRecord:
    """Persisted, inspectable plan before execution."""

    plan_id: str
    session_id: str
    base_graph_id: str
    desired_graph_id: str
    status: ActivityPlanStatus
    created_at: str
    plan: ActivityPlan
    base_realized_projection_id: str | None = None
    desired_realized_projection_id: str | None = None
    desired_graph_revision: int = 0
    derivation_profile: PlanDerivationProfile | None = field(default=None, kw_only=True)
    cleanup_proposal: ConfigurationCleanupProposal | ConfigurationCleanupProposalV2 | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        _validate_text(self.plan_id, "plan_id")
        _validate_text(self.session_id, "session_id")
        _validate_text(self.base_graph_id, "base_graph_id")
        _validate_text(self.desired_graph_id, "desired_graph_id")
        if not isinstance(self.status, ActivityPlanStatus):
            raise OperationsRecordError("activity plan status must be ActivityPlanStatus")
        _validate_text(self.created_at, "created_at")
        if not isinstance(self.plan, ActivityPlan):
            raise OperationsRecordError("activity plan record requires ActivityPlan")
        if (
            self.derivation_profile is not None
            and type(self.derivation_profile) is not PlanDerivationProfile
        ):
            raise OperationsRecordError("activity plan derivation profile must be closed")
        _validate_optional_text(
            self.base_realized_projection_id,
            "base_realized_projection_id",
        )
        _validate_optional_text(
            self.desired_realized_projection_id,
            "desired_realized_projection_id",
        )
        if type(self.desired_graph_revision) is not int or self.desired_graph_revision < 0:
            raise OperationsRecordError(
                "activity plan desired_graph_revision must be nonnegative"
            )
        if self.derivation_profile in (PlanDerivationProfile.CONFIGURATION_CLEANUP_V1,
                                       PlanDerivationProfile.CONFIGURATION_CLEANUP_V2):
            from control_plane_kit_operations.plan_derivation import validate_cleanup_activity_plan
            expected = (ConfigurationCleanupProposal if self.derivation_profile is PlanDerivationProfile.CONFIGURATION_CLEANUP_V1
                        else ConfigurationCleanupProposalV2)
            if type(self.cleanup_proposal) is not expected:
                raise OperationsRecordError("cleanup plan profile is inconsistent")
            validate_cleanup_activity_plan(self.plan, self.cleanup_proposal)
            context = self.cleanup_proposal.descriptor()["context"]
            if any(context[name] != getattr(self, name) for name in (
                "session_id", "base_graph_id", "base_realized_projection_id", "desired_graph_id",
                "desired_realized_projection_id", "desired_graph_revision")):
                raise OperationsRecordError("cleanup plan context is inconsistent")
        elif self.cleanup_proposal is not None:
            raise OperationsRecordError("cleanup plan profile is inconsistent")

    @property
    def base_lineage(self) -> GraphProjectionLineage | None:
        if self.base_realized_projection_id is None:
            return None
        return GraphProjectionLineage(
            self.base_graph_id,
            self.base_realized_projection_id,
        )

    @property
    def desired_lineage(self) -> GraphProjectionLineage | None:
        if self.desired_realized_projection_id is None:
            return None
        return GraphProjectionLineage(
            self.desired_graph_id,
            self.desired_realized_projection_id,
        )


@dataclass(frozen=True)
class ApprovalRequestRecord:
    """Immutable request for authority over one closed persisted subject."""

    request_id: str
    session_id: str
    subject: ApprovalSubject
    requested_by: str
    requested_at: str
    required_scope: PolicyScope
    max_risk: RiskLevel
    destructive: bool
    comment: str | None = None
    idempotency_key: str | None = None
    intent_fingerprint: str | None = None

    def __post_init__(self) -> None:
        _validate_text(self.request_id, "request_id")
        _validate_text(self.session_id, "session_id")
        if not isinstance(
            self.subject,
            (ActivityPlanApprovalSubject, GatewayKeyRotationApprovalSubject),
        ):
            raise OperationsRecordError(
                "approval request requires a closed ApprovalSubject"
            )
        _validate_text(self.requested_by, "requested_by")
        _validate_text(self.requested_at, "requested_at")
        if not isinstance(self.required_scope, PolicyScope):
            raise OperationsRecordError("approval request scope must be PolicyScope")
        if not isinstance(self.max_risk, RiskLevel):
            raise OperationsRecordError("approval request max_risk must be RiskLevel")
        if type(self.destructive) is not bool:
            raise OperationsRecordError("approval request destructive must be bool")
        _validate_optional_text(self.comment, "comment")
        _validate_optional_text(self.idempotency_key, "idempotency_key")
        _validate_optional_text(self.intent_fingerprint, "intent_fingerprint")

    @property
    def plan_id(self) -> str | None:
        """Compatibility projection for activity-plan approval consumers."""

        return getattr(self.subject, "plan_id", None)


@dataclass(frozen=True)
class ApprovalDecisionRecord:
    """Immutable answer to exactly one approval request."""

    decision_id: str
    request_id: str
    actor_id: str
    decision: ApprovalDecisionKind
    scope: PolicyScope
    decided_at: str
    comment: str | None = None
    idempotency_key: str | None = None
    intent_fingerprint: str | None = None

    def __post_init__(self) -> None:
        _validate_text(self.decision_id, "decision_id")
        _validate_text(self.request_id, "request_id")
        _validate_text(self.actor_id, "actor_id")
        if not isinstance(self.decision, ApprovalDecisionKind):
            raise OperationsRecordError("approval decision must be ApprovalDecisionKind")
        if not isinstance(self.scope, PolicyScope):
            raise OperationsRecordError("approval decision scope must be PolicyScope")
        _validate_text(self.decided_at, "decided_at")
        _validate_optional_text(self.comment, "comment")
        _validate_optional_text(self.idempotency_key, "idempotency_key")
        _validate_optional_text(self.intent_fingerprint, "intent_fingerprint")


@dataclass(frozen=True)
class ExecutionIdempotency:
    """Scoped retry identity plus conflict fingerprint for execution admission."""

    key: str
    intent_fingerprint: str

    def __post_init__(self) -> None:
        _validate_text(self.key, "execution idempotency key")
        _validate_text(self.intent_fingerprint, "execution intent_fingerprint")


@dataclass(frozen=True)
class ClaimIdentity:
    """Worker ownership and bounded lease evidence for a claimed request."""

    worker_id: str
    generation: int
    claimed_at: str
    lease_expires_at: str

    def __post_init__(self) -> None:
        _validate_text(self.worker_id, "worker_id")
        if (
            type(self.generation) is not int
            or self.generation < 1
            or self.generation > 2**63 - 1
        ):
            raise OperationsRecordError("claim generation is invalid")
        _validate_text(self.claimed_at, "claimed_at")
        _validate_text(self.lease_expires_at, "lease_expires_at")

    @property
    def fence(self) -> ExecutionLeaseFence:
        return ExecutionLeaseFence(self.worker_id, self.generation)


@dataclass(frozen=True)
class RetryIdentity:
    """Identity of an explicit run attempt."""

    attempt: int
    prior_run_id: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.attempt) is not int
            or self.attempt < 1
            or self.attempt > 2_147_483_647
        ):
            raise OperationsRecordError(
                "retry attempt must be an integer from 1 through 2147483647"
            )
        if self.attempt == 1 and self.prior_run_id is not None:
            raise OperationsRecordError("first attempt cannot reference a prior run")
        if self.attempt > 1:
            _validate_run_id(self.prior_run_id, "prior_run_id")


@dataclass(frozen=True)
class AdmittedRun:
    """Run ownership by one durable execution request."""

    request_id: str

    def __post_init__(self) -> None:
        _validate_text(self.request_id, "request_id")


@dataclass(frozen=True)
class BoundedEvidence:
    """Canonical bounded JSON evidence safe for durable operations records."""

    canonical_json: str = "{}"

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, object] | None = None,
    ) -> "BoundedEvidence":
        candidate = {} if value is None else dict(value)
        _validate_evidence(candidate, path="evidence", depth=0)
        canonical = json.dumps(candidate, sort_keys=True, separators=(",", ":"))
        if len(canonical.encode("utf-8")) > MAX_EVIDENCE_BYTES:
            raise OperationsRecordError(
                f"evidence must not exceed {MAX_EVIDENCE_BYTES} encoded bytes"
            )
        return cls(canonical)

    def __post_init__(self) -> None:
        try:
            value = json.loads(self.canonical_json)
        except (TypeError, ValueError) as error:
            raise OperationsRecordError("evidence must be canonical JSON") from error
        if not isinstance(value, dict):
            raise OperationsRecordError("evidence must encode an object")
        _validate_evidence(value, path="evidence", depth=0)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
        if canonical != self.canonical_json:
            raise OperationsRecordError(
                "evidence JSON must be deterministic and canonical"
            )
        if len(canonical.encode("utf-8")) > MAX_EVIDENCE_BYTES:
            raise OperationsRecordError(
                f"evidence must not exceed {MAX_EVIDENCE_BYTES} encoded bytes"
            )

    def descriptor(self) -> dict[str, object]:
        return json.loads(self.canonical_json)


@dataclass(frozen=True)
class FailureEvidence:
    """Bounded failure evidence suitable for events and operator reads."""

    category: FailureCategory
    code: str
    message: str
    details: BoundedEvidence = field(default_factory=BoundedEvidence)

    def __post_init__(self) -> None:
        if not isinstance(self.category, FailureCategory):
            raise OperationsRecordError("failure category must be FailureCategory")
        _validate_text(self.code, "failure code")
        _validate_text(self.message, "failure message")
        if len(self.message) > MAX_EVIDENCE_TEXT:
            raise OperationsRecordError(
                f"failure message must not exceed {MAX_EVIDENCE_TEXT} characters"
            )
        if not isinstance(self.details, BoundedEvidence):
            raise OperationsRecordError("failure details must be BoundedEvidence")


_RECOVERY_DECISIONS = frozenset(
    {
        RecoveryDecisionKind.RETRY_AS_NEW_RUN,
        RecoveryDecisionKind.RENEW_ACTIVE_CLAIM,
        RecoveryDecisionKind.RENEW_EXPIRED_CLAIM,
        RecoveryDecisionKind.TAKE_OVER_EXPIRED_CLAIM,
        RecoveryDecisionKind.ABANDON_EXPIRED_CLAIM,
    }
)


@dataclass(frozen=True)
class ExecutionLeaseRecoveryEvidence:
    """Bounded durable evidence for one accepted recovery decision."""

    decision_kind: RecoveryDecisionKind
    retained_run_id: RunId
    prior_fence: ExecutionLeaseFence
    replacement_fence: ExecutionLeaseFence | None

    def __post_init__(self) -> None:
        if (
            type(self.decision_kind) is not RecoveryDecisionKind
            or self.decision_kind not in _RECOVERY_DECISIONS
        ):
            raise OperationsRecordError("recovery decision kind is invalid")
        if type(self.retained_run_id) is not RunId:
            raise OperationsRecordError("recovery retained run identity is invalid")
        if type(self.prior_fence) is not ExecutionLeaseFence:
            raise OperationsRecordError("recovery prior fence is invalid")
        if self.replacement_fence is not None and type(
            self.replacement_fence
        ) is not ExecutionLeaseFence:
            raise OperationsRecordError("recovery replacement fence is invalid")
        self._validate_fence_transition()

    def _validate_fence_transition(self) -> None:
        replacement = self.replacement_fence
        if self.decision_kind is RecoveryDecisionKind.RETRY_AS_NEW_RUN:
            if replacement is None or replacement != self.prior_fence:
                raise OperationsRecordError(
                    "retry recovery fence transition is invalid"
                )
            return
        if self.decision_kind is RecoveryDecisionKind.ABANDON_EXPIRED_CLAIM:
            if replacement is not None:
                raise OperationsRecordError(
                    "claim abandonment must not carry a replacement fence"
                )
            return
        if replacement is None:
            raise OperationsRecordError(
                "claim recovery requires a replacement fence"
            )
        if (
            self.prior_fence.generation == 2**63 - 1
            or replacement.generation != self.prior_fence.generation + 1
        ):
            raise OperationsRecordError("claim recovery generation is invalid")
        takeover = (
            self.decision_kind
            is RecoveryDecisionKind.TAKE_OVER_EXPIRED_CLAIM
        )
        same_worker = replacement.worker_id == self.prior_fence.worker_id
        if takeover == same_worker:
            raise OperationsRecordError("claim recovery worker transition is invalid")

    def descriptor(self) -> dict[str, object]:
        return {
            "decision": self.decision_kind.value,
            "retained_run_id": self.retained_run_id.value,
            "prior_fence": self.prior_fence.descriptor(),
            "replacement_fence": (
                None
                if self.replacement_fence is None
                else self.replacement_fence.descriptor()
            ),
        }


@dataclass(frozen=True)
class ExecutionRequestIdentity:
    """Stable ownership coordinates for one execution request."""

    request_id: str
    workspace_id: str
    session_id: str
    plan_id: str

    def __post_init__(self) -> None:
        _validate_text(self.request_id, "request_id")
        _validate_text(self.workspace_id, "workspace_id")
        _validate_text(self.session_id, "session_id")
        _validate_text(self.plan_id, "plan_id")


@dataclass(frozen=True)
class ExecutionRequestRecord:
    """Durable admitted intent to execute one approved canonical plan."""

    identity: ExecutionRequestIdentity
    status: ExecutionRequestStatus
    requested_by: str
    requested_at: str
    approval_request_id: str
    approval_decision_id: str
    idempotency: ExecutionIdempotency
    claim: ClaimIdentity | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ExecutionRequestIdentity):
            raise OperationsRecordError("execution request identity must be typed")
        if not isinstance(self.status, ExecutionRequestStatus):
            raise OperationsRecordError(
                "execution request status must be ExecutionRequestStatus"
            )
        _validate_text(self.requested_by, "requested_by")
        _validate_text(self.requested_at, "requested_at")
        _validate_text(self.approval_request_id, "approval_request_id")
        _validate_text(self.approval_decision_id, "approval_decision_id")
        if not isinstance(self.idempotency, ExecutionIdempotency):
            raise OperationsRecordError("execution request idempotency must be typed")
        if self.status is ExecutionRequestStatus.CLAIMED:
            if not isinstance(self.claim, ClaimIdentity):
                raise OperationsRecordError(
                    "claimed execution request requires claim identity"
                )
        elif self.claim is not None:
            raise OperationsRecordError(
                "only a claimed execution request may carry a claim"
            )


@dataclass(frozen=True)
class ActivityRunRecord:
    """Current projection of one run over its authoritative event history."""

    run_id: str
    plan_id: str
    admission: AdmittedRun
    retry: RetryIdentity
    status: ActivityRunStatus
    created_at: str
    started_at: str | None = None
    settled_at: str | None = None
    metadata: BoundedEvidence = field(default_factory=BoundedEvidence)

    def __post_init__(self) -> None:
        _validate_run_id(self.run_id, "run_id")
        _validate_text(self.plan_id, "plan_id")
        if not isinstance(self.admission, AdmittedRun):
            raise OperationsRecordError("activity run admission must be AdmittedRun")
        if not isinstance(self.retry, RetryIdentity):
            raise OperationsRecordError("activity run retry identity must be typed")
        if self.retry.prior_run_id == self.run_id:
            raise OperationsRecordError("activity run retry identity is incongruent")
        if not isinstance(self.status, ActivityRunStatus):
            raise OperationsRecordError("activity run status must be ActivityRunStatus")
        _validate_text(self.created_at, "created_at")
        _validate_optional_text(self.started_at, "started_at")
        _validate_optional_text(self.settled_at, "settled_at")
        if not isinstance(self.metadata, BoundedEvidence):
            raise OperationsRecordError("activity run metadata must be BoundedEvidence")
        _validate_run_timing(self)


@dataclass(frozen=True)
class ExecutionCommandResultRecord:
    """Exact bounded result retained for command replay."""

    run: ActivityRunRecord
    status: CoordinatorStatus
    effects_attempted: int
    activity_id: str | None = None
    evidence_reads: ExecutionEvidenceReads | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.run, ActivityRunRecord):
            raise OperationsRecordError("execution command result run must be typed")
        if not isinstance(self.status, CoordinatorStatus):
            raise OperationsRecordError("execution command result status must be typed")
        if (
            type(self.effects_attempted) is not int
            or self.effects_attempted < 0
        ):
            raise OperationsRecordError(
                "execution command result effect count is invalid"
            )
        _validate_optional_activity_id(self.activity_id)
        if self.evidence_reads is not None:
            if type(self.evidence_reads) is not ExecutionEvidenceReads:
                raise OperationsRecordError("execution evidence measurement must be typed")
            self.evidence_reads.__post_init__()


@dataclass(frozen=True)
class ManagedExecutionCommandIntent:
    """Historical caller provenance and explicit read lineage, never a grant."""

    actor: PrincipalIdentity
    workspace_id: str
    actor_scopes: tuple[PolicyScope, ...]
    predecessor: EffectAttemptIdentity | None = None

    def __post_init__(self) -> None:
        if (type(self.actor) is not PrincipalIdentity or type(self.actor.kind) is not PrincipalKind
                or type(self.actor.issuer) is not str or type(self.actor.subject_id) is not str
                or type(self.workspace_id) is not str or type(self.actor_scopes) is not tuple
                or any(type(scope) is not PolicyScope for scope in self.actor_scopes)):
            raise OperationsRecordError("managed command provenance is invalid")
        self.actor.__post_init__()
        for name, value in (("issuer", self.actor.issuer), ("actor", self.actor.subject_id),
                ("workspace", self.workspace_id)):
            _validate_text(value, name)
        object.__setattr__(self, "actor_scopes", tuple(sorted(set(self.actor_scopes), key=lambda scope: scope.value)))
        if self.predecessor is not None:
            if type(self.predecessor) is not EffectAttemptIdentity:
                raise OperationsRecordError("managed command predecessor is invalid")
            self.predecessor.__post_init__()
            if self.predecessor.attempt >= 2_147_483_647:
                raise OperationsRecordError("managed command successor is outside its bound")
        if len(json.dumps(self.descriptor(), ensure_ascii=True).encode("ascii")) > 8192:
            raise OperationsRecordError("managed command provenance is outside its bound")

    @property
    def kind(self) -> str:
        return "execute-managed" if self.predecessor is None else "reobserve-connector"

    @property
    def successor(self) -> EffectAttemptIdentity | None:
        prior = self.predecessor
        return None if prior is None else EffectAttemptIdentity(prior.run_id, prior.activity_id, prior.attempt + 1)

    @classmethod
    def from_context(cls, context: TrustedCommandContext, *, predecessor=None):
        if (type(context) is not TrustedCommandContext or type(context.principal) is not AuthenticatedPrincipal
                or type(context.principal.identity) is not PrincipalIdentity
                or type(context.principal.workspace_grants) is not tuple
                or type(context.granted_scopes) is not tuple
                or any(type(scope) is not PolicyScope for scope in context.granted_scopes)
                or any(type(grant) is not WorkspaceGrant or type(grant.scopes) is not tuple
                    or any(type(scope) is not PolicyScope for scope in grant.scopes)
                    for grant in context.principal.workspace_grants)):
            raise OperationsRecordError("managed command requires authenticated context")
        # Re-derive the selected workspace grant; payload fields cannot become
        # caller authority. Retention below does not extend that authority.
        principal = AuthenticatedPrincipal(context.principal.identity,
            tuple(WorkspaceGrant(grant.workspace_id, grant.scopes) for grant in context.principal.workspace_grants))
        rebuilt = TrustedCommandContext(principal, context.workspace_id, context.granted_scopes)
        if rebuilt != context:
            raise OperationsRecordError("managed command context is incongruent")
        return cls(principal.identity, context.workspace_id, context.granted_scopes, predecessor)

    def descriptor(self) -> dict[str, object]:
        return {"kind": self.kind, "actor": self.actor.descriptor(), "workspace_id": self.workspace_id,
            "actor_scopes": [scope.value for scope in self.actor_scopes],
            "predecessor": None if self.predecessor is None else self.predecessor.descriptor(),
            "successor": None if self.successor is None else self.successor.descriptor()}

    @classmethod
    def from_descriptor(cls, value: object):
        invalid = "managed command provenance descriptor is invalid"
        if type(value) is not dict or set(value) != {"kind", "actor", "workspace_id", "actor_scopes", "predecessor", "successor"}:
            raise OperationsRecordError(invalid)
        actor = value["actor"]
        if (type(actor) is not dict or set(actor) != {"issuer", "subject_id", "kind"}
                or type(value["actor_scopes"]) is not list):
            raise OperationsRecordError(invalid)
        result = cls(PrincipalIdentity(actor["issuer"], actor["subject_id"], PrincipalKind(actor["kind"])),
            value["workspace_id"], tuple(PolicyScope(scope) for scope in value["actor_scopes"]),
            None if value["predecessor"] is None else EffectAttemptIdentity.from_descriptor(value["predecessor"]))
        if result.descriptor() != value:
            raise OperationsRecordError(invalid)
        return result


def execution_command_public_id(run_id: str, idempotency_key: str) -> str:
    """Correlate a command across operator surfaces without returning its caller-supplied key."""
    _validate_run_id(run_id, "run_id")
    _validate_text(idempotency_key, "idempotency_key")
    return sha256(rfc8785.dumps([run_id, idempotency_key])).hexdigest()


def execution_command_intent_fingerprint(
    *,
    run_id: str,
    worker_id: str,
    authority_scopes: tuple[PolicyScope, ...],
    claim_generation: int,
    max_effects: int,
    managed_intent: ManagedExecutionCommandIntent | None = None,
) -> str:
    """Fingerprint the complete canonical intent retained by a command receipt."""

    _validate_run_id(run_id, "run_id")
    _validate_text(worker_id, "worker_id")
    scopes = tuple(authority_scopes)
    if (
        not scopes
        or not all(isinstance(scope, PolicyScope) for scope in scopes)
        or scopes != tuple(sorted(set(scopes), key=lambda scope: scope.value))
    ):
        raise OperationsRecordError("execution command scopes are not canonical")
    if (
        type(claim_generation) is not int
        or not 1 <= claim_generation <= 2**63 - 1
    ):
        raise OperationsRecordError("execution command generation is invalid")
    max_effects_text = canonical_positive_decimal(max_effects)
    descriptor = {
        "domain": "control-plane-kit.operations.execution-command.v1",
        "command": "deployment.execute",
        "run_id": run_id,
        "worker_id": worker_id,
        "authority_scopes": [scope.value for scope in scopes],
        "claim_generation": claim_generation,
        "max_effects": max_effects_text,
    }
    if managed_intent is not None:
        if type(managed_intent) is not ManagedExecutionCommandIntent:
            raise OperationsRecordError("managed command intent must be typed")
        managed_intent.__post_init__()
        prior = managed_intent.predecessor
        if prior is not None and (prior.run_id.value != run_id or max_effects != 1):
            raise OperationsRecordError("managed command predecessor or bound is incongruent")
        descriptor.update(domain="control-plane-kit.operations.managed-execution-command.v1",
            command=managed_intent.kind, managed_intent=managed_intent.descriptor())
    payload = json.dumps(
        descriptor,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    return sha256(payload).hexdigest()


def canonical_positive_decimal(value: int) -> str:
    """Render any positive Python integer without narrowing its public domain."""

    if type(value) is not int or value < 1:
        raise OperationsRecordError("execution command effect bound is invalid")
    return str(value)


def positive_int_from_canonical_decimal(value: object) -> int:
    """Parse the exact positive decimal representation owned by the store."""

    if type(value) is not str or re.fullmatch(r"[1-9][0-9]*", value) is None:
        raise OperationsRecordError("execution command effect bound is malformed")
    parsed = int(value)
    if canonical_positive_decimal(parsed) != value:
        raise OperationsRecordError("execution command effect bound is malformed")
    return parsed


def _execution_run_lineage(record: ActivityRunRecord) -> tuple[object, ...]:
    return (
        record.run_id,
        record.plan_id,
        record.admission.request_id,
        record.retry.attempt,
        record.retry.prior_run_id,
        record.created_at,
    )


def _canonical_timestamp_instant(value: object, field_name: str) -> datetime:
    try:
        canonical = validate_canonical_utc_timestamp(value)
        return datetime.fromisoformat(canonical[:-1] + "+00:00")
    except (TypeError, ValueError, OverflowError):
        raise OperationsRecordError(
            f"execution command {field_name} is invalid"
        ) from None


_COMMAND_DIAGNOSTIC_CAUSES = frozenset({
    ("context-preparation", "material-unavailable"), ("context-preparation", "evidence-capacity"),
    ("context-preparation", "evidence-record-limit"), ("context-preparation", "evidence-byte-limit"),
    ("execution-invocation", "evidence-record-limit"), ("execution-invocation", "evidence-byte-limit"),
})


@dataclass(frozen=True)
class ExecutionCommandDiagnostic:
    """Immutable bounded preparation evidence, independent of lifecycle results."""

    phase: str
    category: str
    occurred_at: str
    last_committed_event_ordinal: int
    evidence_reads: ExecutionEvidenceReads | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if (type(self.phase) is not str
                or type(self.category) is not str
                or (self.phase, self.category) not in _COMMAND_DIAGNOSTIC_CAUSES
                or type(self.last_committed_event_ordinal) is not int
                or not 1 <= self.last_committed_event_ordinal <= 2**63 - 1):
            raise OperationsRecordError("execution command diagnostic is invalid")
        _canonical_timestamp_instant(self.occurred_at, "diagnostic timestamp")
        if self.evidence_reads is not None:
            if type(self.evidence_reads) is not ExecutionEvidenceReads:
                raise OperationsRecordError("execution evidence measurement must be typed")
            self.evidence_reads.__post_init__()

    def descriptor(self) -> dict[str, object]:
        return {"phase": self.phase, "category": self.category,
            "occurred_at": self.occurred_at,
            "last_committed_event_ordinal": self.last_committed_event_ordinal}

    def storage_descriptor(self) -> dict[str, object]:
        return with_evidence_reads(self.descriptor(), self.evidence_reads, maximum_bytes=1024)

    @classmethod
    def from_descriptor(cls, value: object) -> ExecutionCommandDiagnostic:
        if type(value) is not dict or set(value) - {"evidence_reads"} != {
                "phase", "category", "occurred_at", "last_committed_event_ordinal"}:
            raise OperationsRecordError("execution command diagnostic is malformed")
        fields = dict(value)
        if "evidence_reads" in fields:
            fields["evidence_reads"] = ExecutionEvidenceReads.from_descriptor(fields["evidence_reads"])
        return cls(**fields)


@dataclass(frozen=True)
class ExecutionCommandReceiptRecord:
    """Durable admission and optional completion of one coordinator command."""

    run_id: str
    idempotency_key: str
    intent_fingerprint: str
    worker_id: str
    authority_scopes: tuple[PolicyScope, ...]
    claim_generation: int
    max_effects: int
    admitted_at: str
    initial_run: ActivityRunRecord
    status: ExecutionCommandReceiptStatus = ExecutionCommandReceiptStatus.INCOMPLETE
    completed_at: str | None = None
    result: ExecutionCommandResultRecord | None = None
    managed_intent: ManagedExecutionCommandIntent | None = None
    diagnostic: ExecutionCommandDiagnostic | None = None

    def __post_init__(self) -> None:
        _validate_run_id(self.run_id, "run_id")
        _validate_text(self.idempotency_key, "idempotency_key")
        if len(self.idempotency_key) > 200:
            raise OperationsRecordError("execution command key is too long")
        _validate_text(self.worker_id, "worker_id")
        scopes = tuple(self.authority_scopes)
        if (
            not scopes
            or not all(isinstance(scope, PolicyScope) for scope in scopes)
            or scopes != tuple(sorted(set(scopes), key=lambda scope: scope.value))
        ):
            raise OperationsRecordError("execution command scopes are not canonical")
        object.__setattr__(self, "authority_scopes", scopes)
        if (
            type(self.claim_generation) is not int
            or not 1 <= self.claim_generation <= 2**63 - 1
        ):
            raise OperationsRecordError("execution command generation is invalid")
        canonical_positive_decimal(self.max_effects)
        expected_fingerprint = execution_command_intent_fingerprint(
            run_id=self.run_id,
            worker_id=self.worker_id,
            authority_scopes=scopes,
            claim_generation=self.claim_generation,
            max_effects=self.max_effects,
            managed_intent=self.managed_intent,
        )
        if self.intent_fingerprint != expected_fingerprint:
            raise OperationsRecordError("execution command fingerprint is invalid")
        admitted_at = _canonical_timestamp_instant(self.admitted_at, "admitted_at")
        if self.diagnostic is not None:
            if (type(self.diagnostic) is not ExecutionCommandDiagnostic
                    or self.status is not ExecutionCommandReceiptStatus.INCOMPLETE):
                raise OperationsRecordError("diagnostic requires an incomplete command")
            self.diagnostic.__post_init__()
            if _canonical_timestamp_instant(self.diagnostic.occurred_at, "diagnostic timestamp") < admitted_at:
                raise OperationsRecordError("diagnostic precedes command admission")
        if (
            not isinstance(self.initial_run, ActivityRunRecord)
            or self.initial_run.run_id != self.run_id
        ):
            raise OperationsRecordError("execution command initial run is incongruent")
        if not isinstance(self.status, ExecutionCommandReceiptStatus):
            raise OperationsRecordError("execution command receipt status is invalid")
        if self.status is ExecutionCommandReceiptStatus.INCOMPLETE:
            if self.completed_at is not None or self.result is not None:
                raise OperationsRecordError(
                    "incomplete execution command cannot carry a result"
                )
        elif (
            self.completed_at is None
            or not isinstance(self.result, ExecutionCommandResultRecord)
            or self.result.run.run_id != self.run_id
        ):
            raise OperationsRecordError(
                "completed execution command requires a congruent result"
            )
        else:
            completed_at = _canonical_timestamp_instant(
                self.completed_at,
                "completed_at",
            )
            if completed_at < admitted_at:
                raise OperationsRecordError(
                    "execution command completion precedes admission"
                )
            if self.result.effects_attempted > self.max_effects:
                raise OperationsRecordError(
                    "execution command result exceeds its effect bound"
                )
            if _execution_run_lineage(self.result.run) != _execution_run_lineage(
                self.initial_run
            ):
                raise OperationsRecordError(
                    "execution command result run lineage is incongruent"
                )


@dataclass(frozen=True)
class ActivityEventRecord:
    """One ordered canonical event used for history reconstruction."""

    event_id: str
    run_id: str
    ordinal: int
    kind: ActivityEventKind
    occurred_at: str
    activity_id: str | None = None
    evidence: BoundedEvidence = field(default_factory=BoundedEvidence)
    failure: FailureEvidence | None = None
    recovery: ExecutionLeaseRecoveryEvidence | None = None

    def __post_init__(self) -> None:
        _validate_text(self.event_id, "event_id")
        _validate_run_id(self.run_id, "run_id")
        if type(self.ordinal) is not int or self.ordinal < 1:
            raise OperationsRecordError("event ordinal must be a positive integer")
        if not isinstance(self.kind, ActivityEventKind):
            raise OperationsRecordError("activity event kind must be ActivityEventKind")
        _validate_text(self.occurred_at, "occurred_at")
        _validate_optional_activity_id(self.activity_id)
        if not isinstance(self.evidence, BoundedEvidence):
            raise OperationsRecordError("activity event evidence must be BoundedEvidence")
        if self.failure is not None and not isinstance(
            self.failure,
            FailureEvidence,
        ):
            raise OperationsRecordError(
                "activity event failure must be FailureEvidence when present"
            )
        if self.kind is ActivityEventKind.RECOVERY_DECISION_RECORDED:
            if type(self.recovery) is not ExecutionLeaseRecoveryEvidence:
                raise OperationsRecordError(
                    "recovery decision event requires typed recovery evidence"
                )
            if self.recovery.retained_run_id.value != self.run_id:
                raise OperationsRecordError(
                    "recovery decision event run identity is incongruent"
                )
            if self.evidence != BoundedEvidence() or self.failure is not None:
                raise OperationsRecordError(
                    "recovery decision event carries contradictory evidence"
                )
        elif self.recovery is not None:
            raise OperationsRecordError(
                "only a recovery decision event may carry recovery evidence"
            )
        elif (
            self.failure is not None
            and self.kind not in _EVENT_KINDS_PERMITTING_FAILURE
        ):
            raise OperationsRecordError(
                "event kind does not permit failure evidence"
            )
        if activity_event_scope(self.kind) is ActivityEventScope.ACTIVITY:
            if self.activity_id is None:
                raise OperationsRecordError("step event requires activity_id")
        elif self.activity_id is not None:
            raise OperationsRecordError("run event must not carry activity_id")


@dataclass(frozen=True)
class ObservationRecord:
    """Observed runtime evidence kept separate from desired graph truth."""

    observation_id: str
    workspace_id: str
    subject_id: str
    status: ObservationStatus
    observed_at: str
    evidence: BoundedEvidence = field(default_factory=BoundedEvidence)
    freshness: ObservationFreshness = ObservationFreshness.FRESH
    graph_id: str | None = None
    probe_kind: ProbeKind | None = None
    probe_outcome: ProbeOutcome | None = None
    endpoint_context: EndpointContext | None = None

    def __post_init__(self) -> None:
        _validate_text(self.observation_id, "observation_id")
        _validate_text(self.workspace_id, "workspace_id")
        _validate_text(self.subject_id, "subject_id")
        if not isinstance(self.status, ObservationStatus):
            raise OperationsRecordError("observation status must be ObservationStatus")
        _validate_text(self.observed_at, "observed_at")
        if not isinstance(self.evidence, BoundedEvidence):
            raise OperationsRecordError("observation evidence must be BoundedEvidence")
        if not isinstance(self.freshness, ObservationFreshness):
            raise OperationsRecordError(
                "observation freshness must be ObservationFreshness"
            )
        _validate_optional_text(self.graph_id, "graph_id")
        if self.probe_kind is not None and not isinstance(self.probe_kind, ProbeKind):
            raise OperationsRecordError("observation probe_kind must be ProbeKind")
        if self.probe_outcome is not None and not isinstance(
            self.probe_outcome,
            ProbeOutcome,
        ):
            raise OperationsRecordError("observation probe_outcome must be ProbeOutcome")
        if self.endpoint_context is not None and not isinstance(
            self.endpoint_context,
            EndpointContext,
        ):
            raise OperationsRecordError(
                "observation endpoint_context must be EndpointContext"
            )
        correlated = (self.graph_id, self.probe_kind, self.probe_outcome)
        if any(value is not None for value in correlated) and any(
            value is None for value in correlated
        ):
            raise OperationsRecordError(
                "correlated observation requires graph, probe kind, and outcome"
            )
        if (
            self.probe_kind in (ProbeKind.PROCESS, ProbeKind.READINESS)
            and self.endpoint_context is not None
        ):
            raise OperationsRecordError(
                f"{self.probe_kind.value} observation cannot claim endpoint context"
            )
        if (
            self.probe_kind is not None
            and self.probe_outcome is not None
            and not probe_outcome_is_valid(self.probe_kind, self.probe_outcome)
        ):
            raise OperationsRecordError(
                f"{self.probe_outcome.value} is not a valid "
                f"{self.probe_kind.value} observation"
            )


def _realized_projection_digest(
    *,
    workspace_id: str,
    source_authored_graph_id: str,
    projection_kind: RealizedGraphProjectionKind,
    projection_key: str,
    graph_descriptor: Mapping[str, object],
) -> str:
    document = {
        "workspace_id": workspace_id,
        "source_authored_graph_id": source_authored_graph_id,
        "projection_kind": projection_kind.value,
        "projection_key": projection_key,
        "graph_descriptor": graph_descriptor,
    }
    encoded = json.dumps(
        document,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


_STARTED_RUN_STATUSES = frozenset(
    {
        ActivityRunStatus.RUNNING,
        ActivityRunStatus.PAUSED,
        ActivityRunStatus.SUCCEEDED,
        ActivityRunStatus.FAILED,
        ActivityRunStatus.COMPENSATING,
        ActivityRunStatus.COMPENSATED,
        ActivityRunStatus.PARTIALLY_FAILED,
        ActivityRunStatus.UNCOMPENSATED_FAILURE,
    }
)
_SETTLED_RUN_STATUSES = frozenset(
    {
        ActivityRunStatus.SUCCEEDED,
        ActivityRunStatus.COMPENSATED,
        ActivityRunStatus.PARTIALLY_FAILED,
        ActivityRunStatus.UNCOMPENSATED_FAILURE,
        ActivityRunStatus.CANCELLED,
    }
)


def _validate_run_timing(record: ActivityRunRecord) -> None:
    if record.status is ActivityRunStatus.CLAIMED and record.started_at is not None:
        raise OperationsRecordError("claimed runs must not carry started_at")
    if record.status in _STARTED_RUN_STATUSES and record.started_at is None:
        raise OperationsRecordError(f"{record.status.value} runs require started_at")
    if record.status in _SETTLED_RUN_STATUSES and record.settled_at is None:
        raise OperationsRecordError(f"{record.status.value} runs require settled_at")
    if record.status not in _SETTLED_RUN_STATUSES and record.settled_at is not None:
        raise OperationsRecordError(f"{record.status.value} runs must remain unsettled")


def _validate_evidence(value: object, *, path: str, depth: int) -> None:
    if depth > MAX_EVIDENCE_DEPTH:
        raise OperationsRecordError(
            f"evidence nesting must not exceed {MAX_EVIDENCE_DEPTH} levels"
        )
    if isinstance(value, dict):
        if len(value) > MAX_EVIDENCE_ITEMS:
            raise OperationsRecordError(
                f"{path} must not contain more than {MAX_EVIDENCE_ITEMS} fields"
            )
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise OperationsRecordError(f"{path} keys must be nonempty text")
            if _secret_shaped(key):
                raise OperationsRecordError(
                    f"{path}.{key} is secret-shaped and cannot enter durable evidence"
                )
            _validate_evidence(item, path=f"{path}.{key}", depth=depth + 1)
        return
    if isinstance(value, list):
        if len(value) > MAX_EVIDENCE_ITEMS:
            raise OperationsRecordError(
                f"{path} must not contain more than {MAX_EVIDENCE_ITEMS} items"
            )
        for index, item in enumerate(value):
            _validate_evidence(item, path=f"{path}[{index}]", depth=depth + 1)
        return
    if isinstance(value, str):
        if len(value) > MAX_EVIDENCE_TEXT:
            raise OperationsRecordError(
                f"{path} text must not exceed {MAX_EVIDENCE_TEXT} characters"
            )
        return
    if type(value) is float and not math.isfinite(value):
        raise OperationsRecordError(f"{path} must contain a finite number")
    if value is None or type(value) in {bool, int, float}:
        return
    raise OperationsRecordError(
        f"{path} contains unsupported evidence value {type(value).__name__}"
    )


def _secret_shaped(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return any(
        marker in normalized
        for marker in ("password", "secret", "token", "credential", "private_key")
    )


def _validate_text(value: str, field: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise OperationsRecordError(f"{field} must be nonempty bounded text")
    if any(ord(character) < 32 for character in value):
        raise OperationsRecordError(f"{field} must not contain control characters")


def _validate_optional_text(value: str | None, field: str) -> None:
    if value is None:
        return
    _validate_text(value, field)


def _validate_run_id(value: object, field: str) -> None:
    try:
        RunId(value)  # type: ignore[arg-type]
    except ValueError:
        pass
    else:
        return
    raise OperationsRecordError(f"{field} is malformed")


def _validate_optional_activity_id(value: object) -> None:
    if value is None:
        return
    try:
        ActivityId(value)  # type: ignore[arg-type]
    except ValueError:
        pass
    else:
        return
    raise OperationsRecordError("activity_id is malformed")
