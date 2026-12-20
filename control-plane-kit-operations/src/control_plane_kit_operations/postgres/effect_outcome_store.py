"""Postgres representation for exact direct effect-attempt outcomes."""

from __future__ import annotations

import json

import rfc8785

from control_plane_kit_core.operations import (
    EffectAttemptFence,
    EffectAttemptIdentity,
    EffectAttemptState,
    EffectAttemptStatus,
    EffectResultKind,
    RunId,
)
from control_plane_kit_core.probe_intents import (
    EndpointContext,
    LiteralEndpointMaterial,
    RuntimeEndpointObservation,
    SecretEndpointMaterial,
)
from control_plane_kit_core.runtime_effect_observation import (
    RuntimeEffectObservationEvidence,
    RuntimeEffectObservationFailure,
    RuntimeEffectObservedAbsent,
    RuntimeEffectObservedConflict,
    RuntimeEffectObservedFailed,
    RuntimeEffectObservedIndeterminate,
    RuntimeEffectObservedSucceeded,
    RuntimeEffectObserverUnsupported,
)
from control_plane_kit_core.runtime_effects import (
    RuntimeEffectContractError,
    RuntimeEffectFailure,
    RuntimeEffectResult,
)
from control_plane_kit_core.types import Protocol
from control_plane_kit_core.verification import (
    VerificationCompleted,
)
from control_plane_kit_operations._verification_descriptors import verification_completed_from_descriptor
from control_plane_kit_operations.effect_attempts import EffectAttemptRecord
from control_plane_kit_operations.execution_invocations import ExecutionInvocationControlError
from control_plane_kit_operations.effect_outcome_evidence import (
    EffectAttemptOutcome,
    EffectAttemptOutcomeRecord,
    EffectOutcomeProfile,
    ExecutionEffectOutcome,
    NativeConnectionEffectOutcome,
    NativeConnectionDiagnostic,
    NativeConnectionObservation,
    NativeConnectionOutcome,
    ObservedEffectOutcome,
    _observed_configuration_candidate,
    effect_outcome_observation_records,
)
from control_plane_kit_operations.postgres.effect_attempt_intent_store import (
    EffectAttemptIntentStore,
)
from control_plane_kit_operations.postgres.execution import PostgresExecutionStore
from control_plane_kit_operations.postgres.observed_state import _observation_record
from control_plane_kit_operations.postgres.schema import PostgresConnection
from control_plane_kit_operations.records import (
    ObservationRecord,
    OperationsRecordError,
)
from control_plane_kit_operations.runtime_management_targets import is_native_connection_operation


_COLUMN_NAMES = (
    "run_id",
    "activity_id",
    "attempt",
    "workspace_id",
    "request_id",
    "profile",
    "preimage",
    "request_fingerprint",
    "fence_worker_id",
    "fence_generation",
    "status",
    "outcome_fingerprint",
    "prior_run_id",
    "prior_activity_id",
    "prior_attempt",
    "original_event_id",
    "original_event_run_id",
    "original_event_ordinal",
    "direct_event_id",
    "direct_event_run_id",
    "direct_event_ordinal",
    "observation_count",
)
_COLUMNS = ", ".join(_COLUMN_NAMES)
_BOUNDED_COLUMNS = ", ".join(
    (
        "CASE WHEN octet_length(preimage) BETWEEN 1 AND 8192 "
        "THEN preimage ELSE NULL END AS preimage"
        if column == "preimage"
        else column
    )
    for column in _COLUMN_NAMES
)
_SELECT = f"SELECT {_BOUNDED_COLUMNS} FROM cpk_effect_attempt_outcomes"
_OBSERVATION_COLUMNS = (
    "observation_id",
    "workspace_id",
    "subject_id",
    "status",
    "observed_at",
    "evidence",
    "freshness",
    "graph_id",
    "probe_kind",
    "probe_outcome",
    "endpoint_context",
)
_OBSERVATION_SELECT = ", ".join(
    (
        "CASE WHEN octet_length(observation.evidence::text) BETWEEN 1 AND 8192 "
        "THEN observation.evidence ELSE NULL END AS evidence"
        if column == "evidence"
        else f"observation.{column}"
    )
    for column in _OBSERVATION_COLUMNS
)
_MEMBERSHIP_QUERY = f"""
SELECT membership.position, membership.observation_count,
       {_OBSERVATION_SELECT}
FROM cpk_effect_attempt_outcome_observations AS membership
JOIN cpk_observations AS observation
  ON observation.observation_id = membership.observation_id
 AND observation.workspace_id = membership.workspace_id
WHERE membership.run_id = %s
  AND membership.activity_id = %s
  AND membership.attempt = %s
ORDER BY membership.position
LIMIT %s
"""


class EffectAttemptOutcomeStore:
    """Caller-transactional immutable direct-outcome aggregate."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def insert(self, record: EffectAttemptOutcomeRecord) -> EffectAttemptOutcomeRecord:
        admitted = _require_record(record)
        identity = admitted.attempt.state.identity
        ownership = self._connection.execute(
            """
            SELECT run.request_id, request.workspace_id
            FROM cpk_activity_runs AS run
            JOIN cpk_execution_requests AS request
              ON request.request_id = run.request_id
            WHERE run.run_id = %s
            """,
            (identity.run_id.value,),
        ).fetchone()
        if ownership is None or ownership[1] != admitted.workspace_id:
            raise OperationsRecordError(
                "effect attempt outcome store input is invalid"
            ) from None
        request_id = ownership[0]
        _require_verification_membership(
            self._connection,
            outcome=admitted.outcome,
            attempt=admitted.attempt,
            observations=admitted.endpoint_observations,
            workspace_id=admitted.workspace_id,
            request_id=request_id,
            error_message="effect attempt outcome store input is invalid",
        )
        self._connection.execute(
            f"""
            INSERT INTO cpk_effect_attempt_outcomes ({_COLUMNS})
            VALUES ({', '.join('%s' for _ in _COLUMN_NAMES)})
            """,
            _record_values(admitted, request_id),
        )
        count = len(admitted.endpoint_observations)
        for position, observation in enumerate(admitted.endpoint_observations):
            self._connection.execute(
                """
                INSERT INTO cpk_effect_attempt_outcome_observations
                  (run_id, activity_id, attempt, workspace_id,
                   observation_count, position, observation_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    identity.run_id.value,
                    identity.activity_id,
                    identity.attempt,
                    admitted.workspace_id,
                    count,
                    position,
                    observation.observation_id,
                ),
            )
        return record

    def get(
        self,
        identity: EffectAttemptIdentity,
        transition_event_id: str,
    ) -> EffectAttemptOutcomeRecord:
        admitted_identity = _require_identity(identity)
        _require_event_id(transition_event_id)
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            numeric = {"attempt", "fence_generation", "prior_attempt", "original_event_ordinal", "direct_event_ordinal", "observation_count"}
            columns = tuple((name, "bytes" if name == "preimage" else "int" if name in numeric else "text",
                8192 if name == "preimage" else 2048) for name in _COLUMN_NAMES)
            rows = read.bounded_rows("cpk_effect_attempt_outcomes", columns,
                "run_id=%s AND activity_id=%s AND attempt=%s AND direct_event_id=%s",
                (admitted_identity.run_id.value, admitted_identity.activity_id, admitted_identity.attempt, transition_event_id))
            if not rows:
                raise KeyError("effect attempt outcome was not found")
            row = rows[0]
            count = _observation_count(row)
            columns = (("membership.position", "int", 32), ("membership.observation_count", "int", 32)) + tuple(
                ("observation." + name, "time" if name == "observed_at" else "json" if name == "evidence"
                 else "text", 8192) for name in _OBSERVATION_COLUMNS)
            memberships = read.bounded_rows("cpk_effect_attempt_outcome_observations membership JOIN cpk_observations observation "
                "ON observation.observation_id=membership.observation_id AND observation.workspace_id=membership.workspace_id",
                columns, "membership.run_id=%s AND membership.activity_id=%s AND membership.attempt=%s", row[:3],
                maximum=count, point=False, order="membership.position", identities=2)
            return _decode_row(self._connection, row, memberships)
        row = self._connection.execute(
            f"""
            {_SELECT}
            WHERE run_id = %s
              AND activity_id = %s
              AND attempt = %s
              AND direct_event_id = %s
            """,
            (
                admitted_identity.run_id.value,
                admitted_identity.activity_id,
                admitted_identity.attempt,
                transition_event_id,
            ),
        ).fetchone()
        if row is None:
            raise KeyError("effect attempt outcome was not found")
        count = _observation_count(row)
        memberships = self._connection.execute(
            _MEMBERSHIP_QUERY,
            (row[0], row[1], row[2], count + 1),
        ).fetchall()
        return _decode_row(self._connection, row, memberships)

    def _configuration_success(self, source, read):
        """B consumes only success, including when C populated the shared cache."""
        from control_plane_kit_core.operations import EffectAttemptStatus
        from .configuration_evidence import _Unavailable
        outcome, attempt = self._configuration_terminal(source, read)
        if attempt.state.status is not EffectAttemptStatus.SUCCEEDED:
            raise _Unavailable
        return outcome, attempt

    def _configuration_publication_success(self, source, read, *, plan, request):
        """Actual installed success may be observed; direct completion stays separate."""
        from control_plane_kit_core.operations import EffectAttemptStatus
        from control_plane_kit_operations._configuration_acceptance import _PUBLICATION_SCOPE
        from control_plane_kit_operations.effect_outcome_evidence import (
            ObservedEffectOutcome, _require_original_installation_outcome,
        )
        from .effect_attempt_store import EffectAttemptStore
        from .configuration_installation_proof import _selection
        from .configuration_evidence import _Unavailable
        identity = source.identity
        rows = read.query("SELECT CASE WHEN octet_length(profile)<=128 THEN profile END "
            "FROM cpk_effect_attempt_outcomes WHERE run_id=%s AND activity_id=%s AND attempt=%s",
            (identity.run_id.value, identity.activity_id, identity.attempt), records=1, octets=128, cells=1)
        if len(rows) != 1:
            raise _Unavailable
        if rows[0][0] == "execution-result":
            return self._configuration_success(source, read)
        if rows[0][0] != "provider-observation":
            raise _Unavailable
        owner = _PUBLICATION_SCOPE.get()
        bounds = None if owner is None or owner._issued is None else owner._issued.read_bounds
        if bounds is not None:
            closure = dict(bounds.source_closures).get(identity)
            if closure is None or closure[:2] != (plan.plan_id, True):
                raise _Unavailable
            rows = read.query("SELECT observation_count=%s FROM cpk_effect_attempt_outcomes "
                "WHERE run_id=%s AND activity_id=%s AND attempt=%s",
                (closure[2], identity.run_id.value, identity.activity_id, identity.attempt),
                records=1, octets=1, cells=1)
            if len(rows) != 1 or rows[0][0] is not True:
                raise _Unavailable
        original = EffectAttemptIntentStore(self._connection).get(identity)
        attempt = EffectAttemptStore(self._connection).get(identity)
        retained = self.get(identity, attempt.latest_transition_event.event_id)
        outcome, intent = retained.outcome, original.intent
        if (type(outcome) is not ObservedEffectOutcome or retained.attempt != attempt
                or attempt.state.status is not EffectAttemptStatus.SUCCEEDED
                or (intent.kind, intent.source, intent.operation, intent.configuration_instances) !=
                    (source.kind, source.source, source.operation, _selection(read, source))
                or original.request_fingerprint != source.request_fingerprint
                or (original.original_start_event.event_id, original.original_start_event.ordinal) !=
                    (source.original_event_id, source.original_event_ordinal)):
            raise _Unavailable
        _require_original_installation_outcome(original, attempt, outcome, original_plan=plan, request=request)
        if owner is not None:
            value = (plan.plan_id, True, len(outcome.endpoint_observations))
            if bounds is not None:
                if dict(bounds.source_closures).get(identity) != value:
                    raise _Unavailable
            elif owner._publication_source_closures.setdefault(identity, value) != value:
                raise _Unavailable
        return outcome, attempt

    def _configuration_terminal(self, source, read, *, original=None):
        """Complete direct result/correlation proof; no observation-membership projection."""
        from control_plane_kit_operations.effect_outcome_evidence import _require_correlated_outcome
        from .configuration_evidence import _Unavailable, _Capacity
        identity = source.identity
        cache_key = ("cpk_effect_attempt_outcomes", identity)
        from control_plane_kit_operations._configuration_acceptance import _require_publication_proof
        _require_publication_proof(read, "sources", cache_key)
        if cache_key not in read.sources:
            numeric = {"attempt", "fence_generation", "prior_attempt", "original_event_ordinal", "direct_event_ordinal", "observation_count"}
            columns = tuple((name, "bytes" if name == "preimage" else "int" if name in numeric else "text",
                8192 if name == "preimage" else 2048) for name in _COLUMN_NAMES)
            rows = read.bounded_rows("cpk_effect_attempt_outcomes", columns,
                "run_id=%s AND activity_id=%s AND attempt=%s",
                (identity.run_id.value, identity.activity_id, identity.attempt))
            if len(rows) != 1:
                raise _Unavailable
            row = rows[0]
            value = _decode_preimage(row[6], row[5])
            events = tuple(_configuration_event(read, event_id) for event_id in (row[15], row[18]))
            outcome, attempt = _outcome_from_events(row, value, *events)
            _require_correlated_outcome(row[3], outcome, attempt)
            # Full result decoding retains every ordinary observation. This
            # proof intentionally owns no observation projection memberships.
            if (type(outcome) is not ExecutionEffectOutcome
                    or attempt.original_start_event.kind.value != "step_started"
                    or row[21] != len(outcome.endpoint_observations)):
                raise _Unavailable
            read.sources[cache_key] = (row, outcome, attempt)
        row, outcome, attempt = read.sources[cache_key]
        if ((row[3], row[4], row[7], row[15], row[17]) != (
                source.source.workspace_id, source.source.request_id, source.request_fingerprint,
                source.original_event_id, source.original_event_ordinal)
                or attempt.state.identity != identity):
            raise _Unavailable
        valid = False
        try:
            # A warm outcome is still an actual result, not a cached decision.
            # Reconstruct its complete row/event correspondence before receipt
            # interpretation, including coherent changes to all cached values.
            decoded = _outcome_from_events(row, _decode_preimage(row[6], row[5]),
                _configuration_event(read, row[15]), _configuration_event(read, row[18]))
            if decoded != (outcome, attempt) or type(outcome) is not ExecutionEffectOutcome:
                raise ValueError
            _require_correlated_outcome(row[3], outcome, attempt)
            if original is not None:
                from control_plane_kit_operations.effect_attempt_intent_evidence import EffectAttemptIntentRecord
                from control_plane_kit_core.runtime_effect_observation import runtime_effect_intent_fingerprint
                from control_plane_kit_operations.effect_outcome_evidence import _require_original_installation_outcome
                from .configuration_installation_proof import _selection
                if type(original) is not EffectAttemptIntentRecord:
                    raise ValueError
                EffectAttemptIntentRecord.__post_init__(original)
                intent = original.intent
                if (original.identity != identity
                        or runtime_effect_intent_fingerprint(intent) != source.request_fingerprint
                        or original.original_start_event != attempt.original_start_event
                        or (intent.kind, intent.source, intent.operation, intent.configuration_instances) !=
                            (source.kind, source.source, source.operation, _selection(read, source))):
                    raise ValueError
                _require_original_installation_outcome(original, attempt, outcome)
            elif (attempt.state.status is EffectAttemptStatus.SUCCEEDED or any(name in outcome.result.evidence
                    for name in ("secret_resolution_receipt", "secret_installation_receipt",
                        "configuration_installation_receipt"))):
                from control_plane_kit_core.secret_installation import secret_installation_receipt_for_correlated_result
                from .configuration_installation_proof import read_installation_proof
                proof = read_installation_proof(read, source)
                secret_installation_receipt_for_correlated_result(proof.correlation, outcome.result)
            valid = True
        except _Capacity:
            raise
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            pass
        if not valid:
            raise _Unavailable
        return outcome, attempt


def _configuration_event(read, event_id):
    from .configuration_evidence import _Unavailable
    from .execution import _activity_event
    key = ("cpk_activity_events", event_id)
    if key not in read.sources:
        rows = read.bounded_rows("cpk_activity_events", (
            ("event_id", "text", 2048), ("run_id", "text", 200), ("ordinal", "int", 16),
            ("event_type", "text", 64), ("occurred_at", "time", 64), ("payload", "json", 16384)),
            "event_id=%s", (event_id,))
        if len(rows) != 1:
            raise _Unavailable
        payload = rows[0][5]
        if type(payload) is not dict or set(payload) != {"activity_id", "evidence", "failure", "recovery"}:
            raise _Unavailable
        read.sources[key] = _activity_event(rows[0])
    return read.sources[key]


def _require_identity(value: object) -> EffectAttemptIdentity:
    if type(value) is not EffectAttemptIdentity:
        raise OperationsRecordError("effect attempt outcome store input is invalid")
    parts = None
    try:
        parts = (value.run_id.value, value.activity_id, value.attempt)
    except AttributeError:
        pass
    if parts is None:
        raise OperationsRecordError("effect attempt outcome store input is invalid")
    admitted = None
    try:
        admitted = EffectAttemptIdentity(RunId(parts[0]), parts[1], parts[2])
    except (TypeError, ValueError):
        pass
    if admitted is None:
        raise OperationsRecordError("effect attempt outcome store input is invalid")
    return admitted


def _require_event_id(value: object) -> None:
    if (
        type(value) is not str
        or not value
        or len(value) > 512
        or any(ord(character) < 32 for character in value)
    ):
        raise OperationsRecordError("effect attempt outcome store input is invalid")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise OperationsRecordError(
            "effect attempt outcome store input is invalid"
        ) from None


def _require_record(value: object) -> EffectAttemptOutcomeRecord:
    if type(value) is not EffectAttemptOutcomeRecord:
        raise OperationsRecordError("effect attempt outcome store input is invalid")
    parts = None
    try:
        parts = (
            value.workspace_id,
            value.outcome,
            value.attempt,
            value.endpoint_observations,
        )
    except AttributeError:
        pass
    if parts is None:
        raise OperationsRecordError("effect attempt outcome store input is invalid")
    admitted = None
    failed = False
    try:
        admitted = EffectAttemptOutcomeRecord(*parts)
        preimage = _encode_preimage(admitted)
    except (TypeError, ValueError, RuntimeEffectContractError, OperationsRecordError):
        failed = True
        preimage = b""
    if failed or admitted is None or not 1 <= len(preimage) <= 8192:
        raise OperationsRecordError("effect attempt outcome store input is invalid")
    return admitted


def _encode_preimage(record: EffectAttemptOutcomeRecord) -> bytes:
    if type(record.outcome) is NativeConnectionEffectOutcome:
        return rfc8785.dumps(record.outcome.acceptance_descriptor())
    value = (
        record.outcome.result
        if type(record.outcome) is ExecutionEffectOutcome
        else record.outcome.observation
    )
    return rfc8785.dumps(value.descriptor())


def _record_values(
    record: EffectAttemptOutcomeRecord,
    request_id: str,
) -> tuple[object, ...]:
    state = record.attempt.state
    identity = state.identity
    prior = state.prior_attempt
    original = record.attempt.original_start_event
    direct = record.attempt.latest_transition_event
    return (
        identity.run_id.value,
        identity.activity_id,
        identity.attempt,
        record.workspace_id,
        request_id,
        record.outcome.profile.value,
        _encode_preimage(record),
        state.request_fingerprint,
        state.fence.worker_id,
        state.fence.generation,
        state.status.value,
        state.outcome_fingerprint,
        None if prior is None else prior.run_id.value,
        None if prior is None else prior.activity_id,
        None if prior is None else prior.attempt,
        original.event_id,
        original.run_id,
        original.ordinal,
        direct.event_id,
        direct.run_id,
        direct.ordinal,
        len(record.endpoint_observations),
    )


def _decode_row(
    connection: PostgresConnection,
    row: object,
    memberships: object,
) -> EffectAttemptOutcomeRecord:
    if type(row) not in (tuple, list) or len(row) != len(_COLUMN_NAMES):
        raise OperationsRecordError("effect attempt outcome row is invalid")
    failed = False
    try:
        preimage = _decode_preimage(row[6], row[5])
    except (
        KeyError,
        RecursionError,
        ValueError,
        RuntimeEffectContractError,
        OperationsRecordError,
    ):
        failed = True
        preimage = None
    if not failed:
        try:
            return _reconstruct_row(connection, row, preimage, memberships)
        except (KeyError, ValueError, RuntimeEffectContractError, OperationsRecordError):
            failed = True
    if failed:
        raise OperationsRecordError("effect attempt outcome row is invalid") from None
    raise RuntimeError("effect attempt outcome row decoder did not return")


def _reconstruct_row(
    connection: PostgresConnection,
    row: tuple[object, ...] | list[object],
    value: RuntimeEffectResult | object,
    memberships: object,
) -> EffectAttemptOutcomeRecord:
    event_store = PostgresExecutionStore(connection)
    record = _record_from_events(row, value, memberships,
        event_store.get_event(row[15]), event_store.get_event(row[18]))
    _require_verification_membership(connection, outcome=record.outcome, attempt=record.attempt,
        observations=record.endpoint_observations, workspace_id=row[3], request_id=row[4],
        error_message="effect attempt outcome row is invalid")
    return record


def _record_from_events(row, value, memberships, original, direct) -> EffectAttemptOutcomeRecord:
    """Reuse the exact historical snapshot decoder after bounded retrieval."""
    outcome, attempt = _outcome_from_events(row, value, original, direct)
    observations = _membership_records(row, memberships)
    return EffectAttemptOutcomeRecord(row[3], outcome, attempt, observations)


def _outcome_from_events(row, value, original, direct):
    """Reconstruct complete result and history without inventing memberships."""
    if type(row) not in (tuple, list) or len(row) != len(_COLUMN_NAMES):
        raise OperationsRecordError("effect attempt outcome row is invalid")
    identity = EffectAttemptIdentity(RunId(row[0]), row[1], row[2])
    prior = (
        None
        if row[12] is None and row[13] is None and row[14] is None
        else EffectAttemptIdentity(RunId(row[12]), row[13], row[14])
    )
    state = EffectAttemptState(
        identity=identity,
        request_fingerprint=row[7],
        fence=EffectAttemptFence(row[8], row[9]),
        status=EffectAttemptStatus(row[10]),
        outcome_fingerprint=row[11],
        prior_attempt=prior,
    )
    if (
        (original.event_id, original.run_id, original.ordinal)
        != (row[15], row[16], row[17])
        or (direct.event_id, direct.run_id, direct.ordinal)
        != (row[18], row[19], row[20])
    ):
        raise ValueError("effect outcome event coordinate is invalid")
    attempt = EffectAttemptRecord(state, original, direct)
    profile = EffectOutcomeProfile(row[5])
    if profile is EffectOutcomeProfile.NATIVE_CONNECTION:
        outcome = NativeConnectionEffectOutcome(identity, row[7], value[0], value[1], value[2])
    elif profile is EffectOutcomeProfile.EXECUTION_RESULT:
        outcome = ExecutionEffectOutcome(identity, row[7], value)
    else:
        outcome = ObservedEffectOutcome(identity, value)
    return outcome, attempt


def _require_verification_membership(
    connection: PostgresConnection,
    *,
    outcome: EffectAttemptOutcome,
    attempt: EffectAttemptRecord,
    observations: tuple[ObservationRecord, ...],
    workspace_id: object,
    request_id: object,
    error_message: str,
) -> None:
    valid = False
    try:
        intent_record = EffectAttemptIntentStore(connection).get(
            attempt.state.identity
        )
        original_plan = None
        if (type(outcome) is ObservedEffectOutcome
                and type(outcome.observation) is RuntimeEffectObservedSucceeded
                and _observed_configuration_candidate(intent_record)):
            from .configuration_evidence import _joined_read
            from .activity_history import PostgresActivityHistoryStore
            with _joined_read(connection):
                original_plan = PostgresActivityHistoryStore(connection).get_plan(intent_record.intent.source.plan_id)
        if (attempt.original_start_event.kind.value == "step_observation_restarted"
                and not is_native_connection_operation(intent_record.intent.operation)):
            _require_signed_reobservation(connection, intent_record, attempt, outcome)
        _require_intent_membership(outcome, attempt, observations, workspace_id, request_id, intent_record,
            original_plan=original_plan)
        valid = True
    except (KeyError, RuntimeEffectContractError, OperationsRecordError, ExecutionInvocationControlError, ValueError):
        pass
    if not valid:
        raise OperationsRecordError(error_message) from None


def _require_signed_reobservation(connection, original, attempt, outcome):
    """Join the retained result to the separately approved command and its own signed verdicts."""
    from control_plane_kit_operations.execution_invocations import ExecutionInvocationKind as Kind
    from control_plane_kit_operations.ordinary_verification_invocations import ordinary_verification_invocation_profile
    from .stores import PostgresStoreBundle

    stores = PostgresStoreBundle(connection)
    from control_plane_kit_core.planning import WaitForHealthy
    if type(original.intent.operation) is not WaitForHealthy:
        from control_plane_kit_operations.health_reobservation import signed_family, signed_successor_approval
        from control_plane_kit_operations.health_signing_authority import _target, _require_health_verdict_for_result
        marker = stores.execution.original_final_invocation(original.identity,
            original_event_id=attempt.original_start_event.event_id, request_fingerprint=original.request_fingerprint,
            kind=Kind.SIGNED_HEALTH_TRANSPORT)
        link = signed_successor_approval(stores, attempt, original.intent, marker)
        if type(outcome) is not ExecutionEffectOutcome or outcome.effect_id != marker.original_event_id:
            raise OperationsRecordError("signed observation outcome changed")
        if outcome.status.value != "uncertain":
            preparation, _ = signed_family(stores, original.identity, marker)
            plan = stores.activity_history.get_plan(link["plan_id"])
            selected, _, _, declaration, _, _ = _target(stores, plan, original.intent, preparation)
            _require_health_verdict_for_result(preparation, declaration, selected.operation, marker, outcome.result)
        return
    marker = stores.execution.original_final_invocation(original.identity,
        original_event_id=attempt.original_start_event.event_id, request_fingerprint=original.request_fingerprint,
        kind=Kind.ORDINARY_VERIFICATION_ACQUISITION)
    if marker is None or type(outcome) is not ExecutionEffectOutcome:
        raise OperationsRecordError("health reobservation evidence is unavailable")
    runtime = stores.runtime_authorities.get_registration(marker.workspace_id, original.intent.authority_ref,
        marker.runtime_registration_id)
    profile = ordinary_verification_invocation_profile(original.intent, original_event_id=marker.original_event_id,
        runtime_authority=runtime, plan=stores.activity_history.get_plan(original.intent.source.plan_id))
    rows = stores.execution.ordinary_verification_invocations(marker, profile)
    reached = {row.target_fingerprint: row for row in rows if row.kind is Kind.ORDINARY_VERIFICATION_CHECK}
    verdicts = tuple(reached[c.target_fingerprint].verification_verdict for c in profile.checks
        if c.target_fingerprint in reached and reached[c.target_fingerprint].outcome.value == "returned")
    if (not profile.http_sample or not all(c.http_sample for c in profile.checks)
            or any(type(item) is not VerificationCompleted for item in verdicts) or verdicts != outcome.result.observations
            or (outcome.status.value == "succeeded" and len(verdicts) != len(profile.checks))):
        raise OperationsRecordError("health reobservation verdicts do not match the declared check results")


def _require_intent_membership(outcome, attempt, observations, workspace_id, request_id, intent_record,
        *, original_plan=None, request=None):
    """Pure original-intent membership law shared with bounded history reads."""
    from control_plane_kit_operations.effect_outcome_evidence import _require_original_installation_outcome
    if (intent_record.workspace_id != workspace_id or intent_record.request_id != request_id):
        raise OperationsRecordError("effect attempt outcome membership is invalid")
    _require_original_installation_outcome(intent_record, attempt, outcome,
        original_plan=original_plan, request=request)
    from control_plane_kit_core.planning.saga import is_health_reobservation_operation
    restarted = attempt.original_start_event.kind.value == "step_observation_restarted"
    native = (type(outcome) is NativeConnectionEffectOutcome
              or (restarted and not is_health_reobservation_operation(intent_record.intent.operation)))
    if not native and not any(type(item) is VerificationCompleted for item in outcome.endpoint_observations):
        return
    expected = effect_outcome_observation_records(outcome, attempt, workspace_id=workspace_id,
        observation_ids=tuple(item.observation_id for item in observations), intent_record=intent_record)
    valid = (intent_record.workspace_id == workspace_id and intent_record.request_id == request_id
             and expected == observations and (not native or (
                 is_native_connection_operation(intent_record.intent.operation)
                 and intent_record.identity == attempt.state.identity
                 and intent_record.original_start_event == attempt.original_start_event
                 and intent_record.request_fingerprint == attempt.state.request_fingerprint)))
    if not valid:
        raise OperationsRecordError("effect attempt outcome membership is invalid")


def _observation_count(row: object) -> int:
    if type(row) not in (tuple, list) or len(row) != len(_COLUMN_NAMES):
        raise OperationsRecordError("effect attempt outcome row is invalid")
    count = row[21]
    if type(count) is not int or not 0 <= count <= 8192:
        raise OperationsRecordError("effect attempt outcome row is invalid")
    return count


def _membership_records(
    row: tuple[object, ...] | list[object],
    rows: object,
) -> tuple[object, ...]:
    count = _observation_count(row)
    if type(rows) not in (tuple, list) or len(rows) != count:
        raise ValueError("effect outcome observation membership is invalid")
    result = []
    for position, membership in enumerate(rows):
        if (
            type(membership) not in (tuple, list)
            or len(membership) != 2 + len(_OBSERVATION_COLUMNS)
            or membership[0] != position
            or membership[1] != count
        ):
            raise ValueError("effect outcome observation membership is invalid")
        result.append(_observation_record(tuple(membership[2:])))
    return tuple(result)


def _decode_preimage(value: object, profile: object) -> object:
    try:
        if type(value) is not bytes or not 1 <= len(value) <= 8192:
            raise ValueError("effect outcome preimage is invalid")
        decoded = json.loads(
            value.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
        if type(decoded) is not dict or rfc8785.dumps(decoded) != value:
            raise ValueError("effect outcome preimage is invalid")
        selected = EffectOutcomeProfile(profile)
        if selected is EffectOutcomeProfile.EXECUTION_RESULT:
            return _runtime_result(decoded)
        if selected is EffectOutcomeProfile.NATIVE_CONNECTION:
            return _native_acceptance(decoded)
        return _runtime_observation(decoded)
    except (KeyError, TypeError, UnicodeError, ValueError, RuntimeEffectContractError):
        raise ValueError("effect outcome preimage is invalid") from None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if type(key) is not str or key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _exact_mapping(value: object, keys: set[str]) -> dict[str, object]:
    if type(value) is not dict or set(value) != keys:
        raise ValueError("descriptor shape is invalid")
    return value


def _runtime_result(value: object) -> RuntimeEffectResult:
    row = _exact_mapping(
        value,
        {"effect_id", "kind", "evidence", "failure", "observations"},
    )
    evidence = _exact_mapping(row["evidence"], set(row["evidence"]))
    observations = _result_observations(row["observations"])
    failure = None if row["failure"] is None else _runtime_failure(row["failure"])
    return RuntimeEffectResult(
        row["effect_id"],
        EffectResultKind(row["kind"]),
        evidence,
        failure,
        observations,
    )


def _native_acceptance(value: object):
    row = _exact_mapping(value, {"observation", "accepted_at", "acceptance_reason"})
    keys = {"outcome", "effect_id", "activity_id", "container_id", "sample_start",
        "sample_end", "ready_connections", "connector_id"}
    if type(row["observation"]) is dict and "diagnostic" in row["observation"]:
        keys = keys | {"diagnostic"}
    raw = _exact_mapping(row["observation"], keys)
    count = raw["ready_connections"]
    if count is not None:
        if (type(count) is not str or not 1 <= len(count) <= 20
                or any(character < "0" or character > "9" for character in count)
                or str(int(count)) != count):
            raise ValueError("native count is invalid")
        count = int(count)
    sample = NativeConnectionObservation(NativeConnectionOutcome(raw["outcome"]),
        raw["effect_id"], raw["activity_id"], raw["container_id"], raw["sample_start"],
        raw["sample_end"], count, raw["connector_id"],
        NativeConnectionDiagnostic(raw["diagnostic"]) if "diagnostic" in raw else None)
    if sample.descriptor() != raw:
        raise ValueError("native sample is invalid")
    return sample, row["accepted_at"], row["acceptance_reason"]


def _runtime_failure(value: object) -> RuntimeEffectFailure:
    row = _exact_mapping(value, {"code", "message", "details"})
    details = _exact_mapping(row["details"], set(row["details"]))
    return RuntimeEffectFailure(row["code"], row["message"], details)


def _runtime_observation(value: object) -> object:
    row = _exact_mapping(
        value,
        {
            "kind",
            "effect_id",
            "request_fingerprint",
            "evidence",
            "failure",
            "observations",
        },
    )
    evidence = RuntimeEffectObservationEvidence(
        _exact_mapping(row["evidence"], set(row["evidence"]))
    )
    failure = (
        None
        if row["failure"] is None
        else _runtime_observation_failure(row["failure"])
    )
    observations = _endpoints(row["observations"])
    variants = {
        "succeeded": RuntimeEffectObservedSucceeded,
        "failed": RuntimeEffectObservedFailed,
        "absent": RuntimeEffectObservedAbsent,
        "conflict": RuntimeEffectObservedConflict,
        "indeterminate": RuntimeEffectObservedIndeterminate,
        "observer-unsupported": RuntimeEffectObserverUnsupported,
    }
    constructor = variants[row["kind"]]
    return constructor(
        row["effect_id"],
        row["request_fingerprint"],
        evidence,
        failure,
        observations,
    )


def _runtime_observation_failure(value: object) -> RuntimeEffectObservationFailure:
    row = _exact_mapping(value, {"code", "message", "details"})
    details_row = _exact_mapping(row["details"], set(row["details"]))
    details = (
        None
        if not details_row
        else RuntimeEffectObservationEvidence(details_row)
    )
    return RuntimeEffectObservationFailure(row["code"], row["message"], details)


def _endpoints(value: object) -> tuple[RuntimeEndpointObservation, ...]:
    if type(value) is not list:
        raise ValueError("runtime endpoints are invalid")
    return tuple(_endpoint(item) for item in value)


def _result_observations(
    value: object,
) -> tuple[RuntimeEndpointObservation | VerificationCompleted, ...]:
    if type(value) is not list:
        raise ValueError("runtime observations are invalid")
    result = []
    for item in value:
        if type(item) is dict and item.get("type") == "verification-completed":
            result.append(verification_completed_from_descriptor(item))
        else:
            result.append(_endpoint(item))
    return tuple(result)


def _endpoint(value: object) -> RuntimeEndpointObservation:
    row = _exact_mapping(
        value,
        {"subject_id", "socket_name", "graph_id", "protocol", "context", "address"},
    )
    protocol = Protocol.from_descriptor(
        _exact_mapping(row["protocol"], {"transport", "application"})
    )
    address_row = _exact_mapping(
        row["address"],
        set(row["address"]),
    )
    kind = address_row.get("kind")
    if kind == "literal" and set(address_row) == {"kind", "value"}:
        address = LiteralEndpointMaterial(address_row["value"])
    elif kind == "secret-reference" and set(address_row) == {"kind", "reference_id"}:
        address = SecretEndpointMaterial(address_row["reference_id"])
    else:
        raise ValueError("runtime endpoint address is invalid")
    return RuntimeEndpointObservation(
        row["subject_id"],
        row["socket_name"],
        row["graph_id"],
        protocol,
        EndpointContext(row["context"]),
        address,
    )


_FIRST_PAGE = f"""
SELECT {_BOUNDED_COLUMNS}
FROM cpk_effect_attempt_outcomes AS outcome
ORDER BY outcome.run_id, outcome.activity_id, outcome.attempt
LIMIT %s
"""
_NEXT_PAGE = f"""
SELECT {_BOUNDED_COLUMNS}
FROM cpk_effect_attempt_outcomes AS outcome
WHERE (outcome.run_id, outcome.activity_id, outcome.attempt) > (%s, %s, %s)
ORDER BY outcome.run_id, outcome.activity_id, outcome.attempt
LIMIT %s
"""


def _validate_current_rows(
    connection: PostgresConnection,
    *,
    limit: int = 64,
) -> None:
    after: tuple[object, object, object] | None = None
    while True:
        query = _FIRST_PAGE if after is None else _NEXT_PAGE
        parameters = (limit,) if after is None else (*after, limit)
        rows = connection.execute(query, parameters).fetchall()
        if type(rows) not in (tuple, list) or len(rows) > limit:
            raise OperationsRecordError("effect attempt outcome row is invalid")
        if not rows:
            return
        for row in rows:
            count = _observation_count(row)
            memberships = connection.execute(
                _MEMBERSHIP_QUERY,
                (row[0], row[1], row[2], count + 1),
            ).fetchall()
            _decode_row(connection, row, memberships)
        last = rows[-1]
        after = (last[0], last[1], last[2])
        if len(rows) < limit:
            return


__all__ = ["EffectAttemptOutcomeStore"]
