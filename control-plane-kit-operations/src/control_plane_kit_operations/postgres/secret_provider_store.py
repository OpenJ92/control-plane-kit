"""Postgres stores for admitted secret providers and provider handles."""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from control_plane_kit_core.secrets import (
    SecretProviderEndpointReference,
    SecretProviderId,
    SecretReference,
    SecretUseIntent,
)
from control_plane_kit_core.secret_selections import SecretVersionSelection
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
from control_plane_kit_operations.secret_providers import (
    AuthorizedSecretUse,
    AuthorizedSecretVersionUse,
    validate_authorized_secret_use,
    SecretProviderRegistrationError,
    RegisteredSecretProvider,
    RegisteredSecretProviderStatus,
    RegisteredSecretReference,
    RegisteredSecretReferenceStatus,
    SecretProviderKind,
    SecretProviderNotFound,
    SecretProviderRegistrationConflict,
    _require_identifier, _require_correlation_identifier,
)


class SecretProviderStore:
    """Persist workspace provider admission without provider material."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def register(
        self,
        candidate: RegisteredSecretProvider,
    ) -> RegisteredSecretProvider:
        if not isinstance(candidate, RegisteredSecretProvider):
            raise TypeError("provider store requires RegisteredSecretProvider")
        if candidate.status is not RegisteredSecretProviderStatus.ACTIVE:
            raise SecretProviderRegistrationConflict(
                "new provider registration must be active"
            )
        encoded_admitted_at = encode_postgres_timestamp(candidate.admitted_at)
        _lock_transaction_key(
            self._connection,
            (
                "secret-provider:"
                f"{candidate.workspace_id}:{candidate.provider_id.value}"
            ),
        )
        existing_candidate = self._get_by_registration_or_none(
            candidate.workspace_id,
            candidate.registration_id,
            for_update=True,
        )
        if existing_candidate is not None:
            return existing_candidate

        active = self._get_active_or_none(
            candidate.workspace_id,
            candidate.provider_id,
            for_update=True,
        )
        if active is not None and active.same_admission_as(candidate):
            return active

        self._validate_supersession(candidate, active)
        if active is not None:
            self._connection.execute(
                """
                UPDATE cpk_secret_providers
                SET status = 'superseded'
                WHERE workspace_id = %s
                  AND registration_id = %s
                  AND status = 'active'
                """,
                (candidate.workspace_id, active.registration_id),
            )

        self._connection.execute(
            """
            INSERT INTO cpk_secret_providers (
              registration_id,
              workspace_id,
              provider_id,
              provider_kind,
              display_name,
              endpoint_reference,
              credential_reference,
              allowed_reference_prefixes,
              allowed_intents,
              admitted_by,
              admitted_at,
              status,
              supersedes_registration_id,
              revoked_by,
              revoked_at,
              metadata
            )
            VALUES (
              %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
              NULL, NULL, %s
            )
            """,
            (
                candidate.registration_id,
                candidate.workspace_id,
                candidate.provider_id.value,
                candidate.provider_kind.value,
                candidate.display_name,
                candidate.endpoint_reference.reference_id,
                candidate.credential_reference.reference_id,
                Jsonb(
                    [
                        reference.reference_id
                        for reference in candidate.allowed_reference_prefixes
                    ]
                ),
                Jsonb([intent.value for intent in candidate.allowed_intents]),
                candidate.admitted_by,
                encoded_admitted_at,
                candidate.status.value,
                candidate.supersedes_registration_id,
                Jsonb(dict(candidate.metadata)),
            ),
        )
        return candidate

    def get_active(
        self,
        workspace_id: str,
        provider_id: SecretProviderId,
    ) -> RegisteredSecretProvider:
        provider = self._get_active_or_none(workspace_id, provider_id)
        if provider is None:
            raise SecretProviderNotFound(
                "active registered secret provider was not found"
            )
        return provider

    def require_active_registration(
        self,
        workspace_id: str,
        registration_id: str,
    ) -> RegisteredSecretProvider:
        provider = self._get_by_registration_or_none(
            workspace_id,
            registration_id,
        )
        if (
            provider is None
            or provider.status is not RegisteredSecretProviderStatus.ACTIVE
        ):
            raise SecretProviderNotFound(
                "active registered secret provider was not found"
            )
        return provider

    def require_active_registration_for_update(
        self,
        workspace_id: str,
        registration_id: str,
    ) -> RegisteredSecretProvider:
        """Lock one exact active provider registration through caller commit."""

        provider = self._get_by_registration_or_none(
            workspace_id,
            registration_id,
            for_update=True,
        )
        if (
            provider is None
            or provider.status is not RegisteredSecretProviderStatus.ACTIVE
        ):
            raise SecretProviderNotFound(
                "active registered secret provider was not found"
            )
        return provider

    def require_active_registration_for_admission(
        self, workspace_id: str, registration_id: str,
    ) -> RegisteredSecretProvider:
        """Stabilize provider lifecycle while allowing concurrent reference FKs.

        SHARE conflicts with lifecycle updates/deletes but permits FK KEY SHARE.
        Do not upgrade this row lock while waiting for a reference advisory lock.
        """
        row = self._connection.execute(
            f"{_PROVIDER_SELECT} WHERE workspace_id=%s AND registration_id=%s FOR SHARE",
            (workspace_id, registration_id),
        ).fetchone()
        provider = None if row is None else _row_to_provider(row)
        if provider is None or provider.status is not RegisteredSecretProviderStatus.ACTIVE:
            raise SecretProviderNotFound("active registered secret provider was not found")
        return provider

    def get_by_registration(
        self,
        workspace_id: str,
        registration_id: str,
    ) -> RegisteredSecretProvider:
        provider = self._get_by_registration_or_none(
            workspace_id,
            registration_id,
        )
        if provider is None:
            raise SecretProviderNotFound(
                "registered secret provider was not found"
            )
        return provider

    def list_active(
        self,
        workspace_id: str,
    ) -> tuple[RegisteredSecretProvider, ...]:
        rows = self._connection.execute(
            f"""
            {_PROVIDER_SELECT}
            WHERE workspace_id = %s
              AND status = 'active'
            ORDER BY provider_id
            """,
            (workspace_id,),
        ).fetchall()
        return tuple(_row_to_provider(row) for row in rows)

    def active_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[RegisteredSecretProvider]:
        if request.collection is not ReadCollection.SECRET_PROVIDERS:
            raise ReadPageError("secret provider page request is incongruent")
        cursor = request.cursor
        seek = ""
        if cursor is None:
            parameters: tuple[object, ...] = (
                request.scope.workspace_id,
                request.limit + 1,
            )
        else:
            seek = "AND provider_id > %s"
            parameters = (
                request.scope.workspace_id,
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            {_PROVIDER_SELECT}
            WHERE workspace_id = %s
              AND status = 'active'
              {seek}
            ORDER BY provider_id ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        return ReadPage.from_candidates(
            request,
            tuple(
                ReadPageCandidate(
                    _row_to_provider(row),
                    IdentityReadCursor(
                        ReadCollection.SECRET_PROVIDERS,
                        request.scope,
                        row[2],
                    ),
                )
                for row in rows
            ),
        )

    def list_history(
        self,
        workspace_id: str,
        provider_id: SecretProviderId,
    ) -> tuple[RegisteredSecretProvider, ...]:
        rows = self._connection.execute(
            f"""
            {_PROVIDER_SELECT}
            WHERE workspace_id = %s
              AND provider_id = %s
            ORDER BY admitted_at, registration_id
            """,
            (workspace_id, provider_id.value),
        ).fetchall()
        return tuple(_row_to_provider(row) for row in rows)

    def revoke_active(
        self,
        workspace_id: str,
        provider_id: SecretProviderId,
        *,
        revoked_by: str,
        revoked_at: str,
    ) -> RegisteredSecretProvider:
        encoded_revoked_at = encode_postgres_timestamp(revoked_at)
        active = self._get_active_or_none(
            workspace_id,
            provider_id,
            for_update=True,
        )
        if active is None:
            history = self.list_history(workspace_id, provider_id)
            if history and history[-1].status is RegisteredSecretProviderStatus.REVOKED:
                return history[-1]
            raise SecretProviderNotFound(
                "active registered secret provider was not found"
            )
        self._connection.execute(
            """
            UPDATE cpk_secret_providers
            SET status = 'revoked',
                revoked_by = %s,
                revoked_at = %s
            WHERE workspace_id = %s
              AND registration_id = %s
              AND status = 'active'
            """,
            (
                revoked_by,
                encoded_revoked_at,
                workspace_id,
                active.registration_id,
            ),
        )
        return self.get_by_registration(workspace_id, active.registration_id)

    def _validate_supersession(
        self,
        candidate: RegisteredSecretProvider,
        active: RegisteredSecretProvider | None,
    ) -> None:
        supersedes = candidate.supersedes_registration_id
        if supersedes is None:
            if active is not None or self.list_history(
                candidate.workspace_id,
                candidate.provider_id,
            ):
                raise SecretProviderRegistrationConflict(
                    "provider replacement requires explicit supersession"
                )
            return

        target = self._get_by_registration_or_none(
            candidate.workspace_id,
            supersedes,
            for_update=True,
        )
        if target is None or target.provider_id != candidate.provider_id:
            raise SecretProviderRegistrationConflict(
                "provider supersession target is invalid"
            )
        if active is not None and active.registration_id != supersedes:
            raise SecretProviderRegistrationConflict(
                "provider supersession evidence is stale"
            )

    def _get_active_or_none(
        self,
        workspace_id: str,
        provider_id: SecretProviderId,
        *,
        for_update: bool = False,
    ) -> RegisteredSecretProvider | None:
        suffix = " FOR UPDATE" if for_update else ""
        row = self._connection.execute(
            f"""
            {_PROVIDER_SELECT}
            WHERE workspace_id = %s
              AND provider_id = %s
              AND status = 'active'
            {suffix}
            """,
            (workspace_id, provider_id.value),
        ).fetchone()
        return None if row is None else _row_to_provider(row)

    def _get_by_registration_or_none(
        self,
        workspace_id: str,
        registration_id: str,
        *,
        for_update: bool = False,
    ) -> RegisteredSecretProvider | None:
        from .configuration_evidence import _value_limited_read
        if not for_update and (read := _value_limited_read(self._connection)) is not None:
            rows = _registration_rows(read, "cpk_secret_providers", _PROVIDER_COLUMNS, workspace_id, registration_id)
            return _row_to_provider(rows[0]) if rows else None
        suffix = " FOR UPDATE" if for_update else ""
        row = self._connection.execute(
            f"""
            {_PROVIDER_SELECT}
            WHERE workspace_id = %s
              AND registration_id = %s
            {suffix}
            """,
            (workspace_id, registration_id),
        ).fetchone()
        return None if row is None else _row_to_provider(row)


class SecretReferenceStore:
    """Persist admitted handles while retaining every lifecycle row."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def register_new(self, candidate: RegisteredSecretReference) -> RegisteredSecretReference:
        """Create-only custody admission; never adopt an existing lifecycle row."""
        if not isinstance(candidate, RegisteredSecretReference):
            raise TypeError("reference store requires RegisteredSecretReference")
        _lock_transaction_key(
            self._connection,
            f"secret-reference:{candidate.workspace_id}:{candidate.reference.reference_id}",
        )
        # No row lock here: version resolution takes a reference row then provider.
        # Intake already holds provider; only new destinations may proceed.
        if self.list_history(candidate.workspace_id, candidate.reference):
            raise SecretProviderRegistrationConflict("new secret reference already has history")
        return self.register(candidate)

    def register(
        self,
        candidate: RegisteredSecretReference,
    ) -> RegisteredSecretReference:
        if not isinstance(candidate, RegisteredSecretReference):
            raise TypeError("reference store requires RegisteredSecretReference")
        if candidate.status is not RegisteredSecretReferenceStatus.ACTIVE:
            raise SecretProviderRegistrationConflict(
                "new secret reference registration must be active"
            )
        encoded_admitted_at = encode_postgres_timestamp(candidate.admitted_at)
        _lock_transaction_key(
            self._connection,
            (
                "secret-reference:"
                f"{candidate.workspace_id}:{candidate.reference.reference_id}"
            ),
        )
        existing_candidate = self._get_by_registration_or_none(
            candidate.workspace_id,
            candidate.registration_id,
            for_update=True,
        )
        if existing_candidate is not None:
            return existing_candidate

        active = self._get_active_or_none(
            candidate.workspace_id,
            candidate.reference,
            for_update=True,
        )
        if active is not None and active.same_admission_as(candidate):
            return active

        self._validate_supersession(candidate, active)
        if active is not None:
            self._connection.execute(
                """
                UPDATE cpk_secret_references
                SET status = 'superseded'
                WHERE workspace_id = %s
                  AND registration_id = %s
                  AND status = 'active'
                """,
                (candidate.workspace_id, active.registration_id),
            )

        self._connection.execute(
            """
            INSERT INTO cpk_secret_references (
              registration_id,
              workspace_id,
              secret_reference,
              provider_registration_id,
              allowed_intents,
              admitted_by,
              admitted_at,
              status,
              supersedes_registration_id,
              revoked_by,
              revoked_at,
              metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s)
            """,
            (
                candidate.registration_id,
                candidate.workspace_id,
                candidate.reference.reference_id,
                candidate.provider_registration_id,
                Jsonb([intent.value for intent in candidate.allowed_intents]),
                candidate.admitted_by,
                encoded_admitted_at,
                candidate.status.value,
                candidate.supersedes_registration_id,
                Jsonb(dict(candidate.metadata)),
            ),
        )
        return candidate

    def get_by_registration(
        self,
        workspace_id: str,
        registration_id: str,
    ) -> RegisteredSecretReference:
        reference = self._get_by_registration_or_none(
            workspace_id,
            registration_id,
        )
        if reference is None:
            raise SecretProviderNotFound(
                "registered secret reference was not found"
            )
        return reference

    def get_active(
        self,
        workspace_id: str,
        reference: SecretReference,
    ) -> RegisteredSecretReference:
        registered = self._get_active_or_none(workspace_id, reference)
        if registered is None:
            raise SecretProviderNotFound(
                "active registered secret reference was not found"
            )
        return registered

    def get_active_for_update(
        self,
        workspace_id: str,
        reference: SecretReference,
    ) -> RegisteredSecretReference:
        """Lock one exact active reference through caller commit."""

        registered = self._get_active_or_none(
            workspace_id,
            reference,
            for_update=True,
        )
        if registered is None:
            raise SecretProviderNotFound(
                "active registered secret reference was not found"
            )
        return registered

    def list_active(
        self,
        workspace_id: str,
    ) -> tuple[RegisteredSecretReference, ...]:
        rows = self._connection.execute(
            f"""
            {_REFERENCE_SELECT}
            WHERE workspace_id = %s
              AND status = 'active'
            ORDER BY secret_reference
            """,
            (workspace_id,),
        ).fetchall()
        return tuple(_row_to_reference(row) for row in rows)

    def active_page(
        self,
        request: ReadPageRequest,
    ) -> ReadPage[RegisteredSecretReference]:
        if request.collection is not ReadCollection.SECRET_REFERENCES:
            raise ReadPageError("secret reference page request is incongruent")
        cursor = request.cursor
        seek = ""
        if cursor is None:
            parameters: tuple[object, ...] = (
                request.scope.workspace_id,
                request.limit + 1,
            )
        else:
            seek = "AND registration_id > %s"
            parameters = (
                request.scope.workspace_id,
                cursor.item_id,
                request.limit + 1,
            )
        rows = self._connection.execute(
            f"""
            {_REFERENCE_SELECT}
            WHERE workspace_id = %s
              AND status = 'active'
              {seek}
            ORDER BY registration_id ASC
            LIMIT %s
            """,
            parameters,
        ).fetchall()
        return ReadPage.from_candidates(
            request,
            tuple(
                ReadPageCandidate(
                    _row_to_reference(row),
                    IdentityReadCursor(
                        ReadCollection.SECRET_REFERENCES,
                        request.scope,
                        row[0],
                    ),
                )
                for row in rows
            ),
        )

    def list_history(
        self,
        workspace_id: str,
        reference: SecretReference,
    ) -> tuple[RegisteredSecretReference, ...]:
        rows = self._connection.execute(
            f"""
            {_REFERENCE_SELECT}
            WHERE workspace_id = %s
              AND secret_reference = %s
            ORDER BY admitted_at, registration_id
            """,
            (workspace_id, reference.reference_id),
        ).fetchall()
        return tuple(_row_to_reference(row) for row in rows)

    def revoke(
        self,
        workspace_id: str,
        registration_id: str,
        *,
        revoked_by: str,
        revoked_at: str,
    ) -> RegisteredSecretReference:
        encoded_revoked_at = encode_postgres_timestamp(revoked_at)
        current = self._get_by_registration_or_none(
            workspace_id,
            registration_id,
            for_update=True,
        )
        if current is None:
            raise SecretProviderNotFound(
                "registered secret reference was not found"
            )
        if current.status is RegisteredSecretReferenceStatus.REVOKED:
            return current
        if current.status is not RegisteredSecretReferenceStatus.ACTIVE:
            raise SecretProviderRegistrationConflict(
                "only an active secret reference may be revoked"
            )
        self._connection.execute(
            """
            UPDATE cpk_secret_references
            SET status = 'revoked',
                revoked_by = %s,
                revoked_at = %s
            WHERE workspace_id = %s
              AND registration_id = %s
              AND status = 'active'
            """,
            (revoked_by, encoded_revoked_at, workspace_id, registration_id),
        )
        return self.get_by_registration(workspace_id, registration_id)

    def _validate_supersession(
        self,
        candidate: RegisteredSecretReference,
        active: RegisteredSecretReference | None,
    ) -> None:
        supersedes = candidate.supersedes_registration_id
        if supersedes is None:
            if active is not None or self.list_history(
                candidate.workspace_id,
                candidate.reference,
            ):
                raise SecretProviderRegistrationConflict(
                    "secret reference replacement requires explicit supersession"
                )
            return

        target = self._get_by_registration_or_none(
            candidate.workspace_id,
            supersedes,
            for_update=True,
        )
        if target is None or target.reference != candidate.reference:
            raise SecretProviderRegistrationConflict(
                "secret reference supersession target is invalid"
            )
        if active is not None and active.registration_id != supersedes:
            raise SecretProviderRegistrationConflict(
                "secret reference supersession evidence is stale"
            )

    def _get_active_or_none(
        self,
        workspace_id: str,
        reference: SecretReference,
        *,
        for_update: bool = False,
    ) -> RegisteredSecretReference | None:
        suffix = " FOR UPDATE" if for_update else ""
        row = self._connection.execute(
            f"""
            {_REFERENCE_SELECT}
            WHERE workspace_id = %s
              AND secret_reference = %s
              AND status = 'active'
            {suffix}
            """,
            (workspace_id, reference.reference_id),
        ).fetchone()
        return None if row is None else _row_to_reference(row)

    def _get_by_registration_or_none(
        self,
        workspace_id: str,
        registration_id: str,
        *,
        for_update: bool = False,
    ) -> RegisteredSecretReference | None:
        from .configuration_evidence import _value_limited_read
        if not for_update and (read := _value_limited_read(self._connection)) is not None:
            rows = _registration_rows(read, "cpk_secret_references", _REFERENCE_COLUMNS, workspace_id, registration_id)
            return _row_to_reference(rows[0]) if rows else None
        suffix = " FOR UPDATE" if for_update else ""
        row = self._connection.execute(
            f"""
            {_REFERENCE_SELECT}
            WHERE workspace_id = %s
              AND registration_id = %s
            {suffix}
            """,
            (workspace_id, registration_id),
        ).fetchone()
        return None if row is None else _row_to_reference(row)


class SecretUseAuthorizationStore:
    """Persist immutable secret-use authorization correlation evidence."""

    def __init__(self, connection: PostgresConnection) -> None:
        self._connection = connection

    def lock_correlation(self, workspace_id: str, correlation_id: str) -> None:
        _lock_transaction_key(
            self._connection,
            f"secret-use:{workspace_id}:{correlation_id}",
        )

    def for_correlations(self, workspace_id, correlations):
        """Observe two exact unique role identities in one statement snapshot."""
        _require_identifier(workspace_id, "workspace_id")
        if type(correlations) is not tuple or len(correlations) != 2 or len(set(correlations)) != 2:
            raise SecretProviderRegistrationConflict("secret-use pair identity is malformed")
        for correlation in correlations:
            _require_correlation_identifier(correlation, "correlation_id")
        rows = self._connection.execute(_SECRET_USE_SELECT
            + " WHERE workspace_id=%s AND correlation_id IN (%s,%s) ORDER BY correlation_id LIMIT 3",
            (workspace_id, *correlations)).fetchall()
        if len(rows) > 2:
            raise SecretProviderRegistrationConflict("secret-use pair identity is malformed")
        return tuple(_row_to_authorized_use(row) for row in rows)

    def for_three_correlations(self, workspace_id, correlations):
        """Observe three exact unique roles in one statement snapshot."""
        _require_identifier(workspace_id, "workspace_id")
        if type(correlations) is not tuple or len(correlations) != 3 or len(set(correlations)) != 3:
            raise SecretProviderRegistrationConflict("secret-use role identities are malformed")
        for correlation in correlations:
            _require_correlation_identifier(correlation, "correlation_id")
        rows = self._connection.execute(_SECRET_USE_SELECT
            + " WHERE workspace_id=%s AND correlation_id IN (%s,%s,%s) ORDER BY correlation_id LIMIT 4",
            (workspace_id, *correlations)).fetchall()
        if len(rows) > 3:
            raise SecretProviderRegistrationConflict("secret-use role identities are malformed")
        return tuple(_row_to_authorized_use(row) for row in rows)

    def add(self, authorized: AuthorizedSecretUse | AuthorizedSecretVersionUse) -> None:
        validate_authorized_secret_use(authorized)
        consumer = type(authorized) is AuthorizedSecretVersionUse
        reference = authorized.selection.reference if consumer else authorized.reference
        intent = authorized.selection.intent if consumer else authorized.intent
        encoded_requested_at = encode_postgres_timestamp(authorized.requested_at)
        self._connection.execute(
            """
            INSERT INTO cpk_secret_use_authorizations (
              authorization_id,
              workspace_id,
              reference_registration_id,
              provider_registration_id,
              secret_reference,
              use_intent,
              actor_subject,
              correlation_id,
              requested_at,
              intent_fingerprint,
              operation_id,
              session_id,
              run_id,
              activity_id,
              effect_id,
              probe_id, authorization_kind, selected_version_id, request_fingerprint, selection_fingerprint
            )
            VALUES (
              %s, %s, %s, %s, %s, %s, %s, %s,
              %s, %s, %s, %s, %s, %s, %s, %s,
              %s, %s, %s, %s
            )
            """,
            (
                authorized.authorization_id,
                authorized.workspace_id,
                authorized.reference_registration_id,
                authorized.provider_registration_id,
                reference.reference_id,
                intent.value,
                authorized.actor_subject,
                authorized.correlation_id,
                encoded_requested_at,
                authorized.intent_fingerprint,
                authorized.operation_id,
                authorized.session_id,
                authorized.run_id,
                authorized.activity_id,
                authorized.effect_id,
                None if consumer else authorized.probe_id,
                "consumer-version" if consumer else "operational",
                authorized.selection.version_id if consumer else None,
                authorized.request_fingerprint if consumer else None,
                authorized.selection_fingerprint if consumer else None,
            ),
        )

    def get(
        self,
        workspace_id: str,
        authorization_id: str,
    ) -> AuthorizedSecretUse | AuthorizedSecretVersionUse:
        from .configuration_evidence import _value_limited_read
        where = "workspace_id=%s AND authorization_id=%s"
        params = (workspace_id, authorization_id)
        if (read := _value_limited_read(self._connection)) is not None:
            columns = tuple((name, "time" if name == "requested_at" else "text", 2048)
                            for name in _SECRET_USE_COLUMNS) + ((_SECRET_USE_VALID, "bool", 5),)
            rows = read.bounded_rows("cpk_secret_use_authorizations", columns, where, params)
            row = rows[0] if rows else None
        else:
            row = self._connection.execute(_SECRET_USE_SELECT + " WHERE " + where, params).fetchone()
        if row is None:
            raise SecretProviderNotFound(
                "authorized secret use was not found"
            )
        return _row_to_authorized_use(row)

    def for_correlation(
        self,
        workspace_id: str,
        correlation_id: str,
    ) -> AuthorizedSecretUse | AuthorizedSecretVersionUse | None:
        row = self._connection.execute(
            f"""
            {_SECRET_USE_SELECT}
            WHERE workspace_id = %s
              AND correlation_id = %s
            """,
            (workspace_id, correlation_id),
        ).fetchone()
        return None if row is None else _row_to_authorized_use(row)


_PROVIDER_COLUMNS = ("registration_id", "workspace_id", "provider_id", "provider_kind", "display_name",
    "endpoint_reference", "credential_reference", "allowed_reference_prefixes", "allowed_intents", "admitted_by",
    "admitted_at", "status", "supersedes_registration_id", "revoked_by", "revoked_at", "metadata")
_REFERENCE_COLUMNS = ("registration_id", "workspace_id", "secret_reference", "provider_registration_id",
    "allowed_intents", "admitted_by", "admitted_at", "status", "supersedes_registration_id", "revoked_by",
    "revoked_at", "metadata")
_PROVIDER_SELECT = "SELECT " + ", ".join(_PROVIDER_COLUMNS) + " FROM cpk_secret_providers"
_REFERENCE_SELECT = "SELECT " + ", ".join(_REFERENCE_COLUMNS) + " FROM cpk_secret_references"


def _registration_rows(read, table, names, workspace_id, registration_id):
    columns = tuple((name, "json" if name in ("allowed_reference_prefixes", "allowed_intents", "metadata")
                     else "time" if name.endswith("_at") else "text", 65536) for name in names)
    return read.bounded_rows(table, columns, "workspace_id=%s AND registration_id=%s",
                             (workspace_id, registration_id))


_SECRET_USE_COLUMNS = ("authorization_id", "workspace_id", "reference_registration_id",
    "provider_registration_id", "secret_reference", "use_intent", "actor_subject", "correlation_id",
    "requested_at", "intent_fingerprint", "operation_id", "session_id", "run_id", "activity_id",
    "effect_id", "probe_id", "authorization_kind", "selected_version_id", "request_fingerprint", "selection_fingerprint")
_SECRET_USE_VALID = "(" + " AND ".join(
    f"({name} IS NULL OR octet_length({name})<=2048)"
    for name in _SECRET_USE_COLUMNS if name != "requested_at") + ")"
_SECRET_USE_SELECT = "SELECT " + ",".join(
    name if name == "requested_at" else
    f"CASE WHEN {name} IS NULL OR octet_length({name})<=2048 THEN {name} END"
    for name in _SECRET_USE_COLUMNS) + ", " + _SECRET_USE_VALID + " FROM cpk_secret_use_authorizations"


def _validate_current_version_authorization_rows(connection: PostgresConnection) -> None:
    """Bound transport and memory while validating the current consumer record shape."""
    cursor = ("", "")
    while True:
        # Valid identifiers are ASCII; keep SQL and Python progress ordering
        # identical even when the database default collation is not C.
        rows = connection.execute(_SECRET_USE_SELECT +
            " WHERE authorization_kind='consumer-version' "
            'AND (workspace_id COLLATE "C",authorization_id COLLATE "C")>(%s,%s) '
            'ORDER BY workspace_id COLLATE "C",authorization_id COLLATE "C" LIMIT 64', cursor).fetchall()
        if not rows:
            return
        if len(rows) > 64:
            raise SecretProviderRegistrationError("secret authorization batch is malformed")
        for row in rows:
            value = _row_to_authorized_use(row)
            if type(value) is not AuthorizedSecretVersionUse or (value.workspace_id, value.authorization_id) <= cursor:
                raise SecretProviderRegistrationError("secret authorization scan is malformed")
            cursor = (value.workspace_id, value.authorization_id)


def _lock_transaction_key(
    connection: PostgresConnection,
    key: str,
) -> None:
    connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (key,),
    )


def _row_to_provider(row: tuple[Any, ...]) -> RegisteredSecretProvider:
    return RegisteredSecretProvider(
        registration_id=row[0],
        workspace_id=row[1],
        provider_id=SecretProviderId(row[2]),
        provider_kind=SecretProviderKind(row[3]),
        display_name=row[4],
        endpoint_reference=SecretProviderEndpointReference(row[5]),
        credential_reference=SecretReference(row[6]),
        allowed_reference_prefixes=tuple(
            SecretReference(value) for value in row[7]
        ),
        allowed_intents=tuple(SecretUseIntent(value) for value in row[8]),
        admitted_by=row[9],
        admitted_at=decode_postgres_timestamp(row[10]),
        status=RegisteredSecretProviderStatus(row[11]),
        supersedes_registration_id=row[12],
        revoked_by=row[13],
        revoked_at=_decode_optional_timestamp(row[14]),
        metadata=row[15],
    )


def _row_to_reference(row: tuple[Any, ...]) -> RegisteredSecretReference:
    return RegisteredSecretReference(
        registration_id=row[0],
        workspace_id=row[1],
        reference=SecretReference(row[2]),
        provider_registration_id=row[3],
        allowed_intents=tuple(SecretUseIntent(value) for value in row[4]),
        admitted_by=row[5],
        admitted_at=decode_postgres_timestamp(row[6]),
        status=RegisteredSecretReferenceStatus(row[7]),
        supersedes_registration_id=row[8],
        revoked_by=row[9],
        revoked_at=_decode_optional_timestamp(row[10]),
        metadata=row[11],
    )


def _row_to_authorized_use(row: tuple[Any, ...]) -> AuthorizedSecretUse | AuthorizedSecretVersionUse:
    result = None
    try:
        if len(row) != 21 or row[20] is not True or row[16] not in ("operational", "consumer-version"):
            raise ValueError
        common = dict(authorization_id=row[0], workspace_id=row[1],
            reference_registration_id=row[2], provider_registration_id=row[3],
            actor_subject=row[6], correlation_id=row[7], requested_at=decode_postgres_timestamp(row[8]),
            intent_fingerprint=row[9], operation_id=row[10], session_id=row[11],
            run_id=row[12], activity_id=row[13], effect_id=row[14])
        reference, intent = SecretReference(row[4]), SecretUseIntent(row[5])
        if row[16] == "consumer-version":
            if row[15] is not None:
                raise ValueError
            result = AuthorizedSecretVersionUse(**common,
                selection=SecretVersionSelection(reference, intent, row[17]),
                request_fingerprint=row[18], selection_fingerprint=row[19])
        else:
            if any(value is not None for value in row[17:20]):
                raise ValueError
            result = AuthorizedSecretUse(**common, reference=reference, intent=intent, probe_id=row[15])
        validate_authorized_secret_use(result)
    except (ValueError, TypeError, AttributeError, IndexError):
        result = None
    if result is None:
        raise SecretProviderRegistrationError("stored secret authorization is malformed")
    return result


def _decode_optional_timestamp(value: object) -> str | None:
    return None if value is None else decode_postgres_timestamp(value)
