"""M10 acceptance tests: CSV batch intake and PROCESS_BATCH_ROW processing against PostgreSQL.

Uploads go through the real API (multipart parsing, validation, transactional creation); rows
are processed by the real ``Worker``, ``BatchRowJobHandler``, intake/dedup service and
``PipelineOrchestrator``. Only the LLM, DNS and HTTP boundaries are test doubles.
"""

import asyncio
import csv
import io
import uuid

import psycopg
import pytest

from app.config import Settings
from app.jobs.handlers import BatchRowJobHandler, LeadJobHandler
from app.jobs.worker import Lane, Worker, WorkerConfig
from app.main import create_app
from app.persistence.db import Database
from tests.auth_support import DEFAULT_SCOPE, authed_client

from .fakes import Harness, html, model_json

pytestmark = pytest.mark.integration

NORTHSTAR = (
    "Hi, I'm Priya from Northstar Robotics (priya@northstarrobotics.ai). We want an AI agent "
    "for support triage. Budget ~$15k."
)
SPAM = "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!"
BILLING = "hey, our billing page is broken and we cannot invoice customers. pls help"


def tag() -> str:
    return uuid.uuid4().hex[:8]


def script(raw: str) -> str:
    """Model output chosen from the message content (deterministic stand-in for the LLM)."""
    if "BOOM" in raw:
        raise RuntimeError("provider exploded")
    if "FOLLOWERS" in raw:
        return model_json(intent="SPAM", summary="Spam.", confidence_score=0.95, actionable=False)
    if "billing" in raw:
        return model_json(intent="SUPPORT", urgency="HIGH", summary="Billing bug.",
                          confidence_score=0.8)  # fmt: skip
    if "Northstar" in raw:
        return model_json(
            contact_name="Priya", email="priya@northstarrobotics.ai",
            company_name="Northstar Robotics", company_domain="northstarrobotics.ai",
            intent="SALES", urgency="MEDIUM", budget="~$15k", summary="AI support triage agent.",
            confidence_score=0.9,
        )  # fmt: skip
    return model_json(intent="SALES", summary="Generic inquiry.", confidence_score=0.6)


def csv_bytes(rows, header=("source", "raw_text", "external_id")) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue().encode()


@pytest.fixture(autouse=True)
def isolate_queue(db_url):
    """Neutralize active jobs left by other tests (TEST_DATABASE_URL is disposable)."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.job_queue SET status = 'FAILED', locked_by = NULL, locked_at = NULL,"
            " lease_expires_at = NULL, last_error = 'test isolation'"
            " WHERE status IN ('QUEUED', 'RUNNING')"
        )
    yield


@pytest.fixture
def harness():
    h = Harness()
    h.extractor.script = script
    h.mx.table["northstarrobotics.ai"] = [(10, "mx.northstarrobotics.ai.")]
    h.web.table["https://northstarrobotics.ai/"] = html(
        "https://northstarrobotics.ai/", "Northstar Robotics"
    )
    return h


def make_client(db_url, harness, **settings):
    values = {"database_url": db_url, "batch_uploads_per_window": 1000} | settings
    return authed_client(create_app(Settings(_env_file=None, **values),
                                 services_factory=harness.factory()))  # fmt: skip


@pytest.fixture
def client(db_url, harness):
    with make_client(db_url, harness) as c:
        yield c


@pytest.fixture
async def db(db_url):
    database = Database(db_url, default_scope=DEFAULT_SCOPE, max_size=10)
    await database.open()
    await database.pool.wait()
    yield database
    await database.close()


async def run_worker(db, harness, *, concurrency: int = 4, **config):
    services = await harness.factory()(Settings(_env_file=None), db)
    handlers = [
        LeadJobHandler(db, services.orchestrator, budget_s=5),
        BatchRowJobHandler(db, services.orchestrator, budget_s=5),
    ]
    values = dict(
        lanes=(Lane("lead", ("PROCESS_SUBMISSION", "PROCESS_BATCH_ROW"), concurrency),
               Lane("webhook", ("DELIVER_WEBHOOK",), 3)),
        max_runtime_s=60.0, drain_reserve_s=5.0, idle_exit_s=0.3, due_horizon_s=0.5,
        poll_interval_s=0.05, job_heartbeat_s=0.2, run_heartbeat_s=0.2,
    )  # fmt: skip
    values.update(config)
    return await Worker(db, handlers, config=WorkerConfig(**values)).run()


def upload(client, data: bytes, filename: str = "leads.csv"):
    return client.post("/api/batches", files={"file": (filename, data, "text/csv")})


def query(db_url, sql, params=()):
    with psycopg.connect(db_url) as conn:
        return conn.execute(sql, params).fetchall()


def make_due(db_url, batch_id) -> None:
    """Skip the retry backoff so the next worker run claims the job immediately."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.job_queue SET available_at = now() WHERE status = 'QUEUED'"
            " AND batch_row_id IN (SELECT id FROM app.batch_rows WHERE batch_id = %s)",
            (batch_id,),
        )


def events(db_url, batch_id):
    return query(
        db_url, "SELECT seq, event_type, data FROM app.batch_events WHERE batch_id = %s"
        " ORDER BY seq", (batch_id,),
    )  # fmt: skip


def assert_counters_match_rows(db_url, batch_id):
    (b,) = query(
        db_url,
        "SELECT total_rows, valid_rows, invalid_rows, queued_rows, processing_rows,"
        " completed_rows, failed_rows, duplicate_rows FROM app.batches WHERE id = %s",
        (batch_id,),
    )
    (r,) = query(
        db_url,
        "SELECT count(*), count(*) FILTER (WHERE status <> 'INVALID'),"
        " count(*) FILTER (WHERE status = 'INVALID'), count(*) FILTER (WHERE status = 'QUEUED'),"
        " count(*) FILTER (WHERE status = 'PROCESSING'),"
        " count(*) FILTER (WHERE status = 'COMPLETED'), count(*) FILTER (WHERE status = 'FAILED'),"
        " count(*) FILTER (WHERE is_duplicate) FROM app.batch_rows WHERE batch_id = %s",
        (batch_id,),
    )
    assert tuple(b) == tuple(r)
    return b


# ---------------------------------------------------------------- happy paths


async def test_ps_three_row_csv_completes_with_isolated_outcomes(client, db, harness, db_url):
    t = tag()
    data = csv_bytes([("email", f"{NORTHSTAR} {t}", ""), ("form", f"{SPAM} {t}", ""),
                      ("dm", f"{BILLING} {t}", "")])  # fmt: skip
    response = upload(client, data, "ps-sample.csv")
    assert response.status_code == 202, response.text
    body = response.json()
    batch_id = body["batch_id"]
    assert body == {
        "batch_id": batch_id, "status": "QUEUED", "total_rows": 3, "valid_rows": 3,
        "invalid_rows": 0, "invalid_row_errors": [],
        "events_url": f"/api/batches/{batch_id}/events", "detail_url": f"/api/batches/{batch_id}",
    }  # fmt: skip
    jobs = query(
        db_url, "SELECT j.job_type, j.status FROM app.job_queue j JOIN app.batch_rows r"
        " ON r.id = j.batch_row_id WHERE r.batch_id = %s", (batch_id,),
    )  # fmt: skip
    assert jobs == [("PROCESS_BATCH_ROW", "QUEUED")] * 3

    report = await run_worker(db, harness)
    assert report.succeeded == 3

    detail = client.get(f"/api/batches/{batch_id}").json()
    assert detail["status"] == "COMPLETED"
    assert detail["filename"] == "ps-sample.csv"
    assert (detail["completed_rows"], detail["failed_rows"], detail["queued_rows"]) == (3, 0, 0)
    assert detail["completed_at"] and detail["started_at"]
    rows = {r["row_number"]: r for r in detail["rows"]}
    assert rows[1]["lead_status"] in ("AUTO_QUALIFIED", "NEEDS_REVIEW")
    assert rows[2]["lead_status"] == "REJECTED"
    assert rows[3]["lead_status"] == "NEEDS_REVIEW"
    assert all(r["status"] == "COMPLETED" and r["lead_id"] for r in detail["rows"])
    assert all(r["processing_status"] == "COMPLETED" for r in detail["rows"])

    subs = query(
        db_url, "SELECT channel, batch_row_id IS NOT NULL FROM app.submissions s"
        " JOIN app.batch_rows r ON r.id = s.batch_row_id WHERE r.batch_id = %s", (batch_id,),
    )  # fmt: skip
    assert subs == [("CSV", True)] * 3
    # No PROCESS_SUBMISSION job is created for CSV rows: the row's own job carries the work.
    (n_sub_jobs,) = query(
        db_url, "SELECT count(*) FROM app.job_queue WHERE job_type = 'PROCESS_SUBMISSION'"
        " AND submission_id IN (SELECT s.id FROM app.submissions s JOIN app.batch_rows r"
        " ON r.id = s.batch_row_id WHERE r.batch_id = %s)", (batch_id,),
    )[0]  # fmt: skip
    assert n_sub_jobs == 0

    ev = events(db_url, batch_id)
    assert [e[0] for e in ev] == list(range(1, len(ev) + 1))  # gap-free, ordered
    types = [e[1] for e in ev]
    assert types[0] == "batch.started" and types[-1] == "batch.completed"
    assert types.count("row.processing") == 3 and types.count("row.completed") == 3
    assert ev[-1][2]["completed_rows"] == 3
    assert_counters_match_rows(db_url, batch_id)


async def test_fifty_row_mixed_file(client, db, harness, db_url):
    t = tag()
    # A lead that already exists (ingested earlier through the API).
    existing = f"Existing lead from Acme about invoices {t}"
    assert (
        client.post("/api/ingest", json={"source": "email", "raw_text": existing}).status_code
        == 201
    )

    rows = [("email", f"Lead number {i} wants a quote {t}", f"EXT-{t}-{i}") for i in range(40)]
    rows += [("email", "Lead number 0 wants a quote " + t, "")]  # within-batch duplicate
    rows += [("form", f"  LEAD NUMBER 1   wants a quote {t} ", "")]  # normalized duplicate
    rows += [("dm", existing, ""), ("email", existing, "")]  # duplicates of the existing lead
    rows += [("fax", "bad source", ""), ("email", " ", ""), ("email", "x" * 10_001, ""),
             ("email", "bad id", "i" * 129)]  # fmt: skip
    rows += [("email", f"Lead number 2 wants a quote {t}", f"EXT-{t}-2")]  # external_id dup
    data = csv_bytes(rows) + b"email,too,many,cells\n"
    assert len(rows) + 1 == 50

    body = upload(client, data).json()
    assert (body["total_rows"], body["valid_rows"], body["invalid_rows"]) == (50, 45, 5)
    assert [(e["row_number"], e["error_code"]) for e in body["invalid_row_errors"]] == [
        (45, "INVALID_SOURCE"), (46, "INVALID_RAW_TEXT"), (47, "RAW_TEXT_TOO_LONG"),
        (48, "INVALID_EXTERNAL_ID"), (50, "MALFORMED_ROW"),
    ]  # fmt: skip

    report = await run_worker(db, harness)
    assert report.succeeded == 45 and report.failed == 0

    detail = client.get(body["detail_url"]).json()
    assert detail["status"] == "COMPLETED"
    counters = assert_counters_match_rows(db_url, body["batch_id"])
    assert counters == (50, 45, 5, 0, 0, 45, 0, 5)

    rows_by_n = {r["row_number"]: r for r in detail["rows"]}
    assert rows_by_n[41]["lead_id"] == rows_by_n[1]["lead_id"] and rows_by_n[41]["is_duplicate"]
    assert rows_by_n[42]["lead_id"] == rows_by_n[2]["lead_id"] and rows_by_n[42]["is_duplicate"]
    assert rows_by_n[49]["lead_id"] == rows_by_n[3]["lead_id"] and rows_by_n[49]["is_duplicate"]
    assert rows_by_n[43]["lead_id"] == rows_by_n[44]["lead_id"]
    assert rows_by_n[43]["is_duplicate"] and rows_by_n[44]["is_duplicate"]
    assert all(rows_by_n[n]["status"] == "INVALID" for n in (45, 46, 47, 48, 50))
    assert rows_by_n[50]["line_number"] == 51

    # One lead per distinct message: 40 new + the pre-existing one; never a second lead.
    lead_ids = {r["lead_id"] for r in detail["rows"] if r["lead_id"]}
    assert len(lead_ids) == 41
    (existing_lead,) = query(db_url, "SELECT id, duplicate_count FROM app.leads WHERE id = %s",
                             (rows_by_n[43]["lead_id"],))  # fmt: skip
    assert existing_lead[1] == 2
    # The LLM was called once per new lead, never for a duplicate.
    assert sum(1 for c in harness.extractor.calls if t in c) == 41


async def test_bounded_concurrency(client, db, harness):
    in_flight = peak = 0
    real_extract = harness.extractor.extract

    async def slow_extract(raw, *, budget_s):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.3)
        try:
            return await real_extract(raw, budget_s=budget_s)
        finally:
            in_flight -= 1

    harness.extractor.extract = slow_extract
    t = tag()
    body = upload(client, csv_bytes([("email", f"row {i} {t}", "") for i in range(12)])).json()
    await run_worker(db, harness, concurrency=3)
    assert peak == 3
    assert client.get(body["detail_url"]).json()["completed_rows"] == 12


# ---------------------------------------------------------------- structural rejections


@pytest.mark.parametrize(
    ("data", "status", "code"),
    [
        (b"source,text\nemail,a\n", 400, "CSV_MISSING_HEADERS"),
        (b"source,raw_text,SOURCE\nemail,a,b\n", 400, "CSV_DUPLICATE_HEADERS"),
        (b"", 400, "CSV_EMPTY"),
        (b"source,raw_text\n", 400, "CSV_EMPTY"),
        (b"source,raw_text\n" + b"email,r\n" * 201, 400, "CSV_TOO_MANY_ROWS"),
        ("source,raw_text\nemail,caf\xe9\n".encode("latin-1"), 400, "CSV_ENCODING_UNSUPPORTED"),
        (b"source,raw_text\nemail," + b"a" * (1024 * 1024) + b"\n", 413, "PAYLOAD_TOO_LARGE"),
    ],
)
def test_invalid_files_create_no_rows_or_jobs(client, db_url, data, status, code):
    response = upload(client, data, f"bad-{code}.csv")
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    batch_id = error["details"]["batch_id"]
    (batch,) = query(db_url, "SELECT status, error_code, total_rows FROM app.batches WHERE id = %s",
                     (batch_id,))  # fmt: skip
    assert batch == ("FAILED", code, 0)
    assert query(db_url, "SELECT count(*) FROM app.batch_rows WHERE batch_id = %s",
                 (batch_id,)) == [(0,)]  # fmt: skip
    assert query(
        db_url, "SELECT count(*) FROM app.job_queue j JOIN app.batch_rows r"
        " ON r.id = j.batch_row_id WHERE r.batch_id = %s", (batch_id,),
    ) == [(0,)]  # fmt: skip
    assert [e[1] for e in events(db_url, batch_id)] == ["batch.error"]


def test_missing_headers_lists_them(client):
    error = upload(client, b"Source,body\nemail,a\n").json()["error"]
    assert error["details"]["missing"] == ["raw_text"]
    assert "raw_text" in error["message"]


def test_request_shape_errors(client):
    no_multipart = client.post("/api/batches", content=b"source,raw_text\n",
                               headers={"Content-Type": "text/csv"})  # fmt: skip
    assert no_multipart.status_code == 400
    assert no_multipart.json()["error"]["code"] == "INVALID_CSV_FILE"
    wrong_field = client.post("/api/batches", files={"upload": ("a.csv", b"x", "text/csv")})
    assert wrong_field.status_code == 400
    assert wrong_field.json()["error"]["code"] == "INVALID_CSV_FILE"


def test_all_invalid_rows_completes_immediately(client, db_url):
    body = upload(client, csv_bytes([("fax", "a", ""), ("email", "", "")])).json()
    assert body["status"] == "COMPLETED"
    assert (body["valid_rows"], body["invalid_rows"]) == (0, 2)
    types = [e[1] for e in events(db_url, body["batch_id"])]
    assert types == ["batch.started", "row.failed", "row.failed", "batch.progress",
                     "batch.completed"]  # fmt: skip


def test_rate_limit(db_url, harness):
    with make_client(db_url, harness, batch_uploads_per_window=2) as c:
        data = csv_bytes([("fax", "a", "")])
        assert [upload(c, data).status_code for _ in range(3)] == [202, 202, 429]


# ---------------------------------------------------------------- failures and retries


async def test_failing_row_retries_then_fails_without_affecting_others(client, db, harness, db_url):
    t = tag()
    body = upload(client, csv_bytes([("email", f"good one {t}", ""), ("email", f"BOOM {t}", ""),
                                     ("email", f"good two {t}", "")])).json()  # fmt: skip
    batch_id = body["batch_id"]

    await run_worker(db, harness)  # attempt 1: row 2 fails, is requeued with backoff
    detail = client.get(body["detail_url"]).json()
    rows = {r["row_number"]: r for r in detail["rows"]}
    assert rows[1]["status"] == rows[3]["status"] == "COMPLETED"
    assert rows[2]["status"] == "QUEUED" and rows[2]["error_code"] == "PROCESSING_ERROR"
    assert detail["status"] == "PROCESSING"

    for _ in range(2):  # attempts 2 and 3
        make_due(db_url, batch_id)
        await run_worker(db, harness)

    detail = client.get(body["detail_url"]).json()
    rows = {r["row_number"]: r for r in detail["rows"]}
    assert rows[2]["status"] == "FAILED" and rows[2]["error_code"] == "PROCESSING_FAILED"
    assert "manual review" in rows[2]["error_message"]
    # C-05: the persisted lead still reaches a human.
    assert rows[2]["lead_status"] == "NEEDS_REVIEW" and rows[2]["processing_status"] == "FAILED"
    assert detail["status"] == "COMPLETED"
    assert (detail["completed_rows"], detail["failed_rows"]) == (2, 1)
    (job,) = query(db_url, "SELECT status, attempt_count FROM app.job_queue WHERE batch_row_id"
                   " = %s", (rows[2]["batch_row_id"],))  # fmt: skip
    assert job == ("FAILED", 3)
    # A retried row never creates a second submission or lead.
    assert query(db_url, "SELECT count(*) FROM app.submissions WHERE batch_row_id = %s",
                 (rows[2]["batch_row_id"],)) == [(1,)]  # fmt: skip
    failed_events = [e[2] for e in events(db_url, batch_id) if e[1] == "row.failed"]
    assert [e["retryable"] for e in failed_events] == [True, True, False]
    assert_counters_match_rows(db_url, batch_id)


async def test_transient_failure_recovers_on_retry(client, db, harness, db_url):
    t = tag()
    attempts = {"n": 0}

    def flaky(raw):
        if t in raw:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise TimeoutError("slow provider")
        return script(raw)

    harness.extractor.script = flaky
    body = upload(client, csv_bytes([("email", f"flaky lead {t}", "")])).json()
    await run_worker(db, harness)
    make_due(db_url, body["batch_id"])
    await run_worker(db, harness)
    detail = client.get(body["detail_url"]).json()
    assert detail["rows"][0]["status"] == "COMPLETED"
    assert detail["rows"][0]["error_code"] is None
    assert detail["status"] == "COMPLETED"


async def test_expired_lease_after_last_attempt_fails_row(client, db, harness, db_url):
    t = tag()
    body = upload(client, csv_bytes([("email", f"stuck {t}", ""), ("email", f"fine {t}", "")]))
    body = body.json()
    (row_id,) = query(db_url, "SELECT id FROM app.batch_rows WHERE batch_id = %s"
                      " AND row_number = 1", (body["batch_id"],))[0]  # fmt: skip
    with psycopg.connect(db_url, autocommit=True) as conn:  # a dead worker's last attempt
        conn.execute(
            "UPDATE app.job_queue SET status = 'RUNNING', attempt_count = 3, locked_by = 'dead',"
            " locked_at = now(), lease_expires_at = now() - interval '1 second'"
            " WHERE batch_row_id = %s", (row_id,),
        )  # fmt: skip
    report = await run_worker(db, harness)
    assert report.swept == 1
    detail = client.get(body["detail_url"]).json()
    rows = {r["row_number"]: r for r in detail["rows"]}
    assert rows[1]["status"] == "FAILED" and rows[1]["error_code"] == "LEASE_EXPIRED"
    assert rows[2]["status"] == "COMPLETED"
    assert detail["status"] == "COMPLETED"
    assert_counters_match_rows(db_url, body["batch_id"])


async def test_crash_after_intake_resumes_without_duplicates(client, db, harness, db_url):
    """The worker dies after the row's intake committed: the retry reuses the submission."""
    t = tag()
    body = upload(client, csv_bytes([("email", f"resume me {t}", "")])).json()
    (row_id,) = query(db_url, "SELECT id FROM app.batch_rows WHERE batch_id = %s",
                      (body["batch_id"],))[0]  # fmt: skip

    calls = {"n": 0}

    def crash_once(raw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("worker lost network")
        return script(raw)

    harness.extractor.script = crash_once
    await run_worker(db, harness)
    make_due(db_url, body["batch_id"])
    await run_worker(db, harness)
    assert query(db_url, "SELECT count(*) FROM app.submissions WHERE batch_row_id = %s",
                 (row_id,)) == [(1,)]  # fmt: skip
    assert query(db_url, "SELECT count(*) FROM app.pipeline_runs p JOIN app.submissions s"
                 " ON s.id = p.submission_id WHERE s.batch_row_id = %s", (row_id,)) == [(1,)]  # fmt: skip
    assert client.get(body["detail_url"]).json()["rows"][0]["status"] == "COMPLETED"


# ---------------------------------------------------------------- reads, persistence, export


def test_list_and_detail_endpoints(client):
    body = upload(client, csv_bytes([("fax", "a", "")]), "listing.csv").json()
    listing = client.get("/api/batches", params={"page_size": 5}).json()
    assert listing["page"] == 1 and listing["page_size"] == 5 and listing["total"] >= 1
    first = listing["items"][0]
    assert first["batch_id"] == body["batch_id"] and first["filename"] == "listing.csv"
    for key in (
        "total_rows",
        "valid_rows",
        "invalid_rows",
        "queued_rows",
        "processing_rows",
        "completed_rows",
        "failed_rows",
        "duplicate_rows",
        "events_url",
        "detail_url",
    ):
        assert key in first
    assert client.get(f"/api/batches/{uuid.uuid4()}").status_code == 404
    assert client.get("/api/batches/not-a-uuid").status_code == 404
    assert client.get("/api/batches", params={"page_size": 0}).status_code == 400
    row = client.get(body["detail_url"]).json()["rows"][0]
    assert row["error_code"] == "INVALID_SOURCE" and row["source"] == "fax"


async def test_batch_survives_api_restart(db_url, harness, db):
    t = tag()
    with make_client(db_url, harness) as first:
        body = upload(first, csv_bytes([("email", f"persist {t}", "")])).json()
    # New process: the queued work and the batch are still there.
    with make_client(db_url, harness) as second:
        assert second.get(body["detail_url"]).json()["status"] == "QUEUED"
    await run_worker(db, harness)
    with make_client(db_url, harness) as third:
        detail = third.get(body["detail_url"]).json()
    assert detail["status"] == "COMPLETED" and detail["rows"][0]["lead_id"]


async def test_formula_injection_round_trip(client, db, harness):
    t = tag()
    formula = f'=HYPERLINK("http://evil.example","click {t}")'
    body = upload(client, csv_bytes([("email", formula, f"=CMD-{t}")])).json()
    assert body["valid_rows"] == 1
    await run_worker(db, harness)
    lead_id = client.get(body["detail_url"]).json()["rows"][0]["lead_id"]
    lead = client.get(f"/api/leads/{lead_id}").json()
    assert (lead["raw_text"], lead["channel"]) == (formula, "CSV")
    export = client.get("/api/leads/export").text
    line = next(ln for ln in export.splitlines() if lead_id in ln)
    assert f"'=CMD-{t}" in line
