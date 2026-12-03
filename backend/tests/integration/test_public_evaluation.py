# ruff: noqa: F811
# F811: shared fixtures imported from test_batches / test_webhooks.
"""M15.1: public evaluation mode next to authenticated multi-tenant SaaS.

Runs on its own database (``lead_triage_evaluation``) with the API connected as a restricted
LOGIN role (member of app_backend, no BYPASSRLS), so every check below is enforced by the same
RLS policies as customer traffic. The evaluation workspace is provisioned with the documented
owner script (docs/sql/m15_1_provision_evaluation_workspace.sql), and a member-less "legacy"
workspace holds pre-existing data that must stay invisible to everyone.
"""

import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import errors

from app.config import Settings
from app.main import create_app
from app.persistence.migrate import apply_migrations, load_migrations
from tests.auth_support import TEST_VERIFIER, auth_headers, create_workspace

from .test_batches import NORTHSTAR, csv_bytes, harness, tag  # noqa: F401 - fixtures
from .test_review import CLINIC, review_script
from .test_runtime_role import _login
from .test_webhooks import PUBLIC_DNS, factory, local_sender, receiver  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration

RUNTIME = "app_runtime_evaluation_test"
PROVISION_SQL = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "sql"
    / "m15_1_provision_evaluation_workspace.sql"
)
USER_A, USER_B, USER_L = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
EMAIL_A, EMAIL_B, EMAIL_L = "a@cust-a.test", "b@cust-b.test", "l@legacy.test"


# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def owner_url(db_url):
    parts = urlsplit(db_url)
    admin = urlunsplit(parts._replace(path="/postgres", query=""))
    url = urlunsplit(parts._replace(path="/lead_triage_evaluation", query=""))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS lead_triage_evaluation WITH (FORCE)")
        conn.execute("CREATE DATABASE lead_triage_evaluation")
    with psycopg.connect(url, autocommit=True) as conn:
        apply_migrations(conn, load_migrations())
    return url


@pytest.fixture(scope="module")
def runtime_url(owner_url):
    return _login(owner_url, RUNTIME)


def provision(owner_url):
    with psycopg.connect(owner_url, autocommit=True) as conn:
        conn.execute(PROVISION_SQL.read_text(encoding="utf-8"))
        return conn.execute("SELECT id FROM app.workspaces WHERE kind = 'evaluation'").fetchone()[0]


@pytest.fixture(scope="module")
def workspaces(owner_url):
    ws_a = create_workspace(owner_url, USER_A, EMAIL_A, name="Customer A")
    ws_b = create_workspace(owner_url, USER_B, EMAIL_B, name="Customer B")
    ws_l = create_workspace(owner_url, USER_L, EMAIL_L, name="Legacy (pre-tenancy data)")
    ws_eval = provision(owner_url)
    assert provision(owner_url) == ws_eval  # the provisioning script is idempotent
    return {"a": ws_a, "b": ws_b, "legacy": ws_l, "eval": ws_eval}


def settings_for(runtime_url, **extra):
    values = {
        "database_url": runtime_url,
        "db_runtime_role": RUNTIME,
        "public_evaluation_mode": True,
        "batch_uploads_per_window": 1000,
        "ingest_rate_per_minute": 1000,
        "review_per_minute": 1000,
        "public_requests_per_minute": 1000,
    } | extra
    return Settings(_env_file=None, **values)


@pytest.fixture
def app(runtime_url, workspaces, harness, receiver):
    harness.extractor.script = review_script
    for host in ("cust-a.test", "cust-b.test", "legacy.test"):
        harness.mx.table[host] = []

    def build(**extra):
        return create_app(
            settings_for(runtime_url, **extra),
            services_factory=factory(harness, local_sender(receiver.port), PUBLIC_DNS),
            auth_verifier=TEST_VERIFIER,
        )

    with TestClient(build()) as client:
        client.build_app = build
        yield client


def ingest(client, headers, text):
    r = client.post("/api/ingest", json={"source": "email", "raw_text": text}, headers=headers)
    assert r.status_code in (200, 201, 202), r.text
    return r.json()


@pytest.fixture
def seeded(app, owner_url, workspaces):
    """Customer A, customer B and the legacy workspace each hold leads; legacy then loses its
    only member and is reclassified, exactly as pre-tenancy data looks after 0003 + 0004."""
    ha, hb = auth_headers(USER_A, EMAIL_A), auth_headers(USER_B, EMAIL_B)
    data = {
        "a": ingest(app, ha, f"{NORTHSTAR} cust-a {tag()}"),
        "b": ingest(app, hb, f"{NORTHSTAR} cust-b {tag()}"),
    }
    with psycopg.connect(owner_url, autocommit=True) as conn:
        kind = conn.execute(
            "SELECT kind FROM app.workspaces WHERE id = %s", (workspaces["legacy"],)
        ).fetchone()[0]
    if kind == "customer":
        data["legacy"] = ingest(app, auth_headers(USER_L, EMAIL_L), f"{CLINIC} legacy {tag()}")
        with psycopg.connect(owner_url, autocommit=True) as conn:
            conn.execute(
                "DELETE FROM app.workspace_members WHERE workspace_id = %s",
                (workspaces["legacy"],),
            )
            conn.execute(
                "UPDATE app.workspaces SET kind = 'legacy' WHERE id = %s", (workspaces["legacy"],)
            )
    with psycopg.connect(owner_url, autocommit=True) as conn:
        data["legacy_ids"] = {
            str(r[0])
            for r in conn.execute(
                "SELECT id FROM app.leads WHERE workspace_id = %s", (workspaces["legacy"],)
            )
        }
    assert data["legacy_ids"]
    return app, ha, hb, data


def lead_ids(client, headers=None) -> set[str]:
    r = client.get("/api/leads", params={"page_size": 100}, headers=headers or {})
    assert r.status_code == 200, r.text
    return {item["lead_id"] for item in r.json()["items"]}


def workspace_of(owner_url, lead_id):
    with psycopg.connect(owner_url, autocommit=True) as conn:
        row = conn.execute(
            "SELECT workspace_id FROM app.leads WHERE id = %s", (lead_id,)
        ).fetchone()
    return row[0]


# ---------------------------------------------------------------- 2, 3: public ingestion


def test_anonymous_ingest_succeeds_and_is_stored_only_in_evaluation_workspace(
    app, owner_url, workspaces
):
    r = app.post("/api/ingest", json={"source": "email", "raw_text": f"{NORTHSTAR} {tag()}"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "AUTO_QUALIFIED" and body["duplicate"] is False
    assert workspace_of(owner_url, body["lead_id"]) == workspaces["eval"]
    # Visible anonymously, and through the normal lead routes.
    assert body["lead_id"] in lead_ids(app)
    for path in ("", "/trace", "/review-history", "/webhook/attempts"):
        assert app.get(f"/api/leads/{body['lead_id']}{path}").status_code == 200, path


PS_KEYS = {"lead_id", "status", "extracted", "enrichment", "routing_reason"}


def test_anonymous_duplicate_returns_the_evaluation_lead_in_the_ps_contract(app):
    text = f"{NORTHSTAR} dup {tag()}"
    first = app.post("/api/ingest", json={"source": "email", "raw_text": text})
    assert first.status_code == 201, first.text
    again = app.post("/api/ingest", json={"source": "email", "raw_text": text})
    assert again.status_code == 200, again.text
    body = again.json()
    assert PS_KEYS <= set(body)
    assert body["duplicate"] is True and body["lead_id"] == first.json()["lead_id"]
    for key in ("status", "extracted", "enrichment", "routing_reason"):
        assert body[key] == first.json()[key], key
    # No internal tenancy or provider details in the contract.
    assert set(body) == PS_KEYS | {
        "pipeline_run_id", "processing_status", "webhook_status", "extraction_outcome",
        "submission_id", "duplicate", "duplicate_match_reason", "request_id",
    }  # fmt: skip
    assert "workspace" not in again.text and "llm_call" not in again.text


def raw_texts(owner_url, workspace_id):
    with psycopg.connect(owner_url, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT DISTINCT ON (lead_id) lead_id, source, raw_text FROM app.submissions"
            " WHERE workspace_id = %s ORDER BY lead_id, received_at",
            (workspace_id,),
        ).fetchall()
    return [(str(r[0]), r[1], r[2]) for r in rows]


def test_anonymous_duplicate_cannot_retrieve_legacy_or_customer_leads(
    seeded, owner_url, workspaces
):
    client, _, _, _ = seeded
    for name in ("a", "b", "legacy"):
        for lead_id, source, text in raw_texts(owner_url, workspaces[name]):
            r = client.post("/api/ingest", json={"source": source, "raw_text": text})
            assert r.status_code in (201, 202), (name, r.text)  # a new lead, never a match
            body = r.json()
            assert body["duplicate"] is False and body["lead_id"] != lead_id
            assert lead_id not in r.text
            assert workspace_of(owner_url, body["lead_id"]) == workspaces["eval"]


def test_customer_duplicates_stay_inside_the_customer_workspace(seeded, owner_url, workspaces):
    client, ha, hb, _ = seeded
    # Own resubmission: full contract for the caller's own lead.
    (a_lead, a_source, a_text), *_ = raw_texts(owner_url, workspaces["a"])
    own = client.post("/api/ingest", json={"source": a_source, "raw_text": a_text}, headers=ha)
    assert own.status_code == 200, own.text
    assert own.json()["duplicate"] is True and PS_KEYS <= set(own.json())
    # B submitting A's exact text gets a new lead in B, never A's lead.
    cross = client.post("/api/ingest", json={"source": a_source, "raw_text": a_text}, headers=hb)
    assert cross.status_code in (201, 202), cross.text
    assert cross.json()["duplicate"] is False and cross.json()["lead_id"] != a_lead
    assert workspace_of(owner_url, cross.json()["lead_id"]) == workspaces["b"]
    # The evaluation workspace's leads are equally out of reach for a customer.
    pub = ingest(client, {}, f"{NORTHSTAR} pub-dup {tag()}")
    text = raw_texts(owner_url, workspaces["eval"])
    pub_text = next(t for lid, _, t in text if lid == pub["lead_id"])
    r = client.post("/api/ingest", json={"source": "email", "raw_text": pub_text}, headers=ha)
    assert r.json()["duplicate"] is False and r.json()["lead_id"] != pub["lead_id"]


def test_ingest_key_duplicates_stay_acknowledgement_only(seeded, owner_url, workspaces):
    client, ha, _, _ = seeded
    created = client.post("/api/workspace/ingest-keys", json={"label": "site"}, headers=ha)
    assert created.status_code == 201, created.text
    key = {"X-Ingest-Key": created.json()["key"]}
    (a_lead, a_source, a_text), *_ = raw_texts(owner_url, workspaces["a"])
    r = client.post("/api/ingest", json={"source": a_source, "raw_text": a_text}, headers=key)
    assert r.status_code == 202, r.text
    assert set(r.json()) == {"accepted", "submission_id", "request_id"}
    assert a_lead not in r.text and "extracted" not in r.text and "status" not in r.text


def test_anonymous_full_evaluation_flow_review_batch_sse_export(app, owner_url, workspaces):
    clinic = ingest(app, {}, f"{CLINIC} flow {tag()}")
    assert clinic["status"] == "NEEDS_REVIEW"
    r = app.post(f"/api/leads/{clinic['lead_id']}/review", json={"action": "APPROVE"})
    assert r.status_code == 200, r.text
    assert app.get(f"/api/leads/{clinic['lead_id']}/review-history").json()["review_versions"]

    up = app.post(
        "/api/batches",
        files={"file": ("e.csv", csv_bytes([("email", f"{NORTHSTAR} b {tag()}", "")]), "text/csv")},
    )
    assert up.status_code == 202, up.text
    bid = up.json()["batch_id"]
    with psycopg.connect(owner_url, autocommit=True) as conn:
        ws = conn.execute("SELECT workspace_id FROM app.batches WHERE id = %s", (bid,)).fetchone()
    assert ws[0] == workspaces["eval"]
    assert app.get(f"/api/batches/{bid}").status_code == 200
    ticket = app.post(f"/api/batches/{bid}/stream-ticket")
    assert ticket.status_code == 200, ticket.text
    # The anonymous ticket is bound to this batch: it cannot follow another one.
    other = app.get(
        f"/api/batches/{uuid.uuid4()}/events", params={"ticket": ticket.json()["ticket"]}
    )
    assert other.status_code == 401

    export = app.get("/api/leads/export")
    assert export.status_code == 200 and clinic["lead_id"] in export.text
    assert app.get("/api/overview").status_code == 200


# ---------------------------------------------------------------- 4, 5: no other workspace


def test_anonymous_cannot_reach_legacy_or_customer_records(seeded):
    client, ha, hb, d = seeded
    foreign = {d["a"]["lead_id"], d["b"]["lead_id"], *d["legacy_ids"]}
    assert not foreign & lead_ids(client)
    for lead_id in foreign:
        for path in ("", "/trace", "/review-history", "/webhook/attempts"):
            r = client.get(f"/api/leads/{lead_id}{path}")
            assert r.status_code == 404, (path, r.text)
            assert lead_id not in r.text
        for action in ("APPROVE", "REJECT"):
            assert (
                client.post(f"/api/leads/{lead_id}/review", json={"action": action}).status_code
                == 404
            )
        assert client.post(f"/api/leads/{lead_id}/webhook/retry").status_code == 404
    export = client.get("/api/leads/export").text
    assert not any(lead_id in export for lead_id in foreign)
    overview = client.get("/api/overview").json()
    assert not foreign & {r["lead_id"] for r in overview["recent_leads"]}
    # Customers' leads are untouched and still theirs.
    assert d["a"]["lead_id"] in lead_ids(client, ha)
    assert d["b"]["lead_id"] in lead_ids(client, hb)


def test_anonymous_cannot_choose_a_workspace(seeded, workspaces, owner_url):
    client, _, _, d = seeded
    for target in (workspaces["a"], workspaces["legacy"], workspaces["eval"], "not-a-uuid"):
        r = client.get("/api/leads", headers={"X-Workspace-Id": str(target)})
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "WORKSPACE_FORBIDDEN"
        r = client.post(
            "/api/ingest",
            json={"source": "email", "raw_text": f"{NORTHSTAR} {tag()}"},
            headers={"X-Workspace-Id": str(target)},
        )
        assert r.status_code == 403, r.text
    # Workspace ids in the query or body are ignored: data stays in the evaluation workspace.
    q = client.get("/api/leads", params={"workspace_id": str(workspaces["a"])})
    assert q.status_code == 200 and d["a"]["lead_id"] not in q.text
    r = client.post(
        "/api/ingest",
        json={"source": "email", "raw_text": f"{NORTHSTAR} {tag()}",
              "workspace_id": str(workspaces["a"])},
    )  # fmt: skip
    if r.status_code in (200, 201, 202):
        assert workspace_of(owner_url, r.json()["lead_id"]) == workspaces["eval"]
    else:
        assert r.status_code == 400  # unknown field rejected: equally safe
    # A presented but invalid credential is rejected, never downgraded to public access.
    for bad in ("Bearer not-a-jwt", "Basic Zm9vOmJhcg==", "Bearer"):
        assert client.get("/api/leads", headers={"Authorization": bad}).status_code == 401
    assert (
        client.post(
            "/api/ingest",
            json={"source": "email", "raw_text": "x"},
            headers={"X-Ingest-Key": "lt_ingest_forged"},
        ).status_code
        == 401
    )


def test_workspace_administration_is_never_public(app):
    for method, path in (
        ("GET", "/api/me"),
        ("POST", "/api/workspaces/join"),
        ("GET", "/api/workspace"),
        ("POST", "/api/workspace/invites"),
        ("GET", "/api/workspace/ingest-keys"),
        ("POST", "/api/workspace/ingest-keys"),
    ):
        r = app.request(method, path, json={})
        assert r.status_code == 401, (path, r.text)


# ---------------------------------------------------------------- 7, 8: customers unchanged


def test_customers_keep_their_own_isolated_workspaces(seeded, workspaces):
    client, ha, hb, d = seeded
    public_lead = ingest(client, {}, f"{NORTHSTAR} pub {tag()}")["lead_id"]
    a_ids, b_ids = lead_ids(client, ha), lead_ids(client, hb)
    assert d["a"]["lead_id"] in a_ids and d["a"]["lead_id"] not in b_ids
    assert d["b"]["lead_id"] in b_ids and d["b"]["lead_id"] not in a_ids
    for ids in (a_ids, b_ids):
        assert public_lead not in ids and not d["legacy_ids"] & ids
    # The evaluation and legacy workspaces are not reachable by customers either.
    for target in (workspaces["eval"], workspaces["legacy"]):
        r = client.get("/api/leads", headers=ha | {"X-Workspace-Id": str(target)})
        assert r.status_code == 403
    me = client.get("/api/me", headers=ha).json()
    assert [w["id"] for w in me["workspaces"]] == [str(workspaces["a"])]
    # Normal customer functionality, including owner-only webhook settings.
    r = client.post(f"/api/leads/{d['a']['lead_id']}/review", json={"action": "REJECT"}, headers=ha)
    assert r.status_code in (200, 409), r.text
    assert client.get("/api/leads/export", headers=ha).status_code == 200


def test_nobody_can_join_the_evaluation_or_legacy_workspace(owner_url, workspaces):
    with psycopg.connect(owner_url, autocommit=True) as conn:
        for target in (workspaces["eval"], workspaces["legacy"]):
            with pytest.raises(errors.CheckViolation):
                conn.execute(
                    "INSERT INTO app.workspace_members (workspace_id, user_id, role)"
                    " VALUES (%s, %s, 'owner')",
                    (target, uuid.uuid4()),
                )
            with pytest.raises(errors.CheckViolation):
                conn.execute(
                    "INSERT INTO app.workspace_invites (workspace_id, code_hash, created_by,"
                    " expires_at) VALUES (%s, %s, %s, now() + interval '1 day')",
                    (target, uuid.uuid4().hex * 2, uuid.uuid4()),
                )
        with pytest.raises(errors.UniqueViolation):
            conn.execute("INSERT INTO app.workspaces (name, kind) VALUES ('x', 'evaluation')")


# ---------------------------------------------------------------- 9: webhooks per workspace


def test_public_webhook_settings_are_confined_to_the_evaluation_workspace(
    seeded, owner_url, workspaces
):
    client, ha, _, d = seeded
    put = client.put(
        "/api/settings/webhook",
        json={"url": "https://webhook.site/customer-a-secret-9876", "enabled": False},
        headers=ha,
    )
    assert put.status_code == 200, put.text

    public_view = client.get("/api/settings/webhook")
    assert public_view.status_code == 200
    assert "9876" not in public_view.text
    r = client.put(
        "/api/settings/webhook",
        json={"url": "https://webhook.site/eval-demo-1111", "enabled": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["configured"] is True
    # Customer A's configuration is unchanged; the evaluation change stayed in its workspace.
    with psycopg.connect(owner_url, autocommit=True) as conn:
        urls = dict(conn.execute("SELECT workspace_id, url FROM app.webhook_configs").fetchall())
    assert urls[workspaces["a"]] == "https://webhook.site/customer-a-secret-9876"
    assert urls[workspaces["eval"]] == "https://webhook.site/eval-demo-1111"
    assert urls[workspaces["b"]] is None and urls[workspaces["legacy"]] is None
    # SSRF protection still applies to the public form.
    for unsafe in ("http://127.0.0.1:9/x", "https://169.254.169.254/latest", "ftp://example.com"):
        bad = client.put("/api/settings/webhook", json={"url": unsafe, "enabled": True})
        assert bad.status_code == 400, (unsafe, bad.text)
    # Customer delivery history is not reachable anonymously.
    assert client.get(f"/api/leads/{d['a']['lead_id']}/webhook/attempts").status_code == 404
    assert client.post(f"/api/leads/{d['a']['lead_id']}/webhook/retry").status_code == 404


# ---------------------------------------------------------------- mode switch, limits


def test_public_mode_off_keeps_every_data_route_private(app):
    with TestClient(app.build_app(public_evaluation_mode=False)) as private:
        for method, path in (("GET", "/api/leads"), ("GET", "/api/overview"),
                             ("POST", "/api/ingest"), ("GET", "/api/settings/webhook")):  # fmt: skip
            r = private.request(method, path, json={"source": "email", "raw_text": "x"})
            assert r.status_code == 401, (path, r.text)


def test_anonymous_traffic_is_rate_limited(app):
    with TestClient(app.build_app(public_requests_per_minute=3)) as limited:
        codes = [limited.get("/api/overview").status_code for _ in range(5)]
        assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
        assert int(limited.get("/api/overview").headers["Retry-After"]) >= 1
        # Probes are never limited.
        assert limited.get("/api/health").status_code == 200


def test_unprovisioned_evaluation_workspace_fails_closed():
    settings = Settings(_env_file=None, public_evaluation_mode=True)
    with TestClient(create_app(settings, auth_verifier=TEST_VERIFIER)) as client:
        r = client.get("/api/leads")
        assert r.status_code == 503 and r.json()["error"]["code"] == "EVALUATION_UNAVAILABLE"
