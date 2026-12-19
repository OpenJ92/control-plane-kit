"""Immutable original refs and protective claims in the start owner's UoW."""
from __future__ import annotations

from hashlib import sha256
from contextlib import contextmanager, ExitStack

from control_plane_kit_core.configuration_instances import ConfigurationInstanceRefCodec
from control_plane_kit_core.operations import EffectAttemptIdentity, RunId
from control_plane_kit_operations.configuration_preparation import (
    ConfigurationAllocationEvidence, ConfigurationRefEvidence, _ConfigurationClaimDisposition, _ref,
)
from control_plane_kit_operations._configuration_protection import _ProtectiveConfigurationAllocation
from control_plane_kit_operations.records import OperationsRecordError
from .configuration_evidence import _Capacity, _EvidenceRead, _PublicationCapacity, _Unavailable, _COMPOSED_READ
from .configuration_source import read_source


_NAMES = ("run_id", "activity_id", "attempt", "artifact_id", "workspace_id", "allocation_id",
    "runtime_id", "node_id", "ref_preimage", "ref_digest", "request_fingerprint", "original_event_id",
    "birth_run_id", "birth_activity_id", "birth_attempt", "birth_artifact_id", "is_birth")
_TEXT = tuple(name for name in _NAMES if name not in ("attempt", "birth_attempt", "is_birth", "ref_preimage"))
_VALID = " AND ".join(f"octet_length(r.{name}) BETWEEN 1 AND 2048" for name in _TEXT)
_VALID += " AND octet_length(r.ref_preimage) BETWEEN 1 AND 4096"
_VALID += " AND octet_length(c.workspace_id) BETWEEN 1 AND 128 AND octet_length(c.allocation_id) BETWEEN 1 AND 128"
_VALID += " AND c.runtime_id=r.runtime_id AND c.node_id=r.node_id"
_SELECT = "SELECT " + ",".join(f"CASE WHEN {_VALID} THEN r.{name} END" for name in _NAMES)
_SELECT += f", CASE WHEN {_VALID} THEN c.workspace_id END, CASE WHEN {_VALID} THEN c.allocation_id END"
_SELECT += " FROM cpk_effect_configuration_refs r LEFT JOIN cpk_configuration_claims c ON "
_SELECT += "(c.run_id,c.activity_id,c.attempt,c.artifact_id)=(r.run_id,r.activity_id,r.attempt,r.artifact_id)"

# C uses the same guarded nineteen-cell join and native decoder as _SELECT.
# Ordinary readers keep their existing fixed reservation and query shape.
_PHASE_REF_TABLE = "cpk_effect_configuration_refs r LEFT JOIN cpk_configuration_claims c ON " + \
    "(c.run_id,c.activity_id,c.attempt,c.artifact_id)=(r.run_id,r.activity_id,r.attempt,r.artifact_id)"
_PHASE_REF_COLUMNS = tuple((f"CASE WHEN {_VALID} THEN r.{name} END",
    "bytes" if name == "ref_preimage" else "bool" if name == "is_birth" else "int" if name in
    ("attempt", "birth_attempt") else "text", 4096 if name == "ref_preimage" else 2048) for name in _NAMES)
_PHASE_REF_COLUMNS += tuple((f"CASE WHEN {_VALID} THEN c.{name} END", "text", 128)
    for name in ("workspace_id", "allocation_id"))


def _key(row):
    return EffectAttemptIdentity(RunId(row[0]), row[1], row[2]), row[3]


def _decode_ref(row):
    """Exact manifest material/claim, independent of requested source history."""
    if len(row) != 19 or any(value is None for value in row):
        raise _Unavailable
    identity, artifact = _key(row)
    ref = ConfigurationInstanceRefCodec().decode_canonical_bytes(row[8])
    birth = EffectAttemptIdentity(RunId(row[12]), row[13], row[14])
    if ((ref.artifact_id, ref.workspace_id, ref.allocation_id, ref.runtime_id, ref.node_id)
            != (artifact, row[4], row[5], row[6], row[7])
            or sha256(row[8]).hexdigest() != row[9]
            or (row[17], row[18]) != (ref.workspace_id, ref.allocation_id)
            or type(row[16]) is not bool
            or row[16] != ((identity, artifact) == (birth, row[15]))):
        raise _Unavailable
    return identity, ref, birth, row[15]


def _decode(row, read):
    identity, ref, birth, birth_artifact = _decode_ref(row)
    source = read_source(read.connection, identity, ref, read=read)
    if source.state == "capacity":
        raise _Capacity
    if (source.state != "complete" or source.source.request_fingerprint != row[10]
            or source.source.original_event_id != row[11]):
        raise _Unavailable
    return ConfigurationRefEvidence(identity, ref, birth, birth_artifact, source.source)


def _paired_disposition(read, key, ref, *, expected=None, protective=False, allow_absent=False):
    """Fresh bounded structural correspondence, below full history proofs."""
    shape = " AND ".join(
        f"(({side}.cleanup_run_id IS NULL AND {side}.cleanup_activity_id IS NULL AND {side}.cleanup_attempt IS NULL) OR "
        f"({side}.cleanup_run_id COLLATE \"C\" ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{{0,199}}$' AND "
        f"{side}.cleanup_activity_id COLLATE \"C\" ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{{0,199}}$' AND {side}.cleanup_attempt>0)) "
        f"AND ({side}.accepted_revision IS NULL OR ({side}.accepted_revision BETWEEN 0 AND 9007199254740991 "
        f"AND {side}.cleanup_run_id IS NULL AND {side}.cleanup_activity_id IS NULL AND {side}.cleanup_attempt IS NULL))"
        for side in ("r", "c"))
    valid = " AND ".join((shape,
        "(r.workspace_id,r.allocation_id,r.runtime_id,r.node_id,r.ref_digest)=(%s,%s,%s,%s,%s)",
        "(c.workspace_id,c.allocation_id,c.runtime_id,c.node_id)=(r.workspace_id,r.allocation_id,r.runtime_id,r.node_id)",
        "r.disposition_kind=c.disposition_kind",
        *(f"{side}.protective=({side}.cleanup_run_id IS NULL AND {side}.cleanup_activity_id IS NULL "
          f"AND {side}.cleanup_attempt IS NULL AND {side}.accepted_revision IS NULL) AND "
          f"{side}.disposition_kind=(CASE WHEN {side}.accepted_revision IS NOT NULL THEN 'accepted-current' "
          f"WHEN {side}.cleanup_run_id IS NOT NULL THEN 'cleanup-closed' ELSE 'outstanding' END)"
          for side in ("r", "c")),
    ))
    # Invalid or oversized metadata is represented only as NULL/false.
    projections = [f"CASE WHEN {shape} THEN {side}.{name} END"
        for side in ("r", "c") for name in ("cleanup_run_id", "cleanup_activity_id", "cleanup_attempt")]
    projections += [f"CASE WHEN {shape} THEN {side}.accepted_revision END" for side in ("r", "c")]
    rows = read.query("SELECT " + ",".join(projections) + ",r.protective,c.protective,(" + valid + ") "
        "FROM (SELECT * FROM cpk_effect_configuration_refs WHERE "
        "(run_id,activity_id,attempt,artifact_id)=(%s,%s,%s,%s)) r FULL JOIN "
        "(SELECT * FROM cpk_configuration_claims WHERE (run_id,activity_id,attempt,artifact_id)=(%s,%s,%s,%s)) c ON "
        "(c.run_id,c.activity_id,c.attempt,c.artifact_id)=(r.run_id,r.activity_id,r.attempt,r.artifact_id) "
        "",
        (ref.workspace_id, ref.allocation_id, ref.runtime_id, ref.node_id,
         sha256(ConfigurationInstanceRefCodec().encode_canonical_bytes(ref)).hexdigest(), *key, *key),
        records=1, octets=855, cells=11, identities=2)
    if not rows and allow_absent:
        return None
    if len(rows) != 1:
        raise _Unavailable
    row = rows[0]
    locator = row[:3]
    revision = row[6]
    if (row[10] is not True or locator != row[3:6] or revision != row[7]
            or type(row[8]) is not bool or type(row[9]) is not bool or row[8] != row[9]
            or row[8] != (locator == (None, None, None) and revision is None)
            or (protective and row[8] is not True)
            or (expected is not None and (locator != expected or revision is not None))):
        raise _Unavailable
    if row[8]:
        return _ConfigurationClaimDisposition("outstanding")
    if revision is not None:
        # Four exact relational identities, not successful-completion proof.
        accepted = read.query("SELECT 1 FROM cpk_configuration_claim_transfers t "
            "JOIN cpk_configuration_invocation_completions d ON "
            "(d.run_id,d.activity_id,d.attempt,d.workspace_id,d.request_fingerprint,d.selection_fingerprint,d.outcome_fingerprint)="
            "(t.run_id,t.activity_id,t.attempt,t.workspace_id,t.request_fingerprint,t.selection_fingerprint,t.outcome_fingerprint) "
            "JOIN cpk_configuration_acceptances h ON (h.workspace_id,h.pinned_revision,h.run_id)="
            "(t.workspace_id,t.acceptance_revision,t.run_id) "
            "JOIN cpk_configuration_accepted_slots s ON "
            "(s.workspace_id,s.pinned_revision,s.runtime_id,s.node_id,s.artifact_id,s.source_run_id,"
            "s.source_activity_id,s.source_attempt,s.source_artifact_id,s.full_ref_digest)="
            "(t.workspace_id,t.acceptance_revision,t.runtime_id,t.node_id,t.artifact_id,t.run_id,"
            "t.activity_id,t.attempt,t.artifact_id,t.ref_digest) "
            "WHERE (t.run_id,t.activity_id,t.attempt,t.artifact_id,t.workspace_id,t.allocation_id,"
            "t.runtime_id,t.node_id,t.ref_digest,t.acceptance_revision)=(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (*key, ref.workspace_id, ref.allocation_id, ref.runtime_id, ref.node_id,
             sha256(ConfigurationInstanceRefCodec().encode_canonical_bytes(ref)).hexdigest(), revision),
            records=1, octets=1, cells=1, identities=4)
        if accepted != [(1,)]:
            raise _Unavailable
        return _ConfigurationClaimDisposition("accepted-current", acceptance_revision=revision)
    if any(value is None for value in locator):
        raise _Unavailable
    # Exact key proof only. No D1/outcome/reservation recursion here.
    closed = read.query("SELECT 1 FROM cpk_configuration_claim_closures c "
        "JOIN cpk_configuration_invocation_closures i ON "
        "(i.run_id,i.activity_id,i.attempt,i.cleanup_run_id,i.cleanup_activity_id,i.cleanup_attempt,i.workspace_id)="
        "(c.run_id,c.activity_id,c.attempt,c.cleanup_run_id,c.cleanup_activity_id,c.cleanup_attempt,c.workspace_id) "
        "JOIN cpk_configuration_cleanup_members m ON "
        "(m.cleanup_run_id,m.cleanup_activity_id,m.cleanup_attempt,m.workspace_id,m.allocation_id)="
        "(c.cleanup_run_id,c.cleanup_activity_id,c.cleanup_attempt,c.workspace_id,c.allocation_id) "
        "WHERE (c.run_id,c.activity_id,c.attempt,c.artifact_id,c.cleanup_run_id,c.cleanup_activity_id,"
        "c.cleanup_attempt,c.workspace_id,c.allocation_id)=(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (*key, *locator, ref.workspace_id, ref.allocation_id), records=1, octets=1, cells=1, identities=3)
    if closed != [(1,)]:
        raise _Unavailable
    return _ConfigurationClaimDisposition("cleanup-closed",
        cleanup_identity=EffectAttemptIdentity(RunId(locator[0]), locator[1], locator[2]))


def _require_unreserved(read, ref):
    if read.query("SELECT 1 FROM cpk_configuration_cleanup_members "
            "WHERE (workspace_id,allocation_id)=(%s,%s) LIMIT 1",
            (ref.workspace_id, ref.allocation_id), records=1, octets=1, cells=1):
        raise _Unavailable


class _OrdinaryStartReadBoundsOwner:
    """One caller transaction's ordinary suffix; never a cleanup issuer."""
    def __init__(self, unit_of_work, guard, prefix, *, prepared_runtime=False):
        from control_plane_kit_operations._configuration_preparation import _ACCOUNTING, _execution_context
        self._uow = unit_of_work
        self._stores = unit_of_work.stores
        self._connection = self._stores.connection
        self._accounting = _ACCOUNTING.get()
        self._context = _execution_context()
        self._guard, self._prefix = guard, prefix
        self._issued = None
        self._active = self._spent = False
        self._transferred_roots = frozenset()
        self._prepared_runtime = prepared_runtime

    def _context_is_current(self):
        from control_plane_kit_operations._configuration_preparation import _ACCOUNTING, _execution_context
        from .configuration_cleanup_read_ceilings import _require
        try:
            stores = self._uow.stores
        except RuntimeError:
            raise _Unavailable from None
        _require(not self._spent and stores is self._stores and not self._uow._commit_requested
            and stores.connection is self._connection and _ACCOUNTING.get() is self._accounting
            and self._accounting is not None and self._accounting.active
            and self._context == _execution_context() == self._accounting.execution_context
            and stores.graphs.owns_receiver_lifecycle(self._guard, self._guard.workspace_id))

    def _require(self, issued, connection):
        from control_plane_kit_operations._configuration_preparation import _BOUND_ORDINARY_START
        from .configuration_cleanup_read_ceilings import _require
        self._context_is_current()
        _require(self._active and issued is self._issued and issued.owner is self
            and connection is self._connection and _BOUND_ORDINARY_START.get() is issued)
        identities = {self._identity}
        identities.update(EffectAttemptIdentity(RunId(key[0]), key[1], key[2])
            for key, _, _ in self._transferred_roots)
        _require(len(issued.installation_shapes) == len(identities)
            and {shape.identity for shape in issued.installation_shapes} == identities)

    def capture(self, material, request, *, prospective_intent, transfers=(), proof_read=None):
        from control_plane_kit_operations._configuration_preparation import (
            _BOUND_ORDINARY_START, _OrdinaryStartReadBounds,
        )
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _BOUND_CLEANUP_PHASE
        from control_plane_kit_operations._configuration_cleanup_read_ceilings import _BOUND_CLEANUP_ORIGINALS
        from control_plane_kit_operations.receiver_execution_scopes import derive_execution_receiver_scopes
        from control_plane_kit_operations.receiver_lifecycle import derive_receiver_bindings
        from .configuration_cleanup_read_ceilings import _require, _transaction
        from .configuration_cleanup_phase_read_bounds import _capture_point, _capture_collection
        self._context_is_current()
        _require(self._issued is None and not self._active and _BOUND_ORDINARY_START.get() is None
            and _BOUND_CLEANUP_PHASE.get() is None and _BOUND_CLEANUP_ORIGINALS.get() is None)
        stores, workspace = self._stores, request.identity.workspace_id
        _require(self._prefix._owner is stores.execution and self._prefix.request == request
            and self._prefix.requested_run.run_id == self._identity.run_id.value)
        original = (material.plan_record, material.base_graph, material.desired_graph)
        derived = derive_execution_receiver_scopes(request.identity, *original)
        pairs = {(p.source_authored_graph_id, p.projection_id): p for p in original[1:]}

        def binding_set(pair, projection):
            return derive_receiver_bindings(workspace, *pair, projection.graph_descriptor)

        bindings = {pair: binding_set(pair, projection) for pair, projection in pairs.items()}
        base_pair = (material.base_graph.source_authored_graph_id, material.base_graph.projection_id)
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
        managed_update = material.plan_record.derivation_profile in (
            *PlanDerivationProfile.managed_updates(), PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1,
            PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
            PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1)
        # Ordinary initial execution still starts without accepted receiver
        # history. The closed retained-update profiles are the only continuations:
        # its base receivers must already have accepted origins and its new
        # desired receivers must still be pending.
        _require(not bindings[base_pair] or managed_update)
        base_receivers = {binding.receiver_id for binding in bindings[base_pair]}
        origins = {}
        for receiver in sorted({b.receiver_id for items in bindings.values() for b in items}):
            origin = stores.graphs.receiver_introduction(workspace, receiver)
            _require(origin is not None and origin.retired_action_id is None)
            if receiver in base_receivers:
                _require(managed_update and origin.first_accepted_action_id is not None)
            else:
                _require(origin.first_accepted_action_id is None)
            origins[(workspace, receiver)] = origin
            pair = (origin.introducing_graph_id, origin.introducing_realized_projection_id)
            if pair not in pairs:
                graph = stores.graphs.get(pair[0])
                projection = stores.realized_graphs.get(pair[1])
                _require(graph.workspace_id == projection.workspace_id == workspace
                    and projection.source_authored_graph_id == pair[0])
                pairs[pair] = projection
                bindings[pair] = binding_set(pair, projection)
        approval = stores.activity_history.get_approval_request(request.approval_request_id)
        sessions = {request.identity.session_id, approval.session_id}
        selectors = {("plan", (request.identity.plan_id,)), ("request", (request.identity.request_id,))}
        if self._prepared_runtime:
            selectors.add(("run", (self._identity.run_id.value,)))
        selectors.update(("session", (session,)) for session in sessions)
        for graph, projection in pairs:
            selectors.update((("graph", (graph,)), ("projection", (projection,)),
                ("raw-graph", (workspace, graph)), ("raw-projection", (workspace, projection, graph))))
        for identity, origin in origins.items():
            selectors.update((("introduction", identity),
                ("origin-action", (origin.introducing_action_id, origin.introducing_session_id, workspace))))
        collections = [("scopes", (request.identity.request_id,),
            tuple((str(i),) for i in range(len(derived.scopes))))]
        read = _EvidenceRead(self._connection)
        accepted_origins = tuple(origin for origin in origins.values()
            if origin.first_accepted_action_id is not None)
        if accepted_origins:
            from .receiver_execution_scopes import _ExecutionScopeStorage
            scope_reader = _ExecutionScopeStorage(self._connection, read)
            receipts = stores.execution._receiver_acceptance_evidence(accepted_origins)
            for action, _, historical_plan, run, historical_desired, historical_bindings in receipts:
                historical_request = stores.execution.get_request(action.payload["execution_request_id"])
                historical_original, historical_derived = scope_reader.verify(historical_request.identity)
                historical_runs = scope_reader.runs(historical_request)
                historical_events = scope_reader.events(run.run_id)
                selectors.update((("acceptance-action", (action.action_id, action.session_id)),
                    ("request", (historical_request.identity.request_id,)), ("run", (run.run_id,)),
                    ("plan", (historical_plan.plan_id,)), ("session", (action.session_id,))))
                for projection in historical_original[1:]:
                    selectors.update((("graph", (projection.source_authored_graph_id,)),
                        ("projection", (projection.projection_id,))))
                collections.extend((("scopes", (historical_request.identity.request_id,),
                        tuple((str(i),) for i in range(len(historical_derived.scopes)))),
                    ("runs", (historical_request.identity.request_id,),
                        tuple((value.run_id,) for value in historical_runs)),
                    ("events", (run.run_id,), tuple((value.event_id,) for value in historical_events)),
                    ("advancement-actions", (action.session_id, run.run_id), ((action.action_id,),)),
                    ("bindings", (workspace, historical_desired.source_authored_graph_id,
                        historical_desired.projection_id),
                        tuple((value.node_id, value.provider_socket_name)
                            for value in historical_bindings))))
        invocations, roots = {}, []
        if transfers:
            _require(type(proof_read) is _EvidenceRead and proof_read.connection is self._connection
                and proof_read.accounting is self._accounting)
        for key, ref, revision in transfers:
            digest = sha256(ConfigurationInstanceRefCodec().encode_canonical_bytes(ref)).hexdigest()
            roots.append((key, digest, revision))
            memo = ("configuration-accepted-transfer", *key, ref.workspace_id, ref.allocation_id, digest, revision)
            _require(memo in proof_read.sources)
            identity = EffectAttemptIdentity(RunId(key[0]), key[1], key[2])
            selection = proof_read.sources.get(("cpk_effect_attempt_intents", identity))
            context = proof_read.sources.get(("configuration-receipt-context", ref.workspace_id, revision))
            _require(selection is not None and context is not None and ref.workspace_id == workspace)
            # Complete own invocation, including unselected siblings; never
            # lifetime allocation history or recursive transfer discovery.
            invocations[key[:3]] = tuple((value.ref.artifact_id,) for value in selection)
            header, _, _, historical_plan, _, _, _ = context
            selectors.add(("header", (workspace, revision)))
            for role, field in (("receipt-action", "action_id"), ("receipt-event", "event_id"),
                    ("request", "request_id"), ("run", "run_id"), ("plan", "plan_id"),
                    ("graph", "graph_id"), ("projection", "projection_id")):
                selectors.add((role, (header[field],)))
            selectors.add(("session", (historical_plan.session_id,)))
            for graph in (historical_plan.base_graph_id, historical_plan.desired_graph_id):
                selectors.add(("graph", (graph,)))
            for projection in (historical_plan.base_realized_projection_id,
                    historical_plan.desired_realized_projection_id):
                if projection is not None:
                    selectors.add(("projection", (projection,)))
        _require(len(roots) == len(set(roots)))
        transaction = _transaction(read)
        _require(transaction == self._guard._transaction_id)
        points = tuple((role, _capture_point(read, role, identity)) for role, identity in sorted(selectors))
        for pair, items in sorted(bindings.items()):
            expected = tuple(sorted((b.node_id, b.provider_socket_name) for b in items))
            collections.append(("bindings", (workspace, *pair), expected))
        for identity, expected in sorted(invocations.items()):
            collections.append(("invocation-refs", identity, expected))
        captured_collections = tuple((role, _capture_collection(read, role, identity, expected))
            for role, identity, expected in sorted(set(collections)))
        from .configuration_installation_proof import measure_installation_shape, measure_prospective_installation
        shapes = {self._identity: measure_prospective_installation(read, self._identity, prospective_intent)}
        for key in sorted(invocations):
            identity = EffectAttemptIdentity(RunId(key[0]), key[1], key[2])
            selection = proof_read.sources[("cpk_effect_attempt_intents", identity)]
            _require(identity not in shapes and bool(selection))
            shapes[identity] = measure_installation_shape(proof_read, selection[0])
        self._transferred_roots = frozenset(roots)
        self._issued = _OrdinaryStartReadBounds(self, transaction, points, captured_collections,
            tuple(shapes[key] for key in sorted(shapes, key=lambda value:
                (value.run_id.value, value.activity_id, value.attempt))))
        return self._issued

    def require_transferred_roots(self, transfers):
        from .configuration_cleanup_read_ceilings import _require
        self._require(self._issued, self._connection)
        roots = tuple((key, sha256(ConfigurationInstanceRefCodec().encode_canonical_bytes(ref)).hexdigest(), revision)
            for key, ref, revision in transfers)
        # Captured identities restrict work, not permission. Every allowed
        # occurrence still performs its fresh structural and cold proof reads.
        _require(len(roots) == len(set(roots)) and set(roots) <= self._transferred_roots)

    @contextmanager
    def bind(self, issued):
        from control_plane_kit_operations._configuration_preparation import _BOUND_ORDINARY_START
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _BOUND_CLEANUP_PHASE
        from control_plane_kit_operations._configuration_cleanup_read_ceilings import _BOUND_CLEANUP_ORIGINALS
        from .configuration_cleanup_read_ceilings import _require, _transaction
        self._context_is_current()
        _require(issued is self._issued and not self._active and _BOUND_ORDINARY_START.get() is None
            and _BOUND_CLEANUP_PHASE.get() is None and _BOUND_CLEANUP_ORIGINALS.get() is None)
        # A failed bind has no active owner and no finally-query to spend.
        _require(_transaction(_EvidenceRead(self._connection)) == issued.transaction_id)
        token = _BOUND_ORDINARY_START.set(issued)
        self._active = True
        try:
            yield
        finally:
            try:
                self._require(issued, self._connection)
                _require(_transaction(_EvidenceRead(self._connection)) == issued.transaction_id)
            finally:
                self._active, self._spent = False, True
                _BOUND_ORDINARY_START.reset(token)


def _ordinary_tail_budget(owner, intent, births):
    """Closed source expression for the whole caller suffix, including refusal.

    Widths restrict transport only. Native fixed readers retain their caps;
    every permission traversal includes the gateway alternative even if the
    discovered approval currently takes the other branch.
    """
    from control_plane_kit_operations._configuration_preparation import _OrdinarySuffixBudget
    from control_plane_kit_operations.configuration_preparation import ConfigurationEvidenceFootprint as F
    from .configuration_installation_proof import installation_budget

    zero, transaction = F(0, 0, 0, 0), F(1, 20, 1, 1)

    def sequence(*parts):
        result = _OrdinarySuffixBudget(zero, zero)
        for part in parts:
            result = result.then(part)
        return result

    def query(rows, octets, cells, identities=1, *, settled=None, close=True, cleanup=0):
        reservation = F(rows * identities, octets, rows * cells, 1)
        peak = reservation.plus(transaction if close else zero).plus(F(0, 0, 0, cleanup))
        return _OrdinarySuffixBudget(reservation if settled is None else settled, peak)

    def native(columns, width, identities=1):
        return sequence(query(1, 12 * columns, columns, identities),
            query(1, width + 1, columns + 1, identities))

    def widths(role):
        entries = [entry.widths for selected, entry in owner._issued.points + owner._issued.collections
            if selected == role]
        if not entries or len({len(entry) for entry in entries}) != 1:
            raise _Unavailable
        # A changed traversal can select another captured key. Do not budget
        # just the previously observed key while admitting the complete set.
        return tuple(max(values) for values in zip(*entries, strict=True))

    def point(role):
        declared = widths(role)
        return sequence(query(1, 20, 1), native(len(declared), sum(declared),
            2 if role == "origin-action" else 1))

    def count(role):
        return max(len(entry.keys) for selected, entry in owner._issued.collections if selected == role)

    def collection(role, identity=None):
        if identity is None:
            declared, n = widths(role), count(role)
        else:
            entries = tuple(entry for selected, entry in owner._issued.collections
                if selected == role and entry.identity == identity)
            if len(entries) != 1:
                raise _Unavailable
            declared, n = entries[0].widths, len(entries[0].keys)
        k, w = len(declared), sum(declared)
        identities = 2 if role == "invocation-refs" else 1
        result = sequence(query(1, 20, 1),
            query(n + 1, 12 * k * (n + 1), k, identities,
                settled=F(n * identities, 12 * k * n, k * n, 1)))
        if n:
            result = result.then(query(n + 1, (w + 1) * (n + 1), k + 1, identities,
                settled=F(n * identities, (w + 1) * n, (k + 1) * n, 1)))
        return result

    def bindings():
        return sequence(point("raw-graph"), point("raw-projection"), collection("bindings"))

    def retained():
        return sequence(point("graph"), point("projection"), bindings())

    def origin():
        return sequence(point("introduction"), bindings(), point("origin-action"),
            point("projection"), point("graph"), query(1, 1, 1))  # conditional draft witness

    def material():
        return sequence(query(1, 20, 1), native(1, 2048), point("plan"),
            point("graph"), point("projection"), point("graph"), point("projection"),
            native(5, 5 * 2048), collection("scopes"))

    def permission():
        result = sequence(point("request"), point("session"), query(1, 1, 1),
            native(9, 65536 + 8 * 2048), material())
        # Only a wholly empty captured membership set selects the legacy
        # raw-binding path. Any captured nonempty alternative needs the full
        # retained traversal even when the currently selected pair is empty.
        if count("bindings"):
            result = result.then(sequence(retained(), retained()))
        else:
            result = result.then(sequence(bindings(), bindings()))
        # One fresh current/desired source traversal. Either side can select a
        # captured pair, so both use the complete captured membership maximum.
        for _ in range(count("bindings")):
            result = result.then(origin())
        # Accepted current membership has real historical receipt groups. Each
        # captured action can select a different captured request/run/history;
        # bound every group without relying on same-pass reader cache sharing.
        for role, _ in owner._issued.points:
            if role == "acceptance-action":
                result = result.then(sequence(point("acceptance-action"), point("request"),
                    material(), collection("runs"), collection("events"),
                    collection("advancement-actions"), collection("bindings")))
        # Keep caller order: accepted history precedes desired-origin reads.
        # A suffix peak includes every earlier settled charge.
        for _ in range(count("bindings")):
            result = result.then(origin())
        result = result.then(sequence(native(15, 15 * 16384), native(9, 9 * 16384)))
        # Native approval truth can change its branch and incur action reads
        # before refusal. This alternative is deliberately unconditional.
        action = native(9, 65536 + 8 * 2048)
        result = result.then(sequence(point("session"), action, point("plan"),
            point("projection"), point("projection"), point("session"), action, point("session"),
            query(2, 216, 9), query(2, 2 * (65536 + 8 * 2048 + 1), 10)))
        return result.then(material())

    c = len(intent.configuration_instances.instances)
    raw = F(0, 0, 0, 1 + 2 * c)
    pair = query(1, 855, 11, 2)
    # The four-identity accepted anchor also bounds the mutually exclusive
    # cleanup anchor's three identities, without granting cleanup permission.
    possible_closure = query(1, 1, 1, 4)

    def issued_check():
        result = query(1, 20, 1)
        for _ in range(c):
            result = result.then(sequence(query(1, 1, 1, settled=F(0, 0, 0, 1)), pair, possible_closure))
        installation_seen = set()
        for root in sorted(owner._transferred_roots):
            result = result.then(cold_transfer(root, installation_seen))
        return result

    def original_intent():
        return sequence(native(10, 1048576 + 9 * 2048), native(3, 128 + 64 + 16384))

    event = native(6, 2 * 2048 + 32 + 128 + 64 + 16384)

    def source():
        # Failed join keeps its full reservation; DataError adds rollback and
        # release before the owner closes. Other failure needs only release.
        return sequence(query(0, 0, 0), query(1, 80032, 17, 3, cleanup=2), query(0, 0, 0))

    installation_shapes = {shape.identity: shape for shape in owner._issued.installation_shapes}
    if len(installation_shapes) != len(owner._issued.installation_shapes):
        raise _Unavailable

    def installation(identity, seen):
        if identity not in installation_shapes:
            raise _Unavailable
        if identity in seen:
            return _OrdinarySuffixBudget(zero, zero)
        seen.add(identity)
        budget = installation_budget(installation_shapes[identity])
        return _OrdinarySuffixBudget(budget.settled, budget.peak.plus(transaction))

    def cold_transfer(root, installation_seen):
        # One cold upper per captured root conservatively covers same-pass
        # sharing without importing measured Q or cross-pass authority caches.
        key = root[0][:3]
        identity = EffectAttemptIdentity(RunId(key[0]), key[1], key[2])
        entries = tuple(entry for role, entry in owner._issued.collections
            if role == "invocation-refs" and entry.identity == key)
        if len(entries) != 1 or not entries[0].keys:
            raise _Unavailable
        if (identity not in installation_shapes or entries[0].keys != tuple((ref.artifact_id,)
                for ref in installation_shapes[identity].configuration_instances.instances)):
            raise _Unavailable
        result = sequence(pair, possible_closure, native(13, 1257), native(7, 730),
            collection("invocation-refs", key), source())
        for _ in entries[0].keys:
            result = result.then(sequence(pair, possible_closure))
        result = result.then(sequence(native(22, 51200), native(6, 18776), native(6, 18776),
            installation(identity, installation_seen), query(1, 32768, 19, 2)))
        for role in ("header", "receipt-action", "receipt-event", "run", "request", "plan",
                "session", "graph", "projection"):
            result = result.then(point(role))
        return result.then(native(12, 24576))

    # The prepared branch keeps the caller's actual placement: runtime lock,
    # original writes, marker insertion, original revalidation, marker recheck.
    authority = native(9, 4 * 2048 + 3 * 64 + 65536 + 16384)
    marker_owners = (sequence(native(13, 13 * 65536), point("run"), point("request"),
        point("plan"), original_intent(), native(21, 21 * 2048), event, event, authority)
        if owner._prepared_runtime else _OrdinarySuffixBudget(zero, zero))
    runtime_read = (sequence(query(1, 1, 1), authority) if owner._prepared_runtime
        else _OrdinarySuffixBudget(zero, zero))
    result = sequence(_OrdinarySuffixBudget(raw, raw), runtime_read, query(1, 1, 1), point("request"),
        query(1, 65, 2), query(1, 1, 1), query(1, 20, 1), query(1, 1, 1),
        issued_check(), original_intent(), issued_check(), query(1, 200, 1), issued_check())
    if owner._prepared_runtime:
        result = result.then(sequence(marker_owners, query(1, 1, 1)))
    for _ in owner._prefix.held_run_ids:
        result = result.then(sequence(query(1, 1, 1), native(10, 65536 + 9 * 2048)))
    result = result.then(sequence(permission(), event, original_intent(), native(21, 21 * 2048), event, event))
    if owner._prepared_runtime:
        result = result.then(sequence(native(19, 18 * 2048 + 8192), marker_owners))
    result = result.then(sequence(query(33, 33 * 32768, 19, 2,
        settled=F(2 * c, c * 32768, 19 * c, 1)), source()))
    seen = {(intent.source.run_id.value, intent.activity_id.value, owner._identity.attempt)}
    for birth, _ in births:
        result = result.then(sequence(pair, possible_closure, query(1, 32768, 19, 2)))
        key = (birth.run_id.value, birth.activity_id, birth.attempt)
        if key not in seen:
            result = result.then(source())
            seen.add(key)
        result = result.then(sequence(pair, possible_closure))
    result = result.then(query(1, 20, 1, close=False))
    # Conservative future feasibility, not current work or a ledger charge.
    # Retain the actual start's settled bound while proving room for one cold
    # terminal traversal after it, including source, outcome, events and close.
    future = sequence(source(), native(22, 51200), event, event,
        installation(owner._identity, set()), query(1, 20, 1, close=False))
    shifted = result.settled.plus(future.peak)
    peak = F(*(max(getattr(result.peak, name), getattr(shifted, name))
        for name in ("records", "value_octets", "scalar_markers", "statements")))
    return _OrdinarySuffixBudget(result.settled, peak), raw


class ConfigurationPreparationStore:
    def __init__(self, connection):
        self._connection = connection
        self._issued = None
        self._ordinary_owner = None

    def _require_issued(self, prepared):
        if (self._issued is not prepared or prepared.stores.configuration_preparation is not self
                or prepared.stores.connection is not self._connection):
            raise OperationsRecordError("configuration start requires owner preparation")
        if self._ordinary_owner is None:
            raise OperationsRecordError("configuration start requires active ordinary scope")
        self._ordinary_owner._require(self._ordinary_owner._issued, self._connection)

    @contextmanager
    def _start_scope(self, unit_of_work, command, request, run, plan, guard, event_kind, prefix,
            *, prepared_runtime=False):
        if self._ordinary_owner is not None or unit_of_work.stores.configuration_preparation is not self:
            raise _Unavailable
        if not prepared_runtime and (command.intent.retained_image_predecessor is not None
                or command.intent.configuration_predecessor is not None):
            raise _Unavailable
        owner = _OrdinaryStartReadBoundsOwner(unit_of_work, guard, prefix, prepared_runtime=prepared_runtime)
        owner._identity = command.transition.identity
        self._ordinary_owner = owner
        try:
            with ExitStack() as contexts:
                owner._contexts = contexts
                yield self._prepare(unit_of_work.stores, command, request, run, plan, guard, event_kind)
        finally:
            self._issued = None
            self._ordinary_owner = None

    @contextmanager
    def _advancement_evidence(self, workspace_id, run_id):
        """One advancement ledger, including locators and original replay."""
        from control_plane_kit_operations._configuration_preparation import _configuration_accounting
        from control_plane_kit_operations.advancement import CurrentGraphAdvancementConflict
        try:
            with _configuration_accounting(("configuration-advancement", workspace_id, run_id), join=True):
                yield
        except _PublicationCapacity as error:
            capacity = error.detail
        except (_Capacity, _Unavailable):
            capacity = None
        else:
            return
        raise CurrentGraphAdvancementConflict("configuration advancement evidence is unavailable",
            capacity=capacity) from None

    def _configure_run(self, run_id, *, replay_request_id=None, replay_activity_id=None):
        """Bounded catalog-free routing from the plan's exact pinned graphs."""
        from control_plane_kit_operations._configuration_preparation import _ACCOUNTING
        read = _EvidenceRead(self._connection)
        if replay_request_id is not None or replay_activity_id is not None:
            if type(replay_request_id) is not str or type(replay_activity_id) is not str:
                return "unavailable"
            # Select one original plan, not current material or lifetime history.
            # LIMIT 2 bounds matching output; the scan is of this one stored plan.
            rows = read.query("""
                WITH pinned AS (
                  SELECT CASE WHEN p.base_realized_projection_id IS NULL THEN b.graph_descriptor
                              ELSE bp.graph_descriptor END AS base,
                         CASE WHEN p.desired_realized_projection_id IS NULL THEN d.graph_descriptor
                              ELSE dp.graph_descriptor END AS desired, p.payload
                  FROM cpk_activity_runs r JOIN cpk_activity_plans p ON p.plan_id=r.plan_id
                  LEFT JOIN cpk_graph_versions b ON b.graph_id=p.base_graph_id
                  LEFT JOIN cpk_graph_versions d ON d.graph_id=p.desired_graph_id
                  LEFT JOIN cpk_realized_graph_projections bp ON bp.projection_id=p.base_realized_projection_id
                  LEFT JOIN cpk_realized_graph_projections dp ON dp.projection_id=p.desired_realized_projection_id
                  WHERE r.run_id=%s AND r.request_id=%s
                ), shaped AS (
                  SELECT *, CASE
                    WHEN jsonb_typeof(payload)='object'
                      AND payload->>'schema'='control-plane-kit.activity-plan'
                      AND jsonb_typeof(payload->'version')='number' AND payload->>'version'='1'
                    THEN payload
                    WHEN jsonb_typeof(payload)='object'
                      AND payload->>'schema'='control-plane-kit.operations.activity-plan-record'
                      AND jsonb_typeof(payload->'version')='number'
                      AND ((payload->>'version'='1' AND payload->>'derivation_profile'
                            IN ('structural-v1','management-graph-pair-v1','managed-update-v1',
                                'retained-management-ingress-v1',
                                'retained-image-ingress-v1','retained-image-declared-checks-v1','retained-configuration-declared-checks-v1'))
                        OR (payload->>'version'='2' AND payload->>'derivation_profile'
                            IN ('configuration-cleanup-v1','configuration-cleanup-v2')))
                    THEN payload->'plan'
                    ELSE NULL END AS plan
                  FROM pinned
                )
                SELECT jsonb_path_exists(base, '$.nodes.*.configuration_artifacts[*]')
                    OR jsonb_path_exists(desired, '$.nodes.*.configuration_artifacts[*]'),
                    base IS NOT NULL AND desired IS NOT NULL,
                    coalesce(payload->>'derivation_profile' IN ('configuration-cleanup-v1','configuration-cleanup-v2'), false)
                    OR payload ? 'cleanup_proposal' OR payload ? 'cleanup_proposal_fingerprint'
                    OR (payload->>'schema'='control-plane-kit.operations.activity-plan-record'
                        AND payload->'version'='2'::jsonb)
                    OR jsonb_path_exists(payload,
                        '$.**.operation ? (@.kind == "cleanup-configuration-instances")'),
                    coalesce(jsonb_typeof(plan)='object'
                      AND plan->>'schema'='control-plane-kit.activity-plan'
                      AND jsonb_typeof(plan->'version')='number' AND plan->>'version'='1'
                      AND jsonb_typeof(plan->'activities')='array'
                      AND (SELECT count(*)=1 AND bool_and(
                            jsonb_typeof(item->'operation')='object'
                            AND jsonb_typeof(item->'operation'->'kind')='string'
                            AND item->'operation'->>'kind'<>'')
                           FROM (SELECT item FROM jsonb_array_elements(
                             CASE WHEN jsonb_typeof(plan->'activities')='array'
                                  THEN plan->'activities' ELSE '[]'::jsonb END) AS elements(item)
                             WHERE jsonb_typeof(item)='object'
                               AND jsonb_typeof(item->'activity_id')='string'
                               AND item->>'activity_id'=%s LIMIT 2) matches), false)
                FROM shaped LIMIT 1
                """, (run_id, replay_request_id, replay_activity_id),
                records=1, octets=4, cells=4, identities=6)
            accounting = _ACCOUNTING.get()
            if rows and (rows[0][0] is True or rows[0][2] is True):
                accounting.active = True
            if (len(rows) != 1 or any(type(value) is not bool for value in rows[0])
                    or rows[0][1] is not True or rows[0][3] is not True):
                return "unavailable"
            return "cleanup" if rows[0][2] else "ordinary"
        rows = read.query("""
            WITH pinned AS (
              SELECT CASE WHEN p.base_realized_projection_id IS NULL THEN b.graph_descriptor
                          ELSE bp.graph_descriptor END AS base,
                     CASE WHEN p.desired_realized_projection_id IS NULL THEN d.graph_descriptor
                          ELSE dp.graph_descriptor END AS desired,
                     p.payload
              FROM cpk_activity_runs r JOIN cpk_activity_plans p ON p.plan_id=r.plan_id
              LEFT JOIN cpk_graph_versions b ON b.graph_id=p.base_graph_id
              LEFT JOIN cpk_graph_versions d ON d.graph_id=p.desired_graph_id
              LEFT JOIN cpk_realized_graph_projections bp ON bp.projection_id=p.base_realized_projection_id
              LEFT JOIN cpk_realized_graph_projections dp ON dp.projection_id=p.desired_realized_projection_id
              WHERE r.run_id=%s
            )
            SELECT jsonb_path_exists(base, '$.nodes.*.configuration_artifacts[*]')
                OR jsonb_path_exists(desired, '$.nodes.*.configuration_artifacts[*]'),
                base IS NOT NULL AND desired IS NOT NULL,
                coalesce(payload->>'derivation_profile' IN ('configuration-cleanup-v1','configuration-cleanup-v2'), false)
                OR payload ? 'cleanup_proposal' OR payload ? 'cleanup_proposal_fingerprint'
                OR jsonb_path_exists(payload,
                    '$.**.operation ? (@.kind == "cleanup-configuration-instances")')
            FROM pinned LIMIT 1
            """, (run_id,), records=1, octets=3, cells=3, identities=6)
        if rows and rows[0][1] is not True:
            raise _Unavailable
        # Any cleanup marker keeps accounting active even when departure left
        # no artifacts. This routing bit never validates or authorizes a plan.
        _ACCOUNTING.get().active = bool(rows and (rows[0][0] or rows[0][2]))

    def _material(self, stores, request, run, activity, read, *, guard=None):
        from .receiver_execution_scopes import _ExecutionScopeStorage
        from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
        from control_plane_kit_operations.graph_authoring import product_references_in_graph
        from control_plane_kit_operations.runtime_effects import (
            _RuntimeEffectMaterial, _connector_ingress_for_node, _has_tunnel_token_delivery,
            _material_graph, _material_node_target, _registered_product_for_node,
        )
        storage = _ExecutionScopeStorage(self._connection, read)
        if guard is not None:
            storage.guard(request.identity.workspace_id, guard)
        (plan, base, desired), _ = storage.verify(request.identity)
        if activity is not None and plan.plan.activity(activity.activity_id) != activity:
            raise _Unavailable
        graphs = tuple(DEFAULT_GRAPH_CODEC.decode(value.graph_descriptor) for value in (base, desired))
        references = sorted(set(reference for graph in graphs for reference in product_references_in_graph(graph)),
            key=lambda reference: reference.descriptor_sha256.value)
        workspace = request.identity.workspace_id
        products = tuple(stores.registered_products._configuration_product(workspace, reference, read)
            for reference in references)
        runtime_refs = sorted(set(runtime.authority_ref for graph in graphs for runtime in graph.runtimes.values()
            if runtime.authority_ref is not None), key=lambda ref: ref.reference_id)
        runtimes = tuple(stores.runtime_authorities._configuration_authority(workspace, ref, read) for ref in runtime_refs)
        by_reference = {authority.authority_ref: authority for authority in runtimes}
        if any(runtime.authority_ref is not None
                and by_reference[runtime.authority_ref].runtime_kind is not runtime.kind
                for graph in graphs for runtime in graph.runtimes.values()):
            raise _Unavailable
        material = _RuntimeEffectMaterial(request, run, plan, base, desired, products, runtime_authorities=runtimes)
        if activity is None:
            return material
        from control_plane_kit_operations._workload_verifier_authority import require_verifier_refresh_authority
        require_verifier_refresh_authority(stores, workspace, graphs[0], graphs[1],
            plan.plan, plan.derivation_profile, activity=activity)
        graph = _material_graph(material, activity.operation)
        node_id = _material_node_target(material, graph, activity)
        if node_id is None:
            return material
        node = graph.nodes[node_id]
        product = _registered_product_for_node(products, node.metadata)
        pulls = stores.image_pull_authorities._configuration_image_authorities(
            workspace, product.descriptor_document.product.image, read)
        deliveries = tuple(stores.runtime_authority_deliveries._configuration_delivery(workspace, ref, read)
            for ref in sorted(set(delivery.authority_ref for delivery in node.runtime_authority_deliveries),
                key=lambda ref: ref.reference_id))
        ingress = _connector_ingress_for_node(graph, node_id)
        authorities, resources, secrets = (), (), ()
        if ingress is not None and not _has_tunnel_token_delivery(tuple(node.secret_deliveries)):
            resource = stores.ingress_resources._configuration_resource(workspace, ingress.ingress_id, read)
            resources = (resource,)
            authorities = (stores.ingress_authorities._configuration_authority(workspace, resource.authority_ref, read),)
            secrets = (stores.generated_ingress_secrets._configuration_source(resource, read),)
        from dataclasses import replace
        return replace(material, image_pull_authorities=pulls, runtime_authority_deliveries=deliveries,
            ingress_authorities=authorities, ingress_resources=resources, generated_ingress_secrets=secrets)

    def _snapshot(self, request, run):
        from .receiver_execution_scopes import _ExecutionScopeStorage
        read = _EvidenceRead(self._connection)
        storage = _ExecutionScopeStorage(self._connection, read)
        original, _ = storage.verify(request.identity)
        return original, storage.events(run.run_id), read

    def _proposal(self, stores, identity, material, activity, read):
        """Immutable optimistic values; the start owner repeats this under L."""
        from control_plane_kit_core.planning import StartNode, ReconcileNode
        from control_plane_kit_core.runtime_effects import RuntimeEffectKind
        from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC
        from control_plane_kit_operations._configuration_preparation import _propose_configuration
        from control_plane_kit_operations.runtime_effects import _runtime_effect_intent_for_material
        if type(activity.operation) not in (StartNode, ReconcileNode):
            return None, ()
        intent = _runtime_effect_intent_for_material(material, activity)
        proposed = _propose_configuration(identity, intent)
        if proposed.kind is not RuntimeEffectKind.CONFIGURATION_ACTIVITY_V1:
            return proposed, ()
        node_id = intent.operation.target.node_id
        base = DEFAULT_GRAPH_CODEC.decode(material.base_graph.graph_descriptor)
        # No historical refs is not authority: every fresh selection needs
        # the exact accepted current occurrence or verified empty E7 origin.
        acceptance = stores.configuration_acceptance
        workspace = stores.workspaces.get(intent.source.workspace_id)
        receipt = acceptance._current_manifest(workspace, read)
        if (receipt[0]["graph_id"], receipt[0]["projection_id"]) != (
                material.base_graph.source_authored_graph_id, material.base_graph.projection_id):
            raise _Unavailable
        rows = tuple(row for row in receipt[3] if row[1] == node_id)
        if node_id not in base.nodes:
            # Historical recreation requires a real accepted departure, not
            # desired-only omission or a missing membership row. E7 can only
            # admit a never-used node after its current/base proof above.
            if rows or (receipt[0]["pinned_revision"] is None
                    and self._node_history(proposed.configuration_instances.instances[0], read)):
                raise _Unavailable
            return proposed, ()
        from control_plane_kit_operations.plan_derivation import PlanDerivationProfile
        profile = material.plan_record.derivation_profile
        # The verified managed compiler admits an edge delta only for the
        # coupled first receiver and route. A bare zero-row manifest is never a birth.
        first_binding = (PlanDerivationProfile.is_managed_update(profile)
            and type(activity.operation) is ReconcileNode and material.plan_record.plan.ready_for_execution
            and base.management_edges != DEFAULT_GRAPH_CODEC.decode(material.desired_graph.graph_descriptor).management_edges)
        if len(rows) > 32 or (not rows and (not first_binding or base.node(node_id).configuration_artifacts
                or receipt[0]["pinned_revision"] is None)):
            raise _Unavailable
        observed = acceptance._observed_bindings(receipt, rows, read)
        refs = tuple(binding.ref for binding in observed.bindings)
        configuration_change = first_binding or profile is PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1
        if refs:
            proposed = _propose_configuration(identity, intent, refs, allow_new_slots=configuration_change)
        if configuration_change or profile is PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1:
            if (type(activity.operation) is not ReconcileNode
                    or (workspace.desired_graph_id, workspace.desired_realized_projection_id, workspace.desired_graph_revision)
                    != (material.plan_record.desired_graph_id, material.plan_record.desired_realized_projection_id,
                        material.plan_record.desired_graph_revision)):
                raise _Unavailable
            from dataclasses import replace
            binding = self._retained_predecessor(stores, material, base, receipt, observed, proposed, read,
                configuration_change=configuration_change, first_binding=first_binding)
            proposed = (replace(proposed, configuration_predecessor=binding) if configuration_change
                else replace(proposed, retained_image_predecessor=binding))
        return proposed, observed.bindings

    @staticmethod
    def _retained_predecessor(stores, material, base, receipt, observed, proposed, read, *, configuration_change, first_binding=False):
        """Join the accepted configuration source to the same installation's receipts and dispatch."""
        from control_plane_kit_core.configuration_installation import (
            configuration_installation_receipt_for_result, configuration_installation_receipt_for_observation,
        )
        from control_plane_kit_core.configuration_invocation import configuration_invocation_correlation_for_request
        from control_plane_kit_core.operations import EffectAttemptStatus
        from control_plane_kit_core.runtime_effect_observation import runtime_effect_request_for_intent
        from control_plane_kit_core.runtime_effects import RetainedImagePredecessor
        from control_plane_kit_operations.effect_outcome_evidence import ExecutionEffectOutcome, ObservedEffectOutcome
        from control_plane_kit_operations.execution_invocations import (
            ExecutionInvocationDisposition, ExecutionInvocationKind, ExecutionInvocationOutcome,
        )
        from control_plane_kit_operations.runtime_effects import _products_for_context
        from control_plane_kit_core.secret_installation import (
            secret_installation_receipt_for_result, secret_installation_receipt_for_observation,
        )
        desired, = proposed.products
        key = desired.runtime_id, desired.node_id
        sources = {binding.source.identity for binding in observed.bindings}
        accepted_refs = tuple(b.ref for b in observed.bindings)
        fileless = first_binding and not accepted_refs
        if fileless:
            _, installed = stores.configuration_acceptance._installation_proof(receipt, read, ordinary_key=key)
            if installed is None:
                raise _Unavailable
            sources = {installed[0].identity}
        if len(sources) != 1 or (not configuration_change and proposed.configuration_instances.instances != accepted_refs):
            raise _Unavailable
        identity, = sources
        if fileless:
            # The scoped source proof already checked the successful attempt,
            # original intent and terminal outcome in this transaction.
            original, outcome = installed
        else:
            original = stores.effect_attempt_intents.get(identity)
            attempt = stores.effect_attempts.get(identity)
            record = stores.effect_outcomes.get(identity, attempt.latest_transition_event.event_id)
            if (record.attempt != attempt or attempt.state.status is not EffectAttemptStatus.SUCCEEDED
                    or original.request_fingerprint != attempt.state.request_fingerprint):
                raise _Unavailable
            outcome = record.outcome
        old_request = runtime_effect_request_for_intent(original.intent, effect_id=original.original_start_event.event_id)
        fp = original.request_fingerprint
        if (outcome.request_fingerprint != fp
                or any(b.source.source.request_fingerprint != fp for b in observed.bindings)
                or (old_request.configuration_instances is None) != fileless
                or (not fileless and old_request.configuration_instances.instances != accepted_refs)
                or old_request.authority_ref != proposed.authority_ref
                or old_request.authority_deliveries != proposed.authority_deliveries):
            raise _Unavailable
        activity = material.plan_record.plan.activity(proposed.activity_id)
        if old_request.products != _products_for_context(material, base, desired.runtime_id, activity):
            raise _Unavailable
        authority = tuple(r for r in material.runtime_authorities if r.authority_ref == proposed.authority_ref)
        dispatch = stores.execution.original_final_invocation(identity, original_event_id=old_request.effect_id,
            request_fingerprint=fp, kind=ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH)
        if (len(authority) != 1 or dispatch is None
                or dispatch.disposition is not ExecutionInvocationDisposition.ADMITTED
                or dispatch.outcome is not ExecutionInvocationOutcome.RETURNED
                or dispatch.runtime_registration_id != authority[0].registration_id):
            raise _Unavailable
        if fileless:
            from control_plane_kit_core.configuration_installation import node_installation_receipt_for_result
            if type(outcome) is not ExecutionEffectOutcome:
                raise _Unavailable
            configuration = node_installation_receipt_for_result(old_request, outcome.result)
            secrets = None
        elif type(outcome) is ExecutionEffectOutcome:
            correlation = configuration_invocation_correlation_for_request(old_request)
            configuration = configuration_installation_receipt_for_result(correlation, outcome.result)
            secrets = secret_installation_receipt_for_result(old_request, outcome.result)
        elif type(outcome) is ObservedEffectOutcome:
            correlation = configuration_invocation_correlation_for_request(old_request)
            configuration = configuration_installation_receipt_for_observation(correlation, outcome.observation)
            secrets = secret_installation_receipt_for_observation(old_request, outcome.observation)
        else:
            raise _Unavailable
        if configuration is None or (secrets is not None and
                (secrets.disposition, secrets.prior_realization_fingerprint, secrets.current_realization_fingerprint) !=
                (configuration.disposition, configuration.prior_realization_fingerprint,
                    configuration.current_realization_fingerprint)):
            raise _Unavailable
        if key in stores.configuration_acceptance._installation_nodes(base):
            bundle = stores.configuration_acceptance._installation_bundle(*receipt[:3], read)
            installed = tuple(b for b in bundle.bindings if b.key == key)
            if (secrets is None or len(installed) != 1 or installed[0].source != identity
                    or installed[0].original_request_fingerprint != fp
                    or installed[0].outcome_fingerprint != outcome.outcome_fingerprint):
                raise _Unavailable
        inputs = dict(workspace_id=proposed.source.workspace_id, plan_id=proposed.source.plan_id,
            base_graph_id=proposed.source.base_graph_id, desired_graph_id=proposed.source.desired_graph_id,
            authority_ref=proposed.authority_ref, previous=old_request.products[0], desired=desired,
            prior_request_fingerprint=fp, current_realization_fingerprint=configuration.current_realization_fingerprint)
        if configuration_change:
            from control_plane_kit_core.runtime_effects import ConfigurationPredecessor, FirstBindingPredecessor
            predecessor = FirstBindingPredecessor if first_binding else ConfigurationPredecessor
            return predecessor.for_materials(**inputs, previous_instances=old_request.configuration_instances,
                desired_instances=proposed.configuration_instances)
        return RetainedImagePredecessor.for_materials(**inputs)

    def _node_history(self, ref, read):
        """Discover both indexed sides before proving any source or pairing."""
        candidates = self._protective_candidates(read,
            "workspace_id=%s AND runtime_id=%s AND node_id=%s",
            (ref.workspace_id, ref.runtime_id, ref.node_id), maximum=256,
            order="artifact_id,run_id,activity_id,attempt")
        roots = {}
        for candidate in candidates:
            claim = self._paired_protective_ref(read, candidate)
            if (claim.ref.workspace_id, claim.ref.runtime_id, claim.ref.node_id) != (
                    ref.workspace_id, ref.runtime_id, ref.node_id):
                raise _Unavailable
            if claim.ref.allocation_id not in roots:
                roots[claim.ref.allocation_id] = self._protective_root(claim.ref, read)
            self._require_direct_root(claim, roots[claim.ref.allocation_id])
        return tuple(row[:5] for row in candidates)

    def _protective_candidates(self, read, where, params, *, maximum,
            order="run_id,activity_id,attempt,artifact_id"):
        # Scope is carried by each independent driver. Do not hide an orphan or
        # routing mismatch behind an inner join, cache hit, or truncation.
        names = ("run_id", "activity_id", "attempt", "artifact_id", "allocation_id",
            "workspace_id", "runtime_id", "node_id")
        columns = tuple((name, "int" if name == "attempt" else "text", cap)
            for name, cap in zip(names, (2048, 2048, 12, 63, 128, 128, 128, 128)))
        sides = tuple(read.bounded_rows(table, columns, "protective AND (" + where + ")", params,
            maximum=maximum, point=False, order=order)
            for table in ("cpk_effect_configuration_refs", "cpk_configuration_claims"))
        if any(len(rows) > maximum for rows in sides):
            raise _Capacity
        if any(any(value is None for value in row) for rows in sides for row in rows):
            raise _Unavailable
        keys = set(row[:4] for rows in sides for row in rows)
        if len(keys) > maximum:
            raise _Capacity
        if sides[0] != sides[1]:
            raise _Unavailable
        return sides[0]

    def _paired_protective_ref(self, read, candidate):
        rows = read.query(_SELECT + " WHERE (r.run_id,r.activity_id,r.attempt,r.artifact_id)=(%s,%s,%s,%s)",
            candidate[:4], records=1, octets=32768, cells=19, identities=2)
        if len(rows) != 1:
            raise _Unavailable
        row = rows[0]
        claim = _decode(row, read)
        if (*row[:4], row[5], row[4], row[6], row[7]) != tuple(candidate):
            raise _Unavailable
        _paired_disposition(read, candidate[:4], claim.ref, protective=True)
        # Only a freshly checked pair may populate the immutable material cache.
        read.refs[_key(row)] = row
        return claim

    def _protective_root(self, exact_ref, read):
        roots = read.query(_SELECT + " WHERE r.workspace_id=%s AND r.allocation_id=%s AND r.is_birth LIMIT 2",
            (exact_ref.workspace_id, exact_ref.allocation_id), records=2, octets=2 * 32768,
            cells=19, identities=2)
        if len(roots) != 1 or roots[0][16] is not True:
            raise _Unavailable
        birth = _decode(roots[0], read)
        if birth.identity != birth.birth_identity or birth.ref != exact_ref:
            raise _Unavailable
        _paired_disposition(read, tuple(roots[0][:4]), birth.ref)
        read.refs[_key(roots[0])] = roots[0]
        return birth

    @staticmethod
    def _require_direct_root(claim, birth):
        if (claim.ref != birth.ref or claim.birth_identity != birth.identity
                or claim.birth_artifact_id != birth.ref.artifact_id):
            raise _Unavailable

    def _protective_allocation_evidence(self, exact_ref, read):
        """Fresh protection and independent direct root; never reuse authority."""
        try:
            _ref(exact_ref)
            birth = self._protective_root(exact_ref, read)
            candidates = self._protective_allocation_candidates(exact_ref, read)
            claims = tuple(self._paired_protective_ref(read, row) for row in candidates)
            for claim in claims:
                self._require_direct_root(claim, birth)
            return _ProtectiveConfigurationAllocation(birth, claims)
        except (_Capacity, _Unavailable):
            raise
        except (ValueError, TypeError, KeyError, AttributeError):
            raise _Unavailable from None

    def _protective_allocation_candidates(self, ref, read):
        from control_plane_kit_operations._configuration_cleanup_phase_read_bounds import _CleanupPhaseReadBounds
        from .configuration_cleanup_phase_read_bounds import _phase_context, _phase_rows
        key = (ref.workspace_id, ref.allocation_id)
        if type(_phase_context(self._connection, read=read)) is not _CleanupPhaseReadBounds:
            return self._protective_candidates(read, "workspace_id=%s AND allocation_id=%s", key, maximum=64)
        sides = tuple(_phase_rows(read, role, key, maximum=64) for role in (
            "outstanding-allocation-refs", "outstanding-allocation-claims"))
        if any(rows is None for rows in sides):
            raise _Unavailable
        if any(len(rows) > 64 for rows in sides) or len({row[:4] for rows in sides for row in rows}) > 64:
            raise _Capacity
        if sides[0] != sides[1] or any(any(value is None for value in row) for rows in sides for row in rows):
            raise _Unavailable
        return sides[0]

    def _historical_protection(self, stores, refs, read):
        """Every historical allocation retains its own material and protection."""
        allocations = []
        acceptance = stores.configuration_acceptance
        candidates = self._node_history(refs[0], read)
        if len(candidates) + len(refs) > 256:
            raise _Capacity
        groups = {}
        for candidate in candidates:
            groups.setdefault(candidate[4], []).append(candidate)
        for allocation_id, rows in groups.items():
            original = acceptance._ref(read, rows[0][:4])
            _, ref, _, _ = _decode_ref(original)
            if (ref.allocation_id != allocation_id
                    or (ref.workspace_id, ref.runtime_id, ref.node_id) != (
                        refs[0].workspace_id, refs[0].runtime_id, refs[0].node_id)):
                raise _Unavailable
            allocation = self._protective_allocation_evidence(ref, read)
            keys = tuple((claim.identity.run_id.value, claim.identity.activity_id,
                claim.identity.attempt, claim.ref.artifact_id) for claim in allocation.claims)
            if keys != tuple(row[:4] for row in rows):
                raise _Unavailable
            allocations.append(allocation)
            if sum(len(value.claims) for value in allocations) + len(refs) > 256:
                raise _Capacity
            for claim in allocation.claims:
                birth = claim.birth_identity
                key = (claim.identity, ref.artifact_id)
                row = (ref.runtime_id, ref.node_id, ref.artifact_id,
                    claim.identity.run_id.value, claim.identity.activity_id, claim.identity.attempt, ref.artifact_id,
                    birth.run_id.value, birth.activity_id, birth.attempt, claim.birth_artifact_id, read.refs[key][9])
                # Every neighbor must have its own original accepted successful
                # use. Unaccepted/uncertain work cannot become reuse permission.
                context = acceptance._original_use(read, row, claim.source)
                acceptance._prove_use(read, row, *context)
        return tuple(allocations)

    def _prepare(self, stores, command, request, run, plan, guard, event_kind):
        from control_plane_kit_core.operations import ActivityEventKind
        from control_plane_kit_core.runtime_effect_observation import runtime_effect_intent_fingerprint
        from control_plane_kit_operations._configuration_preparation import _PreparedConfigurationStart
        from control_plane_kit_operations.configuration_preparation import (
            ConfigurationCapacityDecision, configuration_preparation_capacity,
        )
        from control_plane_kit_operations.effect_attempt_intent_evidence import _encode_runtime_effect_intent
        if event_kind is not ActivityEventKind.STEP_STARTED:
            raise _Unavailable
        owner = self._ordinary_owner
        if owner is None or owner._stores is not stores:
            raise _Unavailable
        read = _EvidenceRead(self._connection)
        activity = plan.plan.activity(command.intent.activity_id)
        material = self._material(stores, request, run, activity, read, guard=guard)
        if material.plan_record != plan:
            raise _Unavailable
        expected, bindings = self._proposal(stores, command.transition.identity, material, activity, read)
        if expected != command.intent or runtime_effect_intent_fingerprint(expected) != command.transition.request_fingerprint:
            raise _Unavailable
        from .configuration_source import _preflight_source
        _preflight_source(read, _encode_runtime_effect_intent(expected), command.transition, expected.source, command.fence)
        refs = expected.configuration_instances.instances
        allocations = self._historical_protection(stores, refs, read)
        if any(claim.identity == command.transition.identity for value in allocations for claim in value.claims):
            # Exact originals use the earlier replay entrance. Fresh ownership
            # cannot recreate an already retained claim under the same key.
            raise _Unavailable
        by_allocation = {value.birth.ref.allocation_id: value for value in allocations}
        selected = tuple(by_allocation.get(ref.allocation_id) for ref in refs)
        if bindings:
            resolved = []
            matched_bindings = []
            for ref, allocation in zip(refs, selected, strict=True):
                slot = lambda value: (value.workspace_id, value.runtime_id, value.node_id,
                    value.artifact_id, value.target_path, value.media_type, value.file_mode)
                slot_bindings = tuple(binding for binding in bindings if slot(binding.ref) == slot(ref))
                if len(slot_bindings) != 1 and not (expected.configuration_predecessor is not None and not slot_bindings):
                    raise _Unavailable
                matching = tuple(binding for binding in bindings if binding.ref == ref)
                if len(matching) > 1:
                    raise _Unavailable
                if matching and allocation is None:
                    # Active-node discovery cannot find a transferred birth
                    # with zero outstanding uses. Prove that exact root and
                    # allocation independently, without recreating protection.
                    allocation = self._protective_allocation_evidence(ref, read)
                    if allocation.claims:
                        raise _Unavailable
                if not matching and allocation is not None:
                    # Changed material receives a new allocation; it cannot
                    # adopt unrelated historical ownership merely because the
                    # retained node has other accepted slots.
                    raise _Unavailable
                resolved.append(allocation)
                matched_bindings.extend(matching)
            selected = tuple(resolved)
            if (tuple(value.birth for value in selected if value is not None)
                    != tuple(binding.birth for binding in matched_bindings)):
                raise _Unavailable
        elif any(value is not None for value in selected):
            # A fresh birth must never silently adopt a historical allocation.
            raise _Unavailable
        transfers = []
        for ref, allocation in zip(refs, selected, strict=True):
            _require_unreserved(read, ref)
            if allocation is not None:
                root = allocation.birth
                key = (root.identity.run_id.value, root.identity.activity_id, root.identity.attempt, root.ref.artifact_id)
                disposition = _paired_disposition(read, key, ref)
                if disposition.kind == "cleanup-closed":
                    raise _Unavailable
                if disposition.kind == "accepted-current":
                    transfers.append((key, ref, disposition.acceptance_revision))
        proof_read, _ = (self._prove_transferred_roots(stores.configuration_acceptance, transfers)
            if transfers else (None, None))
        total_claims = sum(len(value.claims) for value in allocations)
        count = len(refs)
        births = tuple((value.birth.identity, value.birth.ref.artifact_id)
            if value is not None else (command.transition.identity, ref.artifact_id)
            for ref, value in zip(refs, selected, strict=True))
        issued = owner.capture(material, request, prospective_intent=expected, transfers=transfers, proof_read=proof_read)
        owner._contexts.enter_context(owner.bind(issued))
        if transfers:
            # Verify the complete cold traversal under the final transport
            # contract. Discovery/capture/measurement remain prior charges.
            self._prove_transferred_roots(stores.configuration_acceptance, transfers)
        from control_plane_kit_operations.effect_attempt_start_interpreter import _require_fresh_effect_receiver_permission
        _require_fresh_effect_receiver_permission(stores, request, guard, expected, compensation=False)
        budget, raw = _ordinary_tail_budget(owner, expected, births)
        for index, ref in enumerate(refs):
            claim_keys = ()
            if selected[index] is not None:
                claim_keys = tuple((claim.identity, claim.ref.artifact_id) for claim in selected[index].claims)
            for future in (budget.settled, budget.peak):
                decision = configuration_preparation_capacity(current=read.used, reserved_future=future,
                    existing_claim_keys=claim_keys, proposed_claim_key=(command.transition.identity, ref.artifact_id),
                    existing_total_claims=total_claims + count - 1)
                if decision is not ConfigurationCapacityDecision.WITHIN_LIMITS:
                    raise _Capacity
        # Only the raw SQL is prepaid. Tracked queries settle their real rows,
        # bytes and cells, and no later refusal refunds this statement charge.
        read.used = read.used.plus(raw)
        prepared = _PreparedConfigurationStart(stores, guard, command.transition.identity, expected, births)
        self._issued = prepared
        return prepared

    def _prove_transferred_roots(self, acceptance, transfers):
        """Cold exact-root pass on the caller ledger, including nested owners."""
        from control_plane_kit_operations.configuration_preparation import ConfigurationEvidenceFootprint
        from control_plane_kit_operations._configuration_preparation import _BOUND_ORDINARY_START
        if _BOUND_ORDINARY_START.get() is not None:
            if self._ordinary_owner is None:
                raise _Unavailable
            self._ordinary_owner.require_transferred_roots(transfers)
        read = _EvidenceRead(self._connection)
        before = read.used
        token = _COMPOSED_READ.set(read)
        try:
            for key, ref, revision in transfers:
                acceptance._accepted_transfer(read, key, ref, revision)
        finally:
            _COMPOSED_READ.reset(token)
        return read, ConfigurationEvidenceFootprint(*(getattr(read.used, field) - getattr(before, field)
            for field in ("records", "value_octets", "scalar_markers", "statements")))

    def _require_current(self, prepared):
        """Selected allocation permission is never an issued-value cache."""
        read = _EvidenceRead(self._connection)
        try:
            transfers = []
            for ref, (birth, artifact) in zip(prepared.intent.configuration_instances.instances,
                    prepared.births, strict=True):
                _require_unreserved(read, ref)
                # Absence is expected only for this new birth before insertion.
                # Existing transferred roots require their own complete proof;
                # cleanup closure never grants fresh allocation permission.
                key = (birth.run_id.value, birth.activity_id, birth.attempt, artifact)
                disposition = _paired_disposition(read, key, ref, allow_absent=birth == prepared.identity)
                if disposition is not None:
                    if disposition.kind == "cleanup-closed":
                        raise _Unavailable
                    if disposition.kind == "accepted-current":
                        transfers.append((key, ref, disposition.acceptance_revision))
            if transfers:
                self._prove_transferred_roots(prepared.stores.configuration_acceptance, transfers)
        except (_Capacity, _Unavailable):
            raise OperationsRecordError("configuration start requires current allocation permission") from None

    def read_allocation_evidence(self, exact_ref):
        """Complete historical protection only; never permission to reuse/release."""
        _ref(exact_ref)
        return self._allocation_evidence(exact_ref, _EvidenceRead(self._connection, standalone=True))

    def _allocation_evidence(self, exact_ref, read):
        try:
            from .configuration_cleanup_phase_read_bounds import _phase_rows, _phase_context
            _phase_context(self._connection, read=read)
            key = (exact_ref.workspace_id, exact_ref.allocation_id)
            # Bound claims before the reciprocal join can turn a changed key
            # into a NULL ref. Both complete sets and pairing are still proved.
            claimed = _phase_rows(read, "allocation-claims", key)
            rows = _phase_rows(read, "allocation-refs", key)
            if rows is None:
                rows = read.query(_SELECT + " WHERE r.workspace_id=%s AND r.allocation_id=%s"
                " ORDER BY r.run_id,r.activity_id,r.attempt,r.artifact_id LIMIT 65",
                (exact_ref.workspace_id, exact_ref.allocation_id), records=65,
                octets=65 * 32768, cells=19, identities=2)
            if len(rows) > 64:
                raise _Capacity
            if not rows:
                raise _Unavailable
            if claimed is None:
                claimed = read.query("SELECT "
                "CASE WHEN octet_length(run_id)<=200 THEN run_id END,"
                "CASE WHEN octet_length(activity_id)<=200 THEN activity_id END,attempt,"
                "CASE WHEN octet_length(artifact_id)<=63 THEN artifact_id END "
                "FROM cpk_configuration_claims WHERE workspace_id=%s AND allocation_id=%s "
                "ORDER BY run_id,activity_id,attempt,artifact_id LIMIT 65",
                (exact_ref.workspace_id, exact_ref.allocation_id), records=65,
                octets=65 * 480, cells=4)
            if len(claimed) > 64:
                raise _Capacity
            if tuple(tuple(row[:4]) for row in rows) != tuple(claimed):
                raise _Unavailable
            # Discover from refs, not claims: a missing reciprocal claim cannot
            # disappear from protection even inside a deferred transaction.
            for row in rows:
                read.refs[_key(row)] = row
            claims = tuple(_decode(row, read) for row in rows)
            for row, claim in zip(rows, claims, strict=True):
                disposition = _paired_disposition(read, tuple(row[:4]), claim.ref)
                # This is v1 lifetime protection evidence. Accepted transfer
                # requires the later v2 cleanup policy, never an implicit grant.
                if disposition.kind == "accepted-current":
                    raise _Unavailable
            if any(claim.ref != exact_ref for claim in claims):
                raise _Unavailable
            births = {(claim.birth_identity, claim.birth_artifact_id) for claim in claims}
            if len(births) != 1:
                raise _Unavailable
            birth_key = next(iter(births))
            # A direct root must itself occur in the complete allocation set.
            # There is no chain traversal, even when malformed foreign keys exist.
            root = read.refs.get(birth_key)
            if root is None or root[16] is not True or _key(root) != (EffectAttemptIdentity(
                    RunId(root[12]), root[13], root[14]), root[15]):
                raise _Unavailable
            birth = next(claim for claim in claims if (claim.identity, claim.ref.artifact_id) == birth_key)
            return ConfigurationAllocationEvidence("complete", birth, claims)
        except _Capacity:
            return ConfigurationAllocationEvidence("capacity")
        except (_Unavailable, ValueError, TypeError, KeyError, AttributeError, StopIteration):
            return ConfigurationAllocationEvidence("unavailable")

    def _insert_original(self, record, prepared):
        from control_plane_kit_operations._configuration_preparation import _require_prepared
        _require_prepared(prepared, self._connection, record.identity, record.intent)
        identity = record.identity
        for ref, (birth, artifact) in zip(record.intent.configuration_instances.instances, prepared.births, strict=True):
            encoded = ConfigurationInstanceRefCodec().encode_canonical_bytes(ref)
            key = (identity.run_id.value, identity.activity_id, identity.attempt, ref.artifact_id)
            birth_key = (birth.run_id.value, birth.activity_id, birth.attempt, artifact)
            self._connection.execute("INSERT INTO cpk_effect_configuration_refs (" + ",".join(_NAMES)
                + ") VALUES (" + ",".join("%s" for _ in _NAMES) + ")",
                (*key, ref.workspace_id, ref.allocation_id, ref.runtime_id, ref.node_id,
                 encoded, sha256(encoded).hexdigest(), record.request_fingerprint,
                 record.original_start_event.event_id, *birth_key, key == birth_key))
            self._connection.execute("INSERT INTO cpk_configuration_claims "
                "(run_id,activity_id,attempt,artifact_id,workspace_id,allocation_id,runtime_id,node_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (*key, ref.workspace_id, ref.allocation_id, ref.runtime_id, ref.node_id))

    def _require_original(self, record, *, read=None):
        read = _EvidenceRead(self._connection) if read is None else read
        identity = record.identity
        rows = read.query(_SELECT + " WHERE r.run_id=%s AND r.activity_id=%s AND r.attempt=%s"
            " ORDER BY r.artifact_id LIMIT 33", (identity.run_id.value, identity.activity_id, identity.attempt),
            records=33, octets=33 * 32768, cells=19, identities=2)
        if len(rows) != len(record.intent.configuration_instances.instances):
            raise OperationsRecordError("configuration protection is unavailable")
        evidence = tuple(_decode(row, read) for row in rows)
        if (tuple(value.ref for value in evidence) != record.intent.configuration_instances.instances
                or any(value.source.request_fingerprint != record.request_fingerprint
                    or value.source.original_event_id != record.original_start_event.event_id for value in evidence)):
            raise OperationsRecordError("configuration protection is unavailable")
        for value in evidence:
            _paired_disposition(read, (value.identity.run_id.value, value.identity.activity_id,
                value.identity.attempt, value.ref.artifact_id), value.ref)
            key = (value.birth_identity.run_id.value, value.birth_identity.activity_id,
                value.birth_identity.attempt, value.birth_artifact_id)
            roots = read.query(_SELECT + " WHERE (r.run_id,r.activity_id,r.attempt,r.artifact_id)=(%s,%s,%s,%s)",
                key, records=1, octets=32768, cells=19, identities=2)
            if len(roots) != 1 or roots[0][16] is not True:
                raise OperationsRecordError("configuration protection is unavailable")
            root = _decode(roots[0], read)
            _paired_disposition(read, key, root.ref)
            if root.identity != root.birth_identity or root.ref != value.ref:
                raise OperationsRecordError("configuration protection is unavailable")


def _validate_current_rows(connection):
    """Bounded full current verification; never migration, repair or backfill."""
    cursor = ("", "", 0, "")
    while True:
        read = _EvidenceRead(connection, standalone=True)
        rows = read.query(_SELECT + " WHERE (r.run_id,r.activity_id,r.attempt,r.artifact_id)>(%s,%s,%s,%s)"
            " ORDER BY r.run_id,r.activity_id,r.attempt,r.artifact_id LIMIT 32", cursor,
            records=32, octets=32 * 32768, cells=19, identities=2)
        if not rows:
            return
        try:
            for row in rows:
                evidence = _decode(row, read)
                _paired_disposition(read, tuple(row[:4]), evidence.ref)
                root_key = (evidence.birth_identity.run_id.value, evidence.birth_identity.activity_id,
                    evidence.birth_identity.attempt, evidence.birth_artifact_id)
                roots = read.query(_SELECT + " WHERE (r.run_id,r.activity_id,r.attempt,r.artifact_id)=(%s,%s,%s,%s)",
                    root_key, records=1, octets=32768, cells=19, identities=2)
                if len(roots) != 1:
                    raise _Unavailable
                root = _decode(roots[0], read)
                if (root.identity != root.birth_identity or roots[0][16] is not True
                        or root.ref != evidence.ref):
                    raise _Unavailable
                cursor = tuple(row[:4])
        except (_Unavailable, _Capacity, TypeError, ValueError, KeyError):
            raise OperationsRecordError("configuration protection is unavailable") from None
