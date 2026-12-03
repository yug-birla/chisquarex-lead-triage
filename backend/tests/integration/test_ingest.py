"""M7 acceptance tests: POST /api/ingest end to end against PostgreSQL."""

import asyncio
import uuid

import psycopg
import pytest

from app.config import Settings
from app.domain.intake import IntakeRequest
from app.jobs.queue import release_for_retry
from app.main import create_app
from app.orchestration.intake import accept_submission
from app.orchestration.pipeline import mark_unrecoverable
from app.persistence.db import Database
from tests.auth_support import DEFAULT_SCOPE, authed_client

from .fakes import Harness, fallback_outcome, html, model_json

pytestmark = pytest.mark.integration

PS_FIELDS = ["lead_id", "status", "extracted", "enrichment", "routing_reason"]
EXTRACTED_FIELDS = {
    "contact_name", "email", "company_name", "company_domain", "intent", "urgency", "budget",
    "summary", "confidence_score", "missing_fields",
}  # fmt: skip
ENRICHMENT_FIELDS = {
    "domain_valid", "is_free_email", "website_live", "website_status_code", "website_title",
    "enrichment_errors",
}  # fmt: skip


def unique(text: str) -> str:
    return f"{text} [ref {uuid.uuid4().hex[:8]}]"


def qualified_lead(raw: str) -> str:
    """Model output for a clean, verifiable SALES lead (facts present in raw)."""
    return model_json(
        contact_name="Rohan", email="rohan@acmelogistics.io", company_name="Acme Logistics",
        company_domain="acmelogistics.io", intent="SALES", urgency="HIGH", budget="$8k",
        summary="Wants invoice automation.", confidence_score=0.92,
    )  # fmt: skip


ACME = "Hi, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Need invoice automation, $8k."


@pytest.fixture
def harness():
    h = Harness()
    h.mx.table["acmelogistics.io"] = [(10, "mx.acmelogistics.io.")]
    h.web.table["https://acmelogistics.io/"] = html("https://acmelogistics.io/", "Acme Logistics")
    return h


@pytest.fixture
def client(db_url, harness):
    settings = Settings(_env_file=None, database_url=db_url, duplicate_wait_s=1.0)
    with authed_client(create_app(settings, services_factory=harness.factory())) as c:
        yield c


def query(db_url, sql, params=()):
    with psycopg.connect(db_url) as conn:
        return conn.execute(sql, params).fetchall()


# ---------------------------------------------------------------- happy path


def test_valid_lead_returns_complete_ps_response_and_persists_everything(client, harness, db_url):
    harness.extractor.script = qualified_lead
    response = client.post("/api/ingest", json={"source": "email", "raw_text": unique(ACME)})
    assert response.status_code == 201, response.text
    body = response.json()

    assert list(body)[:5] == PS_FIELDS
    assert set(body["extracted"]) == EXTRACTED_FIELDS
    assert set(body["enrichment"]) == ENRICHMENT_FIELDS
    assert body["status"] == "AUTO_QUALIFIED"
    assert body["extracted"]["email"] == "rohan@acmelogistics.io"
    assert body["extracted"]["missing_fields"] == []
    assert body["enrichment"] == {
        "domain_valid": True, "is_free_email": False, "website_live": True,
        "website_status_code": 200, "website_title": "Acme Logistics", "enrichment_errors": [],
    }  # fmt: skip
    assert body["routing_reason"].startswith("AUTO_QUALIFIED:")
    assert body["processing_status"] == "COMPLETED"
    assert body["webhook_status"] == "PENDING"
    assert body["duplicate"] is False and body["submission_id"] and body["request_id"]
    assert body["request_id"] == response.headers["x-request-id"]

    lead_id, run_id = body["lead_id"], body["pipeline_run_id"]
    assert query(db_url, "SELECT outcome, provider FROM app.extraction_results"
                         " WHERE pipeline_run_id = %s", (run_id,)) == [("VALID", "gemini")]  # fmt: skip
    checks = query(db_url, "SELECT check_type, status FROM app.enrichment_results"
                           " WHERE pipeline_run_id = %s ORDER BY check_type", (run_id,))  # fmt: skip
    assert checks == [("EMAIL_DOMAIN", "OK"), ("WEBSITE", "OK")]
    assert query(db_url, "SELECT count(*) FROM app.llm_call_logs WHERE pipeline_run_id = %s",
                 (run_id,)) == [(1,)]  # fmt: skip

    # Durable webhook delivery + job, created with the status transition.
    deliveries = query(db_url, "SELECT id, status, event_type, payload FROM app.webhook_deliveries"
                               " WHERE lead_id = %s", (lead_id,))  # fmt: skip
    assert len(deliveries) == 1
    delivery_id, status, event_type, payload = deliveries[0]
    assert event_type == "lead.qualified"
    assert payload["event_id"] == str(delivery_id) and payload["schema_version"] == "1.0"
    assert payload["lead"]["lead_id"] == lead_id and payload["lead"]["status"] == "AUTO_QUALIFIED"
    # M12/PC-02: the API made attempt #1 after the response. No destination is configured in
    # this test, so the delivery failed terminally (not retryable); the lead status is untouched.
    assert status == "FAILED"
    jobs = query(db_url, "SELECT job_type, status FROM app.job_queue WHERE delivery_id = %s",
                 (delivery_id,))  # fmt: skip
    assert jobs == [("DELIVER_WEBHOOK", "FAILED")]
    assert query(
        db_url,
        "SELECT attempt_no, error_code FROM app.webhook_attempts WHERE delivery_id = %s",
        (delivery_id,),
    ) == [(1, "WEBHOOK_NOT_CONFIGURED")]
    assert query(db_url, "SELECT lead_status, webhook_status FROM app.leads WHERE id = %s",
                 (lead_id,)) == [("AUTO_QUALIFIED", "FAILED")]  # fmt: skip
    assert query(db_url, "SELECT j.status FROM app.job_queue j JOIN app.submissions s"
                         " ON s.id = j.submission_id WHERE s.lead_id = %s", (lead_id,)) == [
        ("SUCCEEDED",)
    ]  # fmt: skip

    events = [r[0] for r in query(db_url, "SELECT event_type FROM app.audit_events"
                                          " WHERE lead_id = %s ORDER BY id", (lead_id,))]  # fmt: skip
    assert events == [
        "SUBMISSION_RECEIVED", "EXTRACTION_COMPLETED", "ENRICHMENT_COMPLETED", "LEAD_ROUTED",
        "WEBHOOK_DELIVERY_CREATED", "WEBHOOK_ATTEMPT",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("raw", "model", "status"),
    [
        ("hey do u build ai agents? reach me at doc.rahul99@gmail.com",
         model_json(email="doc.rahul99@gmail.com", intent="SALES", confidence_score=0.8),
         "NEEDS_REVIEW"),
        ("BUY CHEAP FOLLOWERS NOW CLICK HERE!!!", model_json(intent="SPAM", confidence_score=0.99),
         "REJECTED"),
        ("looking for help with a billing bug on our account, no email attached",
         model_json(intent="SUPPORT", confidence_score=0.9), "NEEDS_REVIEW"),
    ],
)  # fmt: skip
def test_review_and_rejected_leads_never_create_deliveries(
    client, harness, db_url, raw, model, status
):
    harness.mx.table["gmail.com"] = [(5, "gmail-smtp-in.l.google.com.")]
    harness.extractor.script = lambda _: model
    body = client.post("/api/ingest", json={"source": "form", "raw_text": unique(raw)}).json()
    assert body["status"] == status
    assert body["webhook_status"] == "NOT_REQUIRED"
    assert query(db_url, "SELECT count(*) FROM app.webhook_deliveries WHERE lead_id = %s",
                 (body["lead_id"],)) == [(0,)]  # fmt: skip


# ---------------------------------------------------------------- validation (PS 400 rules)


@pytest.mark.parametrize(
    "payload",
    [{"source": "email"}, {"source": "email", "raw_text": ""}, {"source": "email", "raw_text": "  "},
     {"source": "email", "raw_text": 42}, {"source": "email", "raw_text": None},
     {"source": "email", "raw_text": ["x"]}],
)  # fmt: skip
def test_missing_empty_or_non_string_raw_text_is_400_and_nothing_is_called(
    client, harness, db_url, payload
):
    before = query(db_url, "SELECT count(*) FROM app.submissions")[0][0]
    response = client.post("/api/ingest", json=payload)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_RAW_TEXT"
    assert harness.extractor.calls == []
    assert query(db_url, "SELECT count(*) FROM app.submissions")[0][0] == before


def test_invalid_json_and_invalid_source(client):
    bad = client.post(
        "/api/ingest", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_JSON"
    src = client.post("/api/ingest", json={"source": "sms", "raw_text": "hello"})
    assert src.status_code == 400 and src.json()["error"]["code"] == "INVALID_SOURCE"


def test_json_without_content_type_header_is_accepted(client, harness):
    harness.extractor.script = lambda _: model_json(intent="SPAM")
    payload = b'{"source": "dm", "raw_text": "' + unique("spam spam").encode() + b'"}'
    response = client.post("/api/ingest", content=payload, headers={"Content-Type": "text/plain"})
    assert response.status_code == 201


# ---------------------------------------------------------------- deduplication


def test_duplicate_reuses_lead_creates_new_submission_and_skips_processing(client, harness, db_url):
    harness.extractor.script = qualified_lead
    raw = unique(ACME)
    first = client.post("/api/ingest", json={"source": "email", "raw_text": raw}).json()
    # Same message via the web form, with different whitespace and case.
    second = client.post(
        "/api/ingest",
        json={"source": "form", "raw_text": "  " + raw.upper().replace(" ", "   ") + "\r\n"},
        headers={"X-Intake-Channel": "form"},
    )
    assert second.status_code == 200
    body = second.json()
    assert body["lead_id"] == first["lead_id"]
    assert body["submission_id"] != first["submission_id"]
    assert body["duplicate"] is True and body["duplicate_match_reason"] == "FINGERPRINT"
    assert body["status"] == "AUTO_QUALIFIED" and body["extracted"] == first["extracted"]
    assert len(harness.extractor.calls) == 1  # no repeated LLM/enrichment
    assert query(db_url, "SELECT count(*) FROM app.pipeline_runs WHERE lead_id = %s",
                 (first["lead_id"],)) == [(1,)]  # fmt: skip
    assert query(db_url, "SELECT duplicate_count FROM app.leads WHERE id = %s",
                 (first["lead_id"],)) == [(1,)]  # fmt: skip
    channels = query(db_url, "SELECT channel, is_duplicate FROM app.submissions WHERE lead_id = %s"
                             " ORDER BY received_at", (first["lead_id"],))  # fmt: skip
    assert channels == [("API", False), ("FORM", True)]
    assert query(db_url, "SELECT count(*) FROM app.webhook_deliveries WHERE lead_id = %s",
                 (first["lead_id"],)) == [(1,)]  # fmt: skip


def test_external_id_match_and_conflict(client, harness, db_url):
    harness.extractor.script = lambda _: model_json(intent="SUPPORT")
    ext_id = f"CRM-{uuid.uuid4().hex[:6]}"
    raw = unique("billing question")
    first = client.post(
        "/api/ingest", json={"source": "email", "raw_text": raw, "external_id": ext_id}
    ).json()
    same = client.post(
        "/api/ingest", json={"source": "email", "raw_text": raw, "external_id": ext_id}
    )
    assert same.status_code == 200 and same.json()["duplicate_match_reason"] == "EXTERNAL_ID"
    assert same.json()["lead_id"] == first["lead_id"]

    other = client.post(
        "/api/ingest",
        json={"source": "email", "raw_text": unique("different text"), "external_id": ext_id},
    )
    assert other.status_code == 201 and other.json()["lead_id"] != first["lead_id"]
    conflict = query(db_url, "SELECT dedupe_conflict FROM app.submissions WHERE id = %s",
                     (other.json()["submission_id"],))  # fmt: skip
    assert conflict == [("EXTERNAL_ID_TEXT_MISMATCH",)]


def test_same_email_different_inquiry_is_not_merged(client, harness):
    harness.extractor.script = qualified_lead
    a = client.post("/api/ingest", json={"source": "email", "raw_text": unique(ACME)}).json()
    b = client.post(
        "/api/ingest", json={"source": "email", "raw_text": unique(ACME + " Also payroll.")}
    ).json()
    assert a["lead_id"] != b["lead_id"]


async def test_concurrent_identical_submissions_create_one_lead(db_url):
    db = Database(db_url, default_scope=DEFAULT_SCOPE, max_size=10)
    await db.open()
    raw = unique("Concurrent hello from Asha at Bluefin")
    try:

        async def submit():
            async with db.connection() as conn:
                return await accept_submission(
                    conn, IntakeRequest("email", raw, None), channel="API",
                    correlation_id="req_test", job_owner="test",
                )  # fmt: skip

        results = await asyncio.gather(*(submit() for _ in range(10)))
    finally:
        await db.close()
    assert len({r.lead_id for r in results}) == 1
    assert len({r.submission_id for r in results}) == 10
    assert sum(r.created_lead for r in results) == 1
    assert sum(r.pipeline_run_id is not None for r in results) == 1


def test_duplicate_of_lead_still_processing_returns_202(client, db_url):
    raw = unique("Pending lead from Ravi")

    async def create_pending():
        db = Database(db_url, default_scope=DEFAULT_SCOPE)
        await db.open()
        try:
            async with db.connection() as conn:
                await accept_submission(
                    conn, IntakeRequest("email", raw, None), channel="API",
                    correlation_id="req_x", job_owner="elsewhere",
                )  # fmt: skip
        finally:
            await db.close()

    asyncio.run(create_pending())
    response = client.post("/api/ingest", json={"source": "email", "raw_text": raw})
    assert response.status_code == 202
    assert response.json()["status"] is None and response.json()["duplicate"] is True


# ---------------------------------------------------------------- failure handling


def test_failed_extraction_routes_to_review_and_is_never_dropped(client, harness, db_url):
    harness.extractor.script = lambda _: fallback_outcome()
    response = client.post("/api/ingest", json={"source": "dm", "raw_text": unique("hello??")})
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "NEEDS_REVIEW"
    assert body["extraction_outcome"] == "FALLBACK"
    assert body["extracted"]["intent"] == "UNKNOWN"
    assert "extraction failed" in body["routing_reason"]
    logged = query(db_url, "SELECT outcome FROM app.llm_call_logs WHERE pipeline_run_id = %s"
                           " ORDER BY attempt_no", (body["pipeline_run_id"],))  # fmt: skip
    assert logged == [("TIMEOUT",), ("AUTH_ERROR",)]


def test_unexpected_crash_persists_lead_and_hands_job_to_worker(client, harness, db_url):
    def boom(_):
        raise RuntimeError("provider SDK exploded")

    harness.extractor.script = boom
    response = client.post("/api/ingest", json={"source": "email", "raw_text": unique(ACME)})
    assert response.status_code == 202
    body = response.json()
    assert body["status"] is None and body["lead_id"] and body["submission_id"]
    job = query(db_url, "SELECT j.status, j.attempt_count, j.locked_by FROM app.job_queue j"
                        " WHERE j.submission_id = %s", (body["submission_id"],))  # fmt: skip
    assert job == [("QUEUED", 1, None)]
    assert query(db_url, "SELECT error_code FROM app.pipeline_runs WHERE id = %s",
                 (body["pipeline_run_id"],)) == [("PIPELINE_ERROR",)]  # fmt: skip
    events = [r[0] for r in query(db_url, "SELECT event_type FROM app.audit_events"
                                          " WHERE lead_id = %s", (body["lead_id"],))]  # fmt: skip
    assert "PIPELINE_ERROR" in events


async def test_resume_reuses_checkpoints_without_repeating_external_calls(db_url, monkeypatch):
    """AD-24: a crash after extraction and enrichment were persisted must not repeat LLM, DNS
    or HTTP calls when the run is resumed, and finalize stays idempotent."""
    import app.orchestration.pipeline as pipeline_module

    harness = Harness()
    harness.extractor.script = qualified_lead
    harness.mx.table["acmelogistics.io"] = [(10, "mx.acmelogistics.io.")]
    harness.web.table["https://acmelogistics.io/"] = html("https://acmelogistics.io/")
    real_finalize = pipeline_module._finalize

    async def crashing_finalize(*args, **kwargs):
        raise ConnectionError("database connection lost during finalize")

    db = Database(db_url, default_scope=DEFAULT_SCOPE)
    await db.open()
    try:
        async with db.connection() as conn:
            intake = await accept_submission(
                conn, IntakeRequest("email", unique(ACME), None), channel="API",
                correlation_id="req_r", job_owner="test",
            )  # fmt: skip
        orchestrator = (await harness.factory()(Settings(_env_file=None), db)).orchestrator

        monkeypatch.setattr(pipeline_module, "_finalize", crashing_finalize)
        with pytest.raises(ConnectionError):
            await orchestrator.run(intake.pipeline_run_id, llm_budget_s=5)
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT lead_status, processing_status FROM app.leads WHERE id = %s",
                (intake.lead_id,),
            )
            assert await cur.fetchone() == (None, "PROCESSING")

        monkeypatch.setattr(pipeline_module, "_finalize", real_finalize)
        result = await orchestrator.run(intake.pipeline_run_id, llm_budget_s=5)  # recovery
        assert result.lead_status == "AUTO_QUALIFIED"
        assert len(harness.extractor.calls) == 1
        assert len(harness.mx.queries) == 1 and len(harness.web.urls) == 1

        again = await orchestrator.run(intake.pipeline_run_id, llm_budget_s=5)  # duplicate worker
        assert again.delivery_id is None
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT count(*) FROM app.webhook_deliveries WHERE lead_id = %s", (intake.lead_id,)
            )
            assert (await cur.fetchone())[0] == 1
            cur = await conn.execute(
                "SELECT count(*) FROM app.extraction_results WHERE pipeline_run_id = %s",
                (intake.pipeline_run_id,),
            )
            assert (await cur.fetchone())[0] == 1
    finally:
        await db.close()


async def test_exhausted_attempts_route_lead_to_review(db_url):
    """C-05: no lead is left without a status after repeated infrastructure failure."""
    db = Database(db_url, default_scope=DEFAULT_SCOPE)
    await db.open()
    try:
        async with db.connection() as conn:
            intake = await accept_submission(
                conn, IntakeRequest("email", unique("Hello from Meera"), None), channel="API",
                correlation_id="req_u", job_owner="w1",
            )  # fmt: skip
            await conn.execute(
                "UPDATE app.job_queue SET attempt_count = max_attempts WHERE id = %s",
                (intake.job_id,),
            )
            async with conn.transaction():
                status = await release_for_retry(conn, intake.job_id, "w1", "boom")
                assert status == "FAILED"
                await mark_unrecoverable(conn, intake.lead_id, intake.pipeline_run_id, "DB_DOWN")
            cur = await conn.execute(
                "SELECT lead_status, processing_status, routing_reason FROM app.leads WHERE id = %s",
                (intake.lead_id,),
            )
            lead_status, processing, reason = await cur.fetchone()
    finally:
        await db.close()
    assert (lead_status, processing) == ("NEEDS_REVIEW", "FAILED")
    assert "DB_DOWN" in reason


# ---------------------------------------------------------------- abuse controls


def test_per_ip_rate_limit(db_url, harness):
    harness.extractor.script = lambda _: model_json(intent="SPAM")
    settings = Settings(_env_file=None, database_url=db_url, ingest_rate_per_minute=3)
    with authed_client(create_app(settings, services_factory=harness.factory())) as c:
        codes = [
            c.post("/api/ingest", json={"source": "dm", "raw_text": unique("x y z")}).status_code
            for _ in range(4)
        ]
        limited = c.post("/api/ingest", json={"source": "dm", "raw_text": unique("again")})
    assert codes == [201, 201, 201, 429]
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1


def test_ingest_without_database_is_503():
    with authed_client(create_app(Settings(_env_file=None))) as c:
        response = c.post("/api/ingest", json={"source": "email", "raw_text": "hello"})
    assert response.status_code == 503
