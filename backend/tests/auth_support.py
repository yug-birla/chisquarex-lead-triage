"""Test-only authentication and tenancy helpers.

A locally generated ES256 key signs tokens shaped exactly like Supabase Auth access tokens;
the app verifies them through the real ``TokenVerifier`` (signature, iss, aud, exp, sub).
Nothing here is reachable from production code.
"""

from __future__ import annotations

import time
import uuid
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import jwt
import psycopg
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.persistence.tenant import DbScope
from app.security.auth import TokenVerifier

ISSUER = "https://test-project.supabase.co/auth/v1"
AUDIENCE = "authenticated"
KID = "test-key-1"
_PRIVATE_KEY = ec.generate_private_key(ec.SECP256R1())
PUBLIC_KEY = _PRIVATE_KEY.public_key()

DEFAULT_WS = uuid.UUID("00000000-0000-4000-8000-00000000a001")
DEFAULT_USER = uuid.UUID("00000000-0000-4000-8000-000000000001")
DEFAULT_EMAIL = "owner@example.test"
DEFAULT_SCOPE = DbScope(workspace_id=DEFAULT_WS, user_id=DEFAULT_USER)


async def _resolve(kid):
    return PUBLIC_KEY if kid == KID else None


TEST_VERIFIER = TokenVerifier(issuer=ISSUER, audience=AUDIENCE, key_resolver=_resolve)


def token_for(
    user_id=DEFAULT_USER,
    email: str | None = DEFAULT_EMAIL,
    *,
    expires_in: int = 3600,
    issuer: str = ISSUER,
    audience: str = AUDIENCE,
    key=None,
    kid: str = KID,
    algorithm: str = "ES256",
    **extra,
) -> str:
    now = int(time.time())
    claims = {"sub": str(user_id), "aud": audience, "iss": issuer, "iat": now - 5,
              "exp": now + expires_in, "role": "authenticated", "email": email} | extra  # fmt: skip
    return jwt.encode(claims, key or _PRIVATE_KEY, algorithm=algorithm, headers={"kid": kid})


def auth_headers(user_id=DEFAULT_USER, email=DEFAULT_EMAIL, workspace_id=None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token_for(user_id, email)}"}
    if workspace_id is not None:
        headers["X-Workspace-Id"] = str(workspace_id)
    return headers


def authed_client(app, user_id=DEFAULT_USER, email=DEFAULT_EMAIL, **kwargs) -> TestClient:
    """TestClient whose requests carry a valid token for ``user_id`` (default test owner)."""
    if getattr(app.state, "auth_verifier", None) is None:
        app.state.auth_verifier = TEST_VERIFIER
    headers = auth_headers(user_id, email) | kwargs.pop("headers", {})
    return TestClient(app, headers=headers, **kwargs)


def create_workspace(url: str, owner=DEFAULT_USER, email=DEFAULT_EMAIL, workspace_id=None,
                     name="Test workspace") -> uuid.UUID:  # fmt: skip
    """Insert a workspace + owner membership + webhook config (as the migration owner)."""
    ws = workspace_id or uuid.uuid4()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO app.workspaces (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (ws, name),
        )
        conn.execute(
            "INSERT INTO app.workspace_members (workspace_id, user_id, role, email)"
            " VALUES (%s, %s, 'owner', %s) ON CONFLICT DO NOTHING",
            (ws, owner, email),
        )
        conn.execute(
            "INSERT INTO app.webhook_configs (workspace_id, url, enabled) VALUES (%s, NULL, true)"
            " ON CONFLICT DO NOTHING",
            (ws,),
        )
    return ws


def add_member(url: str, workspace_id, user_id, role="member", email=None) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO app.workspace_members (workspace_id, user_id, role, email)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (workspace_id, user_id, role, email),
        )


def with_workspace(url: str, workspace_id) -> str:
    """Bind direct (fixture) connections to a workspace so inserts get its workspace_id."""
    parts = urlsplit(url)
    params = [(k, v) for k, v in parse_qsl(parts.query) if k != "options"]
    params.append(("options", f"-c app.workspace_id={workspace_id}"))
    return urlunsplit(parts._replace(query=urlencode(params, quote_via=quote)))


def base_url(url: str) -> str:
    parts = urlsplit(url)
    params = [(k, v) for k, v in parse_qsl(parts.query) if k != "options"]
    return urlunsplit(parts._replace(query=urlencode(params, quote_via=quote)))
