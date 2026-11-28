"""Postgres store for workspace-scoped OCI pull authority references."""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from control_plane_kit_core.runtime_effects import (
    ImagePullAuthority,
    ImagePullAuthorityCodec,
)
from control_plane_kit_operations.postgres.schema import PostgresConnection
from control_plane_kit_operations.postgres.temporal import (
    decode_postgres_timestamp,
    encode_postgres_timestamp,
)
from control_plane_kit_operations.products import (
    ProductRegistrationConflict,
    ProductRegistrationNotFound,
    RegisteredImagePullAuthority,
    RegisteredImagePullAuthorityStatus,
)


_ACTIVE_IMAGE_SCOPE = (
    "workspace_id=%s AND registry=%s AND status='active' AND "
    "(repository IS NULL OR repository=%s OR left(%s,length(repository)+1)=repository||'/')"
)


class ImagePullAuthorityStore:
    """Persist pull authority admitted into one workspace's operational truth."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def register(
        self,
        *,
        workspace_id: str,
        authority: ImagePullAuthority,
        admitted_by: str,
        admitted_at: str,
    ) -> RegisteredImagePullAuthority:
        candidate = RegisteredImagePullAuthority.from_authority(
            workspace_id=workspace_id,
            authority=authority,
            admitted_by=admitted_by,
            admitted_at=admitted_at,
        )
        encoded_admitted_at = encode_postgres_timestamp(candidate.admitted_at)
        existing = self._get_by_id(workspace_id, candidate.authority_id)
        if existing is not None:
            return existing

        active_conflict = self._active_with_scope(workspace_id, authority)
        if active_conflict is not None:
            raise ProductRegistrationConflict(
                "registered image pull authority replacement requires explicit replacement policy"
            )

        self._connection.execute(
            """
            INSERT INTO cpk_image_pull_authorities (
              authority_id,
              workspace_id,
              authority,
              registry,
              repository,
              credential_reference,
              admitted_by,
              admitted_at,
              status,
              metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '{}'::jsonb)
            """,
            (
                candidate.authority_id,
                candidate.workspace_id,
                Jsonb(ImagePullAuthorityCodec().encode(candidate.authority)),
                candidate.authority.registry,
                candidate.authority.repository,
                candidate.authority.credential_reference.reference_id,
                candidate.admitted_by,
                encoded_admitted_at,
                candidate.status.value,
            ),
        )
        return candidate

    def get(
        self,
        workspace_id: str,
        authority_id: str,
    ) -> RegisteredImagePullAuthority:
        authority = self._get_by_id(workspace_id, authority_id)
        if authority is None:
            raise ProductRegistrationNotFound(
                "registered image pull authority was not found"
            )
        return authority

    def list_active(self, workspace_id: str) -> tuple[RegisteredImagePullAuthority, ...]:
        rows = self._connection.execute(
            """
            SELECT
              authority_id,
              workspace_id,
              authority,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_image_pull_authorities
            WHERE workspace_id = %s
              AND status = 'active'
            ORDER BY registry, repository NULLS FIRST, authority_id
            """,
            (workspace_id,),
        ).fetchall()
        return tuple(_row_to_authority(row) for row in rows)

    def revoke(
        self,
        workspace_id: str,
        authority_id: str,
    ) -> RegisteredImagePullAuthority:
        current = self.get(workspace_id, authority_id)
        if current.status is RegisteredImagePullAuthorityStatus.REVOKED:
            return current
        self._connection.execute(
            """
            UPDATE cpk_image_pull_authorities
            SET status = 'revoked'
            WHERE workspace_id = %s
              AND authority_id = %s
            """,
            (workspace_id, authority_id),
        )
        return self.get(workspace_id, authority_id)

    def has_active_for_image(self, workspace_id, image) -> bool:
        """Check the target registry/repository scope without fetching credential references."""
        from .configuration_evidence import _active_read
        query = "SELECT EXISTS (SELECT 1 FROM cpk_image_pull_authorities WHERE " + _ACTIVE_IMAGE_SCOPE + ")"
        params = (workspace_id, image.registry, image.repository, image.repository)
        read = _active_read(self._connection)
        if read is None:
            return self._connection.execute(query, params).fetchone()[0]
        return read.query(query, params, records=1, octets=1, cells=1)[0][0]

    def _configuration_image_authorities(self, workspace_id, image, read):
        # OCI repository syntax admits at most 128 nonempty components within
        # 255 characters. One active row per exact scope plus the registry row
        # therefore has a domain-derived upper bound of 129; 130 is a sentinel.
        columns = (("authority_id", "text", 2048), ("workspace_id", "text", 2048),
            ("authority", "json", 16384), ("admitted_by", "text", 2048),
            ("admitted_at", "time", 64), ("status", "text", 64), ("metadata", "json", 16384))
        rows = read.bounded_rows("cpk_image_pull_authorities", columns,
            _ACTIVE_IMAGE_SCOPE, (workspace_id, image.registry, image.repository, image.repository), maximum=129,
            order="repository NULLS FIRST,authority_id", point=False)
        authorities = tuple(_row_to_authority(row) for row in rows)
        if any(value.workspace_id != workspace_id or value.status is not RegisteredImagePullAuthorityStatus.ACTIVE
                or not value.authority.permits(image) for value in authorities):
            raise ProductRegistrationConflict("image pull authority selection is invalid")
        return authorities

    def _get_by_id(
        self,
        workspace_id: str,
        authority_id: str,
    ) -> RegisteredImagePullAuthority | None:
        row = self._connection.execute(
            """
            SELECT
              authority_id,
              workspace_id,
              authority,
              admitted_by,
              admitted_at,
              status,
              metadata
            FROM cpk_image_pull_authorities
            WHERE workspace_id = %s
              AND authority_id = %s
            """,
            (workspace_id, authority_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_authority(row)

    def _active_with_scope(
        self,
        workspace_id: str,
        authority: ImagePullAuthority,
    ) -> RegisteredImagePullAuthority | None:
        for registered in self.list_active(workspace_id):
            if (
                registered.authority.registry == authority.registry
                and registered.authority.repository == authority.repository
            ):
                return registered
        return None


def _row_to_authority(row: tuple[Any, ...]) -> RegisteredImagePullAuthority:
    return RegisteredImagePullAuthority(
        authority_id=row[0],
        workspace_id=row[1],
        authority=ImagePullAuthorityCodec().decode(row[2]),
        admitted_by=row[3],
        admitted_at=decode_postgres_timestamp(row[4]),
        status=RegisteredImagePullAuthorityStatus(row[5]),
        metadata=row[6],
    )
