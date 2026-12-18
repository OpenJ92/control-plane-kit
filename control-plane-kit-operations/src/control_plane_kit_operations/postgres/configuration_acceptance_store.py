"""Original accepted membership in the advancement owner's transaction."""
from hashlib import sha256
from dataclasses import replace
from functools import wraps
from contextlib import contextmanager
import json

import rfc8785

from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
from control_plane_kit_core.configuration_instances import ConfigurationInstanceRefCodec
from control_plane_kit_core.planning import ActivityId, StartNode, ReconcileNode
from control_plane_kit_core.runtime_effect_observation import runtime_effect_request_for_intent
from control_plane_kit_core.secret_installation import (
    secret_installation_receipt_for_result, secret_installation_receipt_for_observation,
)
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
from control_plane_kit_operations._configuration_acceptance import (
    _PreparedAdvancementReceipt, _require_prepared_advancement, _history_records, _PUBLICATION_SCOPE,
    _PublicationReadBounds, _require_publication_proof,
    _observe_publication_proof, _ProspectiveConfigurationTransfer,
)
from control_plane_kit_operations._configuration_preparation import _configuration_accounting, _ACCOUNTING, _execution_context
from control_plane_kit_operations.configuration_preparation import (
    ConfigurationAcceptedBinding, ConfigurationCurrentEvidence, ConfigurationAcceptedTransferRecord,
    _ref as _validate_ref,
)
from control_plane_kit_operations.revision_history import historical_advancement
from control_plane_kit_operations.connector_installation import (
    CurrentConnectorInstallation, CurrentConnectorInstallationRead,
)
from control_plane_kit_operations.effect_outcome_evidence import ExecutionEffectOutcome
from control_plane_kit_operations.records import OperationsRecordError
from .configuration_evidence import _EvidenceRead, _Unavailable, _Capacity, _PublicationCapacity, _joined_read
from .activity_history import PostgresActivityHistoryStore, _action_record
from .execution import PostgresExecutionStore, _activity_event
from .graph_store import (
    PostgresGraphTopologyStore, PostgresRealizedGraphProjectionStore, PostgresWorkspaceStore,
    _read_workspace_initialization,
)
from .configuration_preparation_store import _SELECT as _REF_SELECT, _decode_ref, _decode, _paired_disposition
from .effect_outcome_store import EffectAttemptOutcomeStore
from control_plane_kit_operations._accepted_installation_sources import (
    _GeneratedAllocationSource, _InstallationSource, _InstallationSources,
)


_HEADER = ("workspace_id", "pinned_revision", "graph_id", "projection_id", "projection_digest",
    "action_id", "event_id", "run_id", "request_id", "plan_id", "slot_count", "slot_digest")
_INSTALLATION_COLUMNS = (("installation_sources_preimage", "text", 1048576),
    ("installation_source_count", "int", 4), ("installation_sources_digest", "text", 64))
_INSERT_HEADER = _HEADER + tuple(name for name, _, _ in _INSTALLATION_COLUMNS)
_ACTION = ("action_id", "session_id", "ordinal", "action_type", "actor_id", "payload", "created_at",
    "idempotency_key", "intent_fingerprint")
_EVENT = ("event_id", "run_id", "ordinal", "event_type", "occurred_at", "payload")
_LOCATOR = ("advancement_workspace_id", "advancement_request_id", "advancement_plan_id", "advancement_revision")
_SLOT = ("runtime_id", "node_id", "artifact_id", "source_run_id", "source_activity_id", "source_attempt",
    "source_artifact_id", "birth_run_id", "birth_activity_id", "birth_attempt", "birth_artifact_id", "full_ref_digest")
_REF_KEY_COLUMNS = (("run_id", "text", 2048), ("activity_id", "text", 2048),
    ("attempt", "int", 16), ("artifact_id", "text", 2048))
_TRANSFER_COLUMNS = (("run_id", "text", 200), ("activity_id", "text", 200), ("attempt", "int", 10),
    ("artifact_id", "text", 63), ("workspace_id", "text", 128), ("allocation_id", "text", 128),
    ("runtime_id", "text", 128), ("node_id", "text", 128), ("ref_digest", "text", 64),
    ("request_fingerprint", "text", 64), ("selection_fingerprint", "text", 64),
    ("outcome_fingerprint", "text", 64), ("acceptance_revision", "int", 16))


def _membership_digest(slots):
    return sha256(rfc8785.dumps([[list(row[:3]), list(row[3:7]), list(row[7:11]), row[11]] for row in slots])).hexdigest()


def _ref_key(identity, artifact):
    return identity.run_id.value, identity.activity_id, identity.attempt, artifact


def _columns(names):
    return tuple((name, "json" if name == "payload" else "time" if name in ("created_at", "occurred_at")
        else "int" if name in ("ordinal", "pinned_revision", "advancement_revision", "slot_count", "source_attempt", "birth_attempt") else "text",
        65536 if name == "payload" else 2048) for name in names)


def _closed_evidence(method):
    @wraps(method)
    def read(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except (_Capacity, _Unavailable):
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, OperationsRecordError):
            raise _Unavailable from None
    return read


def _public_read(method=None, *, result_type=ConfigurationCurrentEvidence):
    if method is None:
        return lambda selected: _public_read(selected, result_type=result_type)

    @wraps(method)
    def observe(self, *args, **kwargs):
        try:
            current = _ACCOUNTING.get()
            if current is not None:
                if not current.active or current.execution_context != _execution_context():
                    raise _Unavailable
                # A nested observation cannot reset its caller's logical budget.
                return method(self, *args, **kwargs)
            with _configuration_accounting(("configuration-current-read", method.__name__)):
                return method(self, *args, **kwargs)
        except _Capacity:
            return result_type("capacity")
        except (_Unavailable, ValueError, TypeError, KeyError, AttributeError, IndexError, OperationsRecordError):
            return result_type("unavailable")
    return observe


def _read_identifier(value):
    if (type(value) is not str or not value.strip() or len(value.encode("utf-8")) > 2048
            or any(ord(character) < 32 for character in value)):
        raise _Unavailable


class ConfigurationAcceptanceStore:
    def __init__(self, connection):
        self._connection = connection
        self._issued = None
        self._publication_uow = None
        self._publication_active = False

    def _require_publication(self, *, read=None):
        """Check the existing owner's local lifetime before any SQL or cache."""
        from .configuration_cleanup_read_ceilings import _require
        try:
            stores = self._publication_uow.stores if self._publication_uow is not None else None
        except RuntimeError:
            raise _Unavailable from None
        _require(self._publication_active and _PUBLICATION_SCOPE.get() is self
            and stores is self._publication_stores and stores.connection is self._connection
            and stores.configuration_acceptance is self and not self._publication_uow._commit_requested
            and _ACCOUNTING.get() is self._publication_accounting
            and self._publication_accounting is not None and self._publication_accounting.active
            and self._publication_context == _execution_context() == self._publication_accounting.execution_context
            and stores.graphs.owns_receiver_lifecycle(self._publication_guard, self._publication_guard.workspace_id))
        _require(read is None or read.connection is self._connection
            and read.accounting is self._publication_accounting)

    @contextmanager
    def _publication_scope(self, unit_of_work, guard):
        """Keep capture and publication inside one caller-owned transaction."""
        from control_plane_kit_operations._configuration_preparation import _BOUND_ORDINARY_START
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _BOUND_CLEANUP_PHASE
        from control_plane_kit_operations._configuration_cleanup_read_ceilings import _BOUND_CLEANUP_ORIGINALS
        from .configuration_cleanup_read_ceilings import _require, _transaction
        _require(not self._publication_active and _PUBLICATION_SCOPE.get() is None
            and _BOUND_ORDINARY_START.get() is None and _BOUND_CLEANUP_PHASE.get() is None
            and _BOUND_CLEANUP_ORIGINALS.get() is None)
        self._publication_uow = unit_of_work
        self._publication_stores = unit_of_work.stores
        self._publication_accounting = _ACCOUNTING.get()
        self._publication_context = _execution_context()
        self._publication_guard = guard
        self._publication_published = False
        self._publication_own_context_started = False
        self._publication_points = set()
        self._publication_observations = {}
        self._publication_shared_collections = {}
        self._publication_candidates = {}
        self._publication_proof_shapes = {}
        self._publication_receiver_receipts = {}
        self._publication_transfer_dependencies = {}
        self._publication_invocation_members = {}
        self._publication_source_closures = {}
        self._publication_allocation_prefixes = {}
        self._publication_source_bundles = {}
        self._publication_verified_requests = {}
        self._publication_transfers_written = False
        self._publication_transfer_proofs = set()
        self._publication_active = True
        self._issued = None
        token = _PUBLICATION_SCOPE.set(self)
        try:
            self._require_publication()
            read = _EvidenceRead(self._connection)
            transaction = _transaction(read)
            _require(transaction == guard._transaction_id)
            self._publication_transaction = transaction
            completed = False
            try:
                yield
                completed = True
            finally:
                # Retain failed fetch reservations; the single final query is
                # still charged to the same ledger before commit is requested.
                self._require_publication(read=read)
                from psycopg.pq import TransactionStatus
                if self._connection.info.transaction_status == TransactionStatus.INERROR:
                    # A server-aborted transaction cannot execute a close query.
                    # Preserve its original error for the caller's rollback;
                    # never turn a swallowed database failure into success.
                    _require(not completed)
                else:
                    _require(_transaction(read) == transaction)
        finally:
            self._issued = None
            self._publication_active = False
            self._publication_uow = None
            self._publication_stores = None
            self._publication_accounting = None
            self._publication_context = None
            self._publication_guard = None
            self._publication_published = False
            self._publication_own_context_started = False
            self._publication_points = set()
            self._publication_observations = {}
            self._publication_shared_collections = {}
            self._publication_candidates = {}
            self._publication_proof_shapes = {}
            self._publication_receiver_receipts = {}
            self._publication_transfer_dependencies = {}
            self._publication_invocation_members = {}
            self._publication_source_closures = {}
            self._publication_allocation_prefixes = {}
            self._publication_source_bundles = {}
            self._publication_verified_requests = {}
            self._publication_transfers_written = False
            self._publication_transfer_proofs = set()
            _PUBLICATION_SCOPE.reset(token)

    def _require_issued(self, prepared):
        if self._issued is not prepared:
            raise OperationsRecordError("advancement requires owner-issued preparation")
        self._require_publication()
        if (prepared.stores.configuration_acceptance is not self
                or prepared.stores is not self._publication_stores or prepared.guard is not self._publication_guard
                or prepared.stores.connection is not self._connection):
            raise OperationsRecordError("advancement requires owner-issued preparation")

    @_closed_evidence
    def _accepted_transfer(self, read, key, ref, revision):
        """Require the named transfer and return its original receipt."""
        if type(revision) is not int or not 0 <= revision <= 9007199254740991:
            raise _Unavailable
        _, receipt = self._transfer_disposition(read, key, ref, required_revision=revision)
        return receipt

    @_closed_evidence
    def _transfer_disposition(self, read, key, ref, *, required_revision=None):
        """Read the current claim once, then prove its receipt if it was transferred."""
        accounting = _ACCOUNTING.get()
        if (accounting is None or not accounting.active or read.accounting is not accounting
                or read.connection is not self._connection or accounting.execution_context != _execution_context()
                or type(key) is not tuple or len(key) != 4):
            raise _Unavailable
        _validate_ref(ref)
        identity = EffectAttemptIdentity(RunId(key[0]), key[1], key[2])
        if key[3] != ref.artifact_id:
            raise _Unavailable
        from .configuration_cleanup_phase_read_bounds import _cleanup_transfer_dependencies
        if required_revision is not None:
            _cleanup_transfer_dependencies(read, key, ref, required_revision)
        paired = _paired_disposition(read, key, ref)
        if required_revision is not None and (
                paired.kind != "accepted-current" or paired.acceptance_revision != required_revision):
            raise _Unavailable
        if paired.kind != "accepted-current":
            return paired, None
        revision = paired.acceptance_revision
        if required_revision is None:
            _cleanup_transfer_dependencies(read, key, ref, revision)
        digest = sha256(ConfigurationInstanceRefCodec().encode_canonical_bytes(ref)).hexdigest()
        memo = ("configuration-accepted-transfer", *key, ref.workspace_id, ref.allocation_id, digest, revision)
        _require_publication_proof(read, "sources", memo)
        if memo in read.sources:
            return paired, read.sources[memo]
        rows = read.bounded_rows("cpk_configuration_claim_transfers", _TRANSFER_COLUMNS,
            "(run_id,activity_id,attempt,artifact_id)=(%s,%s,%s,%s)", key)
        if len(rows) != 1:
            raise _Unavailable
        row = rows[0]
        if (row[:9] != (*key, ref.workspace_id, ref.allocation_id, ref.runtime_id, ref.node_id, digest)
                or row[12] != revision):
            raise _Unavailable
        from .configuration_completion_store import ConfigurationCompletionStore
        completion = ConfigurationCompletionStore(self._connection)._get(identity, read)
        if (completion is None or completion.identity != identity or completion.workspace_id != ref.workspace_id
                or row[9:12] != (completion.request_fingerprint, completion.selection_fingerprint,
                    completion.outcome_fingerprint)):
            raise _Unavailable
        original = self._ref(read, key)
        evidence = _decode(original, read)
        if evidence.ref != ref:
            raise _Unavailable
        source = evidence.source
        EffectAttemptOutcomeStore(self._connection)._configuration_success(source, read)
        header, _, _, plan, request, run, material = self._receipt_context(ref.workspace_id, revision, read)
        activity = plan.plan.activity(ActivityId(identity.activity_id))
        if (run.run_id != identity.run_id.value or source.identity != identity
                or source.source.request_id != request.identity.request_id
                or source.source.workspace_id != request.identity.workspace_id
                or source.source.plan_id != plan.plan_id
                or (source.source.base_graph_id, source.source.desired_graph_id) != (plan.base_graph_id, plan.desired_graph_id)
                or header["pinned_revision"] != revision
                or type(activity.operation) not in (StartNode, ReconcileNode) or activity.operation != source.operation):
            raise _Unavailable
        slots = read.bounded_rows("cpk_configuration_accepted_slots", _columns(_SLOT),
            "(workspace_id,pinned_revision,runtime_id,node_id,artifact_id)=(%s,%s,%s,%s,%s)",
            (ref.workspace_id, revision, ref.runtime_id, ref.node_id, ref.artifact_id))
        if len(slots) != 1 or slots[0][3:7] != key:
            raise _Unavailable
        if self._material_ref(read, slots[0], material, ref.workspace_id) != original:
            raise _Unavailable
        result = ConfigurationAcceptedTransferRecord(identity, ref, revision, *row[9:12])
        _observe_publication_proof(read, "transfer", memo, row)
        _observe_publication_proof(read, "transfer-slot", memo, slots[0])
        owner = _PUBLICATION_SCOPE.get()
        if owner is not None:
            # Derive the closure from verified objects, including dependencies
            # that an earlier root already populated on this exact reader.
            owner._capture_transfer_dependencies(read, memo, ((identity, ref.artifact_id),),
                tuple(dict.fromkeys((("cpk_effect_attempt_intents", identity),
                    ("cpk_effect_attempt_outcomes", identity),
                    ("cpk_activity_events", completion.original_event_id),
                    ("cpk_activity_events", completion.direct_event_id),
                    ("configuration-installation-proof", identity, completion.request_fingerprint,
                        completion.original_event_id, completion.original_event_ordinal),
                    ("configuration-receipt-context", ref.workspace_id, revision),
                    ("configuration-source-plan", ref.workspace_id, plan.plan_id)))))
        read.sources[memo] = result
        if owner is not None and owner._prospective_transfer(memo) is not None:
            owner._publication_transfer_proofs.add(memo)
        return paired, result

    def _prospective_transfer(self, memo):
        prepared = self._issued
        return None if prepared is None else next((item for item in prepared.transfers if item.memo == memo), None)

    def _capture_transfer_dependencies(self, read, memo, refs, sources):
        from .configuration_cleanup_read_ceilings import _require
        self._require_publication(read=read)
        if self._issued is not None and self._issued.read_bounds is not None:
            expected = self._prospective_transfer(memo)
            _require(expected is not None and self._publication_transfers_written
                and read is self._issued.evidence_read and memo not in self._publication_transfer_proofs
                and memo not in read.sources and refs == expected.refs and sources == expected.sources
                and all(key in read.refs for key in refs) and all(key in read.sources for key in sources))
            return
        _require(self._issued is None or self._issued.read_bounds is None)
        _require(all(key in read.refs for key in refs) and all(key in read.sources for key in sources))
        captured = self._publication_transfer_dependencies.setdefault(read, {})
        dependencies = refs, sources
        _require(memo not in captured or captured[memo] == dependencies)
        captured[memo] = dependencies

    def _freeze_transfer_dependencies(self, read, proof_keys):
        from .configuration_cleanup_read_ceilings import _require
        captured = self._publication_transfer_dependencies.get(read, {})
        frozen = []
        for memo in proof_keys[1]:
            if memo[0] != "configuration-accepted-transfer":
                continue
            _require(memo in captured and memo in read.sources)
            refs, sources = captured[memo]
            _require(all(key in proof_keys[0] and key in read.refs for key in refs)
                and all(key in proof_keys[1] and key in read.sources for key in sources))
            frozen.append((memo, refs, sources))
        return tuple(frozen)

    def _require_proof_cache(self, read, family, key):
        from .configuration_cleanup_read_ceilings import _require
        self._require_publication(read=read)
        prepared = self._issued
        # Preparation still performs the full ordinary source proof. Once the
        # generated records bind, only its exact reader may reuse that proof.
        if prepared is None or prepared.read_bounds is None:
            return
        self._require_issued(prepared)
        _require(read is prepared.evidence_read)
        if family == "refs":
            _require(key in prepared.read_bounds.proof_keys[0] and key in read.refs)
            return
        _require(family == "sources" and key[0] in (
            "cpk_effect_attempt_intents", "cpk_effect_attempt_outcomes", "configuration-source-plan",
            "configuration-receipt-context", "configuration-original-slot", "cpk_activity_events",
            "configuration-accepted-transfer", "configuration-installation-proof"))
        if key[0] == "configuration-accepted-transfer":
            expected = self._prospective_transfer(key)
            if expected is not None:
                _require(self._publication_transfers_written and self._publication_published
                    and self._publication_own_context_started
                    and all(item in prepared.read_bounds.proof_keys[0] and item in read.refs for item in expected.refs)
                    and all(item in read.sources for item in expected.sources)
                    and all(item in prepared.read_bounds.proof_keys[1] for item in expected.sources[:-2]))
                _require((key in read.sources) == (key in self._publication_transfer_proofs))
                return
            _require(key in prepared.read_bounds.proof_keys[1] and key in read.sources)
            dependencies = {memo: (refs, sources)
                for memo, refs, sources in prepared.read_bounds.transfer_dependencies}
            _require(key in dependencies)
            refs, sources = dependencies[key]
            _require(all(item in prepared.read_bounds.proof_keys[0] and item in read.refs for item in refs)
                and all(item in prepared.read_bounds.proof_keys[1] and item in read.sources for item in sources))
            return
        own_context = ("configuration-receipt-context", prepared.workspace.workspace_id,
            prepared.plan.desired_graph_revision)
        own_plan = ("configuration-source-plan", prepared.workspace.workspace_id, prepared.plan.plan_id)
        if key == own_context:
            _require(self._publication_published)
            if not self._publication_own_context_started:
                # The first own context must transport actual stored records;
                # a fabricated warm entry cannot replace publication readback.
                _require(key not in read.sources and own_plan not in read.sources)
                self._publication_own_context_started = True
                return
            _require(key in read.sources)
            return
        if key == own_plan:
            _require(self._publication_published and self._publication_own_context_started
                and own_context in read.sources and key in read.sources)
            return
        _require(key in prepared.read_bounds.proof_keys[1] and key in read.sources)

    def _select_publication_point(self, role, identity):
        from .configuration_cleanup_phase_read_bounds import _shape
        self._require_publication()
        _shape(role)  # Closed package roles only; no SQL or caller registry.
        self._publication_points.add((role, identity))

    def _observe_proof_shape(self, read, family, key, row):
        from .configuration_cleanup_read_ceilings import _require
        self._require_publication(read=read)
        bounds = None if self._issued is None else self._issued.read_bounds
        if bounds is not None:
            _require(read is self._issued.evidence_read and self._publication_transfers_written)
            if family == "invocation":
                members = dict(bounds.invocation_members).get(key)
                _require(members is not None and tuple(value[3] for value in row) == members)
                for value in row:
                    _require(len(value) == 19 and value[:3] == (key.run_id.value, key.activity_id, key.attempt))
                    self._observe_proof_shape(read, "invocation-ref", (key, value[3]), value)
                return
            shapes = {(name, identity): widths for name, identity, widths in bounds.proof_shapes}
            widths = shapes.get((family, key))
            _require(widths is not None and len(row) == len(widths)
                and all(value is None or type(value) in (str, bytes, bool, int) for value in row))
            actual = tuple(0 if value is None else len(value) if type(value) is bytes else 1 if type(value) is bool
                else len(str(value).encode("utf-8")) for value in row)
            _require(all(value <= cap for value, cap in zip(actual, widths, strict=True)))
            if family == "transfer":
                expected = self._prospective_transfer(key)
                _require(expected is not None and row == expected.row)
            elif family == "transfer-slot":
                expected = self._prospective_transfer(key)
                _require(expected is not None and row == expected.slot)
            else:
                _require(family in ("completion", "invocation-ref"))
            return
        if family == "invocation":
            _require(type(row) is tuple and 1 <= len(row) <= 32
                and type(key) is EffectAttemptIdentity)
            identity = (key.run_id.value, key.activity_id, key.attempt)
            _require(all(len(value) == 19 and value[:3] == identity and type(value[3]) is str for value in row))
            members = tuple(value[3] for value in row)
            _require(len(set(members)) == len(members))
            previous = self._publication_invocation_members.get(key)
            _require(previous is None or previous == members)
            self._publication_invocation_members[key] = members
            for value in row:
                # Raw completion siblings are metadata, never point-ref cache.
                self._observe_proof_shape(read, "invocation-ref", (key, value[3]), value)
            return
        columns = None
        if family == "transfer":
            columns = _TRANSFER_COLUMNS
        elif family == "completion":
            from .configuration_completion_store import _COLUMNS
            columns = _COLUMNS
        elif family == "invocation-ref":
            from .configuration_preparation_store import _PHASE_REF_COLUMNS
            columns = _PHASE_REF_COLUMNS
        elif family == "transfer-slot":
            columns = _columns(_SLOT)
        _require(family in ("ref", "source") or columns is not None)
        _require(len(row) == (len(columns) if columns is not None else 19 if family == "ref" else 17))
        _require(all(value is None or type(value) in (str, bytes, bool, int) for value in row))
        widths = tuple(0 if value is None else len(value) if type(value) is bytes else 1 if type(value) is bool
            else len(str(value).encode("utf-8")) for value in row)
        if columns is not None:
            _require(all(width <= cap for width, (_, _, cap) in zip(widths, columns, strict=True)))
        previous = self._publication_proof_shapes.get((family, key))
        if previous is not None:
            widths = tuple(max(a, b) for a, b in zip(previous, widths, strict=True))
        self._publication_proof_shapes[(family, key)] = widths

    def _observe_verified_request(self, read, identity, original):
        """Retain verified locator relationships, never a reusable proof verdict."""
        from .configuration_cleanup_read_ceilings import _require
        self._require_publication(read=read)
        plan, base, desired = original
        value = (identity.session_id, plan.plan_id, plan.base_graph_id, base.projection_id,
            plan.desired_graph_id, desired.projection_id)
        bounds = None if self._issued is None else self._issued.read_bounds
        if bounds is not None:
            _require(dict(bounds.verified_requests).get(identity.request_id) == value)
        else:
            _require(self._publication_verified_requests.setdefault(identity.request_id, value) == value)

    def _observe_receiver_receipt(self, read, action, request, run, desired):
        from .configuration_cleanup_read_ceilings import _require
        self._require_publication(read=read)
        if self._issued is not None and self._issued.read_bounds is not None:
            return
        key = (action.action_id, action.session_id)
        value = (request.identity.request_id, run.run_id, desired.source_authored_graph_id, desired.projection_id)
        old = self._publication_receiver_receipts.get(key)
        _require(old is None or old == value)
        # Already validated receipt relationships for pure forecast counts;
        # these identifiers do not enroll any readable transport selector.
        self._publication_receiver_receipts[key] = value

    def _capture_native_proof_shapes(self, read, proof_keys):
        from .effect_outcome_store import _COLUMN_NAMES
        from .configuration_cleanup_read_ceilings import _require
        shapes = dict(self._publication_proof_shapes)
        for key in proof_keys[1]:
            if key[0] != "cpk_effect_attempt_outcomes":
                continue
            identity = key[1]
            row = read.sources[key][0]
            numeric = {"attempt", "fence_generation", "prior_attempt", "original_event_ordinal", "direct_event_ordinal", "observation_count"}
            columns = tuple((name, "bytes" if name == "preimage" else "int" if name in numeric else "text",
                8192 if name == "preimage" else 2048) for name in _COLUMN_NAMES)
            expressions = tuple(name if kind == "bytes" else name + "::text" for name, kind, _ in columns)
            measured = read.query("SELECT " + ",".join("octet_length(" + value + ")" for value in expressions)
                + " FROM cpk_effect_attempt_outcomes WHERE run_id=%s AND activity_id=%s AND attempt=%s",
                (identity.run_id.value, identity.activity_id, identity.attempt), records=1, octets=264, cells=22)
            _require(len(measured) == 1)
            widths = tuple(0 if value is None else value for value in measured[0])
            _require(all(type(width) is int and 0 <= width <= cap for width, (_, _, cap) in zip(widths, columns, strict=True)))
            shapes[("outcome", identity)] = widths
            for event_id in (row[15], row[18]):
                if ("event", event_id) in shapes:
                    continue
                measured = read.query("SELECT " + ",".join("octet_length(" + name + "::text)" for name in _EVENT)
                    + " FROM cpk_activity_events WHERE event_id=%s", (event_id,), records=1, octets=72, cells=6)
                _require(len(measured) == 1)
                widths = tuple(0 if value is None else value for value in measured[0])
                _require(all(type(width) is int and 0 <= width <= cap for width, cap in zip(widths, (2048, 200, 16, 64, 64, 16384), strict=True)))
                shapes[("event", event_id)] = widths
        for key in proof_keys[1]:
            if key[0] == "configuration-original-slot":
                # These cells are only canonical SQL integers and text, never
                # decoded JSON or time whose Python rendering could shrink.
                row = read.sources[key]
                _require(all(type(value) in (str, int) for value in row))
                shapes[("original-slot", key)] = tuple(len(str(value).encode("utf-8")) for value in row)
        return tuple((family, key, widths) for (family, key), widths in shapes.items())

    def _observe_publication_transport(self, read, role, identity, rows, *, point, cached=False):
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _PhasePoint, _PhaseCollection
        from .configuration_cleanup_phase_read_bounds import _shape
        from .configuration_cleanup_read_ceilings import _require
        self._require_publication(read=read)
        _, columns, _, _, _, keys, _ = _shape(role)
        _require(all(len(row) == len(columns) for row in rows))
        widths = tuple(max((0 if row[index] is None else len(row[index]) if type(row[index]) is bytes
            else len(row[index].encode("utf-8")) for row in rows), default=0) for index in range(len(columns)))
        _require(all(width <= cap for width, (_, _, cap) in zip(widths, columns, strict=True)))
        key = (role, identity)
        if self._issued is not None and self._issued.read_bounds is not None:
            optional = next((present for name, entry, present in self._issued.read_bounds.optional
                if name == role and entry.identity == identity), None)
            if optional is not None:
                _require(len(rows) == int(optional))
            return
        if point:
            _require(len(rows) <= 1)
            present = bool(rows)
            _require(present or role == "compensation-header")
            value = _PhasePoint(identity, widths)
        else:
            present = True
            member_keys = tuple(tuple(row[index] for index in keys) for row in rows)
            _require(len(set(member_keys)) == len(member_keys)
                and all(all(value is not None for value in member) for member in member_keys))
            value = _PhaseCollection(identity, widths, member_keys)
        previous = self._publication_observations.get(key)
        _require(not cached or previous is not None)
        if previous is not None:
            old, was_present = previous
            _require(type(old) is type(value) and was_present == present
                and (point or old.keys == value.keys))
            value = replace(value, widths=tuple(max(a, b) for a, b in zip(old.widths, widths, strict=True)))
        self._publication_observations[key] = (value, present)

    def _observe_publication_collection(self, read, role, identity, keys):
        from .configuration_cleanup_read_ceilings import _require
        self._require_publication(read=read)
        if self._issued is not None and self._issued.read_bounds is not None:
            return
        _require(role in ("bindings", "slots") and len(set(keys)) == len(keys))
        old = self._publication_shared_collections.get((role, identity))
        _require(old is None or old == keys)
        self._publication_shared_collections[(role, identity)] = keys

    def _publication_candidate(self, read, identity, rows=None):
        from .configuration_cleanup_read_ceilings import _require, _transaction
        self._require_publication(read=read)
        _require(read is not None)
        bounds = None if self._issued is None else self._issued.read_bounds
        if bounds is not None:
            entry = next((entry for entry in bounds.candidates if entry[0] == identity), None)
            _require(entry is not None)
            if rows is None:
                _require(_transaction(read) == bounds.transaction_id)
                return entry
            _require(tuple(sorted(tuple(row) for row in rows)) == entry[2])
            return
        if rows is not None:
            _require(all(len(row) == 3 and row[2] is True for row in rows))
            widths = tuple(max((len(row[index].encode("utf-8")) for row in rows), default=0) for index in (0, 1))
            value = (identity, widths, tuple(sorted(tuple(row) for row in rows)))
            previous = self._publication_candidates.get(identity)
            _require(previous is None or previous[2] == value[2])
            self._publication_candidates[identity] = value
        return None

    def _generated_publication_widths(self, read, columns, rows):
        from .configuration_cleanup_read_ceilings import _require
        if not rows:
            return (0,) * len(columns)
        casts = tuple("bytea" if kind == "bytes" else "jsonb" if kind == "json" else
            "timestamptz" if kind == "time" else "bigint" if kind == "int" else "text"
            for _, kind, _ in columns)
        values = tuple(tuple(json.dumps(value) if kind == "json" else value
            for value, (_, kind, _) in zip(row, columns, strict=True)) for row in rows)
        expressions = tuple("v.c" + str(index) for index in range(len(columns)))
        lengths = ",".join("max(octet_length(" + value + ("" if cast == "bytea" else "::text") + "))"
            for value, cast in zip(expressions, casts, strict=True))
        proposed = ",".join("(" + ",".join("%s::" + cast for cast in casts) + ")" for _ in rows)
        result = read.query("SELECT " + lengths + " FROM (VALUES " + proposed + ") AS v("
            + ",".join("c" + str(index) for index in range(len(columns))) + ")",
            tuple(value for row in values for value in row), records=1, octets=12 * len(columns), cells=len(columns))
        _require(len(result) == 1)
        widths = tuple(0 if value is None else value for value in result[0])
        _require(all(type(width) is int and 0 <= width <= cap for width, (_, _, cap) in zip(widths, columns, strict=True)))
        return widths

    def _capture_publication(self, prepared, proof_keys):
        """Freeze all existing selectors and SQL widths before any IDs exist."""
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _PhasePoint, _PhaseCollection
        from .configuration_cleanup_phase_read_bounds import _capture_point, _capture_collection, _shape
        from .configuration_cleanup_read_ceilings import _require
        read = prepared.evidence_read
        points, collections, optional = {}, {}, {}
        for key, (value, present) in self._publication_observations.items():
            if key[0] == "compensation-header":
                optional[key] = (value, present)
            elif type(value) is _PhasePoint:
                points[key] = value
            else:
                collections[key] = value
        for role, identity in sorted(self._publication_points):
            key = (role, identity)
            if key not in points and key not in optional:
                points[key] = _capture_point(read, role, identity)
        for (role, identity), keys in sorted(self._publication_shared_collections.items()):
            value = _capture_collection(read, role, identity, keys)
            previous = collections.get((role, identity))
            _require(previous is None or previous.keys == value.keys)
            if previous is not None:
                value = replace(value, widths=tuple(max(a, b) for a, b in zip(previous.widths, value.widths, strict=True)))
            collections[(role, identity)] = value

        for item in prepared.transfers:
            identity = (item.identity.run_id.value, item.identity.activity_id, item.identity.attempt)
            key = ("invocation-refs", identity)
            if key not in collections:
                members = self._publication_invocation_members[item.identity]
                collections[key] = _capture_collection(read, key[0], identity, tuple((artifact,) for artifact in members))
        # Generated values are declared transport bounds, never semantic rows
        # or invented IDs. Actual PostgreSQL representations bind after IDs.
        generated = tuple((role, tuple(cap for _, _, cap in _shape(role)[1]))
            for role in ("header", "receipt-action", "receipt-event", "acceptance-action", "events", "advancement-actions"))
        slot_widths = tuple(max((len(str(row[index]).encode("utf-8")) for row in prepared.slots), default=0)
            for index in range(len(_SLOT)))
        generated += (("slots", slot_widths),)
        if prepared.receiver_truth is not None:
            before, after, origins = prepared.receiver_truth[:3]
            after_ids = {item.receiver_id for item in after}
            for receiver, origin in origins.items():
                key = ("introduction", (prepared.workspace.workspace_id, receiver))
                value, widths = points[key], list(points[key].widths)
                if receiver in after_ids and origin.first_accepted_action_id is None:
                    widths[10:12] = (2048, max(widths[11], len(prepared.plan.session_id.encode("utf-8"))))
                if receiver not in after_ids and any(item.receiver_id == receiver for item in before):
                    widths[12:14] = (2048, max(widths[13], len(prepared.plan.session_id.encode("utf-8"))))
                points[key] = replace(value, widths=tuple(widths))
        from .configuration_installation_proof import measure_installation_shape
        installation_identities = {key[1] for key in proof_keys[1] if key[0] == "configuration-installation-proof"}
        installation_shapes = tuple(measure_installation_shape(read,
            read.sources[("cpk_effect_attempt_intents", identity)][0])
            for identity in sorted(installation_identities,
                key=lambda value: (value.run_id.value, value.activity_id, value.attempt)))
        return _PublicationReadBounds(proof_keys, self._publication_transaction,
            tuple((role, value) for (role, _), value in points.items()),
            tuple((role, value) for (role, _), value in collections.items()),
            tuple((role, value, present) for (role, _), (value, present) in optional.items()),
            tuple(self._publication_candidates.values()), (),
            self._capture_native_proof_shapes(read, proof_keys), tuple(self._publication_receiver_receipts.items()),
            self._freeze_transfer_dependencies(read, proof_keys), tuple(self._publication_invocation_members.items()), generated,
            installation_shapes, tuple(self._publication_source_closures.items()),
            tuple(self._publication_allocation_prefixes.items()), tuple(self._publication_source_bundles.items()),
            tuple(self._publication_verified_requests.items()))

    def _freeze_publication(self, prepared, event, action):
        """Bind only actual generated additions; existing bounds cannot grow."""
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _PhasePoint, _PhaseCollection
        from .configuration_cleanup_phase_read_bounds import _shape
        from .configuration_cleanup_read_ceilings import _require
        read, bounds = prepared.evidence_read, prepared.read_bounds
        _require(bounds is not None)
        points = {(role, entry.identity): entry for role, entry in bounds.points}
        collections = {(role, entry.identity): entry for role, entry in bounds.collections}
        generated = dict(bounds.generated_widths)

        def measured(role, columns, rows):
            widths = self._generated_publication_widths(read, columns, rows)
            _require(len(widths) == len(generated[role])
                and all(width <= cap for width, cap in zip(widths, generated[role], strict=True)))
            generated[role] = widths
            return widths

        workspace = prepared.workspace.workspace_id
        revision = prepared.plan.desired_graph_revision
        locator = (workspace, prepared.request.identity.request_id, prepared.plan.plan_id, revision)
        event_values = (event.event_id, event.run_id, event.ordinal, event.kind.value, event.occurred_at,
            {"activity_id": event.activity_id, "evidence": event.evidence.descriptor(), "failure": None, "recovery": None})
        action_values = (action.action_id, action.session_id, action.ordinal, action.action_type.value,
            action.actor_id, action.payload, action.created_at, action.idempotency_key, action.intent_fingerprint)
        header = (workspace, revision, prepared.plan.desired_graph_id,
            prepared.desired_projection.projection_id, prepared.desired_projection.projection_digest,
            action.action_id, event.event_id, prepared.run.run_id, prepared.request.identity.request_id,
            prepared.plan.plan_id, len(prepared.slots), _membership_digest(prepared.slots))
        published = []
        for role, identity, values in (
                ("header", (workspace, revision), header),
                ("receipt-action", (action.action_id,), (*action_values, *locator, event.run_id)),
                ("receipt-event", (event.event_id,), (*event_values, *locator)),
                ("acceptance-action", (action.action_id, action.session_id), action_values)):
            published.append((role, _PhasePoint(identity, measured(role, _shape(role)[1], (values,)))))
        slot_widths = measured("slots", _columns(_SLOT), prepared.slots)
        published.append(("slots", _PhaseCollection((workspace, revision), slot_widths,
            tuple(tuple(str(cell) for cell in row[:3]) for row in prepared.slots))))
        for role, identity, values, added in (
                ("events", (event.run_id,), event_values, (event.event_id,)),
                ("advancement-actions", (action.session_id, event.run_id), action_values, (action.action_id,))):
            key = (role, identity)
            if key in collections:
                original = collections[key]
                widths = measured(role, _shape(role)[1], (values,))
                _require(added not in original.keys)
                published.append((role, replace(original, widths=tuple(max(a, b) for a, b in zip(original.widths, widths, strict=True)),
                    keys=(*original.keys, added))))
        if prepared.receiver_truth is not None:
            before, after, origins = prepared.receiver_truth[:3]
            after_ids = {item.receiver_id for item in after}
            for receiver, origin in origins.items():
                key = ("introduction", (workspace, receiver))
                value = points[key]
                widths = list(value.widths)
                if receiver in after_ids and origin.first_accepted_action_id is None:
                    widths[10:12] = (max(widths[10], len(action.action_id.encode())), max(widths[11], len(action.session_id.encode())))
                if receiver not in after_ids and any(item.receiver_id == receiver for item in before):
                    widths[12:14] = (max(widths[12], len(action.action_id.encode())), max(widths[13], len(action.session_id.encode())))
                points[key] = replace(value, widths=tuple(widths))
        receiver_receipts = dict(self._publication_receiver_receipts)
        receiver_receipts[(action.action_id, action.session_id)] = (prepared.request.identity.request_id,
            prepared.run.run_id, prepared.plan.desired_graph_id, prepared.desired_projection.projection_id)
        return replace(bounds, points=tuple((role, value) for (role, _), value in points.items()),
            published=tuple(published), receiver_receipts=tuple(receiver_receipts.items()), generated_widths=tuple(generated.items()))

    def _bind_records(self, prepared, event, action):
        self._require_issued(prepared)
        if prepared.event is not None or prepared.action is not None:
            raise OperationsRecordError("advancement original records are already bound")
        prepared.stores.graphs._require_receiver_lifecycle(prepared.guard, prepared.workspace.workspace_id)
        prepared._validate_records(event, action)
        execution, history = PostgresExecutionStore(self._connection), PostgresActivityHistoryStore(self._connection)
        if (execution.get_run(prepared.run.run_id) != prepared.run
                or execution.get_request(prepared.request.identity.request_id) != prepared.request
                or history.get_plan(prepared.plan.plan_id) != prepared.plan):
            raise _Unavailable
        history.get_session(prepared.plan.session_id)
        self._projection(prepared.plan.desired_graph_id, prepared.desired_projection.projection_id,
            prepared.workspace.workspace_id)
        bounds = self._freeze_publication(prepared, event, action)
        bound = replace(prepared, event=event, action=action, read_bounds=bounds)
        self._issued = bound
        return bound

    def _originals(self, read, action_id, event_id):
        from .configuration_cleanup_phase_read_bounds import _phase_columns, _phase_context
        _phase_context(self._connection, read=read)
        action_names = _ACTION + _LOCATOR + ("advancement_run_id",)
        event_names = _EVENT + _LOCATOR
        actions = read.bounded_rows("cpk_operation_actions",
            _phase_columns(self._connection, "receipt-action", (action_id,), _columns(action_names)), "action_id=%s", (action_id,))
        events = read.bounded_rows("cpk_activity_events",
            _phase_columns(self._connection, "receipt-event", (event_id,), _columns(event_names)), "event_id=%s", (event_id,))
        if len(actions) != 1 or len(events) != 1:
            raise _Unavailable
        payload = events[0][5]
        if type(payload) is not dict or set(payload) != {"activity_id", "evidence", "failure", "recovery"}:
            raise _Unavailable
        return _action_record(actions[0][:9]), _activity_event(events[0][:6]), actions[0][9:], events[0][6:]

    def _projection(self, graph_id, projection_id, workspace_id):
        graph = PostgresGraphTopologyStore(self._connection).get(graph_id)
        projection = PostgresRealizedGraphProjectionStore(self._connection).get(projection_id)
        if (graph.workspace_id != workspace_id or projection.workspace_id != workspace_id
                or projection.source_authored_graph_id != graph_id):
            raise _Unavailable
        material = DEFAULT_GRAPH_CODEC.decode(projection.graph_descriptor)
        slots = {(node.runtime_id, node.node_id, artifact.artifact_id): artifact
            for node in material.nodes.values() for artifact in node.configuration_artifacts}
        if len(slots) > 256:
            raise _Capacity
        return projection, slots, material

    def _ref(self, read, key):
        identity = EffectAttemptIdentity(RunId(key[0]), key[1], key[2])
        cache_key = (identity, key[3])
        _require_publication_proof(read, "refs", cache_key)
        if cache_key not in read.refs:
            rows = read.query(_REF_SELECT + " WHERE (r.run_id,r.activity_id,r.attempt,r.artifact_id)=(%s,%s,%s,%s)",
                key, records=1, octets=32768, cells=19, identities=2)
            if len(rows) != 1:
                raise _Unavailable
            _observe_publication_proof(read, "ref", cache_key, rows[0])
            _decode_ref(rows[0])
            read.refs[cache_key] = rows[0]
        row = read.refs[cache_key]
        if row[:4] != key:
            raise _Unavailable
        return row

    def _material_ref(self, read, row, material, workspace_id):
        original = self._ref(read, row[3:7])
        _, ref, birth, birth_artifact = _decode_ref(original)
        artifact = material.get(row[:3])
        if (artifact is None or ref.workspace_id != workspace_id
                or (ref.runtime_id, ref.node_id, ref.artifact_id) != row[:3]
                or _ref_key(birth, birth_artifact) != row[7:11] or original[9] != row[11]
                or (ref.target_path, ref.media_type, ref.file_mode, ref.content_digest) != (
                    artifact.target_path, artifact.media_type, artifact.file_mode, artifact.content_digest)):
            raise _Unavailable
        return original

    def _prove_use(self, read, row, plan, request, run):
        owner = _PUBLICATION_SCOPE.get()
        prepared = self._issued if owner is None else owner._issued
        bound_readback = prepared is not None and prepared.read_bounds is not None
        if bound_readback:
            # The active owner governs even a fresh store using its reader.
            # Check the outer command before historical source substitution.
            if owner is not self:
                raise _Unavailable
            self._require_issued(prepared)
            self._require_publication(read=read)
            if (read is not prepared.evidence_read or not self._publication_published
                    or row not in prepared.slots or plan != prepared.plan
                    or request != prepared.request or run != prepared.run):
                raise _Unavailable
        original = self._ref(read, row[3:7])
        evidence = _decode(original, read)
        root = self._ref(read, row[7:11])
        birth = _decode(root, read)
        if (root[16] is not True or birth.identity != birth.birth_identity
                or birth.ref != evidence.ref or birth.identity != evidence.birth_identity):
            raise _Unavailable
        # A newer outstanding use does not erase its direct birth's transfer
        # provenance. Each distinct original must prove its own disposition.
        for key in dict.fromkeys((tuple(row[3:7]), tuple(row[7:11]))):
            disposition, _ = self._transfer_disposition(read, key, evidence.ref)
            if bound_readback and disposition.kind == "cleanup-closed":
                raise _Unavailable
        source = evidence.source
        if source.identity.run_id.value != run.run_id:
            plan, request, run = self._original_use(read, row, source)
        activity = plan.plan.activity(ActivityId(source.identity.activity_id))
        # The leaf use always belongs to its own verified execution. Carry
        # needs its exact original acceptance point, never an intermediate
        # receipt chain. Reuse qualifies its own original successful execution;
        # its direct birth can belong to an earlier execution.
        if (source.identity.run_id.value != run.run_id
                or source.source.workspace_id != request.identity.workspace_id
                or source.source.request_id != request.identity.request_id
                or source.source.plan_id != plan.plan_id
                or (source.source.base_graph_id, source.source.desired_graph_id) != (plan.base_graph_id, plan.desired_graph_id)
                or type(activity.operation) not in (StartNode, ReconcileNode)
                or source.operation != activity.operation):
            raise _Unavailable
        EffectAttemptOutcomeStore(self._connection)._configuration_publication_success(source, read, plan=plan, request=request)
        return evidence, birth

    def _original_use(self, read, row, source):
        workspace_id = source.source.workspace_id
        plan_key = ("configuration-source-plan", workspace_id, source.source.plan_id)
        _require_publication_proof(read, "sources", plan_key)
        if plan_key not in read.sources:
            plan = PostgresActivityHistoryStore(self._connection).get_plan(source.source.plan_id)
            self._receipt_context(workspace_id, plan.desired_graph_revision, read)
        context = read.sources.get(plan_key)
        if context is None:
            raise _Unavailable
        header, _, _, plan, request, run, material = context
        if (header["workspace_id"] != workspace_id or plan.plan_id != source.source.plan_id
                or request.identity.request_id != source.source.request_id
                or run.run_id != source.identity.run_id.value):
            raise _Unavailable
        slot_key = ("configuration-original-slot", workspace_id, header["pinned_revision"], *row[:3])
        _require_publication_proof(read, "sources", slot_key)
        if slot_key not in read.sources:
            rows = read.bounded_rows("cpk_configuration_accepted_slots", _columns(_SLOT),
                "workspace_id=%s AND pinned_revision=%s AND runtime_id=%s AND node_id=%s AND artifact_id=%s",
                (workspace_id, header["pinned_revision"], *row[:3]))
            if len(rows) != 1:
                raise _Unavailable
            read.sources[slot_key] = rows[0]
        if read.sources[slot_key] != row:
            raise _Unavailable
        self._material_ref(read, row, material, workspace_id)
        return plan, request, run

    def _manifest(self, read, header, material):
        from .configuration_cleanup_phase_read_bounds import _phase_rows, _phase_context
        _phase_context(self._connection, read=read)
        rows = _phase_rows(read, "slots", (header["workspace_id"], header["pinned_revision"]))
        if rows is None:
            rows = read.bounded_rows("cpk_configuration_accepted_slots", _columns(_SLOT),
            "workspace_id=%s AND pinned_revision=%s", (header["workspace_id"], header["pinned_revision"]),
            maximum=256, point=False, order="runtime_id,node_id,artifact_id")
        if (len(rows) != header["slot_count"] or _membership_digest(rows) != header["slot_digest"]
                or tuple(row[:3] for row in rows) != tuple(sorted(material))):
            raise _Unavailable
        allocations = []
        for row in rows:
            original = self._material_ref(read, row, material, header["workspace_id"])
            allocations.append(_decode_ref(original)[1].allocation_id)
        if len(set(allocations)) != len(allocations):
            raise _Unavailable
        publication = _PUBLICATION_SCOPE.get()
        if publication is not None:
            publication._observe_publication_collection(read, "slots", (header["workspace_id"], header["pinned_revision"]),
                tuple(row[:3] for row in rows))
        return rows

    @_closed_evidence
    def _receipt_context(self, workspace_id, revision, read):
        """Original pair/header/execution point proof, without prior manifests."""
        key = ("configuration-receipt-context", workspace_id, revision)
        _require_publication_proof(read, "sources", key)
        from .configuration_cleanup_phase_read_bounds import _phase_columns, _phase_context
        _phase_context(self._connection, read=read)
        columns = _phase_columns(self._connection, "header", (workspace_id, revision), _columns(_HEADER))
        if key in read.sources:
            return read.sources[key]
        rows = read.bounded_rows("cpk_configuration_acceptances", columns,
            "workspace_id=%s AND pinned_revision=%s", (workspace_id, revision))
        if len(rows) != 1:
            raise _Unavailable
        header = dict(zip(_HEADER, rows[0]))
        from .configuration_cleanup_phase_read_bounds import _phase_require
        parent = (workspace_id, revision)
        for role, child in (("receipt-action", (header["action_id"],)), ("receipt-event", (header["event_id"],)),
                ("request", (header["request_id"],)), ("run", (header["run_id"],)), ("plan", (header["plan_id"],)),
                ("graph", (header["graph_id"],)), ("projection", (header["projection_id"],))):
            _phase_require(self._connection, "header", parent, role, child)
        if not 0 <= header["slot_count"] <= 256:
            raise _Unavailable
        action, event, action_locator, event_locator = self._originals(read, header["action_id"], header["event_id"])
        expected = (workspace_id, header["request_id"], header["plan_id"], revision)
        if event_locator != expected or action_locator != expected + (header["run_id"],):
            raise _Unavailable
        execution, history = PostgresExecutionStore(self._connection), PostgresActivityHistoryStore(self._connection)
        run = execution.get_run(header["run_id"])
        request = execution.get_request(header["request_id"])
        plan = history.get_plan(header["plan_id"])
        _phase_require(self._connection, "header", parent, "session", (plan.session_id,))
        session = history.get_session(plan.session_id)
        if (run.admission.request_id != request.identity.request_id or run.plan_id != plan.plan_id
                or request.identity.workspace_id != workspace_id or request.identity.plan_id != plan.plan_id
                or request.identity.session_id != plan.session_id or session.workspace_id != workspace_id
                or plan.desired_graph_revision != revision or plan.desired_graph_id != header["graph_id"]
                or plan.desired_realized_projection_id != header["projection_id"]):
            raise _Unavailable
        projection, material, _ = self._projection(header["graph_id"], header["projection_id"], workspace_id)
        if (projection.projection_digest != header["projection_digest"] or len(material) != header["slot_count"]
                or len(header["slot_digest"]) != 64
                or any(character not in "0123456789abcdef" for character in header["slot_digest"])):
            raise _Unavailable
        historical_event, historical_action = _history_records(event, action)
        receipt = historical_advancement(workspace_id=workspace_id, session_id=plan.session_id,
            plan_id=plan.plan_id, plan={name: getattr(plan, name) for name in (
                "base_graph_id", "base_realized_projection_id", "desired_graph_id",
                "desired_realized_projection_id", "desired_graph_revision")},
            request_id=request.identity.request_id, run_id=run.run_id,
            projection_digest=projection.projection_digest, events=(historical_event,), actions=(historical_action,))
        if receipt["state"] != "accepted":
            raise _Unavailable
        context = header, action, event, plan, request, run, material
        read.sources[key] = context
        read.sources[("configuration-source-plan", workspace_id, plan.plan_id)] = context
        return context

    @_closed_evidence
    def _receipt_manifest(self, workspace_id, revision, read):
        snapshot_start = read.used.accounted_bytes
        header, action, event, plan, request, run, material = self._receipt_context(workspace_id, revision, read)
        slots = self._manifest(read, header, material)
        if read.used.accounted_bytes - snapshot_start > 3 * 1024 * 1024:
            raise _Capacity
        return header, action, event, slots, plan, request, run

    @_closed_evidence
    def _receipt(self, workspace_id, revision, *, read=None):
        """Full-proof contract retained for replay and current-row verification."""
        read = _EvidenceRead(self._connection) if read is None else read
        receipt = self._receipt_manifest(workspace_id, revision, read)
        for row in receipt[3]:
            self._prove_use(read, row, *receipt[4:])
        self._installation_receipt(receipt, read)
        return receipt[:3]

    def _latest(self, read, *, action, workspace_id):
        table, key, kind, value = (("cpk_operation_actions", "action_id", "action_type", "advance-current-graph")
            if action else ("cpk_activity_events", "event_id", "event_type", "current_graph_advanced"))
        names = (key, *_LOCATOR[:3], "advancement_run_id" if action else "run_id")
        selected = ",".join(f"CASE WHEN octet_length({name}) BETWEEN 1 AND 2048 THEN {name} END" for name in names)
        rows = read.query(f"SELECT {selected},advancement_revision FROM {table} "
            f"WHERE advancement_workspace_id=%s AND {kind}=%s ORDER BY advancement_revision DESC,{key} LIMIT 2",
            (workspace_id, value), records=2, octets=2 * (5 * 2048 + 20), cells=6)
        if any(any(value is None for value in row) or type(row[-1]) is not int or row[-1] < 0 for row in rows):
            raise _Unavailable
        if len(rows) == 2 and rows[0][-1] == rows[1][-1]:
            raise _Unavailable
        return rows[0] if rows else None

    def _current_manifest(self, workspace, read):
        action = self._latest(read, action=True, workspace_id=workspace.workspace_id)
        event = self._latest(read, action=False, workspace_id=workspace.workspace_id)
        if action is None and event is None:
            origin = _read_workspace_initialization(self._connection, workspace.workspace_id)
            if (workspace.current_graph_id, workspace.current_realized_projection_id) != (
                    origin.initial_graph_id, origin.initial_projection_id):
                raise _Unavailable
            return ({"workspace_id": workspace.workspace_id, "graph_id": origin.initial_graph_id,
                "projection_id": origin.initial_projection_id, "pinned_revision": None, "slot_count": 0},
                None, None, (), None, None, None)
        if action is None or event is None or action[1:] != event[1:]:
            raise _Unavailable
        receipt = self._receipt_manifest(workspace.workspace_id, action[-1], read)
        header = receipt[0]
        if (header["action_id"], header["event_id"], header["graph_id"], header["projection_id"]) != (
                action[0], event[0], workspace.current_graph_id, workspace.current_realized_projection_id):
            raise _Unavailable
        return receipt

    def _current_receipt(self, workspace):
        """Advancement and schema current validation retain every source proof."""
        read = _EvidenceRead(self._connection)
        receipt = self._current_manifest(workspace, read)
        for row in receipt[3]:
            self._prove_use(read, row, *receipt[4:])
        if receipt[0]["pinned_revision"] is not None:
            self._installation_receipt(receipt, read)
        return receipt

    def _installation_bundle(self, header, action, event, read):
        """Read the separate bounded commitment without widening artifact context."""
        workspace, revision = header["workspace_id"], header["pinned_revision"]
        expected = event.evidence.descriptor()
        count, digest = expected["installation_source_count"], expected["installation_sources_digest"]
        if (action.payload.get("installation_source_count"), action.payload.get("installation_sources_digest")) != (count, digest):
            raise _Unavailable
        rows = read.query("SELECT octet_length(installation_sources_preimage),"
            "CASE WHEN installation_source_count BETWEEN 0 AND 1024 THEN installation_source_count END,"
            "CASE WHEN octet_length(installation_sources_digest)=64 THEN installation_sources_digest END "
            "FROM cpk_configuration_acceptances WHERE workspace_id=%s AND pinned_revision=%s",
            (workspace, revision), records=1, octets=80, cells=3)
        if (len(rows) != 1 or type(rows[0][0]) is not int or not 0 < rows[0][0] <= 1048576
                or rows[0][1:] != (count, digest)):
            raise _Unavailable
        size = rows[0][0]
        owner = _PUBLICATION_SCOPE.get()
        if owner is self:
            key, value = (workspace, revision), (size, count, digest)
            if self._issued is not None and self._issued.read_bounds is not None:
                prepared = self._issued
                if key == (prepared.workspace.workspace_id, prepared.plan.desired_graph_revision):
                    expected_bundle = (len(prepared.installation_sources.canonical_bytes()),
                        len(prepared.installation_sources.bindings), prepared.installation_sources.digest)
                else:
                    expected_bundle = dict(prepared.read_bounds.source_bundles).get(key)
                if value != expected_bundle:
                    raise _Unavailable
            elif self._publication_source_bundles.setdefault(key, value) != value:
                raise _Unavailable
        rows = read.query("SELECT CASE WHEN octet_length(installation_sources_preimage)=%s "
            "AND installation_source_count=%s AND installation_sources_digest=%s THEN installation_sources_preimage END,"
            "octet_length(installation_sources_preimage)=%s AND installation_source_count=%s "
            "AND installation_sources_digest=%s FROM cpk_configuration_acceptances "
            "WHERE workspace_id=%s AND pinned_revision=%s",
            (size, count, digest, size, count, digest, workspace, revision), records=1, octets=size + 1, cells=2)
        if len(rows) != 1 or rows[0][1] is not True:
            raise _Unavailable
        result = _InstallationSources.decode(rows[0][0])
        if len(result.bindings) != count or result.digest != digest:
            raise _Unavailable
        return result

    @staticmethod
    def _installation_nodes(graph):
        from control_plane_kit_core.secrets import SecretEnvironmentDelivery, SecretFileDelivery
        connectors = {value.connector_node_id for value in graph.public_ingresses}
        return {(node.runtime_id, node.node_id): node for node in graph.nodes.values()
            if node.node_id in connectors or any(type(value) in (SecretEnvironmentDelivery, SecretFileDelivery)
                for value in node.secret_deliveries)}

    @staticmethod
    def _ordinary_node(graph, node):
        from control_plane_kit_core.types import RuntimeKind
        return (not node.configuration_artifacts and not node.secret_deliveries
                and not node.runtime_authority_deliveries and not node.block_spec.control_surfaces
                and graph.runtimes[node.runtime_id].kind is RuntimeKind.DOCKER
                and "product_descriptor_digest" in node.metadata)

    def _ordinary_nodes(self, graph):
        """Only affirmative creation receipts can add these optional sources."""
        return {(node.runtime_id, node.node_id): node for node in graph.nodes.values()
                if self._ordinary_node(graph, node)}

    def _installation_original(self, binding, context, graph, read):
        """Use the existing full original/outcome readers, never latest-success search."""
        from control_plane_kit_core.operations import EffectAttemptStatus
        from control_plane_kit_core.secrets import secret_delivery_sort_key, SecretReferenceEnvironmentDelivery
        from control_plane_kit_operations.effect_outcome_evidence import _require_original_installation_outcome
        from .effect_attempt_intent_store import EffectAttemptIntentStore
        from .effect_attempt_store import EffectAttemptStore
        header, _, _, plan, request, run, _ = context
        bounds = None if self._issued is None else self._issued.read_bounds
        if _PUBLICATION_SCOPE.get() is self and bounds is not None:
            closure = dict(bounds.source_closures).get(binding.source)
            if closure is None:
                raise _Unavailable
            checked = read.query("SELECT observation_count=%s FROM cpk_effect_attempt_outcomes "
                "WHERE run_id=%s AND activity_id=%s AND attempt=%s",
                (closure[2], binding.source.run_id.value, binding.source.activity_id, binding.source.attempt),
                records=1, octets=1, cells=1)
            if len(checked) != 1 or checked[0] != (True,):
                raise _Unavailable
        original = EffectAttemptIntentStore(self._connection).get(binding.source)
        attempt = EffectAttemptStore(self._connection).get(binding.source)
        retained = EffectAttemptOutcomeStore(self._connection).get(binding.source, attempt.latest_transition_event.event_id)
        intent, source, outcome = original.intent, original.intent.source, retained.outcome
        activity = plan.plan.activity(ActivityId(binding.source.activity_id))
        if (binding.source.run_id.value != run.run_id or binding.accepted_revision != header["pinned_revision"]
                or source.workspace_id != header["workspace_id"] or source.request_id != request.identity.request_id
                or source.plan_id != plan.plan_id or source.base_graph_id != plan.base_graph_id
                or source.desired_graph_id != plan.desired_graph_id or intent.operation != activity.operation
                or type(activity.operation) not in (StartNode, ReconcileNode)
                or activity.operation.target.node_id != binding.node_id
                or retained.attempt != attempt or attempt.state.status is not EffectAttemptStatus.SUCCEEDED
                or original.request_fingerprint != binding.original_request_fingerprint
                or outcome.outcome_fingerprint != binding.outcome_fingerprint):
            raise _Unavailable
        receipt = _require_original_installation_outcome(original, attempt, outcome,
            original_plan=plan, request=request)
        if len(intent.products) != 1:
            raise _Unavailable
        material, = intent.products
        node = graph.nodes[binding.node_id]
        if receipt is None:
            from control_plane_kit_core.configuration_installation import node_installation_receipt_for_result
            from control_plane_kit_core.runtime_effect_observation import runtime_effect_request_for_intent
            from control_plane_kit_operations.effect_outcome_evidence import ExecutionEffectOutcome
            if (type(outcome) is not ExecutionEffectOutcome or not self._ordinary_node(graph, node)
                    or binding.generated_allocations or type(activity.operation) is not StartNode
                    or material.reference.identity.key != node.metadata.get("product_identity")
                    or material.reference.descriptor_sha256.value != node.metadata.get("product_descriptor_digest")
                    or intent.authority_ref != graph.runtimes[node.runtime_id].authority_ref
                    or node_installation_receipt_for_result(runtime_effect_request_for_intent(intent,
                        effect_id=original.original_start_event.event_id), outcome.result) is None):
                raise _Unavailable
        if (material.runtime_id, material.node_id) != binding.key or node.runtime_id != binding.runtime_id:
            raise _Unavailable
        authored = tuple(sorted(node.secret_deliveries, key=secret_delivery_sort_key))
        actual = tuple(sorted(material.product.runtime_contract.secret_deliveries, key=secret_delivery_sort_key))
        if any(value not in actual for value in authored):
            raise _Unavailable
        authored_keys = {(value.reference, value.intent) for value in authored
            if type(value) is not SecretReferenceEnvironmentDelivery}
        if tuple(value for value in material.secret_selections
                if (value.reference, value.intent) in authored_keys) != node.secret_selections:
            raise _Unavailable
        remainder = tuple(value for value in actual if value not in authored)
        if remainder or binding.generated_allocations:
            # Generated allocation provenance is verified by the same owner;
            # no active resource or provider lookup can establish historical truth.
            if self._installation_generated(binding, context, graph, original, remainder, read) != binding.generated_allocations:
                raise _Unavailable
        if _PUBLICATION_SCOPE.get() is self:
            from control_plane_kit_operations.effect_outcome_evidence import ObservedEffectOutcome
            value = (plan.plan_id, type(outcome) is ObservedEffectOutcome, len(outcome.endpoint_observations))
            bounds = None if self._issued is None else self._issued.read_bounds
            if bounds is not None:
                if dict(bounds.source_closures).get(binding.source) != value:
                    raise _Unavailable
            elif self._publication_source_closures.setdefault(binding.source, value) != value:
                raise _Unavailable
        return original, outcome

    @staticmethod
    def _direct_allocation_projection(plan, events, start, terminal):
        from control_plane_kit_core.operations.lifecycle import ActivityEventKind
        from control_plane_kit_core.planning.saga import SagaStepId, project_activity_journal
        from control_plane_kit_operations.activity_journal import activity_journal_events
        generations = (start.evidence.descriptor().get("claim_generation"),
            terminal.evidence.descriptor().get("claim_generation"))
        if (start.kind is not ActivityEventKind.STEP_STARTED or terminal.kind is not ActivityEventKind.STEP_SUCCEEDED
                or any(type(value) is not int or value < 1 for value in generations)
                or generations[0] != generations[1]):
            raise _Unavailable
        projected = project_activity_journal(plan, activity_journal_events(events))
        if (projected.state.step(SagaStepId(start.activity_id)).status.value != "succeeded"
                or projected.state.compensation_requested
                or any(event.activity_id == start.activity_id for group in (projected.in_flight, projected.uncertain,
                    projected.compensation_in_flight, projected.compensation_uncertain) for event in group)):
            raise _Unavailable
        return projected

    def _installation_generated(self, binding, context, graph, original, remainder, read):
        from control_plane_kit_core.planning import AllocatePublicIngress
        from control_plane_kit_core.operations.lifecycle import ActivityEventKind
        from control_plane_kit_operations.ingress_authorities import (
            GeneratedSecretPurpose, require_cloudflared_tunnel_token_delivery,
        )
        from .ingress_authority_store import GeneratedIngressSecretReferenceStore
        if len(remainder) != 1:
            raise _Unavailable
        require_cloudflared_tunnel_token_delivery(remainder)
        delivery, = remainder
        node = graph.nodes[binding.node_id]
        ingresses = tuple(value for value in graph.public_ingresses if value.connector_node_id == node.node_id)
        if len(ingresses) != 1:
            raise _Unavailable
        ingress, = ingresses
        generated = GeneratedIngressSecretReferenceStore(self._connection)._installation_source(
            context[0]["workspace_id"], delivery.reference, read)
        selections = tuple(value for value in original.intent.products[0].secret_selections
            if value.reference == delivery.reference and value.intent == delivery.intent)
        if (generated.purpose is not GeneratedSecretPurpose.CLOUDFLARED_TUNNEL_TOKEN
                or len(selections) != 1 or selections[0].version_id != generated.provider_version_id):
            raise _Unavailable
        execution = PostgresExecutionStore(self._connection)
        start = execution.get_event(generated.source_event_id)
        if (start.kind is not ActivityEventKind.STEP_STARTED or start.run_id != generated.source_run_id
                or start.activity_id != generated.source_activity_id):
            raise _Unavailable
        allocation_run = execution.get_run(start.run_id)
        allocation_request = execution.get_request(allocation_run.admission.request_id)
        allocation_plan = PostgresActivityHistoryStore(self._connection).get_plan(allocation_run.plan_id)
        if (allocation_request.identity.workspace_id != context[0]["workspace_id"]
                or allocation_request.identity.plan_id != allocation_plan.plan_id):
            raise _Unavailable
        _, _, allocation_graph = self._projection(allocation_plan.desired_graph_id,
            allocation_plan.desired_realized_projection_id, context[0]["workspace_id"])
        operation = allocation_plan.plan.activity(ActivityId(start.activity_id)).operation
        if (type(operation) is not AllocatePublicIngress or operation.target.ingress_id != ingress.ingress_id
                or ingress not in allocation_graph.public_ingresses):
            raise _Unavailable
        if binding.generated_allocations:
            if len(binding.generated_allocations) != 1 or binding.generated_allocations[0].source_event_id != start.event_id:
                raise _Unavailable
            terminal = execution.get_event(binding.generated_allocations[0].terminal_event_id)
        else:
            available = execution.events_for_run(start.run_id)
            terminals = tuple(event for event in available
                if event.activity_id == start.activity_id and event.kind is ActivityEventKind.STEP_SUCCEEDED)
            if (len(terminals) != 1
                    or sum(event.activity_id == start.activity_id and event.kind is ActivityEventKind.STEP_STARTED
                        for event in available) != 1):
                raise _Unavailable
            terminal, = terminals
            self._direct_allocation_projection(allocation_plan.plan, available, start, terminal)
        terminal_evidence = terminal.evidence.descriptor()
        details = terminal_evidence.get("details", {})
        if (terminal.kind is not ActivityEventKind.STEP_SUCCEEDED or terminal.run_id != start.run_id
                or terminal.activity_id != start.activity_id or terminal.ordinal <= start.ordinal
                or details.get("connector_material_recorded") is not True
                or details.get("ingress_id") != ingress.ingress_id or details.get("hostname") != ingress.hostname
                or details.get("runtime_id") != node.runtime_id or details.get("provider_kind") != "cloudflare"
                or details.get("lifecycle") != ingress.lifecycle.value
                or start.run_id == original.identity.run_id.value
                    and terminal.ordinal >= original.original_start_event.ordinal):
            raise _Unavailable
        count_rows = read.query("SELECT count(*) FROM (SELECT ordinal FROM cpk_activity_events "
            "WHERE run_id=%s AND ordinal<=%s ORDER BY ordinal LIMIT 8193) AS prefix",
            (start.run_id, terminal.ordinal), records=1, octets=20, cells=1)
        if len(count_rows) != 1 or not 1 <= count_rows[0][0] <= 8192:
            raise _Capacity
        bounds = None if self._issued is None else self._issued.read_bounds
        if _PUBLICATION_SCOPE.get() is self and bounds is not None:
            closure = dict(bounds.allocation_prefixes).get((start.event_id, terminal.event_id))
            if closure is None or closure[3] != count_rows[0][0]:
                raise _Unavailable
        columns = (("event_id", "text", 2048), ("run_id", "text", 2048),
            ("ordinal", "int", 32), ("event_type", "text", 128),
            ("occurred_at", "time", 64), ("payload", "json", 65536))
        rows = read.bounded_rows("cpk_activity_events", columns, "run_id=%s AND ordinal<=%s",
            (start.run_id, terminal.ordinal), maximum=count_rows[0][0], point=False, order="ordinal")
        events = tuple(_activity_event(row) for row in rows)
        if (len(events) != count_rows[0][0] or events[-1] != terminal or start not in events
                or sum(event.kind is ActivityEventKind.STEP_STARTED and event.activity_id == start.activity_id
                    for event in events) != 1):
            raise _Unavailable
        self._direct_allocation_projection(allocation_plan.plan, events, start, terminal)
        # Commit all durable payload members, including those ignored by the
        # typed saga projection. Timestamp representation follows its decoder.
        preimage = rfc8785.dumps([list(row[:4]) + [event.occurred_at, row[5]]
            for row, event in zip(rows, events, strict=True)])
        digest = sha256(b"cpk.accepted-generated-allocation-prefix.v1\0" + preimage).hexdigest()
        if _PUBLICATION_SCOPE.get() is self:
            key = start.event_id, terminal.event_id
            value = (start.run_id, allocation_plan.plan_id, allocation_request.identity.request_id, len(events),
                allocation_plan.desired_graph_id, allocation_plan.desired_realized_projection_id)
            bounds = None if self._issued is None else self._issued.read_bounds
            if bounds is not None:
                if dict(bounds.allocation_prefixes).get(key) != value:
                    raise _Unavailable
            elif self._publication_allocation_prefixes.setdefault(key, value) != value:
                raise _Unavailable
        return (_GeneratedAllocationSource(start.event_id, terminal.event_id, digest),)

    def _installation_receipt(self, receipt, read):
        """Preserve the existing full-bundle proof contract for owner callers."""
        return self._installation_proof(receipt, read)[0]

    def _installation_proof(self, receipt, read, *, connector_key=None, ordinary_key=None):
        """Full publication proof, or one exact ordinary predecessor for preparation."""
        header, action, event, slots, plan, request, run = receipt
        bundle = self._installation_bundle(header, action, event, read)
        _, _, graph = self._projection(header["graph_id"], header["projection_id"], header["workspace_id"])
        required = self._installation_nodes(graph).keys()
        if not required <= {value.key for value in bundle.bindings} <= required | self._ordinary_nodes(graph).keys():
            raise _Unavailable
        if connector_key is not None and connector_key not in {
                (graph.nodes[value.connector_node_id].runtime_id, value.connector_node_id)
                for value in graph.public_ingresses}:
            raise _Unavailable
        bindings = bundle.bindings
        if ordinary_key is not None:
            if connector_key is not None or ordinary_key in required:
                raise _Unavailable
            bindings = tuple(binding for binding in bindings if binding.key == ordinary_key)
            if len(bindings) != 1:
                raise _Unavailable
        context = header, action, event, plan, request, run, None
        origins = {}
        selected = None
        for binding in bindings:
            source_context, source_graph = context, graph
            if binding.accepted_revision != header["pinned_revision"]:
                if binding.accepted_revision > header["pinned_revision"]:
                    raise _Unavailable
                if binding.accepted_revision not in origins:
                    previous = self._receipt_context(header["workspace_id"], binding.accepted_revision, read)
                    previous_bundle = self._installation_bundle(*previous[:3], read)
                    _, _, previous_graph = self._projection(previous[0]["graph_id"], previous[0]["projection_id"], header["workspace_id"])
                    origins[binding.accepted_revision] = previous, previous_bundle, previous_graph
                source_context, previous_bundle, source_graph = origins[binding.accepted_revision]
                if (binding not in previous_bundle.bindings
                        or source_graph.nodes.get(binding.node_id) != graph.nodes[binding.node_id]):
                    raise _Unavailable
            relevant = tuple(slot for slot in slots if slot[:2] == binding.key)
            if any(slot[3:6] != (binding.source.run_id.value, binding.source.activity_id, binding.source.attempt)
                    for slot in relevant):
                raise _Unavailable
            original = self._installation_original(binding, source_context, source_graph, read)
            if binding.key == connector_key or binding.key == ordinary_key:
                selected = original
        return bundle, selected

    def _prepare_installation_sources(self, current, base_graph, desired_graph, slots, plan, request, run, read):
        if current[0]["pinned_revision"] is None:
            carried = {}
        else:
            carried = {value.key: value for value in self._installation_receipt(current, read).bindings}
        result = []
        required = self._installation_nodes(desired_graph)
        installations = {}
        for activity in plan.plan.activities:
            if type(activity.operation) in (StartNode, ReconcileNode):
                installations.setdefault(activity.operation.target.node_id, []).append(activity)
        for key, node in sorted((self._ordinary_nodes(desired_graph) | required).items()):
            activities = installations.get(node.node_id, ())
            if key not in required:
                if not activities and (key not in carried or base_graph.nodes.get(node.node_id) != node):
                    continue
                if activities and not any(type(item.operation) is StartNode for item in activities):
                    continue
            if not activities:
                if key not in carried or base_graph.nodes.get(node.node_id) != node:
                    raise _Unavailable
                binding = carried[key]
                # Publication proves cold readback separately from Current validation.
                # A fileless origin has no slot read to load its receipt in this phase.
                self._receipt_context(request.identity.workspace_id, binding.accepted_revision, read)
                result.append(binding)
                continue
            if len(activities) != 1:
                if key not in required:
                    continue
                raise _Unavailable
            activity, = activities
            candidates = read.bounded_rows("cpk_effect_attempt_intents", _REF_KEY_COLUMNS[:3],
                "run_id=%s AND activity_id=%s", (run.run_id, activity.activity_id.value), maximum=2)
            if len(candidates) != 1:
                # Never guess which attempt owns the running node. Legacy
                # multi-attempt starts can advance without optional provenance.
                if key not in required:
                    continue
                raise _Unavailable
            identity = EffectAttemptIdentity(RunId(candidates[0][0]), candidates[0][1], candidates[0][2])
            from .effect_attempt_intent_store import EffectAttemptIntentStore
            from .effect_attempt_store import EffectAttemptStore
            original = EffectAttemptIntentStore(self._connection).get(identity)
            attempt = EffectAttemptStore(self._connection).get(identity)
            outcome = EffectAttemptOutcomeStore(self._connection).get(identity, attempt.latest_transition_event.event_id).outcome
            if key not in required:
                from control_plane_kit_operations.effect_outcome_evidence import ExecutionEffectOutcome
                if type(outcome) is not ExecutionEffectOutcome or "node_installation_receipt" not in outcome.result.evidence:
                    continue
            binding = _InstallationSource(*key, identity, plan.desired_graph_revision,
                original.request_fingerprint, outcome.outcome_fingerprint, ())
            context = ({"workspace_id": request.identity.workspace_id, "pinned_revision": plan.desired_graph_revision},
                None, None, plan, request, run, None)
            remainder = tuple(value for value in original.intent.products[0].product.runtime_contract.secret_deliveries
                if value not in node.secret_deliveries)
            if remainder:
                binding = replace(binding, generated_allocations=self._installation_generated(
                    binding, context, desired_graph, original, remainder, read))
            self._installation_original(binding, context, desired_graph, read)
            relevant = tuple(slot for slot in slots if slot[:2] == key)
            if any(slot[3:6] != candidates[0] for slot in relevant):
                raise _Unavailable
            result.append(binding)
        return _InstallationSources(tuple(result))

    def _observed_bindings(self, receipt, rows, read):
        bindings = []
        for row in rows:
            source, birth = self._prove_use(read, row, *receipt[4:])
            bindings.append(ConfigurationAcceptedBinding(source.ref, source, birth))
        header = receipt[0]
        return ConfigurationCurrentEvidence("complete", header["workspace_id"], header["graph_id"],
            header["projection_id"], header["pinned_revision"], header["slot_count"], tuple(bindings))

    @_public_read
    def read_current_configuration(self, workspace_id, *, node_id=None):
        """Prove the complete manifest, then only the requested original sources."""
        _read_identifier(workspace_id)
        if node_id is not None:
            _read_identifier(node_id)
        read = _EvidenceRead(self._connection)
        receipt = self._current_manifest(PostgresWorkspaceStore(self._connection).get(workspace_id), read)
        rows = tuple(row for row in receipt[3] if node_id is None or row[1] == node_id)
        counts = {}
        for row in rows:
            counts[row[1]] = counts.get(row[1], 0) + 1
        if any(count > 32 for count in counts.values()):
            raise _Capacity
        return self._observed_bindings(receipt, rows, read)

    @_public_read(result_type=CurrentConnectorInstallationRead)
    def read_current_connector_installation(self, workspace_id, *, expected_current_graph_id,
            expected_current_realized_projection_id, runtime_id, node_id):
        """Read exact accepted connector provenance without grants or new locks.

        The caller's UOW owns the snapshot. Pins bind captured current truth;
        they do not freeze later mutations or authorize provider dispatch.
        """
        for value in (workspace_id, expected_current_graph_id,
                expected_current_realized_projection_id, runtime_id, node_id):
            _read_identifier(value)
        workspace = PostgresWorkspaceStore(self._connection).get(workspace_id)
        if (workspace.current_graph_id, workspace.current_realized_projection_id) != (
                expected_current_graph_id, expected_current_realized_projection_id):
            raise _Unavailable
        read = _EvidenceRead(self._connection)
        receipt = self._current_manifest(workspace, read)
        header = receipt[0]
        if header["pinned_revision"] is None:
            raise _Unavailable
        _, selected = self._installation_proof(receipt, read, connector_key=(runtime_id, node_id))
        if selected is None:
            raise _Unavailable
        original, outcome = selected
        request = runtime_effect_request_for_intent(original.intent,
            effect_id=original.original_start_event.event_id)
        installation = (secret_installation_receipt_for_result(request, outcome.result)
            if type(outcome) is ExecutionEffectOutcome else
            secret_installation_receipt_for_observation(request, outcome.observation))
        return CurrentConnectorInstallationRead("complete", CurrentConnectorInstallation(
            workspace_id, header["graph_id"], header["projection_id"], header["pinned_revision"],
            runtime_id, node_id, request, installation))

    def _run_connector_installation(self, stores, *, workspace_id, request_id, run_id,
            plan_id, activity_id, node_id, authority_ref, fence):
        """The worker's fresh read-only snapshot owns the PostgreSQL view and clock."""
        from control_plane_kit_core.planning import PlanGraphSide, resolve_management_observation
        from control_plane_kit_core.policies import ApprovalPolicy
        from control_plane_kit_core.runtime_authority import RuntimeAuthorityReference
        from control_plane_kit_core.topology import validate_graph
        from control_plane_kit_core.types import RuntimeKind
        from control_plane_kit_operations.deployment_transitions import Deploy
        from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict
        from control_plane_kit_operations.execution_leases import ExecutionLeaseFence
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile, derive_activity_plan
        from control_plane_kit_operations.runtime_management_targets import is_native_connection_operation

        try:
            for value in (workspace_id, request_id, run_id, plan_id, activity_id, node_id):
                _read_identifier(value)
            if type(authority_ref) is not RuntimeAuthorityReference or type(fence) is not ExecutionLeaseFence:
                return None
            with _joined_read(self._connection) as read:
                # Reuse the admitted decision. A second run for the request, a
                # changed pointer, or a lost lease cannot select an older success.
                pins = read.query("""
                    SELECT a.max_risk,a.destructive,a.required_scope FROM cpk_activity_runs r
                    JOIN cpk_execution_requests q ON q.request_id=r.request_id AND q.plan_id=r.plan_id
                    JOIN cpk_activity_plans p ON p.plan_id=r.plan_id AND p.session_id=q.session_id
                    JOIN cpk_workspaces w ON w.workspace_id=q.workspace_id
                    JOIN cpk_approval_requests a ON a.request_id=q.approval_request_id
                      AND a.plan_id=p.plan_id AND a.session_id=q.session_id
                    JOIN cpk_approval_decisions d ON d.decision_id=q.approval_decision_id
                      AND d.request_id=a.request_id AND d.scope=a.required_scope
                    WHERE r.run_id=%s AND r.request_id=%s AND r.plan_id=%s AND w.workspace_id=%s
                      AND r.status='running' AND q.status='claimed' AND p.status='planned'
                      AND d.decision='approved' AND q.claim_worker_id=%s AND q.claim_generation=%s
                      AND q.lease_expires_at>clock_timestamp()
                      AND NOT EXISTS (SELECT 1 FROM cpk_activity_runs later WHERE
                        later.request_id=r.request_id AND later.attempt>r.attempt)
                      AND (w.current_graph_id,w.current_realized_projection_id,w.desired_graph_id,
                        w.desired_realized_projection_id,w.desired_graph_revision) =
                        (p.base_graph_id,p.base_realized_projection_id,p.desired_graph_id,
                        p.desired_realized_projection_id,p.desired_graph_revision)
                    """, (run_id, request_id, plan_id, workspace_id, fence.worker_id, fence.generation),
                    records=1, octets=128, cells=3)
                if not pins:
                    return None
                plan = stores.activity_history.get_plan(plan_id)
                if plan.derivation_profile not in (PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1,
                        PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1):
                    return None
                requirement = ApprovalPolicy().requirement_for(plan.plan)
                if pins[0] != (requirement.max_risk.value, requirement.destructive, requirement.required_scope.value):
                    return None
                operation = plan.plan.activity(ActivityId(activity_id)).operation
                if not is_native_connection_operation(operation):
                    return None
                _, _, base = self._projection(plan.base_graph_id, plan.base_realized_projection_id, workspace_id)
                _, _, desired = self._projection(plan.desired_graph_id, plan.desired_realized_projection_id, workspace_id)
                pair = validate_graph(base), validate_graph(desired)
                if plan.plan != derive_activity_plan(Deploy(*pair), profile=plan.derivation_profile) or not plan.plan.ready_for_execution:
                    return None
                resolved = resolve_management_observation(operation, *pair,
                    expected_operation=operation)
                runtime = desired.runtimes[operation.target.runtime_id]
                if (node_id in base.nodes or node_id != resolved.connector_node.node_id
                        or operation.target.graph_side is not PlanGraphSide.DESIRED_GRAPH
                        or runtime.kind is not RuntimeKind.DOCKER or runtime.authority_ref != authority_ref
                        or any(i.ingress_id == resolved.ingress.ingress_id for i in base.public_ingresses)):
                    return None
                authority = stores.runtime_authorities._configuration_authority(workspace_id, authority_ref, read)
                if authority.runtime_kind != runtime.kind:
                    return None
                request = stores.execution.get_request(request_id)
                run = stores.execution.get_run(run_id)
                proof = self._run_connector_start(stores, read, plan, request, run, desired,
                    resolved, authority, fence, activity_id)
                if proof is None:
                    return None
                # The snapshot fixes database facts, but its evidence read may span lease expiry.
                live = read.query("SELECT lease_expires_at>clock_timestamp() FROM cpk_execution_requests WHERE request_id=%s",
                    (request_id,), records=1, octets=1, cells=1)
                return proof if live and live[0][0] is True else None
        except (_Unavailable, _Capacity, ValueError, KeyError, IndexError, TypeError, OperationsRecordError, ExecutionInvocationConflict):
            return None

    def _run_connector_start(self, stores, read, plan, request, run, graph, resolved, authority, fence, activity_id):
        from control_plane_kit_core.configuration_installation import (
            ConfigurationInstallationDisposition, configuration_installation_receipt_for_result,
        )
        from control_plane_kit_core.configuration_invocation import configuration_invocation_correlation_for_request
        from control_plane_kit_core.planning import AllocatePublicIngress
        from control_plane_kit_core.secret_selections import SecretVersionSelection
        from control_plane_kit_operations.connector_installation import RunConnectorInstallation
        from control_plane_kit_operations.effect_outcome_evidence import _require_original_installation_outcome
        from control_plane_kit_operations.execution_invocations import (
            ExecutionInvocationDisposition, ExecutionInvocationKind, ExecutionInvocationOutcome,
        )

        node, ingress = resolved.connector_node, resolved.ingress
        workspace_id = request.identity.workspace_id
        start, = (step for step in plan.plan.activities if type(step.operation) is StartNode
            and step.operation.target.node_id == node.node_id)
        allocation, = (step for step in plan.plan.activities if type(step.operation) is AllocatePublicIngress
            and step.operation.target.ingress_id == ingress.ingress_id)
        if (start.activity_id not in {d.predecessor for d in plan.plan.activity(ActivityId(activity_id)).dependencies}
                or allocation.activity_id not in {d.predecessor for d in start.dependencies}):
            return None
        candidates = read.bounded_rows("cpk_effect_attempts", _REF_KEY_COLUMNS[:3],
            "run_id=%s AND activity_id=%s", (run.run_id, start.activity_id.value), maximum=2)
        if len(candidates) != 1:
            return None
        identity = EffectAttemptIdentity(RunId(run.run_id), start.activity_id.value, candidates[0][2])
        attempt = stores.effect_attempts.get(identity)
        if (attempt.state.status.value != "succeeded"
                or (attempt.state.fence.worker_id, attempt.state.fence.generation) != (fence.worker_id, fence.generation)):
            return None
        original = stores.effect_attempt_intents.get(identity)
        # Wrapped, version-selected StartNode uses prepared runtime dispatch.
        # Its original receipt identifies the daemon registration used at start.
        dispatch = stores.execution.original_final_invocation(identity,
            original_event_id=original.original_start_event.event_id, request_fingerprint=original.request_fingerprint,
            kind=ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH)
        if (dispatch is None or dispatch.disposition is not ExecutionInvocationDisposition.ADMITTED
                or dispatch.outcome is not ExecutionInvocationOutcome.RETURNED
                or dispatch.runtime_registration_id != authority.registration_id):
            return None
        stored = stores.effect_outcomes.get(identity, attempt.latest_transition_event.event_id)
        if stored.attempt != attempt or type(stored.outcome) is not ExecutionEffectOutcome:
            return None
        outcome = stored.outcome
        origin = runtime_effect_request_for_intent(original.intent, effect_id=original.original_start_event.event_id)
        source = origin.source
        if ((source.workspace_id, source.request_id, source.run_id.value, source.plan_id,
                source.base_graph_id, source.desired_graph_id, origin.operation, origin.authority_ref) !=
                (workspace_id, request.identity.request_id, run.run_id, plan.plan_id, plan.base_graph_id,
                plan.desired_graph_id, start.operation, authority.authority_ref)):
            return None
        receipt = _require_original_installation_outcome(original, attempt, outcome, original_plan=plan, request=request)
        configuration = configuration_installation_receipt_for_result(
            configuration_invocation_correlation_for_request(origin), outcome.result)
        if (receipt is None or configuration is None or receipt.disposition is not ConfigurationInstallationDisposition.CREATED
                or configuration.disposition != receipt.disposition
                or configuration.current_realization_fingerprint != receipt.current_realization_fingerprint):
            return None
        material, = origin.products
        wrapper, = origin.configuration_instances.instances
        token, = material.secret_selections
        if (type(token) is not SecretVersionSelection or material.reference.identity.key != node.metadata.get("product_identity")
                or material.reference.descriptor_sha256.value != node.metadata.get("product_descriptor_digest")
                or origin.runtime_kind != authority.runtime_kind):
            return None
        artifact, = node.configuration_artifacts
        if ((material.runtime_id, material.node_id, wrapper.workspace_id, wrapper.runtime_id, wrapper.node_id,
                wrapper.artifact_id, wrapper.content_digest, wrapper.target_path, wrapper.media_type, wrapper.file_mode) !=
                (node.runtime_id, node.node_id, workspace_id, node.runtime_id, node.node_id, artifact.artifact_id,
                artifact.content_digest, artifact.target_path, artifact.media_type, artifact.file_mode)):
            return None
        claim = read.query("SELECT true FROM cpk_configuration_claims WHERE "
            "(run_id,activity_id,attempt,artifact_id,workspace_id,runtime_id,node_id,allocation_id)=(%s,%s,%s,%s,%s,%s,%s,%s)",
            (run.run_id, start.activity_id.value, identity.attempt, wrapper.artifact_id, workspace_id,
            node.runtime_id, node.node_id, wrapper.allocation_id), records=1, octets=1, cells=1)
        if not claim:
            return None
        resource = stores.ingress_resources._configuration_resource(workspace_id, ingress.ingress_id, read)
        if ((resource.source_run_id, resource.source_activity_id, resource.runtime_id, resource.authority_ref,
                resource.hostname, resource.lifecycle) != (run.run_id, allocation.activity_id.value, node.runtime_id,
                ingress.authority_ref, ingress.hostname, ingress.lifecycle)):
            return None
        generated = stores.generated_ingress_secrets._configuration_source(resource, read)
        if (token.reference, token.version_id) != (generated.secret_ref, generated.provider_version_id):
            return None
        # Verify the original event sequence, selected version and successful
        # allocation using the same provenance laws as Current advancement.
        binding = _InstallationSource(node.runtime_id, node.node_id, identity, plan.desired_graph_revision,
            original.request_fingerprint, outcome.outcome_fingerprint, ())
        context = ({"workspace_id": workspace_id, "pinned_revision": plan.desired_graph_revision},
            None, None, plan, request, run, None)
        generated_deliveries = tuple(d for d in material.product.runtime_contract.secret_deliveries
            if d not in node.secret_deliveries)
        proved, = self._installation_generated(binding, context, graph, original, generated_deliveries, read)
        if proved.source_event_id != resource.source_event_id:
            return None
        return RunConnectorInstallation(source, authority.authority_ref, dispatch.runtime_registration_id,
            ingress.ingress_id, allocation.activity_id.value, proved.source_event_id, proved.terminal_event_id,
            start.activity_id.value, origin.effect_id, wrapper, token, receipt)

    def _known_birth(self, read, exact_ref):
        candidates = read.bounded_rows("cpk_effect_configuration_refs", _REF_KEY_COLUMNS,
            "workspace_id=%s AND allocation_id=%s AND is_birth", (exact_ref.workspace_id, exact_ref.allocation_id),
            maximum=2, point=True, order="run_id,activity_id,attempt,artifact_id")
        if len(candidates) != 1:
            raise _Unavailable
        row = self._ref(read, candidates[0])
        birth = _decode(row, read)
        if row[16] is not True or birth.identity != birth.birth_identity or birth.ref != exact_ref:
            raise _Unavailable
        self._transfer_disposition(read, tuple(row[:4]), exact_ref)
        # Known pending/failed/staged allocations need no successful outcome
        # merely to be observed absent. Their reciprocal claim remains protective.
        return birth

    @_public_read
    def read_configuration_use(self, workspace_id, exact_refs):
        """Exact current membership only; empty matches never grant cleanup."""
        _read_identifier(workspace_id)
        if type(exact_refs) is not tuple:
            raise _Unavailable
        if len(exact_refs) > 32:
            raise _Capacity
        for ref in exact_refs:
            _validate_ref(ref)
            if ref.workspace_id != workspace_id:
                raise _Unavailable
        if len({ref.allocation_id for ref in exact_refs}) != len(exact_refs):
            raise _Unavailable
        read = _EvidenceRead(self._connection)
        receipt = self._current_manifest(PostgresWorkspaceStore(self._connection).get(workspace_id), read)
        for ref in exact_refs:
            self._known_birth(read, ref)
        requested = {ref.allocation_id: ref for ref in exact_refs}
        rows = []
        for row in receipt[3]:
            ref = _decode_ref(self._ref(read, row[3:7]))[1]
            candidate = requested.get(ref.allocation_id)
            if candidate is not None:
                if ref != candidate:
                    raise _Unavailable
                rows.append(row)
        return self._observed_bindings(receipt, rows, read)

    @_closed_evidence
    def _prepare(self, stores, workspace, request, run, plan, guard, current_projection, desired_projection, *, receiver_truth=None):
        from control_plane_kit_operations.advancement import _require_complete_success
        self._require_publication()
        if stores is not self._publication_stores or guard is not self._publication_guard:
            raise _Unavailable
        stores.graphs._require_receiver_lifecycle(guard, workspace.workspace_id)
        if (stores.connection is not self._connection or request.identity.workspace_id != workspace.workspace_id
                or request.identity.plan_id != plan.plan_id or run.admission.request_id != request.identity.request_id
                or run.plan_id != plan.plan_id or request.identity.session_id != plan.session_id
                or (workspace.current_graph_id, workspace.current_realized_projection_id,
                    workspace.desired_graph_id, workspace.desired_realized_projection_id, workspace.desired_graph_revision)
                != (plan.base_graph_id, plan.base_realized_projection_id, plan.desired_graph_id,
                    plan.desired_realized_projection_id, plan.desired_graph_revision)):
            raise _Unavailable
        _require_complete_success(plan.plan, run, stores.execution.events_for_run(run.run_id))
        current = self._current_receipt(workspace)
        base, base_slots, base_graph = self._projection(plan.base_graph_id, plan.base_realized_projection_id, workspace.workspace_id)
        desired, material, desired_graph = self._projection(plan.desired_graph_id, plan.desired_realized_projection_id, workspace.workspace_id)
        if base != current_projection or desired != desired_projection:
            raise _Unavailable
        current_slots = {row[:3]: row for row in current[3]}
        if set(current_slots) != set(base_slots):
            raise _Unavailable
        installed_nodes = {activity.operation.target.node_id for activity in plan.plan.activities
            if type(activity.operation) in (StartNode, ReconcileNode)}
        # The current proof's caches must not make the later cold-consumer
        # admission underestimate desired source/receipt work. Fresh caches,
        # same command ledger; every actual repeat remains charged.
        read, slots = _EvidenceRead(self._connection), []
        snapshot_start = read.used.accounted_bytes
        for slot in sorted(material):
            if slot[1] not in installed_nodes:
                if (slot not in current_slots or base_graph.nodes.get(slot[1]) != desired_graph.nodes[slot[1]]):
                    raise _Unavailable
                row = current_slots[slot]
                self._material_ref(read, row, material, workspace.workspace_id)
                slots.append(row)
                continue
            # Discover only this advancing run/slot, before source joins; do not
            # turn an unrelated old successful attempt into a new installation.
            candidates = read.bounded_rows("cpk_effect_configuration_refs", _REF_KEY_COLUMNS,
                "run_id=%s AND workspace_id=%s AND runtime_id=%s AND node_id=%s AND artifact_id=%s",
                (run.run_id, workspace.workspace_id, *slot), maximum=2, point=True, order="activity_id,attempt")
            if len(candidates) != 1:
                raise _Unavailable
            original = self._ref(read, candidates[0])
            _, _, birth, birth_artifact = _decode_ref(original)
            row = (*slot, *candidates[0], *_ref_key(birth, birth_artifact), original[9])
            self._material_ref(read, row, material, workspace.workspace_id)
            slots.append(row)
        # Snapshot material is admitted before provenance work; source/slot
        # consumer size is preflighted again with the complete generated pair.
        if read.used.accounted_bytes - snapshot_start > 3 * 1024 * 1024:
            raise _Capacity
        proof_start = read.used
        self._require_current_slots(read, slots)
        for row in slots:
            self._prove_use(read, row, plan, request, run)
        from control_plane_kit_operations.configuration_preparation import ConfigurationEvidenceFootprint
        proof = ConfigurationEvidenceFootprint(*(getattr(read.used, field) - getattr(proof_start, field)
            for field in ("records", "value_octets", "scalar_markers", "statements")))
        prepared = _PreparedAdvancementReceipt(stores, guard, workspace, request, run, plan,
            current_projection, desired_projection, slots=tuple(slots), evidence_read=read, proof_footprint=proof,
            receiver_truth=receiver_truth, installation_sources=self._prepare_installation_sources(
                current, base_graph, desired_graph, tuple(slots), plan, request, run, read))
        self._issued = prepared
        transfers = self._prepare_transfers(prepared)
        # These reads both verify and select every existing bind-parent role.
        # They precede the pre-ID gate; later bind rereads are strictly bounded.
        if (stores.execution.get_run(run.run_id) != run
                or stores.execution.get_request(request.identity.request_id) != request
                or stores.activity_history.get_plan(plan.plan_id) != plan):
            raise _Unavailable
        stores.activity_history.get_session(plan.session_id)
        self._projection(plan.desired_graph_id, desired_projection.projection_id, workspace.workspace_id)
        prepared = replace(prepared, transfers=transfers)
        self._issued = prepared
        proof_keys = (tuple(read.refs), tuple(key for key in read.sources
            if key[0] in ("cpk_effect_attempt_intents", "cpk_effect_attempt_outcomes", "configuration-source-plan",
                "configuration-receipt-context", "configuration-original-slot", "cpk_activity_events",
                "configuration-accepted-transfer", "configuration-installation-proof")))
        bounds = self._capture_publication(prepared, proof_keys)
        prepared = replace(prepared, read_bounds=bounds)
        self._issued = prepared
        return prepared

    def _require_transfer_absent(self, read, key):
        if read.query("SELECT 1 FROM cpk_configuration_claim_transfers WHERE "
                "(run_id,activity_id,attempt,artifact_id)=(%s,%s,%s,%s) LIMIT 1",
                key, records=1, octets=1, cells=1):
            raise _Unavailable

    def _prepare_transfers(self, prepared):
        from .configuration_completion_store import ConfigurationCompletionStore
        from .configuration_preparation_store import _require_unreserved
        read, completions, transfers = prepared.evidence_read, {}, []
        for slot in prepared.slots:
            key = tuple(slot[3:7])
            if key[0] != prepared.run.run_id:
                continue
            identity = EffectAttemptIdentity(RunId(key[0]), key[1], key[2])
            original = self._ref(read, key)
            _, ref, _, _ = _decode_ref(original)
            if _paired_disposition(read, key, ref).kind != "outstanding":
                continue
            if identity not in completions:
                completions[identity] = ConfigurationCompletionStore(self._connection)._get(identity, read)
            completion = completions[identity]
            if completion is None:
                continue
            _require_unreserved(read, ref)
            self._require_transfer_absent(read, key)
            digest, revision = original[9], prepared.plan.desired_graph_revision
            row = (*key, ref.workspace_id, ref.allocation_id, ref.runtime_id, ref.node_id, digest,
                completion.request_fingerprint, completion.selection_fingerprint, completion.outcome_fingerprint, revision)
            memo = ("configuration-accepted-transfer", *key, ref.workspace_id, ref.allocation_id, digest, revision)
            sources = tuple(dict.fromkeys((("cpk_effect_attempt_intents", identity),
                ("cpk_effect_attempt_outcomes", identity), ("cpk_activity_events", completion.original_event_id),
                ("cpk_activity_events", completion.direct_event_id),
                ("configuration-installation-proof", identity, completion.request_fingerprint,
                    completion.original_event_id, completion.original_event_ordinal),
                ("configuration-receipt-context", ref.workspace_id, revision),
                ("configuration-source-plan", ref.workspace_id, prepared.plan.plan_id))))
            if (memo in read.sources or any(source not in read.sources for source in sources[:-2])
                    or any(source in read.sources for source in sources[-2:])):
                raise _Unavailable
            # Only width/selector commitments are prospective. The reader's
            # semantic memo remains absent until actual stored proof succeeds.
            self._observe_proof_shape(read, "transfer", memo, row)
            self._observe_proof_shape(read, "transfer-slot", memo, slot)
            transfers.append(_ProspectiveConfigurationTransfer(identity, ref, completion, slot,
                row, memo, ((identity, ref.artifact_id),), sources))
        return tuple(sorted(transfers, key=lambda item: item.row[:4]))

    def _insert_transfers(self, prepared):
        from .configuration_preparation_store import _require_unreserved
        self._require_issued(prepared)
        if self._publication_transfers_written or not self._publication_published:
            raise _Unavailable
        _require_prepared_advancement(prepared, self._connection, prepared.workspace.workspace_id, after_cas=True)
        read = prepared.evidence_read
        own_context = ("configuration-receipt-context", prepared.workspace.workspace_id,
            prepared.plan.desired_graph_revision)
        context = read.sources.get(own_context)
        if (context is None or context[1:3] != (prepared.action, prepared.event)
                or context[3:6] != (prepared.plan, prepared.request, prepared.run)):
            raise _Unavailable
        for item in prepared.transfers:
            _require_unreserved(read, item.ref)
            _paired_disposition(read, tuple(item.row[:4]), item.ref, protective=True)
            self._require_transfer_absent(read, tuple(item.row[:4]))
        for item in prepared.transfers:
            inserted = read.query("INSERT INTO cpk_configuration_claim_transfers ("
                + ",".join(name for name, _, _ in _TRANSFER_COLUMNS) + ") VALUES ("
                + ",".join("%s" for _ in item.row) + ") RETURNING 1",
                item.row, records=1, octets=1, cells=1)
            if inserted != [(1,)]:
                raise _Unavailable
            for table in ("cpk_effect_configuration_refs", "cpk_configuration_claims"):
                updated = read.query("UPDATE " + table + " SET accepted_revision=%s WHERE "
                    "(run_id,activity_id,attempt,artifact_id)=(%s,%s,%s,%s) "
                    "AND protective AND accepted_revision IS NULL AND cleanup_run_id IS NULL "
                    "AND cleanup_activity_id IS NULL AND cleanup_attempt IS NULL RETURNING 1",
                    (item.row[-1], *item.row[:4]), records=1, octets=1, cells=1)
                if updated != [(1,)]:
                    raise _Unavailable
        self._publication_transfers_written = True
        for item in prepared.transfers:
            self._accepted_transfer(read, tuple(item.row[:4]), item.ref, item.row[-1])

    def _require_current_slots(self, read, slots):
        from .configuration_preparation_store import _require_unreserved
        for slot in slots:
            row = self._ref(read, slot[3:7])
            _, ref, _, _ = _decode_ref(row)
            _require_unreserved(read, ref)
            for key in dict.fromkeys((tuple(slot[3:7]), tuple(slot[7:11]))):
                original = self._ref(read, key)
                if _decode_ref(original)[1] != ref:
                    raise _Unavailable
                disposition, _ = self._transfer_disposition(read, key, ref)
                if disposition.kind not in ("outstanding", "accepted-current"):
                    raise _Unavailable

    @_closed_evidence
    def _require_current(self, prepared):
        self._require_current_slots(prepared.evidence_read, prepared.slots)

    def _insert(self, prepared):
        workspace_id = prepared.workspace.workspace_id
        _require_prepared_advancement(prepared, self._connection, workspace_id, after_cas=True)
        values = (workspace_id, prepared.plan.desired_graph_revision, prepared.plan.desired_graph_id,
            prepared.desired_projection.projection_id, prepared.desired_projection.projection_digest,
            prepared.action.action_id, prepared.event.event_id, prepared.run.run_id,
            prepared.request.identity.request_id, prepared.plan.plan_id, len(prepared.slots), _membership_digest(prepared.slots))
        installation = prepared.installation_sources
        _EvidenceRead(self._connection).query("INSERT INTO cpk_configuration_acceptances (" + ",".join(_INSERT_HEADER)
            + ") VALUES (" + ",".join("%s" for _ in _INSERT_HEADER) + ") RETURNING 1",
            (*values, installation.canonical_bytes().decode("utf-8"), len(installation.bindings), installation.digest),
            records=1, octets=1, cells=1)
        for slot in prepared.slots:
            _EvidenceRead(self._connection).query("INSERT INTO cpk_configuration_accepted_slots (workspace_id,pinned_revision,"
                + ",".join(_SLOT) + ") VALUES (" + ",".join("%s" for _ in range(14)) + ") RETURNING 1",
                (workspace_id, prepared.plan.desired_graph_revision, *slot), records=1, octets=1, cells=1)
        self._publication_published = True
        # Verify actual stored bytes as well as the pre-CAS consumer preflight.
        header, action, event = self._receipt(workspace_id, prepared.plan.desired_graph_revision, read=prepared.evidence_read)
        if tuple(header[name] for name in _HEADER) != values or action != prepared.action or event != prepared.event:
            raise _Unavailable

    def _preflight(self, prepared):
        """Admit separate material, native-consumer and publication S/H gates."""
        from control_plane_kit_operations.configuration_preparation import (
            MAX_CONFIGURATION_EVIDENCE_BYTES, MAX_PUBLICATION_SNAPSHOT_BYTES,
            ConfigurationCapacityDecision, PublicationCapacityLimit, configuration_evidence_capacity,
        )

        def require_capacity(gate, footprint):
            decision = configuration_evidence_capacity(footprint)
            if decision is ConfigurationCapacityDecision.BYTE_LIMIT:
                raise _PublicationCapacity(PublicationCapacityLimit(
                    gate, "accounted-bytes", footprint.accounted_bytes, MAX_CONFIGURATION_EVIDENCE_BYTES))
            if decision is not ConfigurationCapacityDecision.WITHIN_LIMITS:
                raise _Capacity

        snapshot, future, publication = self._publication_budgets(prepared)
        if snapshot.accounted_bytes > MAX_PUBLICATION_SNAPSHOT_BYTES:
            raise _PublicationCapacity(PublicationCapacityLimit(
                "snapshot", "accounted-bytes", snapshot.accounted_bytes, MAX_PUBLICATION_SNAPSHOT_BYTES))
        for footprint in (future.settled, future.peak):
            require_capacity("future-read", footprint)
        prior = prepared.evidence_read.used
        for footprint in (publication.settled, publication.peak):
            require_capacity("publication", prior.plus(footprint))

    def _publication_budgets(self, prepared):
        """Pure composition of the fixed source query positions and captured facts."""
        from control_plane_kit_operations.configuration_preparation import ConfigurationEvidenceFootprint as F
        from control_plane_kit_operations._configuration_preparation import _OrdinarySuffixBudget as Budget
        from .configuration_cleanup_read_ceilings import _require
        self._require_issued(prepared)
        bounds, read = prepared.read_bounds, prepared.evidence_read
        zero = F(0, 0, 0, 0)
        empty = Budget(zero, zero)

        def chain(*parts):
            result = empty
            for part in parts:
                result = result.then(part)
            return result

        def q(rows, octets, cells, identities=1, *, settled=None, cleanup=zero):
            reserve = F(rows * identities, octets, rows * cells, 1)
            return Budget(reserve if settled is None else settled, reserve.plus(cleanup))

        guard = q(1, 20, 1)
        unit = q(1, 1, 1)

        def native(widths, *, count=1, maximum=1, point=True, identities=1):
            cells, octets = len(widths), sum(widths)
            nominal = maximum if point else maximum + 1
            lengths = q(nominal, nominal * 12 * cells, cells, identities,
                settled=F(count * identities, count * 12 * cells, count * cells, 1))
            if count == 0:
                return lengths
            fetched = maximum if point else count + 1
            return lengths.then(q(fetched, fetched * (octets + 1), cells + 1, identities,
                settled=F(count * identities, count * (octets + 1), count * (cells + 1), 1)))

        # Preserve exact identities as keys; role aliases use explicit maxima
        # only at source positions whose concrete key is not retained there.
        entries = {(role, entry.identity): entry for role, entry in bounds.points + bounds.collections}
        entries.update(((role, entry.identity), entry) for role, entry, _ in bounds.optional)
        entries.update(((role, entry.identity), entry) for role, entry in bounds.published)
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _PhasePoint, _PhaseCollection
        generated = dict(bounds.generated_widths)
        before_ids = prepared.event is None
        workspace = prepared.workspace.workspace_id
        request_id, run_id = prepared.request.identity.request_id, prepared.run.run_id
        revision, plan_id = prepared.plan.desired_graph_revision, prepared.plan.plan_id
        # None identifies an arithmetic-only generated position before IDs.
        # These local entries are never issued to a reader or inserted in a
        # proof cache. Real publication selectors bind only actual records.
        action_id = None if before_ids else prepared.action.action_id
        event_id = None if before_ids else prepared.event.event_id
        for role, identity in (("header", (workspace, revision)), ("receipt-action", (action_id,)),
                ("receipt-event", (event_id,)), ("acceptance-action", (action_id, prepared.plan.session_id))):
            entries[(role, identity)] = _PhasePoint(identity, generated[role])
        entries[("slots", (workspace, revision))] = _PhaseCollection((workspace, revision), generated["slots"],
            tuple(tuple(str(cell) for cell in slot[:3]) for slot in prepared.slots))
        if before_ids:
            for role, identity in (("events", (run_id,)), ("advancement-actions", (prepared.plan.session_id, run_id))):
                key = (role, identity)
                if key in entries:
                    original = entries[key]
                    entries[key] = replace(original, keys=(*original.keys, (None,)),
                        widths=tuple(max(a, b) for a, b in zip(original.widths, generated[role], strict=True)))

        def point(role, identity, *, captured=True):
            value = entries.get((role, identity))
            _require(value is not None)
            result = native(value.widths, identities=2 if role == "origin-action" else 1)
            return guard.then(result) if captured else result

        def collection(role, identity, *, captured=True, native_maximum=None):
            value = entries.get((role, identity))
            _require(value is not None and hasattr(value, "keys"))
            count = len(value.keys)
            result = native(value.widths, count=count,
                maximum=count if native_maximum is None else native_maximum, point=False,
                identities=2 if role == "invocation-refs" else 1)
            return guard.then(result) if captured else result

        def widest_point(role):
            values = tuple(point(role, identity) for selected_role, identity in entries if selected_role == role)
            _require(bool(values))
            fields = ("records", "value_octets", "scalar_markers", "statements")
            return Budget(F(*(max(getattr(value.settled, field) for value in values) for field in fields)),
                F(*(max(getattr(value.peak, field) for value in values) for field in fields)))

        def source_bundle(size):
            return chain(q(1, 80, 3), q(1, size + 1, 2))

        source_closures = dict(bounds.source_closures)
        allocation_prefixes = dict(bounds.allocation_prefixes)

        def generic_installation(identity, *, captured):
            # Both original reads remain cold. Only the same exact eligible
            # member enforced by the generic reader may use a frozen width.
            from .configuration_cleanup_phase_read_bounds import _publication_intent_bound
            source_plan, observed, members = source_closures[identity]
            intent_bound = _publication_intent_bound(bounds, identity) if captured else None
            intent = native((2048,) * 9 + (1048576 if intent_bound is None else intent_bound.widths[9],))
            if intent_bound is not None:
                intent = guard.then(intent)
            intent_event = native((128, 64, 16384))
            event = native((2048, 2048, 32, 128, 64, 16384))
            outcome_widths = tuple(8192 if index == 6 else 2048 for index in range(22))
            membership = native((32, 32) + (8192,) * 11, count=members,
                maximum=members, point=False, identities=2)
            result = chain(intent, intent_event, native((2048,) * 21), event, event,
                native(outcome_widths), membership, event, event, intent, intent_event)
            if captured:
                result = chain(q(1, 1, 1), result)
            if observed:
                result = result.then(point("plan", (source_plan,), captured=captured))
            return result

        def original_installation(binding, *, captured):
            result = generic_installation(binding.source, captured=captured)
            event = native((2048, 2048, 32, 128, 64, 16384))
            for allocation in binding.generated_allocations:
                allocation_run, allocation_plan, allocation_request, count, allocation_graph, allocation_projection = allocation_prefixes[
                    (allocation.source_event_id, allocation.terminal_event_id)]
                result = chain(result, native((2048, 128, 2048, 64, 2048, 2048, 2048, 16384)), event,
                    point("run", (allocation_run,), captured=captured),
                    point("request", (allocation_request,), captured=captured),
                    point("plan", (allocation_plan,), captured=captured),
                    point("graph", (allocation_graph,), captured=captured),
                    point("projection", (allocation_projection,), captured=captured), event, q(1, 20, 1),
                    native((2048, 2048, 32, 128, 64, 65536), count=count, maximum=count, point=False))
            return result

        own_bundle = source_bundle(len(prepared.installation_sources.canonical_bytes()))

        def installation_readback(*, captured):
            result = chain(own_bundle, point("graph", (prepared.plan.desired_graph_id,), captured=captured),
                point("projection", (prepared.desired_projection.projection_id,), captured=captured))
            origins = set()
            for binding in prepared.installation_sources.bindings:
                if binding.accepted_revision != revision and binding.accepted_revision not in origins:
                    saved = read.sources[("configuration-receipt-context", workspace, binding.accepted_revision)]
                    bundle_size = dict(bounds.source_bundles)[(workspace, binding.accepted_revision)][0]
                    result = chain(result, context(saved[0], saved[3], captured=captured), source_bundle(bundle_size),
                        point("graph", (saved[0]["graph_id"],), captured=captured),
                        point("projection", (saved[0]["projection_id"],), captured=captured))
                    origins.add(binding.accepted_revision)
                result = result.then(original_installation(binding, captured=captured))
            return result

        workspace_read = native((81920,) + (0,) * 8)

        def context(header, plan, *, captured):
            positions = (("header", (header["workspace_id"], header["pinned_revision"])),
                ("receipt-action", (header["action_id"],)), ("receipt-event", (header["event_id"],)),
                ("run", (header["run_id"],)), ("request", (header["request_id"],)), ("plan", (header["plan_id"],)),
                ("session", (plan.session_id,)), ("graph", (header["graph_id"],)), ("projection", (header["projection_id"],)))
            return chain(*(point(role, identity, captured=captured) for role, identity in positions))

        own_header = dict(workspace_id=workspace, pinned_revision=revision, action_id=action_id,
            event_id=event_id, run_id=run_id, request_id=request_id, plan_id=plan_id,
            graph_id=prepared.plan.desired_graph_id, projection_id=prepared.desired_projection.projection_id)
        proof_shapes = {(family, key): widths for family, key, widths in bounds.proof_shapes}
        ref_memo, source_memo, outcome_memo, event_memo = set(), set(), set(), set()
        context_memo, plan_memo, slot_memo = set(), set(), set()
        installation_memo = set()
        installation_shapes = {shape.identity: shape for shape in bounds.installation_shapes}
        _require(len(installation_shapes) == len(bounds.installation_shapes))

        def ref_key(key):
            return EffectAttemptIdentity(RunId(key[0]), key[1], key[2]), key[3]

        def ref_budget(key):
            if key in ref_memo:
                return empty
            widths = proof_shapes[("ref", key)]
            ref_memo.add(key)
            return q(1, 32768, 19, 2, settled=F(2, sum(widths), 19, 1))

        def source_budget(identity):
            if identity in source_memo:
                return empty
            widths = proof_shapes[("source", identity)]
            source_memo.add(identity)
            source = read.sources[("cpk_effect_attempt_intents", identity)][0]
            event_memo.add(source.original_event_id)
            savepoint = q(0, 0, 0)
            joined = q(1, 80032, 17, 3, settled=F(3, sum(widths), 17, 1), cleanup=F(0, 0, 0, 2))
            return chain(savepoint, joined, savepoint)

        def outcome_budget(identity):
            from .configuration_installation_proof import installation_budget
            # Publication selects an explicit actual profile; completion and
            # transfer proof remain on the existing direct-only path.
            result = q(1, 128, 1)
            if identity in source_closures and source_closures[identity][1]:
                return result.then(generic_installation(identity, captured=True))
            if identity not in outcome_memo:
                result = result.then(native(proof_shapes[("outcome", identity)]))
                row = read.sources[("cpk_effect_attempt_outcomes", identity)][0]
                for event_id in (row[15], row[18]):
                    if event_id not in event_memo:
                        result = result.then(native(proof_shapes[("event", event_id)]))
                        event_memo.add(event_id)
                outcome_memo.add(identity)
            _require(identity in installation_shapes)
            if identity not in installation_memo:
                result = result.then(installation_budget(installation_shapes[identity]))
                installation_memo.add(identity)
            return result

        transfers = {ref_key(memo[1:5]): memo for memo, _, _ in bounds.transfer_dependencies}
        prospective = {item.memo: item for item in prepared.transfers}
        transfers.update((ref_key(item.memo[1:5]), item.memo) for item in prepared.transfers)
        invocation_members, transfer_memo = dict(bounds.invocation_members), set()
        native_pair = q(1, 855, 11, 2)
        native_accepted = native_pair.then(q(1, 1, 1, 4))
        sibling_branches = (native_pair, native_accepted, native_pair.then(q(1, 1, 1, 3)))
        # Sibling disposition is not retained as authority. Bound its finite
        # structural branches at every repeated completion position instead.
        def sibling_cost(kind):
            return F(*(max(getattr(getattr(branch, kind), field) for branch in sibling_branches)
                for field in ("records", "value_octets", "scalar_markers", "statements")))

        sibling_disposition = Budget(sibling_cost("settled"), sibling_cost("peak"))

        def transfer_budget(key):
            memo = transfers[key]
            # The caller already counted the fresh disposition on this visit.
            result = empty
            if memo in transfer_memo:
                return result
            identity, _ = key
            members = invocation_members[identity]
            widths = tuple(proof_shapes[("invocation-ref", (identity, artifact))] for artifact in members)
            invocation = q(33, 33 * 32768, 19, 2,
                settled=F(2 * len(members), sum(map(sum, widths)), 19 * len(members), 1))
            result = chain(result, native(proof_shapes[("transfer", memo)]),
                native(proof_shapes[("completion", identity)]), invocation,
                *(source_budget(identity) for _ in members),
                *(sibling_disposition for _ in members), source_budget(identity), outcome_budget(identity),
                ref_budget(key), source_budget(identity), outcome_budget(identity))
            # Completion/I repeat per cold root; their raw siblings never
            # populate ref_memo, and there is no completion or slot memo.
            context_key = (memo[5], memo[-1])
            if memo in prospective:
                header, plan = own_header, prepared.plan
            else:
                header, _, _, plan, _, _, _ = read.sources[("configuration-receipt-context", *context_key)]
            if context_key not in context_memo:
                result = result.then(context(header, plan, captured=False))
                context_memo.add(context_key)
                plan_memo.add((header["workspace_id"], plan.plan_id))
            result = result.then(native(proof_shapes[("transfer-slot", memo)]))
            transfer_memo.add(memo)
            return result

        snapshot_budget = chain(context(own_header, prepared.plan, captured=False),
            collection("slots", (workspace, revision), captured=False, native_maximum=256),
            *(ref_budget(ref_key(slot[3:7])) for slot in prepared.slots))
        context_memo.add((workspace, revision))
        plan_memo.add((workspace, plan_id))
        # Native S/H describes this captured post-publication proof state.
        # Later changed-state readers can cold-prove new roots under their own
        # shared ledger; they do not inherit publication's frozen-memo refusal.
        future = snapshot_budget
        for slot in prepared.slots:
            source_key, birth_key = ref_key(slot[3:7]), ref_key(slot[7:11])
            raw = read.refs[source_key]
            source = next(value for value in read.sources[("cpk_effect_attempt_intents", source_key[0])]
                if (value.ref.workspace_id, value.ref.allocation_id, value.ref.artifact_id) == (raw[4], raw[5], raw[3]))
            future = chain(future, ref_budget(source_key), source_budget(source_key[0]),
                ref_budget(birth_key), source_budget(birth_key[0]))
            for key in dict.fromkeys((source_key, birth_key)):
                future = future.then(native_accepted if key in transfers else native_pair)
                if key in transfers:
                    future = future.then(transfer_budget(key))
            if source.identity.run_id.value != run_id:
                source_plan = (source.source.workspace_id, source.source.plan_id)
                saved = read.sources[("configuration-source-plan", *source_plan)]
                header, _, _, plan, _, _, _ = saved
                old_context = (source.source.workspace_id, header["pinned_revision"])
                if source_plan not in plan_memo:
                    future = future.then(point("plan", (source.source.plan_id,), captured=False))
                    if old_context not in context_memo:
                        future = future.then(context(header, plan, captured=False))
                        context_memo.add(old_context)
                    plan_memo.add(source_plan)
                old_slot = ("configuration-original-slot", *old_context, *slot[:3])
                if old_slot not in slot_memo:
                    future = future.then(native(proof_shapes[("original-slot", old_slot)]))
                    slot_memo.add(old_slot)
            future = future.then(outcome_budget(source.identity))
        future = chain(workspace_read, q(2, 20520, 6), q(2, 20520, 6), future,
            installation_readback(captured=False))

        transferred_keys = {memo[1:5] for memo, _, _ in bounds.transfer_dependencies}

        def publication_disposition(key):
            paired = q(1, 855, 11, 2)
            accepted = paired.then(q(1, 1, 1, 4))
            closed = paired.then(q(1, 1, 1, 3))
            transferred = key in transferred_keys
            success = accepted if transferred else paired
            # A changed disposition still pays for its actual anchor before refusal.
            alternatives = (closed, accepted)
            peak = F(*(max(getattr(value.peak, field) for value in (success, *alternatives))
                for field in ("records", "value_octets", "scalar_markers", "statements")))
            return Budget(success.settled, peak)

        def publication_slot(slot):
            return chain(*(publication_disposition(key)
                for key in dict.fromkeys((tuple(slot[3:7]), tuple(slot[7:11])))))

        current_slots = chain(*(chain(q(1, 1, 1, settled=F(0, 0, 0, 1)), publication_slot(slot))
            for slot in prepared.slots))
        readback = empty
        for slot in prepared.slots:
            readback = chain(readback, publication_slot(slot), q(1, 128, 1))
            identity = ref_key(slot[3:7])[0]
            if identity in source_closures and source_closures[identity][1]:
                readback = readback.then(generic_installation(identity, captured=True))
        prepared_guard = chain(guard, workspace_read, point("request", (request_id,)), point("run", (run_id,)), current_slots)
        body = chain(prepared_guard, *(native((2048,)) for _ in range(3)), unit, workspace_read,
            prepared_guard, unit, prepared_guard, unit, prepared_guard, unit,
            *(unit for _ in prepared.slots), context(own_header, prepared.plan, captured=True),
            collection("slots", (workspace, revision)), readback, installation_readback(captured=True))
        # All old-state checks precede every write; all paired writes precede
        # any cold prospective root. The exact own receipt is already proved.
        absent = q(1, 1, 1, settled=F(0, 0, 0, 1))
        body = chain(body, prepared_guard,
            *(chain(absent, native_pair, absent) for _ in prepared.transfers),
            *(chain(unit, unit, unit) for _ in prepared.transfers))
        from .configuration_completion_store import _COLUMNS as completion_columns
        for item in prepared.transfers:
            identity = (item.identity.run_id.value, item.identity.activity_id, item.identity.attempt)
            # These two unchanged native point readers use their declared caps;
            # the full-S role itself uses SQL-captured per-column bounds.
            body = chain(body, native_accepted,
                native(tuple(cap for _, _, cap in _TRANSFER_COLUMNS)),
                native(tuple(cap for _, _, cap in completion_columns)),
                collection("invocation-refs", identity),
                *(sibling_disposition for _ in invocation_members[item.identity]),
                # _receipt_context checks the bound header's transaction even
                # on its actual-readback cache hit, before returning context.
                guard,
                native(tuple(cap for _, _, cap in _columns(_SLOT))))
        if prepared.receiver_truth is not None:
            before, after, origins, scopes, original, _, evidence = prepared.receiver_truth

            request_material = dict(bounds.verified_requests)

            def verify(selected_request, *, history_points=None):
                session, selected_plan, base_graph, base_projection, desired_graph, desired_projection = request_material[selected_request]

                def original_point(role, identity, source_graph):
                    # These two fixed originals() query shapes use cache=True
                    # on one _Transport per history reader. Include its full
                    # selector and frozen column widths; query options and
                    # column expressions are constant for each role here.
                    key = (role, workspace, identity, source_graph, entries[(role, identity)].widths)
                    if history_points is not None:
                        if key in history_points:
                            # _phase_columns still checks the transaction on
                            # a raw-row cache hit; decoding/scope proof repeats.
                            return guard
                        history_points.add(key)
                    return point(role, identity)

                return chain(point("session-workspace", (session,)), point("plan", (selected_plan,)),
                    original_point("graph", (base_graph,), base_graph),
                    original_point("projection", (base_projection,), base_graph),
                    original_point("graph", (desired_graph,), desired_graph),
                    original_point("projection", (desired_projection,), desired_graph),
                    point("scope-header", (selected_request,)), collection("scopes", (selected_request,)))

            def binding_material(graph_id, projection_id):
                return chain(point("raw-graph", (workspace, graph_id)),
                    point("raw-projection", (workspace, projection_id, graph_id)),
                    collection("bindings", (workspace, graph_id, projection_id)))

            def retained(graph_id, projection_id):
                return chain(point("graph", (graph_id,)), point("projection", (projection_id,)), binding_material(graph_id, projection_id))

            # The post-CAS source read sees Current and Desired at the same
            # projection. Its membership memo lasts for that one read only.
            source_memberships = {(prepared.plan.desired_graph_id, prepared.desired_projection.projection_id)}

            def origin_budget(origin):
                key = (origin.introducing_graph_id, origin.introducing_realized_projection_id)
                membership = empty
                if key not in source_memberships:
                    membership = binding_material(*key)
                    source_memberships.add(key)
                return chain(point("introduction", (workspace, origin.receiver_id)), membership,
                    point("origin-action", (origin.introducing_action_id, origin.introducing_session_id, workspace)),
                    point("projection", (origin.introducing_realized_projection_id,)), point("graph", (origin.introducing_graph_id,)), unit)

            runtime_wide = {scope.runtime_id for scope in scopes if scope.node_id is None}
            selected_scopes = {scope for scope in scopes if scope.node_id is None or scope.runtime_id not in runtime_wide}
            prefixes = {(workspace, scope.runtime_id, kind, node) for scope in selected_scopes
                for kind, node in (("runtime", None), ("all-nodes" if scope.node_id is None else "node", scope.node_id))}
            candidates = {identity: (widths, rows) for identity, widths, rows in bounds.candidates}
            history = guard
            for identity in sorted(prefixes):
                widths, rows = candidates[identity]
                count, width = len(rows), sum(widths) + 1
                history = chain(history, guard, q(count + 1, (count + 1) * width, 3,
                    settled=F(count, count * width, count * 3, 1)))
            # Build one complete cold history pass. Reusing its resulting
            # budget twice below represents two independent empty caches.
            history_points = set()
            for item in evidence.requests:
                selected_request = item.request.identity.request_id
                history = chain(history, point("request", (selected_request,)),
                    verify(selected_request, history_points=history_points), collection("runs", (selected_request,)))
                for run in item.runs:
                    selected_run = run.run.run_id
                    history = chain(history, collection("events", (selected_run,)), collection("attempts", (selected_run,)),
                        collection("intents", (selected_run,)), collection("outcomes", (selected_run,)))
                    for outcome in run.outcomes:
                        identity = outcome.attempt.state.identity
                        key = (identity.run_id.value, identity.activity_id, identity.attempt)
                        members = entries[("outcome-memberships", key)]
                        history = chain(history, collection("outcome-memberships", key),
                            *(widest_point("observation") for _ in members.keys))
                    optional = next((entry, present) for role, entry, present in bounds.optional
                        if role == "compensation-header" and entry.identity == (selected_run,))
                    history = chain(history, guard, native(optional[0].widths, count=int(optional[1])))
                    for record, program in run.compensations:
                        history = chain(history, collection("compensation-steps", (program.program_id,)),
                            point("compensation-action", (record.action_id,)), collection("compensation-bindings", (program.program_id,)))
                    history = chain(history, collection("advancement-actions", (item.request.identity.session_id, selected_run)),
                        collection("cancellation-actions", (item.request.identity.session_id, selected_run)))
            plan, base, desired = original
            comparison = chain(point("request", (request_id,)), point("run", (run_id,)), workspace_read,
                guard, verify(request_id), retained(plan.base_graph_id, base.projection_id), retained(plan.desired_graph_id, desired.projection_id),
                *(point("introduction", (workspace, receiver)) for receiver in origins))
            after_ids = {binding.receiver_id for binding in after}
            witnesses = [binding.receiver_id for binding in after if origins[binding.receiver_id].first_accepted_action_id is None]
            witnesses += [binding.receiver_id for binding in before if binding.receiver_id not in after_ids]
            witness = chain(*(chain(guard, q(1, 1, 1, 2), point("introduction", (workspace, receiver)),
                q(1, 32, 1), point("introduction", (workspace, receiver))) for receiver in witnesses))
            receipts, seen_requests = empty, set()
            relationships = dict(bounds.receiver_receipts)
            relationships[(action_id, prepared.plan.session_id)] = (request_id, run_id,
                prepared.plan.desired_graph_id, prepared.desired_projection.projection_id)
            actions = dict.fromkeys((origins[binding.receiver_id].first_accepted_action_id or action_id,
                origins[binding.receiver_id].first_accepted_session_id or prepared.plan.session_id) for binding in after)
            for selected_action, session_id in actions:
                selected_request, selected_run, graph_id, projection_id = relationships[(selected_action, session_id)]
                receipts = receipts.then(point("acceptance-action", (selected_action, session_id)))
                if selected_request not in seen_requests:
                    receipts = chain(receipts, point("request", (selected_request,)), verify(selected_request), collection("runs", (selected_request,)))
                    seen_requests.add(selected_request)
                receipts = chain(receipts, collection("events", (selected_run,)), collection("advancement-actions", (session_id, selected_run)),
                    collection("bindings", (workspace, graph_id, projection_id)))
            receivers = dict.fromkeys(binding.receiver_id for binding in after)
            sources = chain(retained(plan.desired_graph_id, desired.projection_id),
                *(origin_budget(origins[receiver]) for receiver in receivers), receipts)
            body = chain(body, history, comparison, witness, sources, comparison, history)
        if before_ids:
            # This gate precedes clock/IDs. Keep both ordinal allocators, all
            # guarded existing-parent bind rereads and every generated probe.
            probes = chain(*(q(1, 12 * len(generated[role]), len(generated[role]))
                for role in ("header", "receipt-action", "receipt-event", "acceptance-action")))
            if prepared.slots:
                probes = probes.then(q(1, 144, 12))
            for role, identity in (("events", (run_id,)), ("advancement-actions", (prepared.plan.session_id, run_id))):
                if (role, identity) in entries:
                    probes = probes.then(q(1, 12 * len(generated[role]), len(generated[role])))
            binding = chain(guard, point("run", (run_id,)), point("request", (request_id,)),
                point("plan", (plan_id,)), point("session", (prepared.plan.session_id,)),
                point("graph", (prepared.plan.desired_graph_id,)),
                point("projection", (prepared.desired_projection.projection_id,)), probes)
            body = chain(unit, q(1, 20, 1), unit, q(1, 20, 1), binding, body)
        # Every failed query can leave its full reservation outstanding before
        # the one usable close. INERROR cleanup performs less work, never more.
        publication = Budget(body.settled.plus(guard.settled), body.peak.plus(guard.peak))
        return snapshot_budget.settled.plus(own_bundle.settled), future, publication

    def _verify_replay(self, result):
        header, action, event = self._receipt(result.workspace_id, result.desired_graph_revision)
        if action != result.action or event != result.event:
            raise _Unavailable


def validate_configuration_advancement_rows(connection):
    """Bounded original-side scans; no backfill, adoption or repair."""
    store = ConfigurationAcceptanceStore(connection)
    _validate_transfer_rows(connection, store)
    for table, key, kind, value in (("cpk_operation_actions", "action_id", "action_type", "advance-current-graph"),
            ("cpk_activity_events", "event_id", "event_type", "current_graph_advanced")):
        cursor = ""
        while True:
            rows = _EvidenceRead(connection, standalone=True).bounded_rows(table,
                _columns((key, "advancement_workspace_id", "advancement_revision")),
                f"{key}>%s AND {kind}=%s", (cursor, value), maximum=32, order=key)
            if not rows:
                break
            for identity, workspace_id, revision in rows:
                with _configuration_accounting(("configuration-verification", table, identity)):
                    header, _, _ = store._receipt(workspace_id, revision)
                    if header[key] != identity:
                        raise _Unavailable
            cursor = rows[-1][0]
    # Also discover headers independently: a header pointing at unrelated
    # history must not evade the original-kind scans above.
    cursor = ("", -1)
    previous_workspace = None
    while True:
        rows = _EvidenceRead(connection, standalone=True).bounded_rows("cpk_configuration_acceptances",
            _columns(("workspace_id", "pinned_revision")), "(workspace_id,pinned_revision)>(%s,%s)",
            cursor, maximum=32, order="workspace_id,pinned_revision")
        if not rows:
            return
        for workspace_id, revision in rows:
            with _configuration_accounting(("configuration-verification", workspace_id, revision)):
                store._receipt(workspace_id, revision)
                if workspace_id != previous_workspace:
                    store._current_receipt(PostgresWorkspaceStore(connection).get(workspace_id))
                    previous_workspace = workspace_id
        cursor = rows[-1]


def _validate_transfer_rows(connection, store):
    """Independent original-key pages; every retained disposition is point-proved."""
    cursor = ("", "", 0, "")
    columns = _TRANSFER_COLUMNS[:4] + (_TRANSFER_COLUMNS[-1],)
    while True:
        rows = _EvidenceRead(connection, standalone=True).bounded_rows("cpk_configuration_claim_transfers",
            columns, "(run_id,activity_id,attempt,artifact_id)>(%s,%s,%s,%s)", cursor,
            maximum=32, order="run_id,activity_id,attempt,artifact_id")
        if not rows:
            return
        for row in rows:
            key = row[:4]
            with _configuration_accounting(("configuration-transfer-verification", *key)):
                with _joined_read(connection) as read:
                    ref = _decode(store._ref(read, key), read).ref
                    store._accepted_transfer(read, key, ref, row[4])
            cursor = key
