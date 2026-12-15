"""Revision history read service boundary; no durable semantics in adapters."""
from dataclasses import replace

from control_plane_kit_core.identity import PrincipalKind, TrustedCommandContext
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.read_pages import WorkspaceReadScope
from control_plane_kit_operations.revision_history import (
    RevisionHistoryStore, WorkspaceHistoryCursor, WorkspaceHistoryPage,
)
from .errors import ReadModelError


class WorkspaceHistoryReadError(ReadModelError):
    def __init__(self, status):
        self.status = status
        super().__init__({400: "workspace history position is malformed",
                          403: "workspace history is forbidden",
                          409: "workspace history is unavailable"}[status])


class WorkspaceHistoryReadService:
    """Authorize each page separately. A cursor does not confer access."""

    def __init__(self, snapshot_factory):
        self._snapshot_factory = snapshot_factory

    def read(self, workspace_id, *, context: TrustedCommandContext, limit=10,
             cursor: WorkspaceHistoryCursor | None = None) -> WorkspaceHistoryPage:
        authorized = False
        try:
            if type(context) is TrustedCommandContext:
                checked = replace(context)
                authorized = (checked.workspace_id == workspace_id
                              and checked.principal.identity.kind is PrincipalKind.OPERATOR
                              and PolicyScope.INSTANCE_WORKSPACE_READ in checked.granted_scopes)
        except (AttributeError, TypeError, ValueError):
            authorized = False
        if not authorized:
            raise WorkspaceHistoryReadError(403)
        valid = False
        try:
            scope = WorkspaceReadScope(workspace_id)
            valid = (type(limit) is int and 1 <= limit <= 10 and
                     (cursor is None or (type(cursor) is WorkspaceHistoryCursor
                                         and replace(cursor).workspace_id == workspace_id)))
        except (AttributeError, TypeError, ValueError):
            valid = False
        if not valid:
            raise WorkspaceHistoryReadError(400)
        try:
            with self._snapshot_factory().workspace_history_snapshot() as history:
                page = history.workspace_page(scope, limit, cursor)
                if type(page) is WorkspaceHistoryPage and page.workspace_id == workspace_id:
                    return page
        except Exception:
            # Database and retained input errors must not escape the read boundary.
            raise WorkspaceHistoryReadError(409) from None
        raise WorkspaceHistoryReadError(409)


class _RevisionHistoryReadProjection:
    def __init__(self, require_workspace, store: RevisionHistoryStore | None):
        self._workspace = require_workspace
        self._store = store

    def _require_store(self):
        if self._store is None:
            raise ReadModelError("revision history is unavailable")
        return self._store

    def page(self, request):
        self._workspace(request.scope.workspace_id)
        try:
            return self._require_store().page(request)
        except KeyError:
            raise ReadModelError("missing draft revision") from None

    def presence(self, scope):
        try:
            return self._require_store().presence(scope)
        except KeyError:
            raise ReadModelError("missing draft revision") from None
