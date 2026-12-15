"""Direct installation and verification of the current operations schema."""

from __future__ import annotations

from importlib.resources import files
from typing import Any, ContextManager, Protocol

from .current_data_validation import CurrentRowDrift, validate_current_rows
from control_plane_kit_operations.workspace_permissions import WorkspacePermissionError
from .current_schema_contract import CURRENT_POSTGRES_SCHEMA_CONTRACT
from .current_schema_verification import (
    current_namespace_adjuncts_are_exact,
    current_schema_contract_is_exact,
    expected_relations_are_present,
    namespace_is_object_free,
)


class PostgresConnection(Protocol):
    def execute(self, query: str, params: object = ...) -> Any: ...


class _SchemaConnection(PostgresConnection, Protocol):
    @property
    def autocommit(self) -> bool: ...

    def transaction(self) -> ContextManager[Any]: ...


class SchemaInstallationError(RuntimeError):
    """A bounded failure to install or verify the operations schema."""


class _ResetRequired(Exception):
    pass


class _EmptyNamespaceRequired(Exception):
    pass


_CURRENT_SCHEMA_SQL = (
    files(__package__).joinpath("current_schema.sql").read_text(encoding="utf-8")
)
_ADVISORY_LOCK_SQL = """
SELECT pg_advisory_xact_lock(
  hashtextextended(current_database() || chr(31) || current_schema(), 0)
)
"""
_CURRENT_RELATIONS = tuple(
    relation.name for relation in CURRENT_POSTGRES_SCHEMA_CONTRACT.relations
)
_CURRENT_RELATION_LOCK_SQL = "\n".join(
    f'LOCK TABLE ONLY "{relation}" IN SHARE MODE;' for relation in _CURRENT_RELATIONS
)


def install_schema(connection: _SchemaConnection, *, require_empty: bool = False) -> None:
    """Create or verify current truth; optionally require fresh namespace admission.

    Fresh-only admission is checked under the existing namespace lock. Caller
    transaction ownership is unchanged: a nested return is not a caller commit.
    """

    if type(require_empty) is not bool:
        raise SchemaInstallationError("operations schema installation option is invalid")

    try:
        autocommit = connection.autocommit
    except Exception:
        autocommit = None
    if type(autocommit) is not bool:
        raise SchemaInstallationError(
            "operations schema installation failed"
        ) from None

    failure: str | None = None
    try:
        with connection.transaction():
            _install_under_transaction(connection, require_empty=require_empty)
    except _EmptyNamespaceRequired:
        failure = "operations schema requires an empty namespace"
    except _ResetRequired:
        failure = "operations schema reset is required"
    except Exception:
        failure = "operations schema installation failed"
    if failure is not None:
        raise SchemaInstallationError(failure) from None


def _install_under_transaction(connection: _SchemaConnection, *, require_empty: bool) -> None:
    connection.execute(_ADVISORY_LOCK_SQL)
    if namespace_is_object_free(connection):
        connection.execute(_CURRENT_SCHEMA_SQL)
        connection.execute(_CURRENT_RELATION_LOCK_SQL)
        if not _current_schema_is_exact(connection):
            raise RuntimeError("fresh schema verification failed")
        return

    if require_empty:
        raise _EmptyNamespaceRequired
    if not expected_relations_are_present(connection):
        raise _ResetRequired
    connection.execute(_CURRENT_RELATION_LOCK_SQL)
    if not _current_schema_is_exact(connection):
        raise _ResetRequired


def _current_schema_is_exact(connection: PostgresConnection) -> bool:
    if not current_schema_contract_is_exact(connection):
        return False
    if not current_namespace_adjuncts_are_exact(connection):
        return False
    try:
        validate_current_rows(connection)
        from .workspace_permission_store import validate_workspace_permission_rows
        validate_workspace_permission_rows(connection)
        from .managed_runtime_assignment_store import validate_managed_runtime_assignment_rows
        validate_managed_runtime_assignment_rows(connection)
        from .execution import validate_execution_invocation_rows, validate_command_diagnostic_rows
        validate_command_diagnostic_rows(connection)
        validate_execution_invocation_rows(connection)
        from .runtime_effect_origin_store import validate_runtime_effect_origin_rows
        validate_runtime_effect_origin_rows(connection)
        from .ingress_invocation_store import validate_ingress_invocation_rows
        validate_ingress_invocation_rows(connection)
        from .provider_policy_command_store import validate_provider_policy_command_rows
        validate_provider_policy_command_rows(connection)
        from .current_health_observation_store import validate_current_health_observations
        validate_current_health_observations(connection)
    except (CurrentRowDrift, WorkspacePermissionError):
        return False
    return True


__all__ = ["PostgresConnection", "SchemaInstallationError", "install_schema"]
