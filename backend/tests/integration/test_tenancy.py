# ruff: noqa: F811
# F811: shared fixtures imported from test_batches / test_webhooks.
"""M15: multi-tenant authentication and isolation (mandatory security tests).

Runs on its own database (``lead_triage_tenancy``) with the API and worker connected as a
restricted LOGIN role (member of app_backend, no BYPASSRLS, owns nothing), so the RLS policies
from migration 0003 are genuinely enforced. Tokens are ES256 JWTs verified by the real
TokenVerifier (signature, iss, aud, exp, sub).
"""

import time
import uuid
from urllib.parse import urlsplit, urlunsplit

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from psycopg import errors

from app.config import Settings
from app.jobs.handlers import LeadJobHandler, WebhookJobHandler
from app.jobs.worker import Lane, Worker, WorkerConfig
from app.main import create_app
from app.persistence.db import Database
from app.persistence.migrate import apply_migrations, load_migrations
from app.webhooks.delivery import WebhookDeliveryService
from tests.auth_support import (
    ISSUER,
    TEST_VERIFIER,
    auth_headers,
    create_workspace,
    token_for,
)

from .test_batches import NORTHSTAR, csv_bytes, harness, tag  # noqa: F401 - fixtures
from .test_review import CLINIC, review_script
from .test_runtime_role import _login
from .test_webhooks import factory, local_sender, receiver  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration

RUNTIME = "app_runtime_tenancy_test"
USER_A, USER_B, MEMBER_A = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
EMAIL_A, EMAIL_B, EMAIL_M = "a@tenant-a.test", "b@tenant-b.test", "m@tenant-a.test"
APPEND_ONLY = ("submissions", "extraction_results", "enrichment_results", "llm_call_logs",
               "review_versions", "webhook_attempts", "audit_events", "batch_events")  # fmt: skip


# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def owner_url(db_url):
    parts = urlsplit(db_url)
    admin = urlunsplit(parts._replace(path="/postgres", query=""))
    url = urlunsplit(parts._replace(path="/lead_triage_tenancy", query=""))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS lead_triage_tenancy WITH (FORCE)")
        conn.execute("CREATE DATABASE lead_triage_tenancy")
    with psycopg.connect(url, autocommit=True) as conn:
        apply_migrations(conn, load_migrations())
    return url


@pytest.fixture(scope="module")
def runtime_url(owner_url):
    return _login(owner_url, RUNTIME)


@pytest.fixture(scope="module")
def workspaces(owner_url):
    ws_a = create_workspace(owner_url, USER_A, EMAIL_A, name="Tenant A")
    ws_b = create_workspace(owner_url, USER_B, EMAIL_B, name="Tenant B")
    return ws_a, ws_b


@pytest.fixture
def app(runtime_url, workspaces, harness, receiver):
    harness.extractor.script = review_script
    for host in ("tenant-a.test", "tenant-b.test"):
        harness.mx.table[host] = []
    settings = Settings(
        _env_file=None,
        database_url=runtime_url,
        db_runtime_role=RUNTIME,
        batch_uploads_per_window=1000,
        ingest_rate_per_minute=1000,
        review_per_minute=1000,
    )

    def build():
        return create_app(
            settings,
            services_factory=factory(harness, local_sender(receiver.port)),
            auth_verifier=TEST_VERIFIER,
        )

    with TestClient(build()) as client:
        client.build_app = build
        yield client


def as_user(client, user, email, **extra):
    return auth_headers(user, email) | extra


def ingest(client, headers, text):
    r = client.post("/api/ingest", json={"source": "email", "raw_text": text}, headers=headers)
    assert r.status_code in (200, 201, 202), r.text
    return r.json()


@pytest.fixture
def two_tenants(app, workspaces):
    """Workspace A and B each with one NEEDS_REVIEW lead and one AUTO_QUALIFIED lead."""
    ha, hb = as_user(app, USER_A, EMAIL_A), as_user(app, USER_B, EMAIL_B)
    data = {
        "a_review": ingest(app, ha, f"{CLINIC} tenant-a {tag()}"),
        "b_review": ingest(app, hb, f"{CLINIC} tenant-b {tag()}"),
        "a_qual": ingest(app, ha, f"{NORTHSTAR} tenant-a {tag()}"),
        "b_qual": ingest(app, hb, f"{NORTHSTAR} tenant-b {tag()}"),
    }
    return app, ha, hb, data


def lead_ids(client, headers) -> set[str]:
    r = client.get("/api/leads", params={"page_size": 100}, headers=headers)
    assert r.status_code == 200, r.text
    return {item["lead_id"] for item in r.json()["items"]}


# ---------------------------------------------------------------- 1, 2: own data


def test_each_user_creates_and_reads_own_workspace_leads(two_tenants):
    client, ha, hb, d = two_tenants
    a_ids, b_ids = lead_ids(client, ha), lead_ids(client, hb)
    assert {d["a_review"]["lead_id"], d["a_qual"]["lead_id"]} <= a_ids
    assert {d["b_review"]["lead_id"], d["b_qual"]["lead_id"]} <= b_ids
    for lead in (d["a_review"], d["a_qual"]):
        assert client.get(f"/api/leads/{lead['lead_id']}", headers=ha).status_code == 200
    for lead in (d["b_review"], d["b_qual"]):
        assert client.get(f"/api/leads/{lead['lead_id']}", headers=hb).status_code == 200


# ---------------------------------------------------------------- 3, 4, 5: no cross access


@pytest.mark.parametrize("direction", ["a_to_b", "b_to_a"])
def test_no_cross_tenant_list_read_modify_review_or_export(two_tenants, direction):
    client, ha, hb, d = two_tenants
    me, other = (ha, "b") if direction == "a_to_b" else (hb, "a")
    foreign = [d[f"{other}_review"]["lead_id"], d[f"{other}_qual"]["lead_id"]]

    assert not set(foreign) & lead_ids(client, me)
    for lead_id in foreign:
        for path in ("", "/trace", "/review-history", "/webhook/attempts"):
            r = client.get(f"/api/leads/{lead_id}{path}", headers=me)
            assert r.status_code == 404, (path, r.text)
            assert lead_id not in r.text and "tenant-" + other not in r.text
        for action in ("APPROVE", "REJECT"):
            r = client.post(f"/api/leads/{lead_id}/review", json={"action": action}, headers=me)
            assert r.status_code == 404, r.text
        assert client.post(f"/api/leads/{lead_id}/webhook/retry", headers=me).status_code == 404

    export = client.get("/api/leads/export", headers=me)
    assert export.status_code == 200
    assert not any(lead_id in export.text for lead_id in foreign)

    overview = client.get("/api/overview", headers=me).json()
    assert overview["counts"]["total"] == len(lead_ids(client, me))
    recent = {r["lead_id"] for r in overview["recent_leads"]}
    assert not set(foreign) & recent
    # The foreign leads are untouched.
    owner = ha if other == "a" else hb
    assert client.get(f"/api/leads/{foreign[0]}", headers=owner).json()["status"] == "NEEDS_REVIEW"


# ---------------------------------------------------------------- 6: batches, SSE, CSV


def test_cross_tenant_batch_sse_and_csv_are_denied(app, workspaces):
    ha, hb = as_user(app, USER_A, EMAIL_A), as_user(app, USER_B, EMAIL_B)
    data = csv_bytes([("email", f"{NORTHSTAR} batch-a {tag()}", "")])
    up = app.post("/api/batches", files={"file": ("a.csv", data, "text/csv")}, headers=ha)
    assert up.status_code == 202, up.text
    bid = up.json()["batch_id"]

    assert app.get(f"/api/batches/{bid}", headers=ha).status_code == 200
    assert app.get(f"/api/batches/{bid}", headers=hb).status_code == 404
    assert bid not in app.get("/api/batches", headers=hb).text
    assert app.post(f"/api/batches/{bid}/stream-ticket", headers=hb).status_code == 404
    # A's valid ticket cannot be replayed for another batch, and a tampered one is refused.
    ticket = app.post(f"/api/batches/{bid}/stream-ticket", headers=ha).json()["ticket"]
    other = uuid.uuid4()
    assert app.get(f"/api/batches/{other}/events", params={"ticket": ticket}).status_code == 401
    forged = ticket[:-2] + ("AA" if not ticket.endswith("AA") else "BB")
    assert app.get(f"/api/batches/{bid}/events", params={"ticket": forged}).status_code == 401
    assert app.get(f"/api/batches/{bid}/events").status_code == 401
    assert bid not in app.get("/api/leads/export", headers=hb).text


# ---------------------------------------------------------------- 7: history isolation


def test_review_history_and_webhook_history_are_tenant_isolated(two_tenants):
    client, ha, hb, d = two_tenants
    a_lead = d["a_review"]["lead_id"]
    r = client.post(f"/api/leads/{a_lead}/review", json={"action": "APPROVE"}, headers=ha)
    assert r.status_code == 200, r.text
    assert client.get(f"/api/leads/{a_lead}/review-history", headers=ha).json()["review_versions"]
    assert client.get(f"/api/leads/{a_lead}/review-history", headers=hb).status_code == 404
    assert client.get(f"/api/leads/{a_lead}/webhook/attempts", headers=hb).status_code == 404

    # Webhook settings are per workspace: A's destination is invisible to B.
    put = client.put("/api/settings/webhook", json={"url": "https://webhook.site/tenant-a-1234",
                                                    "enabled": False}, headers=ha)  # fmt: skip
    assert put.status_code == 200, put.text
    b_view = client.get("/api/settings/webhook", headers=hb).json()
    assert b_view["configured"] is False and "1234" not in str(b_view)
    a_stats = client.get("/api/settings/webhook", headers=ha).json()["recent_deliveries"]
    b_stats = b_view["recent_deliveries"]
    assert a_stats["total"] >= 1 and b_stats["total"] < a_stats["total"] + 10  # sanity


# ---------------------------------------------------------------- 8: no workspace switching


def test_workspace_cannot_be_changed_by_request_parameters(two_tenants, workspaces):
    client, ha, _, d = two_tenants
    _, ws_b = workspaces
    forged = as_user(client, USER_A, EMAIL_A, **{"X-Workspace-Id": str(ws_b)})
    r = client.get("/api/leads", headers=forged)
    assert (r.status_code, r.json()["error"]["code"]) == (403, "WORKSPACE_FORBIDDEN")
    bad = as_user(client, USER_A, EMAIL_A, **{"X-Workspace-Id": "not-a-uuid"})
    assert client.get("/api/leads", headers=bad).status_code == 403
    # Query/body parameters naming a workspace are ignored.
    ids = {i["lead_id"] for i in client.get("/api/leads", params={"workspace_id": str(ws_b)},
                                        headers=ha).json()["items"]}  # fmt: skip
    assert d["b_review"]["lead_id"] not in ids
    r = client.post("/api/ingest", json={"source": "email", "workspace_id": str(ws_b),
                                         "raw_text": f"{CLINIC} smuggle {tag()}"}, headers=ha)  # fmt: skip
    # An injected workspace_id is ignored: the lead lands in the caller's own workspace.
    assert r.status_code in (200, 201, 202), r.text
    smuggled = r.json()["lead_id"]
    assert smuggled in lead_ids(client, ha)
    assert smuggled not in lead_ids(client, as_user(client, USER_B, EMAIL_B))


# ---------------------------------------------------------------- 9: logged out / bad tokens


@pytest.mark.parametrize(
    "path",
    ["/api/overview", "/api/leads", "/api/leads/export", "/api/batches", "/api/settings/webhook",
     "/api/workspace", "/api/me", f"/api/leads/{uuid.uuid4()}"],
)  # fmt: skip
def test_logged_out_user_gets_nothing(app, path):
    r = app.get(path)
    assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_REQUIRED"
    assert r.headers.get("www-authenticate") == "Bearer"


def test_invalid_tokens_are_rejected(app, workspaces):
    other_key = ec.generate_private_key(ec.SECP256R1())
    now = int(time.time())
    hs = jwt.encode({"sub": str(USER_A), "aud": "authenticated", "iss": ISSUER, "iat": now,
                     "exp": now + 60}, "x" * 32, algorithm="HS256")  # fmt: skip
    bad = {
        "expired": token_for(USER_A, expires_in=-120),
        "wrong_issuer": token_for(USER_A, issuer="https://evil.supabase.co/auth/v1"),
        "wrong_audience": token_for(USER_A, audience="anon"),
        "foreign_key": token_for(USER_A, key=other_key),
        "unknown_kid": token_for(USER_A, kid="other"),
        "hs256": hs,
        "garbage": "not.a.jwt",
        "anon_role": token_for(USER_A, role="anon"),
    }
    for name, token in bad.items():
        r = app.get("/api/leads", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, name
    expired = app.get("/api/leads", headers={"Authorization": f"Bearer {bad['expired']}"})
    assert expired.json()["error"]["code"] == "AUTH_EXPIRED"


# ---------------------------------------------------------------- 10: same account, 2 sessions


def test_same_account_in_two_sessions_sees_the_same_data(two_tenants, app):
    _, _, _, d = two_tenants
    # Two independent sessions: separate clients, separately issued tokens (no shared state).
    t1 = {"Authorization": f"Bearer {token_for(USER_A, EMAIL_A)}"}
    time.sleep(1.1)
    t2 = {"Authorization": f"Bearer {token_for(USER_A, EMAIL_A)}"}
    assert t1 != t2
    # Two independent app instances (separate connection pools, no shared memory) stand in
    # for two devices/browsers; only the database and the token identity are shared.
    with TestClient(app.build_app()) as laptop, TestClient(app.build_app()) as phone:
        me1, me2 = laptop.get("/api/me", headers=t1).json(), phone.get("/api/me", headers=t2).json()
        assert me1["active_workspace_id"] == me2["active_workspace_id"]
        assert lead_ids(laptop, t1) == lead_ids(phone, t2)
        lead = d["a_review"]["lead_id"]
        r = laptop.post(f"/api/leads/{lead}/review", json={"action": "REJECT"}, headers=t1)
        assert r.status_code in (200, 409), r.text  # 409 if an earlier test already reviewed
        h1 = laptop.get(f"/api/leads/{lead}/review-history", headers=t1).json()
        h2 = phone.get(f"/api/leads/{lead}/review-history", headers=t2).json()
        assert h1 == h2 and h1["review_versions"]


def test_first_sign_in_creates_exactly_one_workspace(app):
    newcomer = uuid.uuid4()
    h = {"Authorization": f"Bearer {token_for(newcomer, 'new@x.test')}"}
    assert app.get("/api/leads", headers=h).json()["error"]["code"] == "NO_WORKSPACE"
    first = app.get("/api/me", headers=h).json()
    second = app.get("/api/me", headers=h).json()
    assert len(first["workspaces"]) == 1 and first["workspaces"][0]["role"] == "owner"
    assert first["active_workspace_id"] == second["active_workspace_id"]
    assert app.get("/api/leads", headers=h).json()["items"] == []


# ---------------------------------------------------------------- 11: shared workspace


def test_invited_member_shares_workspace_data_but_not_owner_powers(two_tenants):
    client, ha, hb, d = two_tenants
    hm = as_user(client, MEMBER_A, EMAIL_M)
    invite = client.post("/api/workspace/invites", headers=ha)
    assert invite.status_code == 201
    assert client.post("/api/workspace/invites", headers=hm).status_code in (403, 404, 401)
    joined = client.post("/api/workspaces/join", json={"code": invite.json()["code"]}, headers=hm)
    assert joined.status_code == 200, joined.text
    reuse = client.post("/api/workspaces/join", json={"code": invite.json()["code"]},
                        headers=as_user(client, uuid.uuid4(), "x@x.test"))  # fmt: skip
    assert reuse.status_code == 400  # single use

    assert d["a_qual"]["lead_id"] in lead_ids(client, hm)
    assert d["b_qual"]["lead_id"] not in lead_ids(client, hm)
    assert client.get(f"/api/leads/{d['a_qual']['lead_id']}", headers=hm).status_code == 200
    r = client.put("/api/settings/webhook", json={"url": None, "enabled": True}, headers=hm)
    assert r.json()["error"]["code"] == "WORKSPACE_OWNER_REQUIRED"
    members = client.get("/api/workspace", headers=hm).json()["members"]
    assert {m["role"] for m in members} == {"owner", "member"}
    # B's owner cannot use A's invite flow to see A's members.
    assert EMAIL_M not in client.get("/api/workspace", headers=hb).text


# ---------------------------------------------------------------- ingest keys


def test_ingest_key_is_create_only_and_tenant_bound(app, workspaces, owner_url):
    ha, hb = as_user(app, USER_A, EMAIL_A), as_user(app, USER_B, EMAIL_B)
    assert app.post("/api/workspace/ingest-keys", json={"label": "site"},
                    headers=as_user(app, MEMBER_A, EMAIL_M)).status_code in (403, 404)  # fmt: skip
    created = app.post("/api/workspace/ingest-keys", json={"label": "site"}, headers=ha)
    assert created.status_code == 201
    key = created.json()["key"]
    assert key not in app.get("/api/workspace/ingest-keys", headers=ha).text  # shown once

    text = f"{NORTHSTAR} via-key {tag()}"
    r = app.post("/api/ingest", json={"source": "form", "raw_text": text},
                 headers={"X-Ingest-Key": key})  # fmt: skip
    assert r.status_code == 202, r.text
    assert set(r.json()) == {"accepted", "submission_id", "request_id"}  # no lead data echoed
    # A duplicate does not reveal the existing lead either.
    dup = app.post("/api/ingest", json={"source": "form", "raw_text": text},
                   headers={"X-Ingest-Key": key})  # fmt: skip
    assert set(dup.json()) == {"accepted", "submission_id", "request_id"}

    ws_a, _ = workspaces
    with psycopg.connect(owner_url) as conn:
        placed = conn.execute(
            "SELECT DISTINCT workspace_id FROM app.submissions WHERE raw_text = %s", (text,)
        ).fetchall()
    assert placed == [(ws_a,)]
    lead_id = None
    with psycopg.connect(owner_url) as conn:
        lead_id = str(conn.execute("SELECT lead_id FROM app.submissions WHERE raw_text = %s",
                                   (text,)).fetchone()[0])  # fmt: skip
    assert lead_id in lead_ids(app, ha) and lead_id not in lead_ids(app, hb)
    for path in ("/api/leads", "/api/leads/export", "/api/overview", "/api/batches"):
        assert app.get(path, headers={"X-Ingest-Key": key}).status_code == 401, path

    key_id = created.json()["id"]
    assert app.post(f"/api/workspace/ingest-keys/{key_id}/revoke", headers=hb).status_code == 404
    assert app.post(f"/api/workspace/ingest-keys/{key_id}/revoke", headers=ha).status_code == 200
    revoked = app.post("/api/ingest", json={"source": "form", "raw_text": f"x {tag()}"},
                       headers={"X-Ingest-Key": key})  # fmt: skip
    assert revoked.status_code == 401


# ---------------------------------------------------------------- 12: worker tenant safety


async def test_worker_processes_each_job_in_its_own_workspace(
    runtime_url, owner_url, workspaces, harness, receiver
):
    ws_a, ws_b = workspaces
    harness.extractor.script = review_script
    # Accept one submission per workspace through the real intake path (as the API would), then
    # simulate an API crash: the inline lease expires and the worker must resume each job.
    from app.domain.intake import IntakeRequest
    from app.orchestration.intake import accept_submission
    from app.persistence.tenant import use_scope, workspace_scope

    jobs = {}
    intake_db = Database(runtime_url, expected_role=RUNTIME)
    await intake_db.open()
    try:
        for ws in (ws_a, ws_b):
            with use_scope(workspace_scope(ws)):
                async with intake_db.connection(timeout=10) as conn:
                    result = await accept_submission(
                        conn, IntakeRequest("email", f"{CLINIC} worker-{ws} {tag()}", None),
                        channel="API", correlation_id="t", job_owner="crashed-api",
                    )  # fmt: skip
            jobs[ws] = result.lead_id
    finally:
        await intake_db.close()
    with psycopg.connect(owner_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.job_queue SET lease_expires_at = now() - interval '1 second'"
            " WHERE locked_by = 'crashed-api' AND status = 'RUNNING'"
        )

    db = Database(runtime_url, expected_role=RUNTIME, application_name="lead-triage-worker")
    await db.open()
    try:
        await db.pool.wait(timeout=10)
        from app.orchestration.services import build_production_orchestrator  # noqa: F401
        from tests.integration.test_webhooks import factory as svc_factory

        services = await svc_factory(harness, local_sender(receiver.port))(
            Settings(_env_file=None), db
        )
        worker = Worker(
            db,
            [LeadJobHandler(db, services.orchestrator, budget_s=5),
             WebhookJobHandler(WebhookDeliveryService(db, local_sender(receiver.port)))],
            config=WorkerConfig(
                lanes=(Lane("lead", ("PROCESS_SUBMISSION",), 2),
                       Lane("webhook", ("DELIVER_WEBHOOK",), 1)),
                max_runtime_s=20, drain_reserve_s=1, idle_exit_s=0.5, due_horizon_s=0.1,
                poll_interval_s=0.05, job_heartbeat_s=0.5, run_heartbeat_s=1,
            ),
        )  # fmt: skip
        report = await worker.run()
        await services.aclose()
    finally:
        await db.close()
    assert report.failed == 0 and report.succeeded >= 2

    with psycopg.connect(owner_url) as conn:  # owner: sees everything, checks consistency
        for ws, lead in jobs.items():
            status = conn.execute("SELECT lead_status FROM app.leads WHERE id = %s",
                                  (lead,)).fetchone()[0]  # fmt: skip
            assert status == "NEEDS_REVIEW"
            for table in ("pipeline_runs", "audit_events", "review_versions"):
                rows = conn.execute(
                    f"SELECT DISTINCT workspace_id FROM app.{table} WHERE lead_id = %s", (lead,)
                ).fetchall()
                assert rows in ([], [(ws,)]), (table, rows)
            runs = conn.execute(
                "SELECT DISTINCT e.workspace_id FROM app.extraction_results e JOIN"
                " app.pipeline_runs r ON r.id = e.pipeline_run_id WHERE r.lead_id = %s",
                (lead,),
            ).fetchall()
            assert runs == [(ws,)]


def test_composite_keys_forbid_cross_workspace_references(owner_url, workspaces):
    """Even the owner (no RLS) cannot attach a child row in B to a parent lead in A."""
    ws_a, ws_b = workspaces
    with psycopg.connect(owner_url, autocommit=True) as conn:
        conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ws_a),))
        lead_a = conn.execute(
            "INSERT INTO app.leads (fingerprint, source) VALUES (%s, 'email') RETURNING id",
            (uuid.uuid4().hex * 2,),
        ).fetchone()[0]
        conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ws_b),))
        with pytest.raises(errors.ForeignKeyViolation):
            conn.execute(
                "INSERT INTO app.submissions (lead_id, source, raw_text, fingerprint, channel)"
                " VALUES (%s, 'email', 'x', %s, 'API')",
                (lead_a, uuid.uuid4().hex * 2),
            )


# ---------------------------------------------------------------- 13: RLS without app filters


def test_rls_blocks_cross_tenant_queries_without_application_filters(runtime_url, workspaces,
                                                                      two_tenants):  # fmt: skip
    ws_a, ws_b = workspaces
    _, _, _, d = two_tenants
    with psycopg.connect(runtime_url, autocommit=True) as conn:
        assert conn.execute("SELECT current_user").fetchone()[0] == RUNTIME

        def as_ws(ws, scope=""):
            conn.execute(
                "SELECT set_config('app.workspace_id', %s, false), set_config('app.scope', %s,"
                " false)", (str(ws) if ws else "", scope),
            )  # fmt: skip

        as_ws(None)
        for table in ("leads", "submissions", "audit_events", "webhook_configs", "ingest_keys",
                      "workspace_invites", "job_queue", "workspaces", "workspace_members"):  # fmt: skip
            assert conn.execute(f"SELECT count(*) FROM app.{table}").fetchone()[0] == 0, table
        with pytest.raises((errors.NotNullViolation, errors.InsufficientPrivilege)):  # fail closed
            conn.execute("INSERT INTO app.leads (fingerprint, source) VALUES (%s, 'email')",
                         (uuid.uuid4().hex * 2,))  # fmt: skip

        as_ws(ws_a)
        a_ws_ids = {r[0] for r in conn.execute("SELECT DISTINCT workspace_id FROM app.leads")}
        assert a_ws_ids == {ws_a}
        b_lead = d["b_review"]["lead_id"]
        assert conn.execute("SELECT count(*) FROM app.leads WHERE id = %s",
                            (b_lead,)).fetchone()[0] == 0  # fmt: skip
        cur = conn.execute("UPDATE app.leads SET summary = 'pwned' WHERE id = %s", (b_lead,))
        assert cur.rowcount == 0
        with pytest.raises(errors.InsufficientPrivilege):  # WITH CHECK: cannot write into B
            conn.execute(
                "INSERT INTO app.leads (workspace_id, fingerprint, source)"
                " VALUES (%s, %s, 'email')", (ws_b, uuid.uuid4().hex * 2),
            )  # fmt: skip
        with pytest.raises(errors.InsufficientPrivilege):  # cannot move a row to B
            conn.execute("UPDATE app.leads SET workspace_id = %s", (ws_b,))
        # Append-only protections are unchanged under tenancy.
        for table in APPEND_ONLY:
            for stmt in (f"UPDATE app.{table} SET workspace_id = workspace_id",
                         f"DELETE FROM app.{table}"):  # fmt: skip
                with pytest.raises(errors.InsufficientPrivilege):
                    conn.execute(stmt)

        as_ws(None, "system")  # worker scheduling scope: job ids only, no customer content
        assert conn.execute("SELECT count(*) FROM app.leads").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM app.submissions").fetchone()[0] == 0
        assert conn.execute("SELECT count(DISTINCT workspace_id) FROM app.job_queue"
                            ).fetchone()[0] >= 1  # fmt: skip

        attrs = conn.execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        assert attrs == (False, False)
