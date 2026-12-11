"""Postgres store for operation sessions and command history."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Jsonb

from control_plane_kit_core.approval_subjects import (
    ActivityPlanApprovalSubject,
    GatewayKeyRotationApprovalSubject,
    approval_subject_from_descriptor,
)
from control_plane_kit_core.operations.commands import OperatorCommandKind
from control_plane_kit_core.operations.lifecycle import LifecycleOperationKind
from control_plane_kit_operations.plan_derivation import (
    decode_stored_activity_plan_record,
    encode_stored_activity_plan,
)
from control_plane_kit_core.planning import RiskLevel
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.postgres.schema import PostgresConnection
from control_plane_kit_operations.postgres.temporal import (
    decode_postgres_cursor_timestamp,
    decode_postgres_timestamp,
    encode_postgres_cursor_timestamp,
    encode_postgres_timestamp,
)
from control_plane_kit_operations.read_pages import (
    OrdinalReadCursor,
    ReadCollection,
    ReadPage,
    ReadPageCandidate,
    ReadPageError,
    ReadPageRequest,
    TemporalReadCursor,
)
from control_plane_kit_operations.records import (
    ActivityPlanRecord,
    ActivityPlanStatus,
    ApprovalDecisionKind,
    ApprovalDecisionRecord,
    ApprovalRequestRecord,
    OperationActionRecord,
    OperationsRecordError,
    OperationSessionRecord,
    OperationSessionStatus,
)


class PostgresActivityHistoryStore:
    """Postgres-backed operation session and action history store."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def add_session(self, record: OperationSessionRecord) -> OperationSessionRecord:
        self._connection.execute(
            """
            INSERT INTO cpk_operation_sessions
              (session_id, workspace_id, actor_id, title, status, created_at, closed_at,
               metadata, idempotency_key, intent_fingerprint)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                record.session_id,
                record.workspace_id,
                record.actor_id,
                record.title,
                record.status.value,
                encode_postgres_timestamp(record.created_at),
                _encode_optional_timestamp(record.closed_at),
                Jsonb(record.metadata),
                record.idempotency_key,
                record.intent_fingerprint,
            ),
        )
        return record

    def lock_session_idempotency(self, workspace_id: str, idempotency_key: str) -> None:
        """Serialize session starts before the session row exists."""

        self._connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"operation-session:{workspace_id}:{idempotency_key}",),
        )

    def lock_action_idempotency(self, session_id: str, idempotency_key: str) -> None:
        """Serialize one session-scoped command before its action row exists."""
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            read.query("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"operation-action:{session_id}:{idempotency_key}",), records=1, octets=1, cells=1)
            return
        self._connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"operation-action:{session_id}:{idempotency_key}",),
        )

    def get_session(self, session_id: str) -> OperationSessionRecord:
        from .configuration_cleanup_phase_read_bounds import _phase_context
        _phase_context(self._connection)
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            return self._configuration_session(read, session_id)
        row = self._connection.execute(
            """
            SELECT session_id, workspace_id, actor_id, title, status, created_at,
                   closed_at, metadata, idempotency_key, intent_fingerprint
            FROM cpk_operation_sessions
            WHERE session_id = %s
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"missing session {session_id!r}")
        return _session_record(row)

    def _configuration_session(self, read, session_id):
        names = ("session_id", "workspace_id", "actor_id", "title", "status", "created_at",
            "closed_at", "metadata", "idempotency_key", "intent_fingerprint")
        columns = tuple((name, "json" if name == "metadata" else "time" if name in
            ("created_at", "closed_at") else "text", 65536 if name == "metadata" else 2048) for name in names)
        from .configuration_cleanup_phase_read_bounds import _phase_columns
        columns = _phase_columns(self._connection, "session", (session_id,), columns)
        rows = read.bounded_rows("cpk_operation_sessions", columns, "session_id=%s", (session_id,))
        if not rows:
            raise KeyError("missing operation session")
        return _session_record(rows[0])

    def get_session_for_update(self, session_id: str) -> OperationSessionRecord:
        """Lock and return the authoritative lifecycle row for one session."""
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            read.query("SELECT 1 FROM cpk_operation_sessions WHERE session_id=%s FOR UPDATE",
                (session_id,), records=1, octets=1, cells=1)
            return self._configuration_session(read, session_id)
        row = self._connection.execute(
            """
            SELECT session_id, workspace_id, actor_id, title, status, created_at,
                   closed_at, metadata, idempotency_key, intent_fingerprint
            FROM cpk_operation_sessions
            WHERE session_id = %s
            FOR UPDATE
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"missing session {session_id!r}")
        return _session_record(row)

    def session_for_idempotency(
        self,
        workspace_id: str,
        idempotency_key: str,
    ) -> OperationSessionRecord | None:
        row = self._connection.execute(
            """
            SELECT session_id, workspace_id, actor_id, title, status, created_at,
                   closed_at, metadata, idempotency_key, intent_fingerprint
            FROM cpk_operation_sessions
            WHERE workspace_id = %s AND idempotency_key = %s
            """,
            (workspace_id, idempotency_key),
        ).fetchone()
        return None if row is None else _session_record(row)

    def sessions_for_workspace(
        self,
        workspace_id: str,
    ) -> tuple[OperationSessionRecord, ...]:
        rows = self._connection.execute(
            """
            SELECT session_id, workspace_id, actor_id, title, status, created_at,
                   closed_at, metadata, idempotency_key, intent_fingerprint
            FROM cpk_operation_sessions
            WHERE workspace_id = %s
            ORDER BY created_at ASC, session_id ASC
            """,
            (workspace_id,),
        ).fetchall()
        return tuple(_session_record(row) for row in rows)

    def session_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[OperationSessionRecord]:
        if request.collection not in {
            ReadCollection.ACTIVITY_SESSIONS,
            ReadCollection.OPEN_SESSIONS,
        }:
            raise ReadPageError("session page request is incongruent")
        open_filter = (
            "AND status = 'open'"
            if request.collection is ReadCollection.OPEN_SESSIONS
            else ""
        )
        cursor = request.cursor
        seek = ""
        parameters: tuple[object, ...]
        if cursor is None:
            parameters = (request.scope.workspace_id, request.limit + 1)
        else:
            seek = "AND (created_at, session_id) > (%s, %s)"
            parameters = (
                request.scope.workspace_id,
                encode_postgres_cursor_timestamp(cursor.instant),
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            SELECT session_id, workspace_id, actor_id, title, status, created_at,
                   closed_at, metadata, idempotency_key, intent_fingerprint
            FROM cpk_operation_sessions
            WHERE workspace_id = %s
              {open_filter}
              {seek}
            ORDER BY created_at ASC, session_id ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        candidates = tuple(
            ReadPageCandidate(
                item=_session_record(row),
                cursor_after_item=TemporalReadCursor(
                    request.collection,
                    request.scope,
                    decode_postgres_cursor_timestamp(row[5]),
                    row[0],
                ),
            )
            for row in rows
        )
        return ReadPage.from_candidates(request, candidates)

    def transition_open_session(
        self,
        session_id: str,
        *,
        replacement: OperationSessionStatus,
        closed_at: str,
    ) -> OperationSessionRecord | None:
        if replacement not in {
            OperationSessionStatus.CLOSED,
            OperationSessionStatus.CANCELLED,
        }:
            raise ValueError("operation sessions may transition only to terminal")
        encoded_closed_at = encode_postgres_timestamp(closed_at)
        row = self._connection.execute(
            """
            UPDATE cpk_operation_sessions
            SET status = %s, closed_at = %s
            WHERE session_id = %s AND status = 'open'
            RETURNING session_id, workspace_id, actor_id, title, status, created_at,
                      closed_at, metadata, idempotency_key, intent_fingerprint
            """,
            (replacement.value, encoded_closed_at, session_id),
        ).fetchone()
        return None if row is None else _session_record(row)

    def add_action(self, record: OperationActionRecord) -> OperationActionRecord:
        return self._insert_action(record)

    def _add_advancement_action(self, record, prepared_receipt):
        return self._insert_action(record, prepared_receipt)

    def _insert_action(self, record, prepared_receipt=None):
        locators = (None,) * 5
        if record.action_type is LifecycleOperationKind.ADVANCE_CURRENT_GRAPH:
            from control_plane_kit_operations._configuration_acceptance import _require_prepared_advancement
            _require_prepared_advancement(prepared_receipt, self._connection,
                record.payload.get("workspace_id"), after_cas=True)
            if record != prepared_receipt.action:
                raise OperationsRecordError("advancement action differs from original owner")
            locators = (prepared_receipt.workspace.workspace_id, prepared_receipt.request.identity.request_id,
                prepared_receipt.plan.plan_id, prepared_receipt.run.run_id, prepared_receipt.plan.desired_graph_revision)
        elif prepared_receipt is not None:
            raise OperationsRecordError("prepared advancement requires original action")
        query = """
            INSERT INTO cpk_operation_actions
              (action_id, session_id, ordinal, action_type, actor_id, payload,
               created_at, idempotency_key, intent_fingerprint, advancement_workspace_id,
               advancement_request_id, advancement_plan_id, advancement_run_id, advancement_revision)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
        values = (
                record.action_id,
                record.session_id,
                record.ordinal,
                record.action_type.value,
                record.actor_id,
                Jsonb(record.payload),
                encode_postgres_timestamp(record.created_at),
                record.idempotency_key,
                record.intent_fingerprint,
            ) + locators
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            read.query(query + " RETURNING 1", values, records=1, octets=1, cells=1)
        else:
            self._connection.execute(query, values)
        return record

    def prepared_handoff_action(self, action_id: str) -> OperationActionRecord | None:
        return self._bounded_action("action_id=%s", (action_id,), "replacement handoff receipt is oversized")

    def workspace_lease_action(self, action_id, *, session_id, run_id, actor, installation, workspace, key_prefix):
        """Authorize the receipt coordinates before retrieving or sizing its payload."""
        where = (
            "action_id=%s AND session_id=%s AND actor_id=%s AND action_type=%s "
            "AND starts_with(idempotency_key, %s) AND payload->>'retained_run_id'=%s "
            "AND payload->'workspace_confirmation'->>'installation_id'=%s "
            "AND payload->'workspace_confirmation'->>'workspace_id'=%s "
            "AND payload->'workspace_confirmation'->'actor'=%s"
        )
        params = (action_id, session_id, actor.subject_id, LifecycleOperationKind.RECORD_RECOVERY_DECISION.value,
                  key_prefix, run_id, installation, workspace, Jsonb(actor.descriptor()))
        return self._bounded_action(where, params, "workspace lease receipt is oversized")

    def _bounded_action(self, where, params, oversized):
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            names = ("action_id", "session_id", "ordinal", "action_type", "actor_id",
                     "payload", "created_at", "idempotency_key", "intent_fingerprint")
            columns = tuple((name, "json" if name == "payload" else "int" if name == "ordinal"
                else "time" if name == "created_at" else "text", 16384 if name == "payload" else 2048)
                for name in names)
            rows = read.bounded_rows("cpk_operation_actions", columns, where, params)
            return None if not rows else _action_record(rows[0])
        row = self._connection.execute(
            "SELECT action_id, session_id, ordinal, action_type, actor_id, "
            "CASE WHEN octet_length(payload::text) <= 16384 THEN payload END, "
            "created_at, idempotency_key, intent_fingerprint FROM cpk_operation_actions WHERE " + where,
            params,
        ).fetchone()
        if row is None:
            return None
        if row[5] is None:
            raise OperationsRecordError(oversized)
        return _action_record(row)

    def action_for_idempotency(
        self,
        session_id: str,
        idempotency_key: str,
    ) -> OperationActionRecord | None:
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            names = ("action_id", "session_id", "ordinal", "action_type", "actor_id", "payload",
                "created_at", "idempotency_key", "intent_fingerprint")
            columns = tuple((name, "json" if name == "payload" else "int" if name == "ordinal"
                else "time" if name == "created_at" else "text", 65536 if name == "payload" else 2048)
                for name in names)
            rows = read.bounded_rows("cpk_operation_actions", columns,
                "session_id=%s AND idempotency_key=%s", (session_id, idempotency_key))
            return None if not rows else _action_record(rows[0])
        row = self._connection.execute(
            """
            SELECT action_id, session_id, ordinal, action_type, actor_id, payload,
                   created_at, idempotency_key, intent_fingerprint
            FROM cpk_operation_actions
            WHERE session_id = %s AND idempotency_key = %s
            """,
            (session_id, idempotency_key),
        ).fetchone()
        return None if row is None else _action_record(row)

    def next_action_ordinal(self, session_id: str) -> int:
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            if not read.query("SELECT 1 FROM cpk_operation_sessions WHERE session_id=%s FOR UPDATE",
                    (session_id,), records=1, octets=1, cells=1):
                raise KeyError("missing operation session")
            return read.query("SELECT COALESCE(MAX(ordinal),0)+1 FROM cpk_operation_actions WHERE session_id=%s",
                (session_id,), records=1, octets=20, cells=1)[0][0]
        session = self._connection.execute(
            "SELECT session_id FROM cpk_operation_sessions WHERE session_id = %s FOR UPDATE",
            (session_id,),
        ).fetchone()
        if session is None:
            raise KeyError(f"missing session {session_id!r}")
        row = self._connection.execute(
            """
            SELECT COALESCE(MAX(ordinal), 0) + 1
            FROM cpk_operation_actions
            WHERE session_id = %s
            """,
            (session_id,),
        ).fetchone()
        return int(row[0])

    def actions_for_session(self, session_id: str) -> tuple[OperationActionRecord, ...]:
        rows = self._connection.execute(
            """
            SELECT action_id, session_id, ordinal, action_type, actor_id, payload,
                   created_at, idempotency_key, intent_fingerprint
            FROM cpk_operation_actions
            WHERE session_id = %s
            ORDER BY ordinal ASC
            """,
            (session_id,),
        ).fetchall()
        return tuple(_action_record(row) for row in rows)

    def _projection_publication_actions(
        self, session_id: str, desired_projection_id: str,
    ) -> tuple[OperationActionRecord, ...]:
        """Return at most two candidate receipts so ambiguity cannot be hidden.

        The caller validates session ownership and all original associations.
        LIMIT bounds returned material, not PostgreSQL's internal scan work.
        """
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            names = ("action_id", "session_id", "ordinal", "action_type", "actor_id", "payload",
                "created_at", "idempotency_key", "intent_fingerprint")
            columns = tuple((name, "json" if name == "payload" else "int" if name == "ordinal"
                else "time" if name == "created_at" else "text", 65536 if name == "payload" else 2048)
                for name in names)
            # Two candidates, not a collection's three-row overflow sentinel.
            # The semantic consumer still rejects ambiguity after decoding.
            rows = read.bounded_rows("cpk_operation_actions", columns,
                "session_id=%s AND action_type=%s AND payload->>'desired_realized_projection_id'=%s",
                (session_id, OperatorCommandKind.PUBLISH_DESIRED_REALIZED_PROJECTION.value,
                    desired_projection_id), maximum=2, point=True)
            return tuple(_action_record(row) for row in rows)
        rows = self._connection.execute(
            """
            SELECT action_id, session_id, ordinal, action_type, actor_id, payload,
                   created_at, idempotency_key, intent_fingerprint
            FROM cpk_operation_actions
            WHERE session_id = %s AND action_type = %s
              AND payload->>'desired_realized_projection_id' = %s
            LIMIT 2
            """,
            (session_id, OperatorCommandKind.PUBLISH_DESIRED_REALIZED_PROJECTION.value,
             desired_projection_id),
        ).fetchall()
        return tuple(_action_record(row) for row in rows)

    def action_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[OperationActionRecord]:
        if request.collection is not ReadCollection.SESSION_ACTIONS:
            raise ReadPageError("action page request is incongruent")
        cursor = request.cursor
        parameters: tuple[object, ...]
        seek = ""
        if cursor is None:
            parameters = (request.scope.session_id, request.limit + 1)
        else:
            seek = "AND (ordinal, action_id) > (%s, %s)"
            parameters = (
                request.scope.session_id,
                cursor.ordinal,
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            SELECT action_id, session_id, ordinal, action_type, actor_id, payload,
                   created_at, idempotency_key, intent_fingerprint
            FROM cpk_operation_actions
            WHERE session_id = %s
              {seek}
            ORDER BY ordinal ASC, action_id ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        candidates = tuple(
            ReadPageCandidate(
                item=_action_record(row),
                cursor_after_item=OrdinalReadCursor(
                    ReadCollection.SESSION_ACTIONS,
                    request.scope,
                    row[2],
                    row[0],
                ),
            )
            for row in rows
        )
        return ReadPage.from_candidates(request, candidates)

    def add_plan(self, record: ActivityPlanRecord) -> ActivityPlanRecord:
        record.__post_init__()
        if record.cleanup_proposal is not None:
            context = record.cleanup_proposal.descriptor()["context"]
            if self.get_session(record.session_id).workspace_id != context["workspace_id"]:
                raise OperationsRecordError("cleanup plan workspace is inconsistent")
        if (
            record.base_realized_projection_id is None
            or record.desired_realized_projection_id is None
        ):
            raise OperationsRecordError(
                "activity plan record requires complete graph lineage"
            )
        query = """
            WITH candidate (
              plan_id, session_id, base_graph_id, desired_graph_id,
              base_realized_projection_id, desired_realized_projection_id,
              desired_graph_revision, status, created_at, payload
            ) AS (
              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            )
            INSERT INTO cpk_activity_plans
              (plan_id, session_id, base_graph_id, desired_graph_id,
               base_realized_projection_id, desired_realized_projection_id,
               desired_graph_revision, status, created_at, payload)
            SELECT candidate.plan_id, candidate.session_id,
                   candidate.base_graph_id, candidate.desired_graph_id,
                   candidate.base_realized_projection_id,
                   candidate.desired_realized_projection_id,
                   candidate.desired_graph_revision, candidate.status,
                   candidate.created_at, candidate.payload
            FROM candidate
            JOIN cpk_operation_sessions AS session
              ON session.session_id = candidate.session_id
            JOIN cpk_realized_graph_projections AS base_projection
              ON base_projection.projection_id =
                   candidate.base_realized_projection_id
            JOIN cpk_realized_graph_projections AS desired_projection
              ON desired_projection.projection_id =
                   candidate.desired_realized_projection_id
            WHERE base_projection.workspace_id = session.workspace_id
              AND desired_projection.workspace_id = session.workspace_id
              AND base_projection.source_authored_graph_id =
                    candidate.base_graph_id
              AND desired_projection.source_authored_graph_id =
                    candidate.desired_graph_id
            RETURNING plan_id
            """
        values = (
                record.plan_id,
                record.session_id,
                record.base_graph_id,
                record.desired_graph_id,
                record.base_realized_projection_id,
                record.desired_realized_projection_id,
                record.desired_graph_revision,
                record.status.value,
                encode_postgres_timestamp(record.created_at),
                Jsonb(encode_stored_activity_plan(record.plan, profile=record.derivation_profile,
                    cleanup_proposal=record.cleanup_proposal)),
            )
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            rows = read.query(query, values, records=1, octets=2048, cells=1)
            inserted = rows[0] if rows else None
        else:
            inserted = self._connection.execute(query, values).fetchone()
        if inserted is None:
            raise OperationsRecordError(
                "activity plan record requires complete graph lineage"
            )
        return record

    def overview_plans(
        self, workspace_id: str, desired_graph_id: str,
        desired_realized_projection_id: str, desired_graph_revision: int,
    ) -> tuple[ActivityPlanRecord, ...]:
        """Return at most two eligible plans; ordering never elects a winner."""
        rows = self._connection.execute(
            """
            SELECT plan.plan_id, plan.session_id, plan.base_graph_id,
                   plan.desired_graph_id, plan.base_realized_projection_id,
                   plan.desired_realized_projection_id, plan.desired_graph_revision,
                   plan.status, plan.created_at, plan.payload
            FROM cpk_activity_plans AS plan
            JOIN cpk_operation_sessions AS session
              ON session.session_id = plan.session_id
            WHERE session.workspace_id = %s AND session.status = 'open'
              AND plan.status = 'planned' AND plan.desired_graph_id = %s
              AND plan.desired_realized_projection_id = %s
              AND plan.desired_graph_revision = %s
            ORDER BY plan.created_at, plan.plan_id
            LIMIT 2
            """,
            (workspace_id, desired_graph_id, desired_realized_projection_id,
             desired_graph_revision),
        ).fetchall()
        return tuple(_plan_record(row) for row in rows)

    def overview_pending_approvals(
        self, plan_id: str,
    ) -> tuple[ApprovalRequestRecord, ...]:
        """Bound pending plan approvals without hiding incongruent sessions."""
        rows = self._connection.execute(
            """
            SELECT request.request_id, request.session_id, request.plan_id,
                   request.rotation_id, request.subject_kind,
                   request.subject_payload, request.review_digest,
                   request.requested_by, request.requested_at,
                   request.required_scope, request.max_risk, request.destructive,
                   request.comment, request.idempotency_key, request.intent_fingerprint
            FROM cpk_approval_requests AS request
            WHERE request.plan_id = %s
              AND NOT EXISTS (
                SELECT 1 FROM cpk_approval_decisions AS decision
                WHERE decision.request_id = request.request_id
              )
            ORDER BY request.requested_at, request.request_id
            LIMIT 2
            """,
            (plan_id,),
        ).fetchall()
        return tuple(_approval_request_record(row) for row in rows)

    def get_plan(self, plan_id: str) -> ActivityPlanRecord:
        return self._get_plan(plan_id, for_share=False)

    def get_plan_for_share(self, plan_id: str) -> ActivityPlanRecord:
        """Retain a plan's current status and payload through the caller's UoW."""
        return self._get_plan(plan_id, for_share=True)

    def _get_plan(self, plan_id: str, *, for_share: bool) -> ActivityPlanRecord:
        from .configuration_cleanup_phase_read_bounds import _phase_context
        _phase_context(self._connection)
        from .configuration_evidence import _active_read
        from .configuration_cleanup_read_ceilings import _cleanup_original_limits
        ceilings = _cleanup_original_limits(self._connection, "plan", plan_id)
        if (read := _active_read(self._connection)) is not None:
            from .receiver_execution_scopes import _PLAN, _Transport, _columns, _decode
            if for_share:
                read.query("SELECT 1 FROM cpk_activity_plans WHERE plan_id=%s FOR SHARE",
                    (plan_id,), records=1, octets=1, cells=1)
            rows = _Transport(self._connection, read).read("cpk_activity_plans",
                _columns(_PLAN, json_columns=("payload",), ceilings=ceilings),
                "plan_id=%s", (plan_id,), point=True, phase=("plan", (plan_id,)), immutable_point=True)
            if not rows:
                raise KeyError("missing activity plan")
            record = _plan_record(_decode(rows[0], _PLAN, json_columns=("payload",),
                int_columns=("desired_graph_revision",), time_columns=("created_at",)))
            from .configuration_cleanup_phase_read_bounds import _phase_require
            for side in ("base", "desired"):
                _phase_require(self._connection, "plan", (plan_id,), "graph", (getattr(record, side+"_graph_id"),))
                projection_id = getattr(record, side+"_realized_projection_id")
                if projection_id is not None:
                    _phase_require(self._connection, "plan", (plan_id,), "projection", (projection_id,))
            return record
        lock = "FOR SHARE" if for_share else ""
        row = self._connection.execute(
            f"""
            SELECT plan_id, session_id, base_graph_id, desired_graph_id,
                   base_realized_projection_id, desired_realized_projection_id,
                   desired_graph_revision, status, created_at, payload
            FROM cpk_activity_plans
            WHERE plan_id = %s
            {lock}
            """,
            (plan_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"missing activity plan {plan_id!r}")
        return _plan_record(row)

    def plans_for_session(self, session_id: str) -> tuple[ActivityPlanRecord, ...]:
        rows = self._connection.execute(
            """
            SELECT plan_id, session_id, base_graph_id, desired_graph_id,
                   base_realized_projection_id, desired_realized_projection_id,
                   desired_graph_revision, status, created_at, payload
            FROM cpk_activity_plans
            WHERE session_id = %s
            ORDER BY created_at ASC, plan_id ASC
            """,
            (session_id,),
        ).fetchall()
        return tuple(_plan_record(row) for row in rows)

    def plan_page(self, request: ReadPageRequest) -> ReadPage[ActivityPlanRecord]:
        if request.collection is not ReadCollection.SESSION_PLANS:
            raise ReadPageError("plan page request is incongruent")
        cursor = request.cursor
        seek = ""
        parameters: tuple[object, ...]
        if cursor is None:
            parameters = (request.scope.session_id, request.limit + 1)
        else:
            seek = "AND (created_at, plan_id) > (%s, %s)"
            parameters = (
                request.scope.session_id,
                encode_postgres_cursor_timestamp(cursor.instant),
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            SELECT plan_id, session_id, base_graph_id, desired_graph_id,
                   base_realized_projection_id, desired_realized_projection_id,
                   desired_graph_revision, status, created_at, payload
            FROM cpk_activity_plans
            WHERE session_id = %s
              {seek}
            ORDER BY created_at ASC, plan_id ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        candidates = tuple(
            ReadPageCandidate(
                item=_plan_record(row),
                cursor_after_item=TemporalReadCursor(
                    ReadCollection.SESSION_PLANS,
                    request.scope,
                    decode_postgres_cursor_timestamp(row[8]),
                    row[0],
                ),
            )
            for row in rows
        )
        return ReadPage.from_candidates(request, candidates)

    def add_approval_request(
        self,
        record: ApprovalRequestRecord,
    ) -> ApprovalRequestRecord:
        self._insert_approval(
            """
            INSERT INTO cpk_approval_requests
              (request_id, session_id, plan_id, rotation_id, subject_kind,
               subject_payload, review_digest, requested_by, requested_at,
               required_scope, max_risk, destructive, comment, idempotency_key,
               intent_fingerprint)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                record.request_id,
                record.session_id,
                record.plan_id,
                _rotation_id(record),
                record.subject.kind.value,
                Jsonb(record.subject.descriptor()),
                record.subject.review_digest,
                record.requested_by,
                encode_postgres_timestamp(record.requested_at),
                record.required_scope.value,
                record.max_risk.value,
                record.destructive,
                record.comment,
                record.idempotency_key,
                record.intent_fingerprint,
            ),
        )
        return record

    def get_approval_request(self, request_id: str) -> ApprovalRequestRecord:
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            names = ("request_id", "session_id", "plan_id", "rotation_id", "subject_kind",
                "subject_payload", "review_digest", "requested_by", "requested_at", "required_scope",
                "max_risk", "destructive", "comment", "idempotency_key", "intent_fingerprint")
            columns = tuple((name, "json" if name == "subject_payload" else "time" if name == "requested_at"
                else "bool" if name == "destructive" else "text", 16384) for name in names)
            rows = read.bounded_rows("cpk_approval_requests", columns, "request_id=%s", (request_id,))
            if not rows:
                raise KeyError("missing approval request")
            return _approval_request_record(rows[0])
        row = self._connection.execute(
            """
            SELECT request_id, session_id, plan_id, rotation_id, subject_kind,
                   subject_payload, review_digest, requested_by, requested_at,
                   required_scope, max_risk, destructive, comment,
                   idempotency_key, intent_fingerprint
            FROM cpk_approval_requests
            WHERE request_id = %s
            """,
            (request_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"missing approval request {request_id!r}")
        return _approval_request_record(row)

    def approval_request_for_idempotency(
        self,
        session_id: str,
        idempotency_key: str,
    ) -> ApprovalRequestRecord | None:
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            names = ("request_id", "session_id", "plan_id", "rotation_id", "subject_kind",
                "subject_payload", "review_digest", "requested_by", "requested_at", "required_scope",
                "max_risk", "destructive", "comment", "idempotency_key", "intent_fingerprint")
            columns = tuple((name, "json" if name == "subject_payload" else "time" if name == "requested_at"
                else "bool" if name == "destructive" else "text", 16384) for name in names)
            rows = read.bounded_rows("cpk_approval_requests", columns,
                "session_id=%s AND idempotency_key=%s", (session_id, idempotency_key))
            return _approval_request_record(rows[0]) if rows else None
        row = self._connection.execute(
            """
            SELECT request_id, session_id, plan_id, rotation_id, subject_kind,
                   subject_payload, review_digest, requested_by, requested_at,
                   required_scope, max_risk, destructive, comment,
                   idempotency_key, intent_fingerprint
            FROM cpk_approval_requests
            WHERE session_id = %s AND idempotency_key = %s
            """,
            (session_id, idempotency_key),
        ).fetchone()
        return None if row is None else _approval_request_record(row)

    def approval_requests_for_session(
        self,
        session_id: str,
    ) -> tuple[ApprovalRequestRecord, ...]:
        rows = self._connection.execute(
            """
            SELECT request_id, session_id, plan_id, rotation_id, subject_kind,
                   subject_payload, review_digest, requested_by, requested_at,
                   required_scope, max_risk, destructive, comment,
                   idempotency_key, intent_fingerprint
            FROM cpk_approval_requests
            WHERE session_id = %s
            ORDER BY requested_at ASC, request_id ASC
            """,
            (session_id,),
        ).fetchall()
        return tuple(_approval_request_record(row) for row in rows)

    def approval_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[_ApprovalReadProjection]:
        if request.collection is not ReadCollection.SESSION_APPROVALS:
            raise ReadPageError("approval page request is incongruent")
        return self._approval_projection_page(request, pending_only=False)

    def pending_approval_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[_ApprovalReadProjection]:
        if request.collection is not ReadCollection.PENDING_APPROVALS:
            raise ReadPageError("pending approval page request is incongruent")
        return self._approval_projection_page(request, pending_only=True)

    def _approval_projection_page(
        self,
        request: ReadPageRequest,
        *,
        pending_only: bool,
    ) -> ReadPage[_ApprovalReadProjection]:
        cursor = request.cursor
        seek = ""
        parent = (
            "session.workspace_id = %s"
            if pending_only
            else "request.session_id = %s"
        )
        pending = "AND decision.request_id IS NULL" if pending_only else ""
        parent_id = (
            request.scope.workspace_id if pending_only else request.scope.session_id
        )
        parameters: tuple[object, ...]
        if cursor is None:
            parameters = (parent_id, request.limit + 1)
        else:
            seek = "AND (request.requested_at, request.request_id) > (%s, %s)"
            parameters = (
                parent_id,
                encode_postgres_cursor_timestamp(cursor.instant),
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            SELECT request.request_id, request.session_id, request.plan_id,
                   request.rotation_id, request.subject_kind,
                   request.subject_payload, request.review_digest,
                   request.requested_by, request.requested_at,
                   request.required_scope, request.max_risk, request.destructive,
                   request.comment, request.idempotency_key,
                   request.intent_fingerprint,
                   decision.decision_id, decision.request_id, decision.actor_id,
                   decision.decision, decision.scope, decision.decided_at,
                   decision.comment, decision.idempotency_key,
                   decision.intent_fingerprint
            FROM cpk_approval_requests AS request
            JOIN cpk_operation_sessions AS session
              ON session.session_id = request.session_id
            LEFT JOIN cpk_approval_decisions AS decision
              ON decision.request_id = request.request_id
            WHERE {parent}
              {pending}
              {seek}
            ORDER BY request.requested_at ASC, request.request_id ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        candidates = tuple(
            ReadPageCandidate(
                item=_approval_read_projection(row),
                cursor_after_item=TemporalReadCursor(
                    request.collection,
                    request.scope,
                    decode_postgres_cursor_timestamp(row[8]),
                    row[0],
                ),
            )
            for row in rows
        )
        return ReadPage.from_candidates(request, candidates)

    def approval_request_for_rotation(
        self,
        rotation_id: str,
    ) -> ApprovalRequestRecord | None:
        row = self._connection.execute(
            """
            SELECT request_id, session_id, plan_id, rotation_id, subject_kind,
                   subject_payload, review_digest, requested_by, requested_at,
                   required_scope, max_risk, destructive, comment,
                   idempotency_key, intent_fingerprint
            FROM cpk_approval_requests
            WHERE rotation_id = %s
            """,
            (rotation_id,),
        ).fetchone()
        return None if row is None else _approval_request_record(row)

    def add_approval_decision(
        self,
        record: ApprovalDecisionRecord,
    ) -> ApprovalDecisionRecord:
        self._insert_approval(
            """
            INSERT INTO cpk_approval_decisions
              (decision_id, request_id, actor_id, decision, scope, decided_at,
               comment, idempotency_key, intent_fingerprint)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                record.decision_id,
                record.request_id,
                record.actor_id,
                record.decision.value,
                record.scope.value,
                encode_postgres_timestamp(record.decided_at),
                record.comment,
                record.idempotency_key,
                record.intent_fingerprint,
            ),
        )
        return record

    def _insert_approval(self, query, values):
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            read.query(query + " RETURNING 1", values, records=1, octets=1, cells=1)
        else:
            self._connection.execute(query, values)

    def approval_decision_for_request(
        self,
        request_id: str,
    ) -> ApprovalDecisionRecord | None:
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            names = ("decision_id", "request_id", "actor_id", "decision", "scope", "decided_at",
                "comment", "idempotency_key", "intent_fingerprint")
            columns = tuple((name, "time" if name == "decided_at" else "text", 16384) for name in names)
            rows = read.bounded_rows("cpk_approval_decisions", columns, "request_id=%s", (request_id,))
            return _approval_decision_record(rows[0]) if rows else None
        row = self._connection.execute(
            """
            SELECT decision_id, request_id, actor_id, decision, scope, decided_at,
                   comment, idempotency_key, intent_fingerprint
            FROM cpk_approval_decisions
            WHERE request_id = %s
            """,
            (request_id,),
        ).fetchone()
        return None if row is None else _approval_decision_record(row)

    def approval_decision_for_idempotency(
        self,
        request_id: str,
        idempotency_key: str,
    ) -> ApprovalDecisionRecord | None:
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            names = ("decision_id", "request_id", "actor_id", "decision", "scope", "decided_at",
                "comment", "idempotency_key", "intent_fingerprint")
            columns = tuple((name, "time" if name == "decided_at" else "text", 16384) for name in names)
            rows = read.bounded_rows("cpk_approval_decisions", columns,
                "request_id=%s AND idempotency_key=%s", (request_id, idempotency_key))
            return _approval_decision_record(rows[0]) if rows else None
        row = self._connection.execute(
            """
            SELECT decision_id, request_id, actor_id, decision, scope, decided_at,
                   comment, idempotency_key, intent_fingerprint
            FROM cpk_approval_decisions
            WHERE request_id = %s AND idempotency_key = %s
            """,
            (request_id, idempotency_key),
        ).fetchone()
        return None if row is None else _approval_decision_record(row)


@dataclass(frozen=True, slots=True)
class _ApprovalReadProjection:
    request: ApprovalRequestRecord
    decision: ApprovalDecisionRecord | None


def _approval_read_projection(row: tuple[Any, ...]) -> _ApprovalReadProjection:
    decision = None if row[15] is None else _approval_decision_record(row[15:24])
    return _ApprovalReadProjection(_approval_request_record(row[:15]), decision)


def _session_record(row: tuple[Any, ...]) -> OperationSessionRecord:
    return OperationSessionRecord(
        session_id=row[0],
        workspace_id=row[1],
        actor_id=row[2],
        title=row[3],
        status=OperationSessionStatus(row[4]),
        created_at=decode_postgres_timestamp(row[5]),
        closed_at=_decode_optional_timestamp(row[6]),
        metadata=row[7],
        idempotency_key=row[8],
        intent_fingerprint=row[9],
    )


def _action_record(row: tuple[Any, ...]) -> OperationActionRecord:
    return OperationActionRecord(
        action_id=row[0],
        session_id=row[1],
        ordinal=row[2],
        action_type=_action_kind(row[3]),
        actor_id=row[4],
        payload=row[5],
        created_at=decode_postgres_timestamp(row[6]),
        idempotency_key=row[7],
        intent_fingerprint=row[8],
    )


def _plan_record(row: tuple[Any, ...]) -> ActivityPlanRecord:
    stored = decode_stored_activity_plan_record(row[9])
    return ActivityPlanRecord(
        plan_id=row[0],
        session_id=row[1],
        base_graph_id=row[2],
        desired_graph_id=row[3],
        base_realized_projection_id=row[4],
        desired_realized_projection_id=row[5],
        desired_graph_revision=row[6],
        status=ActivityPlanStatus(row[7]),
        created_at=decode_postgres_timestamp(row[8]),
        plan=stored.plan,
        derivation_profile=stored.profile,
        cleanup_proposal=stored.cleanup_proposal,
    )


def _approval_request_record(row: tuple[Any, ...]) -> ApprovalRequestRecord:
    subject = approval_subject_from_descriptor(row[5])
    if subject.kind.value != row[4] or subject.review_digest != row[6]:
        raise ValueError("approval subject persistence is inconsistent")
    if isinstance(subject, ActivityPlanApprovalSubject):
        if row[2] != subject.plan_id or row[3] is not None:
            raise ValueError("activity-plan approval identity is inconsistent")
    elif isinstance(subject, GatewayKeyRotationApprovalSubject):
        if row[2] is not None or row[3] != subject.rotation_id:
            raise ValueError("rotation approval identity is inconsistent")
    return ApprovalRequestRecord(
        request_id=row[0],
        session_id=row[1],
        subject=subject,
        requested_by=row[7],
        requested_at=decode_postgres_timestamp(row[8]),
        required_scope=PolicyScope(row[9]),
        max_risk=RiskLevel(row[10]),
        destructive=row[11],
        comment=row[12],
        idempotency_key=row[13],
        intent_fingerprint=row[14],
    )


def _rotation_id(record: ApprovalRequestRecord) -> str | None:
    if isinstance(record.subject, GatewayKeyRotationApprovalSubject):
        return record.subject.rotation_id
    return None


def _approval_decision_record(row: tuple[Any, ...]) -> ApprovalDecisionRecord:
    return ApprovalDecisionRecord(
        decision_id=row[0],
        request_id=row[1],
        actor_id=row[2],
        decision=ApprovalDecisionKind(row[3]),
        scope=PolicyScope(row[4]),
        decided_at=decode_postgres_timestamp(row[5]),
        comment=row[6],
        idempotency_key=row[7],
        intent_fingerprint=row[8],
    )


def _action_kind(value: str) -> OperatorCommandKind | LifecycleOperationKind:
    try:
        return OperatorCommandKind(value)
    except ValueError:
        return LifecycleOperationKind(value)


def _encode_optional_timestamp(value: str | None) -> object:
    return None if value is None else encode_postgres_timestamp(value)


def _decode_optional_timestamp(value: object) -> str | None:
    return None if value is None else decode_postgres_timestamp(value)
