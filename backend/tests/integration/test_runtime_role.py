# ruff: noqa: F811
# F811: shared fixtures imported from test_batches / test_webhooks / test_review.
"""M14.1: the API and worker run as a restricted LOGIN role that inherits ``app_backend``.

A throwaway login (``app_runtime_test``, random per-session password, never persisted) is
created on ``lead_triage_test``. The real ingest, review, webhook and worker paths run through
it; append-only tables reject UPDATE/DELETE on that same connection identity; and readiness
plus the pool fail closed for ``postgres`` and for misconfigured roles.
"""

import secrets
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import errors, sql

from app.config import Settings
from app.main import create_app
from app.persistence.db import Database
from app.persistence.identity import DbIdentity

from .test_batches import (  # noqa: F401 - fixtures
    NORTHSTAR,
    harness,
    isolate_queue,
    query,
    tag,
)
from .test_review import ingest_review_lead, review_script
from .test_webhooks import (  # noqa: F401 - fixtures
    local_sender,
    make_client,
    receiver,
    reset_webhook_config,
    run_webhook_worker,
    set_config,
)

pytestmark = pytest.mark.integration

RUNTIME = "app_runtime_test"
NOINHERIT = "app_runtime_noinherit_test"
APPEND_ONLY = (
    "submissions", "extraction_results", "enrichment_results", "llm_call_logs",
    "review_versions", "webhook_attempts", "audit_events", "batch_events",
)  # fmt: skip


def _login(db_url: str, role: str, *, inherit: bool = True) -> str:
    """(Re)create ``role`` as a minimal LOGIN member of app_backend; return its URL."""
    password = secrets.token_urlsafe(24)
    with psycopg.connect(db_url, autocommit=True) as admin:
        exists = admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        verb = "ALTER" if exists else "CREATE"
        admin.execute(
            sql.SQL(
                "{} ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE {} PASSWORD {}"
            ).format(
                sql.SQL(verb),
                sql.Identifier(role),
                sql.SQL("INHERIT" if inherit else "NOINHERIT"),
                sql.Literal(password),
            )
        )
        admin.execute(sql.SQL("GRANT app_backend TO {}").format(sql.Identifier(role)))
    parts = urlsplit(db_url)
    netloc = f"{role}:{quote(password, safe='')}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit(parts._replace(netloc=netloc))


@pytest.fixture(scope="module")
def runtime_url(db_url):
    return _login(db_url, RUNTIME)


def ready(url: str, role: str | None, **extra):
    settings = Settings(
        _env_file=None, database_url=url, db_runtime_role=role, ready_timeout_s=3, **extra
    )
    with TestClient(create_app(settings)) as client:
        return client.get("/api/ready")


# ---------------------------------------------------------------- identity / readiness


def test_runtime_login_has_only_inherited_app_backend_privileges(db_url, runtime_url):
    (row,) = query(
        db_url,
        "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolcanlogin, rolinherit"
        " FROM pg_roles WHERE rolname = %s",
        (RUNTIME,),
    )
    assert row == (False, False, False, False, True, True)
    memberships = query(
        db_url,
        "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid"
        " JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = %s",
        (RUNTIME,),
    )
    assert memberships == [("app_backend",)]
    owned = query(
        db_url,
        "SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner"
        " WHERE r.rolname = %s",
        (RUNTIME,),
    )
    assert owned == [(0,)]


def test_ready_passes_as_restricted_runtime_role(runtime_url):
    response = ready(runtime_url, RUNTIME)
    assert response.status_code == 200, response.text
    role = response.json()["checks"]["db_role"]
    assert role == {"expected": RUNTIME, "actual": RUNTIME, "status": "ok"}
    assert "password" not in response.text.lower() and "55432" not in response.text


def test_ready_fails_closed_when_connected_as_postgres(db_url):
    response = ready(db_url, RUNTIME)
    assert response.status_code == 503
    details = response.json()["error"]["details"]
    assert details["db_role"]["expected"] == RUNTIME
    assert details["db_role"]["actual"] == urlsplit(db_url).username
    assert details["db_role"]["status"] == "rejected"
    assert {"unexpected_role", "superuser"} <= set(details["db_role"]["problems"])
    assert "postgresql://" not in response.text and "@" not in response.text


def test_ready_fails_for_a_different_restricted_role(runtime_url):
    response = ready(runtime_url, "app_runtime")
    assert response.status_code == 503
    role = response.json()["error"]["details"]["db_role"]
    assert role["actual"] == RUNTIME and role["problems"] == ["unexpected_role"]


def test_noinherit_member_is_rejected(db_url):
    url = _login(db_url, NOINHERIT, inherit=False)
    response = ready(url, NOINHERIT)
    assert response.status_code == 503
    assert response.json()["error"]["details"]["db_role"]["problems"] == [
        "not_inheriting_app_backend"
    ]


async def test_pool_never_hands_out_a_wrong_identity_connection(db_url):
    db = Database(db_url, expected_role=RUNTIME, connect_timeout_s=2)
    await db.open()
    try:
        with pytest.raises(Exception):  # noqa: B017 - PoolTimeout: every connection discarded
            async with db.connection(timeout=2) as conn:
                await conn.execute("SELECT 1")
        assert db.last_identity is not None and db.last_identity.current_user != RUNTIME
    finally:
        await db.close()


def test_set_role_is_not_accepted_as_runtime_identity():
    ident = DbIdentity(RUNTIME, RUNTIME, "postgres", False, False, False, False, True, False)
    assert ident.problems == ["role_switched"]


def test_forbidden_runtime_role_names_are_rejected_by_settings():
    for name in ("postgres", "app_backend"):
        with pytest.raises(ValueError):
            Settings(_env_file=None, db_runtime_role=name)
    assert Settings(_env_file=None).expected_db_role is None
    prod = Settings.model_construct(app_env="prod", db_runtime_role=None)
    assert prod.expected_db_role == "app_runtime"


# ---------------------------------------------------------------- application behaviour


@pytest.fixture
def runtime_client(runtime_url, db_url, harness, receiver):
    harness.extractor.script = review_script
    set_config(db_url, receiver.url())
    with make_client(
        runtime_url, harness, local_sender(receiver.port), db_runtime_role=RUNTIME
    ) as client:
        yield client


def test_ingest_review_webhook_and_reads_work_as_runtime_role(runtime_client, db_url, receiver):
    client = runtime_client
    assert client.get("/api/ready").json()["checks"]["db_role"]["status"] == "ok"

    approved = ingest_review_lead(client)
    r = client.post(f"/api/leads/{approved['lead_id']}/review", json={"action": "APPROVE"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED"

    rejected = ingest_review_lead(client)
    r = client.post(f"/api/leads/{rejected['lead_id']}/review", json={"action": "REJECT"})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"

    qualified = client.post(
        "/api/ingest", json={"source": "email", "raw_text": f"{NORTHSTAR} {tag()}"}
    )
    assert qualified.status_code == 201 and qualified.json()["status"] == "AUTO_QUALIFIED"

    assert client.get("/api/leads").status_code == 200
    assert client.get(f"/api/leads/{approved['lead_id']}").status_code == 200
    # Webhook persistence happened under the runtime role: deliveries + attempts stored.
    (status,) = query(
        db_url, "SELECT webhook_status FROM app.leads WHERE id = %s", (approved["lead_id"],)
    )[0]
    assert status == "DELIVERED"
    attempts = query(
        db_url,
        "SELECT count(*) FROM app.webhook_attempts a JOIN app.webhook_deliveries d"
        " ON d.id = a.delivery_id WHERE d.lead_id = %s",
        (approved["lead_id"],),
    )
    assert attempts[0][0] >= 1
    assert len(receiver.requests) >= 2  # approval + auto-qualified, both to the local receiver


async def test_worker_runs_as_runtime_role(runtime_url, db_url, receiver, isolate_queue):
    db = Database(runtime_url, expected_role=RUNTIME, application_name="lead-triage-worker")
    await db.open()
    try:
        await db.pool.wait(timeout=10)
        async with db.connection() as conn:
            cur = await conn.execute("SELECT current_user, session_user")
            assert await cur.fetchone() == (RUNTIME, RUNTIME)
        summary = await run_webhook_worker(db, local_sender(receiver.port))
        assert summary is not None
        assert db.last_identity is not None and db.last_identity.status == "ok"
    finally:
        await db.close()


@pytest.mark.parametrize("table", APPEND_ONLY)
def test_append_only_tables_reject_update_and_delete_as_runtime_login(runtime_url, table):
    with psycopg.connect(runtime_url, autocommit=True) as conn:
        assert conn.execute("SELECT current_user").fetchone() == (RUNTIME,)
        (column,) = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'app'"
            " AND table_name = %s ORDER BY ordinal_position LIMIT 1",
            (table,),
        ).fetchone()
        for statement in (
            sql.SQL("UPDATE app.{t} SET {c} = {c} WHERE false"),
            sql.SQL("DELETE FROM app.{t} WHERE false"),
        ):
            with pytest.raises(errors.InsufficientPrivilege):
                conn.execute(statement.format(t=sql.Identifier(table), c=sql.Identifier(column)))


async def test_worker_entrypoint_exits_3_for_wrong_role(db_url, monkeypatch):
    """The real ``main_async`` refuses to start before building providers or claiming jobs."""
    from app.jobs import worker as worker_mod

    monkeypatch.setenv("DATABASE_URL", db_url)  # migration owner, not the runtime login
    monkeypatch.setenv("DB_RUNTIME_ROLE", RUNTIME)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "1")
    built = []
    monkeypatch.setattr(
        "app.orchestration.services.build_production_orchestrator",
        lambda *a, **k: built.append(1),
    )
    assert await worker_mod.main_async(max_runtime_s=5) == 3
    assert built == []


async def test_worker_entrypoint_starts_as_runtime_role(runtime_url, monkeypatch, isolate_queue):
    from app.jobs import worker as worker_mod

    monkeypatch.setenv("DATABASE_URL", runtime_url)
    monkeypatch.setenv("DB_RUNTIME_ROLE", RUNTIME)
    monkeypatch.setenv("APP_ENV", "test")
    for name in ("GEMINI_API_KEYS", "GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GROQ_API_KEY"):
        monkeypatch.setenv(name, "")  # no external LLM calls from a test
    monkeypatch.setenv("WORKER_IDLE_EXIT_S", "0.5")
    monkeypatch.setenv("WORKER_DRAIN_RESERVE_S", "1")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "0.1")
    assert await worker_mod.main_async(max_runtime_s=10) == 0
