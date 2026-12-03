"""Liveness and readiness probes (plan §7.7)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app import __version__
from app.api.errors import error_response
from app.persistence.identity import read_identity
from app.persistence.migrate import load_migrations

router = APIRouter(prefix="/api", tags=["health"])
logger = logging.getLogger(__name__)


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness only: no dependency checks, so a sleeping/paused database never fails it."""
    return {"status": "ok", "version": __version__}


@router.get("/ready", response_model=None)
async def ready(request: Request) -> JSONResponse | dict[str, Any]:
    settings = request.app.state.settings
    db = request.app.state.db
    checks: dict[str, Any] = {
        "db": "not_configured",
        "migrations": "unknown",
        "llm_configured": settings.llm_configured,
        "webhook_configured": None,
        "db_role": {"expected": settings.expected_db_role, "actual": None, "status": "unknown"},
    }
    if db is not None:
        try:
            async with db.connection(timeout=settings.ready_timeout_s) as conn:
                # Re-read on the very connection application queries use (fail closed).
                identity = await read_identity(conn, settings.expected_db_role)
                checks["db_role"] = identity.public()
                checks["db"] = "ok"
                expected = [m.version for m in load_migrations()]
                cur = await conn.execute("SELECT to_regclass('app.schema_migrations') IS NOT NULL")
                applied: set[str] = set()
                if (await cur.fetchone())[0]:
                    cur = await conn.execute("SELECT version FROM app.schema_migrations")
                    applied = {row[0] for row in await cur.fetchall()}
                pending = [v for v in expected if v not in applied]
                checks["migrations"] = "ok" if not pending else f"pending: {', '.join(pending)}"
                if not pending:
                    cur = await conn.execute("SELECT url IS NOT NULL FROM app.webhook_configs")
                    row = await cur.fetchone()
                    checks["webhook_configured"] = bool(row and row[0])
        except Exception as exc:  # readiness must report, never crash
            logger.warning("readiness check failed", extra={"error_type": type(exc).__name__})
            if checks["db"] != "ok":
                checks["db"] = "unreachable"
                # The pool discards wrong-identity connections; report what it saw.
                last = getattr(db, "last_identity", None)
                if last is not None and last.problems:
                    checks["db_role"] = last.public()
            elif checks["migrations"] == "unknown":
                checks["migrations"] = "error"

    role_ok = checks["db_role"]["status"] in ("ok", "not_enforced")
    if checks["db"] == "ok" and checks["migrations"] == "ok" and role_ok:
        return {"status": "ready", "version": __version__, "checks": checks}
    return error_response(503, "SERVICE_UNAVAILABLE", "Service is not ready.", details=checks)
