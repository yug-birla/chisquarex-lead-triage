# ruff: noqa: F811
# F811: shared fixtures imported from test_batches / test_webhooks.
"""M13: human review, approval and rejection against PostgreSQL.

Leads reach NEEDS_REVIEW through the real ``/api/ingest`` pipeline (fake LLM/DNS/HTTP only).
Approvals are delivered by the real M12 ``WebhookDeliveryService`` and ``SecureHttpClient`` to
a real local HTTP receiver; nothing is sent to an external service.
"""

import asyncio
import threading

import psycopg
import pytest

from app.config import Settings
from app.domain.review import ReviewFieldError
from app.orchestration import review as review_mod
from app.orchestration.review import ReviewConflict, apply_review

from .fakes import model_json
from .test_batches import (  # noqa: F401 - fixtures
    NORTHSTAR,
    db,
    harness,
    isolate_queue,
    query,
    script,
    tag,
)
from .test_webhooks import (  # noqa: F401 - fixtures
    attempts_of,
    delivery_of,
    local_sender,
    make_client,
    make_due,
    receiver,
    reset_webhook_config,
    run_webhook_worker,
    set_config,
)

pytestmark = pytest.mark.integration

CLINIC = (
    "Hello, this is Dr. Asha Menon (asha.menon.clinic@gmail.com). We run a small dental "
    "clinic and want help automating appointment reminders."
)


def review_script(raw: str) -> str:
    if "dental" in raw:
        return model_json(
            contact_name="Asha Menon", email="asha.menon.clinic@gmail.com",
            intent="SALES", urgency="LOW", summary="Dental clinic wants reminder automation.",
            confidence_score=0.7,
        )  # fmt: skip
    return script(raw)


@pytest.fixture
def review_harness(harness):
    harness.extractor.script = review_script
    return harness


def ingest_review_lead(client, text=None) -> dict:
    r = client.post(
        "/api/ingest", json={"source": "email", "raw_text": text or f"{CLINIC} {tag()}"}
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "NEEDS_REVIEW", body
    return body


@pytest.fixture
def client(db_url, review_harness, receiver):
    set_config(db_url, receiver.url())
    with make_client(db_url, review_harness, local_sender(receiver.port)) as c:
        yield c


def lead_row(db_url, lead_id):
    (row,) = query(
        db_url,
        "SELECT lead_status, webhook_status, email, company_domain, company_name, intent,"
        " current_review_version_id, current_extraction_id, confidence_score, summary"
        " FROM app.leads WHERE id = %s",
        (lead_id,),
    )
    keys = ("lead_status", "webhook_status", "email", "company_domain", "company_name",
            "intent", "review_version_id", "extraction_id", "confidence", "summary")  # fmt: skip
    return dict(zip(keys, row, strict=True))


def ai_extraction(db_url, lead_id):
    return query(
        db_url,
        "SELECT e.data FROM app.extraction_results e JOIN app.leads l"
        " ON l.current_extraction_id = e.id WHERE l.id = %s",
        (lead_id,),
    )[0][0]


def deliveries(db_url, lead_id):
    return query(
        db_url,
        "SELECT id, event_type, status, review_version_id FROM app.webhook_deliveries"
        " WHERE lead_id = %s",
        (lead_id,),
    )


def audits(db_url, lead_id):
    return query(
        db_url,
        "SELECT event_type, outcome, metadata FROM app.audit_events WHERE lead_id = %s"
        " AND stage = 'REVIEW' ORDER BY id",
        (lead_id,),
    )


# ================================================================ eligibility


def test_ineligible_leads_return_409(client, db_url):
    qualified = client.post(
        "/api/ingest", json={"source": "email", "raw_text": f"{NORTHSTAR} {tag()}"}
    ).json()
    assert qualified["status"] == "AUTO_QUALIFIED"
    r = client.post(f"/api/leads/{qualified['lead_id']}/review", json={"action": "APPROVE"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "REVIEW_NOT_ALLOWED"

    lead = ingest_review_lead(client)
    with psycopg.connect(db_url, autocommit=True) as conn:  # still processing
        conn.execute(
            "UPDATE app.leads SET processing_status = 'PROCESSING' WHERE id = %s",
            (lead["lead_id"],),
        )
    r = client.post(f"/api/leads/{lead['lead_id']}/review", json={"action": "REJECT"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "REVIEW_NOT_ALLOWED"
    assert lead_row(db_url, lead["lead_id"])["lead_status"] == "NEEDS_REVIEW"


def test_unknown_lead_and_bad_bodies(client):
    assert (
        client.post("/api/leads/not-a-uuid/review", json={"action": "APPROVE"}).status_code == 404
    )
    missing = "00000000-0000-0000-0000-000000000000"
    assert (
        client.post(f"/api/leads/{missing}/review", json={"action": "APPROVE"}).status_code == 404
    )
    lead = ingest_review_lead(client)
    url = f"/api/leads/{lead['lead_id']}/review"
    assert client.post(url, json={"action": "MAYBE"}).json()["error"]["code"] == "VALIDATION_ERROR"
    assert client.post(url, json={"action": "APPROVE", "x": 1}).status_code == 400
    assert client.post(url, content=b"{nope").json()["error"]["code"] == "INVALID_JSON"
    long_label = client.post(url, json={"action": "APPROVE", "reviewer_label": "x" * 81})
    assert long_label.status_code == 400


def test_forbidden_and_invalid_edits_change_nothing(client, db_url):
    lead = ingest_review_lead(client)
    url = f"/api/leads/{lead['lead_id']}/review"
    for edits, field in (
        ({"confidence_score": 1.0}, "confidence_score"),
        ({"missing_fields": []}, "missing_fields"),
        ({"email": "not-an-email"}, "email"),
        ({"company_domain": "http://"}, "company_domain"),
        ({"company_domain": "gmail.com"}, "company_domain"),
        ({"intent": "MAYBE"}, "intent"),
        ({"summary": "   "}, "summary"),
        ({"budget": 5}, "budget"),
        ({"routing_reason": "x"}, "routing_reason"),
    ):
        r = client.post(url, json={"action": "APPROVE", "edited_fields": edits})
        assert r.status_code == 400, (edits, r.text)
        err = r.json()["error"]
        assert err["code"] == "INVALID_REVIEW_FIELDS" and field in err["details"]["fields"]
    row = lead_row(db_url, lead["lead_id"])
    assert row["lead_status"] == "NEEDS_REVIEW" and row["review_version_id"] is None
    assert deliveries(db_url, lead["lead_id"]) == [] and audits(db_url, lead["lead_id"]) == []


# ================================================================ approval


def test_approve_without_edits_delivers_lead_approved(client, db_url, receiver):
    lead = ingest_review_lead(client)
    before = ai_extraction(db_url, lead["lead_id"])
    r = client.post(f"/api/leads/{lead['lead_id']}/review", json={"action": "APPROVE"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "APPROVED" and body["review_version"] == 1
    assert body["changes"] == [] and body["webhook_status"] == "PENDING" and body["delivery_id"]

    row = lead_row(db_url, lead["lead_id"])
    assert row["lead_status"] == "APPROVED" and row["webhook_status"] == "DELIVERED"
    assert ai_extraction(db_url, lead["lead_id"]) == before
    [(_delivery_id, event, status, version_id)] = deliveries(db_url, lead["lead_id"])
    assert event == "lead.approved" and status == "DELIVERED"
    assert str(version_id) == body["review_version_id"] == str(row["review_version_id"])
    [req] = receiver.requests
    assert req["json"]["event_type"] == "lead.approved"
    assert req["json"]["lead"]["status"] == "APPROVED"
    assert req["json"]["lead"]["review"]["version"] == 1
    assert req["json"]["lead"]["review"]["reviewer_label"] == "Evaluator"
    assert req["json"]["lead"]["extracted"] == before  # no edits: same values


def test_approve_with_edits_sends_reviewed_values_and_keeps_ai_extraction(client, db_url, receiver):
    lead = ingest_review_lead(client)
    before = ai_extraction(db_url, lead["lead_id"])
    assert before["missing_fields"] == ["company_name", "company_domain", "budget"]
    r = client.post(
        f"/api/leads/{lead['lead_id']}/review",
        json={
            "action": "APPROVE",
            "reviewer_label": "  Ops   Lead ",
            "edited_fields": {
                "email": "Asha@SmileDental.IN",
                "company_name": "Smile Dental",
                "company_domain": "https://www.SmileDental.in/contact",
                "intent": "sales",
                "budget": "₹40,000",
                "contact_name": "Asha Menon",  # unchanged value: not a change
            },
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["field"] for c in body["changes"]] == [
        "email", "company_name", "company_domain", "budget",
    ]  # fmt: skip
    assert body["changes"][0] == {
        "field": "email", "before": "asha.menon.clinic@gmail.com", "after": "asha@smiledental.in",
    }  # fmt: skip
    assert body["unverified_fields"] == ["email", "company_domain"]

    # Original AI extraction untouched; canonical lead fields reflect the review.
    assert ai_extraction(db_url, lead["lead_id"]) == before
    row = lead_row(db_url, lead["lead_id"])
    assert (row["email"], row["company_domain"], row["company_name"]) == (
        "asha@smiledental.in", "smiledental.in", "Smile Dental",
    )  # fmt: skip
    assert float(row["confidence"]) == before["confidence_score"]

    history = client.get(f"/api/leads/{lead['lead_id']}/review-history").json()
    [v] = history["review_versions"]
    assert v["reviewer_label"] == "Ops Lead" and v["action"] == "APPROVE"
    assert v["previous_lead_status"] == "NEEDS_REVIEW" and v["created_at"]
    assert v["final_fields"]["missing_fields"] == []  # recomputed
    assert v["final_fields"]["confidence_score"] == before["confidence_score"]
    assert v["base_extraction_id"] == str(row["extraction_id"])
    assert v["delivery_status"] == "DELIVERED"

    [req] = receiver.requests
    sent = req["json"]["lead"]
    assert sent["extracted"] == v["final_fields"]
    assert sent["extracted"]["email"] == "asha@smiledental.in"
    assert sent["review"]["unverified_fields"] == ["email", "company_domain"]
    # Enrichment evidence is the pipeline run's (for the AI's gmail address), not re-verified.
    assert sent["enrichment"]["is_free_email"] is True

    detail = client.get(f"/api/leads/{lead['lead_id']}").json()
    assert detail["original_extraction"] == before
    assert detail["extracted"]["email"] == "asha@smiledental.in"
    assert detail["latest_review"]["version"] == 1 and detail["reviewable"] is False
    assert detail["enrichment"]["is_free_email"] is True

    [(event, outcome, meta), (event2, _, _)] = audits(db_url, lead["lead_id"])
    assert (event, outcome, event2) == ("LEAD_REVIEWED", "APPROVED", "WEBHOOK_DELIVERY_CREATED")
    assert meta["changed_fields"] == ["email", "company_name", "company_domain", "budget"]
    trace = client.get(f"/api/leads/{lead['lead_id']}/trace").json()
    assert len(trace["review_versions"]) == 1


def test_clearing_a_field_recomputes_missing_fields(client, db_url):
    lead = ingest_review_lead(client)
    r = client.post(
        f"/api/leads/{lead['lead_id']}/review",
        json={"action": "REJECT", "edited_fields": {"contact_name": "  ", "email": None}},
    )
    assert r.status_code == 200, r.text
    v = client.get(f"/api/leads/{lead['lead_id']}/review-history").json()["review_versions"][0]
    assert v["final_fields"]["missing_fields"] == [
        "contact_name", "email", "company_name", "company_domain", "budget",
    ]  # fmt: skip


def test_repeated_review_is_rejected(client, db_url):
    lead = ingest_review_lead(client)
    url = f"/api/leads/{lead['lead_id']}/review"
    assert client.post(url, json={"action": "APPROVE"}).status_code == 200
    again = client.post(url, json={"action": "APPROVE"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "REVIEW_NOT_ALLOWED"
    assert client.post(url, json={"action": "REJECT"}).status_code == 409
    assert len(deliveries(db_url, lead["lead_id"])) == 1
    assert len(client.get(f"{url[:-7]}/review-history").json()["review_versions"]) == 1


def test_concurrent_approvals_create_one_review_and_one_delivery(client, db_url):
    lead = ingest_review_lead(client)
    url = f"/api/leads/{lead['lead_id']}/review"
    barrier = threading.Barrier(6)
    results = []

    def go(action):
        barrier.wait()
        results.append(client.post(url, json={"action": action}))

    threads = [threading.Thread(target=go, args=(a,)) for a in ["APPROVE"] * 4 + ["REJECT"] * 2]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409, 409, 409, 409, 409], [r.text for r in results]
    assert {r.json()["error"]["code"] for r in results if r.status_code == 409} <= {
        "REVIEW_CONFLICT", "REVIEW_NOT_ALLOWED",
    }  # fmt: skip
    winner = next(r.json() for r in results if r.status_code == 200)
    versions = query(db_url, "SELECT count(*) FROM app.review_versions WHERE lead_id = %s",
                     (lead["lead_id"],))[0][0]  # fmt: skip
    assert versions == 1
    expected = 1 if winner["status"] == "APPROVED" else 0
    assert len(deliveries(db_url, lead["lead_id"])) == expected
    jobs = query(
        db_url,
        "SELECT count(*) FROM app.job_queue j JOIN app.webhook_deliveries d"
        " ON d.id = j.delivery_id WHERE d.lead_id = %s",
        (lead["lead_id"],),
    )[0][0]
    assert jobs == expected


async def test_concurrent_transactions_race_to_conflict(db, db_url, client):
    """Two DB transactions racing directly (no API pre-check): exactly one wins."""
    lead = ingest_review_lead(client)

    async def attempt():
        async with db.connection() as conn, conn.transaction():
            await asyncio.sleep(0)
            return await apply_review(
                conn, lead["lead_id"], action="APPROVE", reviewer_label="r", edited_fields=None
            )

    results = await asyncio.gather(attempt(), attempt(), attempt(), return_exceptions=True)
    wins = [r for r in results if not isinstance(r, Exception)]
    assert len(wins) == 1
    assert all(isinstance(r, ReviewConflict) for r in results if isinstance(r, Exception))
    assert len(deliveries(db_url, lead["lead_id"])) == 1


# ================================================================ rejection


def test_reject_without_edits_creates_no_delivery(client, db_url, receiver):
    lead = ingest_review_lead(client)
    before = ai_extraction(db_url, lead["lead_id"])
    r = client.post(
        f"/api/leads/{lead['lead_id']}/review",
        json={"action": "REJECT", "reviewer_label": "QA"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "REJECTED" and body["delivery_id"] is None
    assert body["webhook_status"] == "NOT_REQUIRED"
    row = lead_row(db_url, lead["lead_id"])
    assert row["lead_status"] == "REJECTED" and row["webhook_status"] == "NOT_REQUIRED"
    assert deliveries(db_url, lead["lead_id"]) == [] and receiver.requests == []
    assert ai_extraction(db_url, lead["lead_id"]) == before
    [(event, outcome, meta)] = audits(db_url, lead["lead_id"])
    assert (event, outcome, meta["reviewer_label"]) == ("LEAD_REVIEWED", "REJECTED", "QA")


def test_reject_with_edits_stores_edits(client, db_url, receiver):
    lead = ingest_review_lead(client)
    r = client.post(
        f"/api/leads/{lead['lead_id']}/review",
        json={"action": "REJECT", "edited_fields": {"intent": "SPAM", "summary": "Not a lead."}},
    )
    assert r.status_code == 200
    assert [c["field"] for c in r.json()["changes"]] == ["intent", "summary"]
    row = lead_row(db_url, lead["lead_id"])
    assert (row["lead_status"], row["intent"], row["summary"]) == (
        "REJECTED",
        "SPAM",
        "Not a lead.",
    )
    assert deliveries(db_url, lead["lead_id"]) == [] and receiver.requests == []


# ================================================================ versioning and atomicity


def test_previous_versions_are_preserved(client, db_url):
    """A lead returned to review (e.g. by an operator) gets version 2; version 1 is kept."""
    lead = ingest_review_lead(client)
    url = f"/api/leads/{lead['lead_id']}/review"
    assert client.post(url, json={"action": "REJECT", "reviewer_label": "first"}).status_code == 200
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("UPDATE app.leads SET lead_status = 'NEEDS_REVIEW' WHERE id = %s",
                     (lead["lead_id"],))  # fmt: skip
    r = client.post(
        url,
        json={"action": "APPROVE", "reviewer_label": "second",
              "edited_fields": {"budget": "$5k"}},
    )  # fmt: skip
    assert r.status_code == 200 and r.json()["review_version"] == 2
    history = client.get(f"/api/leads/{lead['lead_id']}/review-history").json()
    assert [(v["version"], v["action"], v["reviewer_label"]) for v in history["review_versions"]] == [
        (2, "APPROVE", "second"), (1, "REJECT", "first"),
    ]  # fmt: skip
    assert history["review_versions"][1]["delivery_id"] is None


APPEND_ONLY = (
    "submissions", "extraction_results", "enrichment_results", "llm_call_logs",
    "review_versions", "webhook_attempts", "audit_events", "batch_events",
)  # fmt: skip


async def test_review_runs_and_history_is_immutable_as_app_backend(db, db_url, client):
    """Behavioural least-privilege check (plan §6.3, AD-12), not a catalog lookup.

    The real approval transaction runs under ``SET LOCAL ROLE app_backend``; afterwards that
    role must be refused UPDATE and DELETE on the version it just wrote and on every other
    append-only table. Fails (never skips) if the role is missing or is privileged.
    """
    (role,) = query(
        db_url,
        "SELECT rolsuper, rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = 'app_backend'",
    ) or [None]
    assert role is not None, "app_backend role missing: migration 0001 did not create it"
    assert role == (False, False, False), f"app_backend must be unprivileged NOLOGIN, got {role}"

    lead = ingest_review_lead(client)
    async with db.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL ROLE app_backend")
            cur = await conn.execute("SELECT current_user")
            assert (await cur.fetchone())[0] == "app_backend"
            outcome = await apply_review(
                conn, lead["lead_id"], action="APPROVE", reviewer_label="least-privilege",
                edited_fields={"budget": "$9k"},
            )  # fmt: skip
        assert outcome.status == "APPROVED" and outcome.delivery_id is not None

        for table in APPEND_ONLY:
            for statement in (
                f"UPDATE app.{table} SET {{col}} = {{col}}",
                f"DELETE FROM app.{table}",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    async with conn.transaction():
                        await conn.execute("SET LOCAL ROLE app_backend")
                        cur = await conn.execute(
                            "SELECT column_name FROM information_schema.columns"
                            " WHERE table_schema = 'app' AND table_name = %s LIMIT 1",
                            (table,),
                        )
                        col = (await cur.fetchone())[0]
                        await conn.execute(statement.format(col=col))

    # The version written as app_backend is intact.
    (row,) = query(
        db_url,
        "SELECT reviewer_label, final_fields->>'budget' FROM app.review_versions WHERE id = %s",
        (outcome.review_version_id,),
    )
    assert row == ("least-privilege", "$9k")


async def test_failure_mid_transaction_rolls_everything_back(db, db_url, client, monkeypatch):
    lead = ingest_review_lead(client)
    real = review_mod.write_audit

    async def failing(conn, event_type, **kw):
        if event_type == "WEBHOOK_DELIVERY_CREATED":
            raise RuntimeError("simulated crash")
        await real(conn, event_type, **kw)

    monkeypatch.setattr(review_mod, "write_audit", failing)
    with pytest.raises(RuntimeError):
        async with db.connection() as conn, conn.transaction():
            await apply_review(conn, lead["lead_id"], action="APPROVE", reviewer_label="r",
                               edited_fields={"budget": "$1"})  # fmt: skip
    row = lead_row(db_url, lead["lead_id"])
    assert row["lead_status"] == "NEEDS_REVIEW" and row["review_version_id"] is None
    assert query(db_url, "SELECT count(*) FROM app.review_versions WHERE lead_id = %s",
                 (lead["lead_id"],))[0][0] == 0  # fmt: skip
    assert deliveries(db_url, lead["lead_id"]) == [] and audits(db_url, lead["lead_id"]) == []


async def test_field_error_inside_transaction_rolls_back_status(db, db_url, client):
    lead = ingest_review_lead(client)
    with pytest.raises(ReviewFieldError):
        async with db.connection() as conn, conn.transaction():
            await apply_review(conn, lead["lead_id"], action="APPROVE", reviewer_label="r",
                               edited_fields={"email": "bad"})  # fmt: skip
    assert lead_row(db_url, lead["lead_id"])["lead_status"] == "NEEDS_REVIEW"


# ================================================================ M12 engine integration


async def test_failed_delivery_keeps_approved_status_and_worker_retries(
    db_url, review_harness, receiver, db
):
    set_config(db_url, receiver.url())
    receiver.respond(503)
    with make_client(db_url, review_harness, local_sender(receiver.port)) as c:
        lead = ingest_review_lead(c)
        body = c.post(f"/api/leads/{lead['lead_id']}/review", json={"action": "APPROVE"}).json()
    d = delivery_of(db_url, lead["lead_id"])
    assert d["status"] == "PENDING" and d["attempt_count"] == 1 and d["last_status_code"] == 503
    assert lead_row(db_url, lead["lead_id"])["lead_status"] == "APPROVED"

    make_due(db_url, d["id"])
    await run_webhook_worker(db, local_sender(receiver.port))
    d = delivery_of(db_url, lead["lead_id"])
    assert d["status"] == "DELIVERED" and d["attempt_count"] == 2
    assert [a["status_code"] for a in attempts_of(db_url, d["id"])] == [503, 200]
    row = lead_row(db_url, lead["lead_id"])
    assert row["lead_status"] == "APPROVED" and row["webhook_status"] == "DELIVERED"
    # Both attempts carried the same reviewed snapshot.
    assert receiver.requests[0]["json"] == receiver.requests[1]["json"]
    assert str(body["delivery_id"]) == str(d["id"])


def test_permanent_failure_allows_manual_retry(db_url, review_harness, receiver):
    set_config(db_url, receiver.url())
    receiver.respond(400)
    with make_client(db_url, review_harness, local_sender(receiver.port)) as c:
        lead = ingest_review_lead(c)
        c.post(f"/api/leads/{lead['lead_id']}/review", json={"action": "APPROVE"})
        d = delivery_of(db_url, lead["lead_id"])
        assert d["status"] == "FAILED"
        assert lead_row(db_url, lead["lead_id"])["lead_status"] == "APPROVED"
        attempts = c.get(f"/api/leads/{lead['lead_id']}/webhook/attempts").json()
        assert attempts["deliveries"][0]["delivery"]["retry_allowed"] is True
        r = c.post(f"/api/leads/{lead['lead_id']}/webhook/retry")
        assert r.status_code == 202
    d = delivery_of(db_url, lead["lead_id"])
    assert d["status"] == "DELIVERED" and d["attempt_count"] == 2
    assert lead_row(db_url, lead["lead_id"])["lead_status"] == "APPROVED"


def test_review_rate_limit(db_url, review_harness, receiver):
    set_config(db_url, receiver.url())
    with make_client(db_url, review_harness, local_sender(receiver.port), review_per_minute=2) as c:
        missing = "00000000-0000-0000-0000-000000000000"
        codes = [c.post(f"/api/leads/{missing}/review", json={"action": "REJECT"}).status_code
                 for _ in range(3)]  # fmt: skip
    assert codes == [404, 404, 429]


def test_settings_default():
    assert Settings(_env_file=None).review_per_minute == 30
