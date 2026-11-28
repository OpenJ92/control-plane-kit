"""Postgres store for workspace-scoped runtime authorities."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from psycopg.types.json import Jsonb

from control_plane_kit_core.runtime_authority import (
    RuntimeAuthorityAccessDelivery,
    RuntimeAuthorityAccessDeliveryCodec,
    RuntimeAuthorityReference,
)
from control_plane_kit_core.types import RuntimeKind
from control_plane_kit_operations.postgres.schema import PostgresConnection
from control_plane_kit_operations.postgres.temporal import (
    decode_postgres_timestamp,
    encode_postgres_timestamp,
)
from control_plane_kit_operations.read_pages import (
    IdentityReadCursor,
    ReadCollection,
    ReadPage,
    ReadPageCandidate,
    ReadPageError,
    ReadPageRequest,
)
from control_plane_kit_operations.runtime_authorities import (
    DockerRuntimeAuthority,
    DockerRuntimeAuthorityCodec,
    RegisteredRuntimeAuthorityDelivery,
    RegisteredRuntimeAuthorityDeliveryStatus,
    RegisteredRuntimeAuthority,
    RegisteredRuntimeAuthorityStatus,
    RuntimeAuthorityKind,
    RuntimeAuthorityNotFound,
    RuntimeAuthorityRegistrationConflict,
    RuntimeAuthorityRegistrationError,
    _validate_identifier,
)


_LOOKUP_ERROR = "runtime authority lookup is invalid"
_ROW_ERROR = "registered runtime authority row is invalid"

_HISTORICAL_COLUMNS = (("registration_id", 2048), ("workspace_id", 2048),
    ("authority_ref", 2048), ("runtime_kind", 64), ("authority", 65536),
    ("admitted_by", 2048), ("admitted_at", None), ("status", 64), ("metadata", 16384))
_HISTORICAL_SELECT = "SELECT " + ",".join(
    name if limit is None else
    f"CASE WHEN octet_length({name}::text)<={limit} THEN {name} END"
    for name, limit in _HISTORICAL_COLUMNS) + " FROM cpk_runtime_authorities "


class RuntimeAuthorityStore:
    """Persist runtime authorities admitted into one workspace."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def register(
        self,
        *,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
        runtime_kind: RuntimeKind,
        authority: DockerRuntimeAuthority,
        admitted_by: str,
        admitted_at: str,
    ) -> RegisteredRuntimeAuthority:
        candidate = RegisteredRuntimeAuthority.from_authority(
            workspace_id=workspace_id,
            authority_ref=authority_ref,
            runtime_kind=runtime_kind,
            authority=authority,
            admitted_by=admitted_by,
            admitted_at=admitted_at,
        )
        encoded_admitted_at = encode_postgres_timestamp(candidate.admitted_at)
        existing = self._get_active_by_ref(workspace_id, authority_ref)
        if existing is not None:
            if (
                existing.runtime_kind == candidate.runtime_kind
                and existing.authority == candidate.authority
            ):
                return existing
            raise RuntimeAuthorityRegistrationConflict(
                "registered runtime authority replacement requires explicit replacement policy"
            )

        self._connection.execute(
            """
            INSERT INTO cpk_runtime_authorities (
              registration_id,
              workspace_id,
              authority_ref,
              runtime_kind,
              authority_kind,
              authority,
              credential_references,
              admitted_by,
              admitted_at,
              status,
              metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '{}'::jsonb)
            """,
            (
                candidate.registration_id,
                candidate.workspace_id,
                candidate.authority_ref.reference_id,
                candidate.runtime_kind.value,
                candidate.authority_kind.value,
                Jsonb(DockerRuntimeAuthorityCodec().encode(candidate.authority)),
                Jsonb(_credential_references(candidate)),
                candidate.admitted_by,
                encoded_admitted_at,
                candidate.status.value,
            ),
        )
        return candidate

    def get(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> RegisteredRuntimeAuthority:
        row = self._connection.execute(
            """
            SELECT
              registration_id,
              workspace_id,
              authority_ref,
              runtime_kind,
              authority,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_runtime_authorities
            WHERE workspace_id = %s
              AND authority_ref = %s
            ORDER BY
              CASE status WHEN 'active' THEN 0 ELSE 1 END,
              admitted_at DESC,
              registration_id DESC
            LIMIT 1
            """,
            (workspace_id, authority_ref.reference_id),
        ).fetchone()
        if row is None:
            raise RuntimeAuthorityNotFound("registered runtime authority was not found")
        return _row_to_authority(row)

    def _configuration_authority(self, workspace_id, reference, read):
        columns = (("registration_id", "text", 2048), ("workspace_id", "text", 2048),
            ("authority_ref", "text", 2048), ("runtime_kind", "text", 64),
            ("authority", "json", 65536), ("admitted_by", "text", 2048),
            ("admitted_at", "time", 64), ("status", "text", 64), ("metadata", "json", 16384))
        rows = read.bounded_rows("cpk_runtime_authorities", columns,
            "workspace_id=%s AND authority_ref=%s AND status='active'", (workspace_id, reference.reference_id))
        if not rows:
            raise RuntimeAuthorityNotFound("registered runtime authority is unavailable")
        value = _row_to_authority(rows[0])
        if value.workspace_id != workspace_id or value.authority_ref != reference:
            raise RuntimeAuthorityNotFound("registered runtime authority is unavailable")
        return value

    def get_active_for_update(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> RegisteredRuntimeAuthority:
        invalid = (
            type(workspace_id) is not str
            or not workspace_id
            or len(workspace_id) > 512
            or any(ord(character) < 32 for character in workspace_id)
            or type(authority_ref) is not RuntimeAuthorityReference
        )
        admitted_reference = None
        if not invalid:
            reference_id = authority_ref.reference_id
            invalid = type(reference_id) is not str
        if not invalid:
            try:
                admitted_reference = RuntimeAuthorityReference(reference_id)
            except ValueError:
                invalid = True
        if invalid:
            raise RuntimeAuthorityRegistrationError(_LOOKUP_ERROR) from None
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            read.query("SELECT 1 FROM cpk_runtime_authorities WHERE workspace_id=%s AND authority_ref=%s "
                "AND status='active' FOR UPDATE", (workspace_id, admitted_reference.reference_id),
                records=1, octets=1, cells=1)
            return self._configuration_authority(workspace_id, admitted_reference, read)
        rows = self._connection.execute(
            """
            SELECT
              registration_id,
              workspace_id,
              authority_ref,
              runtime_kind,
              authority,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_runtime_authorities
            WHERE workspace_id = %s
              AND authority_ref = %s
              AND status = 'active'
            FOR UPDATE
            """,
            (workspace_id, admitted_reference.reference_id),
        ).fetchall()
        if not rows:
            raise RuntimeAuthorityNotFound(
                "registered runtime authority was not found"
            ) from None
        if len(rows) != 1:
            raise RuntimeAuthorityRegistrationError(_ROW_ERROR) from None
        row = rows[0]
        if type(row) is not tuple or len(row) != 9:
            raise RuntimeAuthorityRegistrationError(_ROW_ERROR) from None
        invalid = False
        try:
            candidate = _row_to_authority(row)
        except ValueError:
            invalid = True
        if invalid:
            raise RuntimeAuthorityRegistrationError(_ROW_ERROR) from None
        return candidate

    def list_active(self, workspace_id: str) -> tuple[RegisteredRuntimeAuthority, ...]:
        rows = self._connection.execute(
            """
            SELECT
              registration_id,
              workspace_id,
              authority_ref,
              runtime_kind,
              authority,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_runtime_authorities
            WHERE workspace_id = %s
              AND status = 'active'
            ORDER BY authority_ref
            """,
            (workspace_id,),
        ).fetchall()
        return tuple(_row_to_authority(row) for row in rows)

    def active_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[RegisteredRuntimeAuthority]:
        if request.collection is not ReadCollection.RUNTIME_AUTHORITIES:
            raise ReadPageError("runtime authority page request is incongruent")
        cursor = request.cursor
        seek = ""
        if cursor is None:
            parameters: tuple[object, ...] = (
                request.scope.workspace_id,
                request.limit + 1,
            )
        else:
            seek = "AND authority_ref > %s"
            parameters = (
                request.scope.workspace_id,
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            SELECT registration_id, workspace_id, authority_ref, runtime_kind,
                   authority, admitted_by, admitted_at, status, metadata
            FROM cpk_runtime_authorities
            WHERE workspace_id = %s
              AND status = 'active'
              {seek}
            ORDER BY authority_ref ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        return ReadPage.from_candidates(
            request,
            tuple(
                ReadPageCandidate(
                    _row_to_authority(row),
                    IdentityReadCursor(
                        ReadCollection.RUNTIME_AUTHORITIES,
                        request.scope,
                        row[2],
                    ),
                )
                for row in rows
            ),
        )

    def get_registration(self, workspace_id, authority_ref, registration_id):
        """Read one retained identity without current selection or row locking."""
        return self._registration(workspace_id, authority_ref, registration_id, for_update=False)

    def get_registration_for_update(self, workspace_id, authority_ref, registration_id):
        """Lock one retained identity, including revoked rows used by exact replay."""
        return self._registration(workspace_id, authority_ref, registration_id, for_update=True)

    def _registration(self, workspace_id, authority_ref, registration_id, *, for_update):
        _validate_identifier(workspace_id, "workspace_id")
        _validate_identifier(registration_id, "registration_id")
        if not isinstance(authority_ref, RuntimeAuthorityReference):
            raise RuntimeAuthorityRegistrationError(_LOOKUP_ERROR)
        from .configuration_evidence import _active_read
        if (read := _active_read(self._connection)) is not None:
            where = "registration_id=%s AND workspace_id=%s AND authority_ref=%s"
            parameters = (registration_id, workspace_id, authority_ref.reference_id)
            if for_update:
                read.query("SELECT 1 FROM cpk_runtime_authorities WHERE " + where + " FOR UPDATE",
                    parameters, records=1, octets=1, cells=1)
            columns = tuple((name, "json" if name in ("authority", "metadata")
                else "time" if name == "admitted_at" else "text", 64 if limit is None else limit)
                for name, limit in _HISTORICAL_COLUMNS)
            rows = read.bounded_rows("cpk_runtime_authorities", columns, where, parameters)
            if not rows:
                raise RuntimeAuthorityNotFound("registered runtime authority was not found")
            return _row_to_authority(rows[0])
        selection = ("SELECT registration_id,workspace_id,authority_ref,runtime_kind,authority,admitted_by,"
            "admitted_at,status,metadata FROM cpk_runtime_authorities " if for_update else _HISTORICAL_SELECT)
        row = self._connection.execute(selection
            + "WHERE registration_id=%s AND workspace_id=%s AND authority_ref=%s"
            + (" FOR UPDATE" if for_update else ""),
            (registration_id, workspace_id, authority_ref.reference_id),
        ).fetchone()
        if row is None:
            raise RuntimeAuthorityNotFound("registered runtime authority was not found")
        if not for_update and (type(row) is not tuple or len(row) != 9 or any(value is None for value in row)):
            raise RuntimeAuthorityRegistrationError(_ROW_ERROR)
        return _row_to_authority(row)

    def revoke(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> RegisteredRuntimeAuthority:
        observed = self.get(workspace_id, authority_ref)
        current = self.get_registration_for_update(workspace_id, authority_ref, observed.registration_id)
        if current.status is RegisteredRuntimeAuthorityStatus.REVOKED:
            return current
        self._connection.execute(
            """
            UPDATE cpk_runtime_authorities
            SET status = 'revoked'
            WHERE registration_id = %s
              AND status = 'active'
            """,
            (current.registration_id,),
        )
        # Same owner transaction and authority-before-assignment lock order.
        # Preserve the original registration lifecycle and separate delivery owner.
        from .managed_runtime_assignment_store import ManagedRuntimeAssignmentStore
        ManagedRuntimeAssignmentStore(self._connection).invalidate_authority(current)
        return replace(current, status=RegisteredRuntimeAuthorityStatus.REVOKED)

    def _get_active_by_ref(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> RegisteredRuntimeAuthority | None:
        row = self._connection.execute(
            """
            SELECT
              registration_id,
              workspace_id,
              authority_ref,
              runtime_kind,
              authority,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_runtime_authorities
            WHERE workspace_id = %s
              AND authority_ref = %s
              AND status = 'active'
            """,
            (workspace_id, authority_ref.reference_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_authority(row)


def _row_to_authority(row: tuple[Any, ...]) -> RegisteredRuntimeAuthority:
    return RegisteredRuntimeAuthority(
        registration_id=row[0],
        workspace_id=row[1],
        authority_ref=RuntimeAuthorityReference(row[2]),
        runtime_kind=RuntimeKind(row[3]),
        authority=DockerRuntimeAuthorityCodec().decode(row[4]),
        admitted_by=row[5],
        admitted_at=decode_postgres_timestamp(row[6]),
        status=RegisteredRuntimeAuthorityStatus(row[7]),
        metadata=row[8],
    )


def _credential_references(authority: RegisteredRuntimeAuthority) -> dict[str, object]:
    if authority.authority_kind is RuntimeAuthorityKind.LOCAL_DOCKER_SOCKET:
        return {}
    descriptor = authority.authority.descriptor()
    references = descriptor.get("credential_references")
    if not isinstance(references, dict):
        return {}
    return dict(references)


class RuntimeAuthorityDeliveryStore:
    """Persist admitted process access delivery for runtime authorities."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def register(
        self,
        *,
        workspace_id: str,
        delivery: RuntimeAuthorityAccessDelivery,
        admitted_by: str,
        admitted_at: str,
    ) -> RegisteredRuntimeAuthorityDelivery:
        candidate = RegisteredRuntimeAuthorityDelivery.from_delivery(
            workspace_id=workspace_id,
            delivery=delivery,
            admitted_by=admitted_by,
            admitted_at=admitted_at,
        )
        encoded_admitted_at = encode_postgres_timestamp(candidate.admitted_at)
        self._require_active_authority(workspace_id, delivery.authority_ref)
        existing = self._get_active_by_ref(workspace_id, delivery.authority_ref)
        if existing is not None:
            if existing.delivery == candidate.delivery:
                return existing
            raise RuntimeAuthorityRegistrationConflict(
                "registered runtime authority delivery replacement requires explicit replacement policy"
            )

        self._connection.execute(
            """
            INSERT INTO cpk_runtime_authority_deliveries (
              delivery_id,
              workspace_id,
              authority_ref,
              delivery_kind,
              delivery,
              secret_references,
              admitted_by,
              admitted_at,
              status,
              metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '{}'::jsonb)
            """,
            (
                candidate.delivery_id,
                candidate.workspace_id,
                candidate.authority_ref.reference_id,
                candidate.delivery.delivery_kind.value,
                Jsonb(RuntimeAuthorityAccessDeliveryCodec().encode(delivery)),
                Jsonb(_delivery_secret_references(candidate)),
                candidate.admitted_by,
                encoded_admitted_at,
                candidate.status.value,
            ),
        )
        return candidate

    def get(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> RegisteredRuntimeAuthorityDelivery:
        row = self._connection.execute(
            """
            SELECT
              delivery_id,
              workspace_id,
              delivery,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_runtime_authority_deliveries
            WHERE workspace_id = %s
              AND authority_ref = %s
            ORDER BY
              CASE status WHEN 'active' THEN 0 ELSE 1 END,
              admitted_at DESC,
              delivery_id DESC
            LIMIT 1
            """,
            (workspace_id, authority_ref.reference_id),
        ).fetchone()
        if row is None:
            raise RuntimeAuthorityNotFound(
                "registered runtime authority delivery was not found"
            )
        return _row_to_delivery(row)

    def _configuration_delivery(self, workspace_id, reference, read):
        columns = (("delivery_id", "text", 2048), ("workspace_id", "text", 2048),
            ("delivery", "json", 65536), ("admitted_by", "text", 2048),
            ("admitted_at", "time", 64), ("status", "text", 64), ("metadata", "json", 16384))
        rows = read.bounded_rows("cpk_runtime_authority_deliveries", columns,
            "workspace_id=%s AND authority_ref=%s AND status='active'", (workspace_id, reference.reference_id))
        if not rows:
            raise RuntimeAuthorityNotFound("registered runtime authority delivery is unavailable")
        value = _row_to_delivery(rows[0])
        if value.workspace_id != workspace_id or value.authority_ref != reference:
            raise RuntimeAuthorityNotFound("registered runtime authority delivery is unavailable")
        return value

    def list_active(
        self,
        workspace_id: str,
    ) -> tuple[RegisteredRuntimeAuthorityDelivery, ...]:
        rows = self._connection.execute(
            """
            SELECT
              delivery_id,
              workspace_id,
              delivery,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_runtime_authority_deliveries
            WHERE workspace_id = %s
              AND status = 'active'
            ORDER BY authority_ref
            """,
            (workspace_id,),
        ).fetchall()
        return tuple(_row_to_delivery(row) for row in rows)

    def active_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[RegisteredRuntimeAuthorityDelivery]:
        if request.collection is not ReadCollection.RUNTIME_AUTHORITY_DELIVERIES:
            raise ReadPageError("runtime delivery page request is incongruent")
        cursor = request.cursor
        seek = ""
        if cursor is None:
            parameters: tuple[object, ...] = (
                request.scope.workspace_id,
                request.limit + 1,
            )
        else:
            seek = "AND authority_ref > %s"
            parameters = (
                request.scope.workspace_id,
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            SELECT delivery_id, workspace_id, delivery, admitted_by,
                   admitted_at, status, metadata, authority_ref
            FROM cpk_runtime_authority_deliveries
            WHERE workspace_id = %s
              AND status = 'active'
              {seek}
            ORDER BY authority_ref ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        return ReadPage.from_candidates(
            request,
            tuple(
                ReadPageCandidate(
                    _row_to_delivery(row[:7]),
                    IdentityReadCursor(
                        ReadCollection.RUNTIME_AUTHORITY_DELIVERIES,
                        request.scope,
                        row[7],
                    ),
                )
                for row in rows
            ),
        )

    def revoke(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> RegisteredRuntimeAuthorityDelivery:
        current = self.get(workspace_id, authority_ref)
        if current.status is RegisteredRuntimeAuthorityDeliveryStatus.REVOKED:
            return current
        self._connection.execute(
            """
            UPDATE cpk_runtime_authority_deliveries
            SET status = 'revoked'
            WHERE workspace_id = %s
              AND authority_ref = %s
              AND status = 'active'
            """,
            (workspace_id, authority_ref.reference_id),
        )
        return self.get(workspace_id, authority_ref)

    def require_active_for_update(self, workspace_id: str, delivery: RuntimeAuthorityAccessDelivery) -> None:
        """Fence the approved access delivery by its exact immutable declaration."""
        from .configuration_evidence import _active_read
        query = ("SELECT 1 FROM cpk_runtime_authority_deliveries WHERE workspace_id=%s AND authority_ref=%s "
            "AND delivery=%s AND status='active' FOR UPDATE")
        parameters = (workspace_id, delivery.authority_ref.reference_id, Jsonb(delivery.descriptor()))
        read = _active_read(self._connection)
        rows = (self._connection.execute(query, parameters).fetchall() if read is None
            else read.query(query, parameters, records=1, octets=1, cells=1))
        if len(rows) != 1:
            raise RuntimeAuthorityNotFound("active runtime authority delivery is unavailable")

    def _get_active_by_ref(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> RegisteredRuntimeAuthorityDelivery | None:
        row = self._connection.execute(
            """
            SELECT
              delivery_id,
              workspace_id,
              delivery,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_runtime_authority_deliveries
            WHERE workspace_id = %s
              AND authority_ref = %s
              AND status = 'active'
            """,
            (workspace_id, authority_ref.reference_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_delivery(row)

    def _require_active_authority(
        self,
        workspace_id: str,
        authority_ref: RuntimeAuthorityReference,
    ) -> None:
        row = self._connection.execute(
            """
            SELECT 1
            FROM cpk_runtime_authorities
            WHERE workspace_id = %s
              AND authority_ref = %s
              AND status = 'active'
            """,
            (workspace_id, authority_ref.reference_id),
        ).fetchone()
        if row is None:
            raise RuntimeAuthorityNotFound(
                "runtime authority delivery requires an active registered authority"
            )


def _row_to_delivery(row: tuple[Any, ...]) -> RegisteredRuntimeAuthorityDelivery:
    return RegisteredRuntimeAuthorityDelivery(
        delivery_id=row[0],
        workspace_id=row[1],
        delivery=RuntimeAuthorityAccessDeliveryCodec().decode(row[2]),
        admitted_by=row[3],
        admitted_at=decode_postgres_timestamp(row[4]),
        status=RegisteredRuntimeAuthorityDeliveryStatus(row[5]),
        metadata=row[6],
    )


def _delivery_secret_references(
    delivery: RegisteredRuntimeAuthorityDelivery,
) -> list[dict[str, object]]:
    return [value.descriptor() for value in delivery.delivery.secret_references]
