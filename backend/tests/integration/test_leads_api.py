"""M8 read APIs against a dedicated, freshly migrated database (exact counts are deterministic)."""

import csv
import io
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from app.config import Settings
from app.main import create_app
from app.persistence.migrate import apply_migrations, load_migrations
from tests.auth_support import DEFAULT_WS, authed_client, create_workspace, with_workspace

from .fakes import Harness, html, model_json

pytestmark = pytest.mark.integration

ACME = "Hi, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Need invoice automation, $8k."
GMAIL = "hey do u build ai agents for clinics? reach me at doc.rahul99@gmail.com"
SPAM = "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!"
SUPPORT = "looking for help with a billing bug on our account, no email attached"
NOVA = "Partnership idea from Priya at Nova Labs (priya@novalabs.example). Let's integrate."
FORMULA = 'Hello from =HYPERLINK("http://evil.example") Corp, contact me at boss@acmelogistics.io'

MODELS = {
    ACME: model_json(contact_name="Rohan", email="rohan@acmelogistics.io", company_name="Acme Logistics",
                     company_domain="acmelogistics.io", intent="SALES", urgency="HIGH", budget="$8k",
                     summary="Wants invoice automation.", confidence_score=0.92),
    GMAIL: model_json(email="doc.rahul99@gmail.com", intent="SALES", confidence_score=0.8,
                      summary="Asks about AI agents for a clinic."),
    SPAM: model_json(intent="SPAM", confidence_score=0.99, summary="Promotional spam."),
    SUPPORT: model_json(intent="SUPPORT", confidence_score=0.9, summary="Billing bug."),
    NOVA: model_json(contact_name="Priya", email="priya@novalabs.example", company_name="Nova Labs",
                     intent="PARTNERSHIP", urgency="MEDIUM", confidence_score=0.85,
                     summary="Partnership proposal."),
    FORMULA: model_json(company_name="=HYPERLINK(\"http://evil.example\") Corp", email="boss@acmelogistics.io",
                        intent="SALES", confidence_score=0.5, summary="+1 suspicious"),
}  # fmt: skip


@pytest.fixture(scope="module")
def m8_db_url(db_url):
    parts = urlsplit(db_url)
    url = urlunsplit(parts._replace(path="/lead_triage_m8"))
    with psycopg.connect(db_url, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS lead_triage_m8 WITH (FORCE)")
        admin.execute("CREATE DATABASE lead_triage_m8")
    with psycopg.connect(url, autocommit=True) as conn:
        apply_migrations(conn, load_migrations())
    create_workspace(url, workspace_id=DEFAULT_WS)
    return with_workspace(url, DEFAULT_WS)


@pytest.fixture(scope="module")
def harness():
    h = Harness()
    h.extractor.script = lambda raw: MODELS[raw]
    h.mx.table.update({"acmelogistics.io": [(10, "mx.acmelogistics.io.")],
                       "gmail.com": [(5, "gmail-smtp-in.l.google.com.")]})  # fmt: skip
    h.web.table["https://acmelogistics.io/"] = html("https://acmelogistics.io/", "Acme <Logistics>")
    return h


@pytest.fixture(scope="module")
def client(m8_db_url, harness):
    settings = Settings(_env_file=None, database_url=m8_db_url, ingest_rate_per_minute=1000)
    with authed_client(create_app(settings, services_factory=harness.factory())) as c:
        yield c


@pytest.fixture(scope="module")
def seeded(client, m8_db_url):
    # Empty-state assertions must run before seeding.
    empty = client.get("/api/overview").json()
    ids = {}
    for raw, source in ((ACME, "email"), (GMAIL, "dm"), (SPAM, "form"), (SUPPORT, "dm"),
                        (NOVA, "transcript"), (FORMULA, "email")):  # fmt: skip
        response = client.post("/api/ingest", json={"source": source, "raw_text": raw})
        assert response.status_code == 201, response.text
        ids[raw] = response.json()["lead_id"]
    # A duplicate submission of ACME via the form.
    client.post("/api/ingest", json={"source": "form", "raw_text": ACME})
    # Approval is M13; simulate an approved lead directly in the database for read-side tests.
    with psycopg.connect(m8_db_url) as conn:
        conn.execute("UPDATE app.leads SET lead_status = 'APPROVED' WHERE id = %s", (ids[NOVA],))
    return {"empty_overview": empty, "ids": ids}


# ---------------------------------------------------------------- overview


def test_overview_on_empty_database(seeded):
    empty = seeded["empty_overview"]
    assert empty["counts"] == {
        "total": 0, "auto_qualified": 0, "needs_review": 0, "approved": 0, "rejected": 0,
        "processing": 0, "processing_failed": 0, "duplicate_submissions": 0,
    }  # fmt: skip
    assert empty["recent_leads"] == [] and empty["recent_batches"] == []
    assert empty["recent_failures"] == []
    assert empty["webhook"] == {"pending": 0, "delivered": 0, "failed": 0}


def test_overview_counts_match_persisted_data(client, seeded):
    body = client.get("/api/overview").json()
    assert body["counts"] == {
        "total": 6, "auto_qualified": 1, "needs_review": 3, "approved": 1, "rejected": 1,
        "processing": 0, "processing_failed": 0, "duplicate_submissions": 1,
    }  # fmt: skip
    assert body["by_source"] == {"email": 2, "form": 1, "dm": 2, "transcript": 1}
    # The AUTO_QUALIFIED lead's delivery: attempted once by the API (PC-02) and FAILED because
    # no destination is configured in this database. Never reported as delivered.
    assert body["webhook"] == {"pending": 0, "delivered": 0, "failed": 1}
    assert len(body["recent_leads"]) == 6
    assert body["recent_leads"][0]["lead_id"] == seeded["ids"][FORMULA]  # newest first


# ---------------------------------------------------------------- list


def ids_of(response):
    return [item["lead_id"] for item in response.json()["items"]]


def test_list_defaults_newest_first_with_pagination_metadata(client, seeded):
    body = client.get("/api/leads").json()
    assert body["total"] == 6 and body["page"] == 1 and body["page_size"] == 25
    assert body["total_pages"] == 1
    assert body["items"][0]["lead_id"] == seeded["ids"][FORMULA]
    item = body["items"][-1]
    assert item["lead_id"] == seeded["ids"][ACME]
    assert {"status", "contact_name", "company_name", "intent", "source", "created_at"} <= set(item)
    assert item["duplicate_count"] == 1


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"status": "AUTO_QUALIFIED"}, [ACME]),
        ({"status": "needs_review"}, [FORMULA, SUPPORT, GMAIL]),
        ({"status": "APPROVED"}, [NOVA]),
        ({"status": "REJECTED"}, [SPAM]),
        ({"status": "ALL"}, [FORMULA, NOVA, SUPPORT, SPAM, GMAIL, ACME]),
        ({"source": "dm"}, [SUPPORT, GMAIL]),
        ({"intent": "SALES"}, [FORMULA, GMAIL, ACME]),
        ({"intent": "SALES", "source": "email"}, [FORMULA, ACME]),
        ({"processing_status": "COMPLETED"}, [FORMULA, NOVA, SUPPORT, SPAM, GMAIL, ACME]),
        ({"webhook_status": "FAILED"}, [ACME]),
        ({"webhook_status": "PENDING"}, []),
        ({"q": "ACME LOGISTICS"}, [ACME]),  # company name, case-insensitive
        ({"q": "rahul99"}, [GMAIL]),
        ({"q": "priya"}, [NOVA]),
        ({"q": "acmelogistics.io"}, [FORMULA, ACME]),
        ({"q": "%"}, []),  # wildcard is escaped, not a match-all
        ({"q": "_"}, []),
        ({"sort": "created_at_asc", "intent": "SALES"}, [ACME, GMAIL, FORMULA]),
        ({"created_from": "2999-01-01"}, []),
        ({"created_to": "2000-01-01"}, []),
    ],
)
def test_filters_search_and_sort(client, seeded, params, expected):
    response = client.get("/api/leads", params=params)
    assert response.status_code == 200, response.text
    assert ids_of(response) == [seeded["ids"][raw] for raw in expected]
    assert response.json()["total"] == len(expected)


def test_pagination_boundaries(client, seeded):
    first = client.get("/api/leads", params={"page_size": 4}).json()
    second = client.get("/api/leads", params={"page_size": 4, "page": 2}).json()
    beyond = client.get("/api/leads", params={"page_size": 4, "page": 9}).json()
    assert len(first["items"]) == 4 and len(second["items"]) == 2 and beyond["items"] == []
    assert first["total_pages"] == second["total_pages"] == 2
    assert not set(ids_of_list(first)) & set(ids_of_list(second))


def ids_of_list(body):
    return [i["lead_id"] for i in body["items"]]


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"status": "MAYBE"}, "status"),
        ({"source": "fax"}, "source"),
        ({"intent": "BUY"}, "intent"),
        ({"processing_status": "DONE"}, "processing_status"),
        ({"webhook_status": "SENT"}, "webhook_status"),
        ({"page": "0"}, "page"),
        ({"page": "x"}, "page"),
        ({"page_size": "101"}, "page_size"),
        ({"sort": "name"}, "sort"),
        ({"created_from": "yesterday"}, "created_from"),
        ({"created_from": "2026-12-05", "created_to": "2026-12-01"}, "created_from"),
        ({"q": "x" * 101}, "q"),
    ],
)
def test_invalid_filters_are_400_with_standard_envelope(client, seeded, params, field):
    response = client.get("/api/leads", params=params)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "INVALID_FILTER" and error["details"] == {"field": field}
    assert error["request_id"] == response.headers["x-request-id"]


# ---------------------------------------------------------------- detail


def test_lead_detail(client, seeded):
    lead_id = seeded["ids"][ACME]
    response = client.get(f"/api/leads/{lead_id}", headers={"X-Request-ID": "trace-detail-01"})
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "trace-detail-01"
    body = response.json()
    assert body["lead_id"] == lead_id and body["status"] == "AUTO_QUALIFIED"
    assert body["raw_text"] == ACME and body["channel"] == "API"
    assert body["submission_count"] == 2
    assert body["extracted"]["email"] == "rohan@acmelogistics.io"
    assert body["original_extraction"] == body["extracted"] and body["reviewed"] is False
    assert body["enrichment"]["website_title"] == "Acme <Logistics>"
    assert [c["check_type"] for c in body["enrichment_checks"]] == ["EMAIL_DOMAIN", "WEBSITE"]
    assert body["enrichment_checks"][0]["mx_hosts"] == ["mx.acmelogistics.io"]
    assert (
        body["processing"]["provider"] == "gemini"
        and body["processing"]["run_status"] == "COMPLETED"
    )
    assert body["processing"]["extraction_outcome"] == "VALID"
    assert body["latest_delivery"]["status"] == "FAILED"
    assert body["latest_delivery"]["last_error_code"] == "WEBHOOK_NOT_CONFIGURED"
    assert body["latest_delivery"]["attempt_count"] == 1
    assert any(r["rule"] == "T3_CONFIDENCE" for r in body["routing_rules"])


@pytest.mark.parametrize("lead_id", ["00000000-0000-0000-0000-000000000000", "not-a-uuid"])
def test_unknown_lead_is_404(client, seeded, lead_id):
    for path in (f"/api/leads/{lead_id}", f"/api/leads/{lead_id}/trace"):
        response = client.get(path)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------- trace


def test_trace_timeline_is_chronological_and_grounded(client, seeded):
    body = client.get(f"/api/leads/{seeded['ids'][ACME]}/trace").json()
    timeline = body["timeline"]
    stages = [item["stage"] for item in timeline]
    assert stages[:9] == ["intake", "dedup", "run", "llm", "validation", "enrichment",
                          "enrichment", "triage", "persist"]  # fmt: skip
    # The webhook delivery and its attempt, and the duplicate submission, come later.
    assert stages.count("webhook") == 2 and stages[-2:] in (
        ["intake", "dedup"],
        ["webhook", "webhook"],
    )
    times = [item["at"] for item in timeline if item["at"]]
    assert times == sorted(times)
    created, attempt = [i for i in timeline if i["stage"] == "webhook"]
    assert created["status"] == "completed"
    assert attempt["status"] == "failed"  # never presented as delivered
    llm = next(i for i in timeline if i["stage"] == "llm")
    assert (
        llm["provider"] == "gemini"
        and llm["model"] == "fake-model"
        and llm["status"] == "completed"
    )
    dup = [i for i in timeline if i["stage"] == "dedup"][1]
    assert dup["title"] == "Duplicate linked"
    assert len(body["submissions"]) == 2 and len(body["pipeline_runs"]) == 1
    assert body["pipeline_runs"][0]["extraction"]["outcome"] == "VALID"
    assert body["audit_events"][0]["event_type"] == "SUBMISSION_RECEIVED"


def test_trace_for_rejected_lead_has_no_webhook(client, seeded):
    timeline = client.get(f"/api/leads/{seeded['ids'][SPAM]}/trace").json()["timeline"]
    assert all(item["stage"] != "webhook" for item in timeline)
    skipped = [i for i in timeline if i["stage"] == "enrichment"]
    assert {i["status"] for i in skipped} == {"skipped"}  # no email, no domain


# ---------------------------------------------------------------- export


def parse_export(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    text = response.content.decode("utf-8")
    assert text.startswith("﻿")
    return list(csv.DictReader(io.StringIO(text[1:])))


def test_export_matches_filtered_view(client, seeded):
    params = {"intent": "SALES", "source": "email"}
    rows = parse_export(client.get("/api/leads/export", params=params))
    listed = client.get("/api/leads", params=params).json()
    assert [r["lead_id"] for r in rows] == ids_of_list(listed)
    assert rows[0].keys() >= {"lead_id", "status", "email", "routing_reason", "website_title"}


def test_export_neutralizes_formula_injection(client, seeded):
    rows = parse_export(client.get("/api/leads/export", params={"q": "boss@"}))
    assert len(rows) == 1
    assert rows[0]["company_name"].startswith("'=HYPERLINK")
    assert rows[0]["summary"] == "'+1 suspicious"


def test_export_rejects_invalid_filters(client, seeded):
    assert client.get("/api/leads/export", params={"status": "nope"}).status_code == 400
