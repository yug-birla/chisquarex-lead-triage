"""Authentication and tenant-context middleware (pure ASGI, deny by default).

Every ``/api`` route requires a verified Supabase Auth user who is a member of the active
workspace, except:
- public probes and docs (``PUBLIC_PATHS``);
- ``POST /api/ingest``, which also accepts a tenant-bound ingest key (create-only);
- ``GET /api/batches/{id}/events`` (SSE), which takes a short-lived signed stream ticket
  because browsers' EventSource cannot send an Authorization header;
- ``/api/me`` and ``/api/workspaces/join``, which need a verified user but may run before the
  user has a workspace.

The active workspace is the one named by ``X-Workspace-Id`` *if the user is a member of it*,
otherwise the user's first workspace. Client-supplied workspace ids are never trusted on
their own. The resulting ``DbScope`` is bound for the whole request (including background
tasks it spawns), and RLS enforces it in the database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from starlette.responses import JSONResponse

from app.api.errors import error_body
from app.persistence.tenant import DbScope, use_scope
from app.security.auth import AuthError, TokenVerifier

logger = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({"/api/health", "/api/ready", "/api/docs", "/api/openapi.json"})
USER_ONLY_PATHS = frozenset({"/api/me", "/api/workspaces/join"})
INGEST_PATH = "/api/ingest"
EVENTS_PATH = re.compile(r"^/api/batches/([0-9a-fA-F-]{36})/events$")
INGEST_KEY_HEADER = "x-ingest-key"
WORKSPACE_HEADER = "x-workspace-id"
STREAM_TICKET_TTL_S = 120


@dataclass(frozen=True)
class Principal:
    kind: str  # "user" | "ingest_key" | "stream_ticket"
    workspace_id: UUID | None
    user_id: UUID | None = None
    email: str | None = None
    role: str | None = None  # workspace role for users

    @property
    def is_owner(self) -> bool:
        return self.kind == "user" and self.role == "owner"


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class StreamTickets:
    """HMAC-signed, short-lived tickets binding (batch, workspace, user). The key is random per
    process: the API runs as one process per instance (plan §14.4)."""

    def __init__(self, key: bytes | None = None, ttl_s: int = STREAM_TICKET_TTL_S) -> None:
        self._key = key or secrets.token_bytes(32)
        self.ttl_s = ttl_s

    def issue(self, batch_id, workspace_id, user_id) -> str:
        body = json.dumps(
            {"b": str(batch_id), "w": str(workspace_id), "u": str(user_id),
             "e": int(time.time()) + self.ttl_s},
            separators=(",", ":"),
        ).encode()  # fmt: skip
        sig = hmac.new(self._key, body, hashlib.sha256).digest()
        return _b64(body) + "." + _b64(sig)

    def verify(self, ticket: str, batch_id: str) -> tuple[UUID, UUID]:
        try:
            body_b64, sig_b64 = ticket.split(".", 1)
            body = _unb64(body_b64)
            expected = hmac.new(self._key, body, hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _unb64(sig_b64)):
                raise ValueError("bad signature")
            data = json.loads(body)
            if data["b"].lower() != batch_id.lower() or data["e"] < time.time():
                raise ValueError("wrong batch or expired")
            return UUID(data["w"]), UUID(data["u"])
        except (ValueError, KeyError, TypeError) as exc:
            raise AuthError("STREAM_TICKET_INVALID", "Stream ticket invalid or expired.") from exc


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _deny(status: int, code: str, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(error_body(code, message, None), status_code=status, headers=headers)


class AuthMiddleware:
    def __init__(self, app, *, get_state) -> None:
        self.app = app
        # Late-bound: verifier/db/tickets live on app.state, created at startup.
        self._state = get_state

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        method: str = scope.get("method", "GET")
        if not path.startswith("/api") or path in PUBLIC_PATHS or method == "OPTIONS":
            await self.app(scope, receive, send)
            return
        try:
            principal = await self._authenticate(scope, path, method)
        except AuthError as exc:
            status = (
                503
                if exc.code in ("AUTH_UNAVAILABLE", "AUTH_NOT_CONFIGURED")
                else (403 if exc.code in ("WORKSPACE_FORBIDDEN", "NO_WORKSPACE") else 401)
            )
            await _deny(status, exc.code, exc.message)(scope, receive, send)
            return
        scope.setdefault("state", {})["principal"] = principal
        db_scope = DbScope(workspace_id=principal.workspace_id, user_id=principal.user_id)
        with use_scope(db_scope):
            await self.app(scope, receive, send)

    async def _authenticate(self, scope, path: str, method: str) -> Principal:
        state = self._state()
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}

        match = EVENTS_PATH.match(path)
        if match and method == "GET":
            ticket = _query_param(scope, "ticket")
            if not ticket:
                raise AuthError("AUTH_REQUIRED", "A stream ticket is required.")
            workspace_id, user_id = state.stream_tickets.verify(ticket, match.group(1))
            return Principal("stream_ticket", workspace_id, user_id)

        token = _bearer(headers)
        if path == INGEST_PATH and method == "POST" and token is None:
            key = headers.get(INGEST_KEY_HEADER)
            if not key:
                raise AuthError("AUTH_REQUIRED", "Sign in, or send an X-Ingest-Key.")
            workspace_id = await _resolve_ingest_key(state.db, key)
            if workspace_id is None:
                raise AuthError("INGEST_KEY_INVALID", "Ingest key is invalid or revoked.")
            return Principal("ingest_key", workspace_id)

        if token is None:
            raise AuthError("AUTH_REQUIRED", "Sign in to continue.")
        verifier: TokenVerifier | None = state.auth_verifier
        if verifier is None:
            raise AuthError("AUTH_NOT_CONFIGURED", "Authentication is not configured.")
        user = await verifier.verify(token)
        if path in USER_ONLY_PATHS:
            return Principal("user", None, user.user_id, user.email)

        memberships = await _memberships(state.db, user.user_id)
        if not memberships:
            raise AuthError("NO_WORKSPACE", "No workspace yet; open the app to create one.")
        wanted = headers.get(WORKSPACE_HEADER)
        if wanted:
            try:
                wanted_id = UUID(wanted)
            except ValueError as exc:
                raise AuthError("WORKSPACE_FORBIDDEN", "Not a member of that workspace.") from exc
            role = memberships.get(wanted_id)
            if role is None:
                raise AuthError("WORKSPACE_FORBIDDEN", "Not a member of that workspace.")
            return Principal("user", wanted_id, user.user_id, user.email, role)
        workspace_id, role = next(iter(memberships.items()))
        return Principal("user", workspace_id, user.user_id, user.email, role)


def _bearer(headers: dict[str, str]) -> str | None:
    value = headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def _query_param(scope, name: str) -> str | None:
    from urllib.parse import parse_qs

    values = parse_qs(scope.get("query_string", b"").decode("latin-1")).get(name)
    return values[0] if values else None


async def _memberships(db, user_id: UUID) -> dict[UUID, str]:
    if db is None:
        raise AuthError("AUTH_UNAVAILABLE", "Workspace storage is not configured.")
    try:
        with use_scope(DbScope(user_id=user_id)):
            async with db.connection(timeout=5) as conn:
                cur = await conn.execute(
                    "SELECT workspace_id, role FROM app.workspace_members WHERE user_id = %s"
                    " ORDER BY created_at, workspace_id",
                    (user_id,),
                )
                rows = await cur.fetchall()
    except AuthError:
        raise
    except Exception as exc:
        logger.warning("membership lookup failed", extra={"error": type(exc).__name__})
        raise AuthError("AUTH_UNAVAILABLE", "Workspace storage is unavailable.") from exc
    return {row[0]: row[1] for row in rows}


async def _resolve_ingest_key(db, key: str) -> UUID | None:
    if db is None or len(key) > 200:
        return None
    try:
        async with db.connection(timeout=5) as conn:
            cur = await conn.execute("SELECT app.resolve_ingest_key(%s)", (hash_secret(key),))
            row = await cur.fetchone()
    except Exception as exc:
        logger.warning("ingest key lookup failed", extra={"error": type(exc).__name__})
        raise AuthError("AUTH_UNAVAILABLE", "Lead storage is temporarily unavailable.") from exc
    return row[0] if row else None


def principal_of(request) -> Principal:
    principal: Any = request.scope.get("state", {}).get("principal")
    if principal is None:  # unreachable for protected routes; defensive
        raise AuthError("AUTH_REQUIRED", "Sign in to continue.")
    return principal
