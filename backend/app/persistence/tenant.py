"""Tenant context for database access (migration 0003).

The active scope lives in a ``ContextVar`` set only from *verified* identity: the auth
middleware (JWT subject + membership, or a tenant-bound ingest key) or the worker (the claimed
job's own ``workspace_id``). ``Database.connection()`` writes it into the session settings
``app.workspace_id`` / ``app.user_id`` / ``app.scope`` on every checkout, and the pool clears
them when the connection is returned, so context can never leak between pooled connections.
RLS then restricts every tenant table to that workspace. No scope = no tenant rows.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class DbScope:
    workspace_id: UUID | None = None
    user_id: UUID | None = None
    system: bool = False  # worker scheduling: job_queue across workspaces, nothing else

    def settings(self) -> tuple[str, str, str]:
        return (
            str(self.workspace_id) if self.workspace_id else "",
            str(self.user_id) if self.user_id else "",
            "system" if self.system else "",
        )


NO_SCOPE = DbScope()
SYSTEM_SCOPE = DbScope(system=True)
_current: ContextVar[DbScope | None] = ContextVar("db_scope", default=None)

SET_CONTEXT_SQL = (
    "SELECT set_config('app.workspace_id', %s, false), set_config('app.user_id', %s, false),"
    " set_config('app.scope', %s, false)"
)
SET_LOCAL_WORKSPACE_SQL = (
    "SELECT set_config('app.workspace_id', %s, true), set_config('app.scope', '', true)"
)


def current_scope() -> DbScope | None:
    return _current.get()


@contextmanager
def use_scope(scope: DbScope) -> Iterator[DbScope]:
    token = _current.set(scope)
    try:
        yield scope
    finally:
        _current.reset(token)


def workspace_scope(workspace_id, user_id=None) -> DbScope:
    if workspace_id is None:
        raise ValueError("workspace_id is required for a tenant scope")
    return DbScope(workspace_id=UUID(str(workspace_id)), user_id=user_id)


async def enter_workspace_locally(conn, workspace_id) -> None:
    """Switch an open *transaction* to one workspace (reverts at commit/rollback).

    Used by the worker's sweep, which finds exhausted jobs in system scope and must settle
    each job's lead/delivery inside that job's own workspace.
    """
    await conn.execute(SET_LOCAL_WORKSPACE_SQL, (str(UUID(str(workspace_id))),))
