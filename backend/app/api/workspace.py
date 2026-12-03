"""Account bootstrap, workspace membership, invites, ingest keys and stream tickets."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request
from psycopg.rows import dict_row

from app.api.auth_middleware import hash_secret, principal_of
from app.api.errors import ApiError
from app.persistence.tenant import DbScope, use_scope

router = APIRouter(prefix="/api", tags=["workspace"])

INVITE_TTL = timedelta(days=7)
INGEST_KEY_PREFIX = "lt_ingest_"


def _db(request: Request):
    db = request.app.state.db
    if db is None:
        raise ApiError("SERVICE_UNAVAILABLE", "Workspace storage is not configured.", 503)
    return db


def _require_owner(request: Request):
    principal = principal_of(request)
    if not principal.is_owner:
        raise ApiError("WORKSPACE_OWNER_REQUIRED", "Only the workspace owner can do this.", 403)
    return principal


async def _workspaces_for(db, user_id: UUID) -> list[dict[str, Any]]:
    with use_scope(DbScope(user_id=user_id)):
        async with db.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT w.id, w.name, m.role FROM app.workspace_members m"
                " JOIN app.workspaces w ON w.id = m.workspace_id WHERE m.user_id = %s"
                " ORDER BY m.created_at, w.id",
                (user_id,),
            )
            rows = await cur.fetchall()
    return [{"id": str(r["id"]), "name": r["name"], "role": r["role"]} for r in rows]


@router.get("/me")
async def me(request: Request) -> dict[str, Any]:
    """Return the verified user and their workspaces; creates a personal workspace on first
    sign-in (the same account then sees it from any device or browser)."""
    principal = principal_of(request)
    db = _db(request)
    async with db.connection() as conn:
        await conn.execute(
            "SELECT app.ensure_user_workspace(%s, %s)", (principal.user_id, principal.email)
        )
    workspaces = await _workspaces_for(db, principal.user_id)
    return {
        "user": {"id": str(principal.user_id), "email": principal.email},
        "workspaces": workspaces,
        "active_workspace_id": workspaces[0]["id"] if workspaces else None,
    }


@router.post("/workspaces/join")
async def join_workspace(request: Request) -> dict[str, Any]:
    principal = principal_of(request)
    body = await request.json() if await request.body() else {}
    code = str(body.get("code", "")).strip() if isinstance(body, dict) else ""
    if not code or len(code) > 200:
        raise ApiError("VALIDATION_ERROR", "An invite code is required.", 400)
    db = _db(request)
    async with db.connection() as conn:
        cur = await conn.execute(
            "SELECT app.redeem_workspace_invite(%s, %s, %s)",
            (principal.user_id, principal.email, hash_secret(code)),
        )
        workspace_id = (await cur.fetchone())[0]
    if workspace_id is None:
        raise ApiError("INVITE_INVALID", "Invite code is invalid, used or expired.", 400)
    workspaces = await _workspaces_for(db, principal.user_id)
    return {"workspace_id": str(workspace_id), "workspaces": workspaces}


@router.get("/workspace")
async def current_workspace(request: Request) -> dict[str, Any]:
    principal = principal_of(request)
    async with _db(request).connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute("SELECT id, name, created_at FROM app.workspaces WHERE id = %s",
                          (principal.workspace_id,))  # fmt: skip
        ws = await cur.fetchone()
        await cur.execute(
            "SELECT user_id, email, role, created_at FROM app.workspace_members"
            " WHERE workspace_id = %s ORDER BY created_at",
            (principal.workspace_id,),
        )
        members = await cur.fetchall()
    if ws is None:
        raise ApiError("NOT_FOUND", "Workspace not found.", 404)
    return {
        "id": str(ws["id"]),
        "name": ws["name"],
        "role": principal.role,
        "members": [
            {"user_id": str(m["user_id"]), "email": m["email"], "role": m["role"],
             "joined_at": m["created_at"].isoformat()}
            for m in members
        ],
    }  # fmt: skip


@router.post("/workspace/invites", status_code=201)
async def create_invite(request: Request) -> dict[str, Any]:
    principal = _require_owner(request)
    code = "lt_invite_" + secrets.token_urlsafe(24)
    expires = datetime.now(UTC) + INVITE_TTL
    async with _db(request).connection() as conn:
        await conn.execute(
            "INSERT INTO app.workspace_invites (code_hash, created_by, expires_at)"
            " VALUES (%s, %s, %s)",
            (hash_secret(code), principal.user_id, expires),
        )
    return {"code": code, "expires_at": expires.isoformat(), "note": "Shown once; share privately."}


@router.get("/workspace/ingest-keys")
async def list_ingest_keys(request: Request) -> dict[str, Any]:
    principal_of(request)
    async with _db(request).connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(
            "SELECT id, label, key_prefix, created_at, last_used_at, revoked_at"
            " FROM app.ingest_keys ORDER BY created_at DESC"
        )
        rows = await cur.fetchall()
    return {"items": [{k: (v.isoformat() if isinstance(v, datetime) else
                          str(v) if isinstance(v, UUID) else v) for k, v in r.items()}
                      for r in rows]}  # fmt: skip


@router.post("/workspace/ingest-keys", status_code=201)
async def create_ingest_key(request: Request) -> dict[str, Any]:
    principal = _require_owner(request)
    body = await request.json() if await request.body() else {}
    label = str(body.get("label", "Website")).strip()[:80] if isinstance(body, dict) else ""
    if not label:
        raise ApiError("VALIDATION_ERROR", "A label is required.", 400)
    key = INGEST_KEY_PREFIX + secrets.token_urlsafe(32)
    async with _db(request).connection() as conn:
        cur = await conn.execute(
            "INSERT INTO app.ingest_keys (label, key_prefix, key_hash, created_by)"
            " VALUES (%s, %s, %s, %s) RETURNING id",
            (label, key[: len(INGEST_KEY_PREFIX) + 4], hash_secret(key), principal.user_id),
        )
        key_id = (await cur.fetchone())[0]
    return {"id": str(key_id), "label": label, "key": key,
            "note": "Shown once. It can only submit new leads to this workspace."}  # fmt: skip


@router.post("/workspace/ingest-keys/{key_id}/revoke")
async def revoke_ingest_key(key_id: UUID, request: Request) -> dict[str, Any]:
    _require_owner(request)
    async with _db(request).connection() as conn:
        cur = await conn.execute(
            "UPDATE app.ingest_keys SET revoked_at = coalesce(revoked_at, now())"
            " WHERE id = %s RETURNING id",
            (key_id,),
        )
        if await cur.fetchone() is None:
            raise ApiError("NOT_FOUND", "Ingest key not found.", 404)
    return {"id": str(key_id), "revoked": True}


@router.post("/batches/{batch_id}/stream-ticket")
async def stream_ticket(batch_id: UUID, request: Request) -> dict[str, Any]:
    principal = principal_of(request)
    if principal.kind not in ("user", "public"):
        raise ApiError("FORBIDDEN", "Sign in to follow batch progress.", 403)
    async with _db(request).connection() as conn:
        cur = await conn.execute("SELECT 1 FROM app.batches WHERE id = %s", (batch_id,))
        if await cur.fetchone() is None:  # RLS: another workspace's batch is simply absent
            raise ApiError("NOT_FOUND", "Batch not found.", 404)
    ticket = request.app.state.stream_tickets.issue(
        batch_id, principal.workspace_id, principal.user_id
    )
    return {"ticket": ticket, "expires_in": request.app.state.stream_tickets.ttl_s}
