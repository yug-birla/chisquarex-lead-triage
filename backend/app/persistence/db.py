"""Async PostgreSQL connection pool (psycopg 3).

The pool opens without waiting so the API can start (and answer /api/health) while Supabase
is waking up or unreachable; readiness reports the database state separately.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool

from app.persistence.identity import DbIdentity, RuntimeRoleError, read_identity
from app.persistence.tenant import NO_SCOPE, SET_CONTEXT_SQL, DbScope, current_scope

logger = logging.getLogger(__name__)


def build_conninfo(url: str, *, connect_timeout_s: float, application_name: str) -> str:
    """Add connection defaults without overriding explicit URL parameters.

    Supabase hosts require TLS; ``sslmode=require`` is added for them when unspecified.
    """
    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params.setdefault("connect_timeout", str(max(1, int(connect_timeout_s))))
    params.setdefault("application_name", application_name)
    if (parts.hostname or "").endswith(".supabase.com") or (parts.hostname or "").endswith(
        ".supabase.co"
    ):
        params.setdefault("sslmode", "require")
    return urlunsplit(parts._replace(query=urlencode(params, quote_via=quote)))


class Database:
    def __init__(
        self,
        url: str,
        *,
        max_size: int = 5,
        connect_timeout_s: float = 5.0,
        application_name: str = "lead-triage-api",
        expected_role: str | None = None,
        default_scope: DbScope = NO_SCOPE,
    ) -> None:
        self.expected_role = expected_role
        # Used when no request/job scope is active. Production code leaves it empty (fail
        # closed); test fixtures may bind a database to one workspace.
        self.default_scope = default_scope
        # Identity of the most recently opened pool connection (safe diagnostics only).
        self.last_identity: DbIdentity | None = None
        self._conninfo = build_conninfo(
            url, connect_timeout_s=connect_timeout_s, application_name=application_name
        )
        self.pool = AsyncConnectionPool(
            self._conninfo,
            min_size=1,
            max_size=max_size,
            open=False,
            kwargs={"autocommit": True, "row_factory": tuple_row},
            configure=self._verify_identity,
            reset=self._clear_context,
            name=application_name,
        )

    async def _verify_identity(self, conn) -> None:
        """Fail closed: a connection with the wrong identity is discarded by the pool before
        any application query can use it (psycopg_pool drops connections whose ``configure``
        raises)."""
        identity = await read_identity(conn, self.expected_role)
        self.last_identity = identity
        if identity.problems:
            logger.error("database runtime role rejected", extra={"db_role": identity.public()})
            raise RuntimeRoleError(f"database runtime role rejected: {identity.problems}")

    @staticmethod
    async def _clear_context(conn) -> None:
        """Runs when a connection returns to the pool; if it raises, the pool discards it."""
        await conn.execute(SET_CONTEXT_SQL, ("", "", ""))

    async def open(self) -> None:
        await self.pool.open(wait=False)

    async def close(self) -> None:
        await self.pool.close()

    @asynccontextmanager
    async def connection(self, timeout: float | None = None):  # noqa: ASYNC109 - pool API
        """Borrow a connection with the current tenant scope applied (app.persistence.tenant)."""
        scope = current_scope() or self.default_scope
        async with self.pool.connection(timeout=timeout) as conn:
            await conn.execute(SET_CONTEXT_SQL, scope.settings())
            yield conn
