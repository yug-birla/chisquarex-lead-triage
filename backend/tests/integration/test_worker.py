"""M9 acceptance tests: persistent job queue and worker against PostgreSQL.

The worker under test uses the real queue SQL, the real ``LeadJobHandler`` and the real
``PipelineOrchestrator``; only the external boundaries (LLM, DNS, HTTP) are test doubles.
"""

import asyncio
import uuid

import psycopg
import pytest

from app.config import Settings
from app.domain.intake import IntakeRequest
from app.jobs.handlers import LeadJobHandler
from app.jobs.queue import (
    claim_jobs,
    complete_job,
    release_for_retry,
    renew_lease,
    sweep_exhausted,
)
from app.jobs.worker import EXIT_BUDGET, EXIT_IDLE, Lane, Worker, WorkerConfig
from app.orchestration.intake import accept_submission
from app.persistence.db import Database
from tests.auth_support import DEFAULT_SCOPE

from .conftest import insert_lead, insert_submission
from .fakes import Harness, html, model_json

pytestmark = pytest.mark.integration

ACME = "Hi, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Need invoice automation, $8k."
LEAD_TYPES = ("PROCESS_SUBMISSION",)


def unique(text: str) -> str:
    return f"{text} [ref {uuid.uuid4().hex[:8]}]"


def qualified(_raw: str) -> str:
    return model_json(
        contact_name="Rohan", email="rohan@acmelogistics.io", company_name="Acme Logistics",
        company_domain="acmelogistics.io", intent="SALES", urgency="HIGH", budget="$8k",
        summary="Wants invoice automation.", confidence_score=0.92,
    )  # fmt: skip


def fast_config(**overrides) -> WorkerConfig:
    values = dict(
        lanes=(Lane("lead", ("PROCESS_SUBMISSION", "PROCESS_BATCH_ROW"), 4),
               Lane("webhook", ("DELIVER_WEBHOOK",), 3)),
        max_runtime_s=30.0, drain_reserve_s=5.0, idle_exit_s=0.3, due_horizon_s=0.5,
        poll_interval_s=0.05, job_heartbeat_s=0.2, run_heartbeat_s=0.2,
    )  # fmt: skip
    values.update(overrides)
    return WorkerConfig(**values)


@pytest.fixture(autouse=True)
def isolate_queue(db_url):
    """Neutralize active jobs left by other test modules (TEST_DATABASE_URL is disposable)."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.job_queue SET status = 'FAILED', locked_by = NULL, locked_at = NULL,"
            " lease_expires_at = NULL, last_error = 'test isolation'"
            " WHERE status IN ('QUEUED', 'RUNNING')"
        )
    yield


@pytest.fixture
async def db(db_url):
    database = Database(db_url, default_scope=DEFAULT_SCOPE, max_size=10)
    await database.open()
    await database.pool.wait()
    yield database
    await database.close()


@pytest.fixture
def harness():
    h = Harness()
    h.extractor.script = qualified
    h.mx.table["acmelogistics.io"] = [(10, "mx.acmelogistics.io.")]
    h.web.table["https://acmelogistics.io/"] = html("https://acmelogistics.io/", "Acme Logistics")
    return h


async def make_worker(db, harness, **config) -> Worker:
    services = await harness.factory()(Settings(_env_file=None), db)
    handler = LeadJobHandler(db, services.orchestrator, budget_s=5)
    return Worker(db, [handler], config=fast_config(**config))


async def handed_off_lead(db, text: str | None = None):
    """A lead whose inline API attempt failed: the job is QUEUED for the worker (attempt 1 used)."""
    async with db.connection() as conn:
        intake = await accept_submission(
            conn, IntakeRequest("email", text or unique(ACME), None), channel="API",
            correlation_id="req_w", job_owner="api:test",
        )  # fmt: skip
        await conn.execute(
            "UPDATE app.job_queue SET status = 'QUEUED', locked_by = NULL, locked_at = NULL,"
            " lease_expires_at = NULL WHERE id = %s",
            (intake.job_id,),
        )
    return intake


async def fetch(db, sql, params=()):
    async with db.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


def make_jobs(db_url, n: int) -> list[uuid.UUID]:
    ids = []
    with psycopg.connect(db_url, autocommit=True) as conn:
        for _ in range(n):
            submission = insert_submission(conn, insert_lead(conn))
            ids.append(conn.execute(
                "INSERT INTO app.job_queue (job_type, submission_id, max_attempts,"
                " idempotency_key) VALUES ('PROCESS_SUBMISSION', %s, 3, %s) RETURNING id",
                (submission, f"test:{submission}"),
            ).fetchone()[0])  # fmt: skip
    return ids


async def expire_lease(db, job_id):
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE app.job_queue SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (job_id,),
        )


# ---------------------------------------------------------------- 1, 2: atomic claiming


async def test_two_concurrent_claimers_get_disjoint_jobs(db, db_url):
    job_ids = set(make_jobs(db_url, 50))
    claimed: dict[str, list] = {"w1": [], "w2": []}

    async def claimer(owner):
        while True:
            async with db.connection() as conn:
                jobs = await claim_jobs(conn, LEAD_TYPES, owner, 5)
            if not jobs:
                return
            claimed[owner].extend(j.id for j in jobs)
            await asyncio.sleep(0)

    await asyncio.gather(claimer("w1"), claimer("w2"))
    w1, w2 = set(claimed["w1"]), set(claimed["w2"])
    assert w1.isdisjoint(w2)
    assert len(claimed["w1"]) + len(claimed["w2"]) == 50
    assert w1 | w2 == job_ids
    assert w1 and w2, "both workers should have made progress"

    rows = await fetch(db, "SELECT locked_by, attempt_count, status FROM app.job_queue"
                           " WHERE id = ANY(%s)", (list(job_ids),))  # fmt: skip
    assert all(status == "RUNNING" and attempts == 1 for _, attempts, status in rows)
    owners = {r[0] for r in rows}
    assert owners == {"w1", "w2"}


async def test_claim_respects_limit_type_and_availability(db, db_url):
    later = make_jobs(db_url, 1)[0]
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE app.job_queue SET available_at = now() + interval '1 hour' WHERE id = %s",
            (later,),
        )
        assert await claim_jobs(conn, LEAD_TYPES, "w", 10) == []
        assert await claim_jobs(conn, ("DELIVER_WEBHOOK",), "w", 10) == []
    make_jobs(db_url, 3)
    async with db.connection() as conn:
        assert len(await claim_jobs(conn, LEAD_TYPES, "w", 2)) == 2
        assert len(await claim_jobs(conn, LEAD_TYPES, "w", 2)) == 1


# ---------------------------------------------------------------- 3, 8: leases and fencing


async def test_expired_lease_is_reclaimed_as_a_new_attempt(db, db_url):
    (job_id,) = make_jobs(db_url, 1)
    async with db.connection() as conn:
        (first,) = await claim_jobs(conn, LEAD_TYPES, "w1", 1)
        assert await claim_jobs(conn, LEAD_TYPES, "w2", 1) == []  # lease still valid
    await expire_lease(db, job_id)
    async with db.connection() as conn:
        (second,) = await claim_jobs(conn, LEAD_TYPES, "w2", 1)
    assert (first.attempt_count, second.attempt_count) == (1, 2)
    assert second.locked_by == "w2"


async def test_stale_owner_cannot_renew_complete_or_fail_a_reclaimed_job(db, db_url):
    (job_id,) = make_jobs(db_url, 1)
    async with db.connection() as conn:
        await claim_jobs(conn, LEAD_TYPES, "w1", 1)
    await expire_lease(db, job_id)
    async with db.connection() as conn:
        (taken,) = await claim_jobs(conn, LEAD_TYPES, "w2", 1)
        assert await renew_lease(conn, job_id, "w1") is False
        assert await complete_job(conn, job_id, "w1") is False
        assert await release_for_retry(conn, job_id, "w1", "late error") is None
        assert await complete_job(conn, job_id, "w2", attempt=taken.attempt_count) is True
    assert await fetch(db, "SELECT status, locked_by, last_error FROM app.job_queue"
                           " WHERE id = %s", (job_id,)) == [("SUCCEEDED", "w2", None)]  # fmt: skip


async def test_attempt_fencing_blocks_the_same_owner_after_it_reclaimed_its_own_job(db, db_url):
    (job_id,) = make_jobs(db_url, 1)
    async with db.connection() as conn:
        (old,) = await claim_jobs(conn, LEAD_TYPES, "w1", 1)
    await expire_lease(db, job_id)
    async with db.connection() as conn:
        (new,) = await claim_jobs(conn, LEAD_TYPES, "w1", 1)
        assert await complete_job(conn, job_id, "w1", attempt=old.attempt_count) is False
        assert await complete_job(conn, job_id, "w1", attempt=new.attempt_count) is True


# ---------------------------------------------------------------- 7: idempotent completion


async def test_completion_is_idempotent(db, db_url):
    (job_id,) = make_jobs(db_url, 1)
    async with db.connection() as conn:
        (job,) = await claim_jobs(conn, LEAD_TYPES, "w1", 1)
        assert await complete_job(conn, job_id, "w1", attempt=job.attempt_count) is True
        assert await complete_job(conn, job_id, "w1", attempt=job.attempt_count) is False
        assert await release_for_retry(conn, job_id, "w1", "after success") is None
    assert await fetch(db, "SELECT status FROM app.job_queue WHERE id = %s",
                       (job_id,)) == [("SUCCEEDED",)]  # fmt: skip


async def test_rerunning_a_finished_lead_job_makes_no_external_calls(db, harness):
    intake = await handed_off_lead(db)
    worker = await make_worker(db, harness)
    await worker.run()
    calls = len(harness.extractor.calls)
    # A duplicate job for the same submission (e.g. a stale copy) finds the run COMPLETED.
    async with db.connection() as conn:
        await conn.execute(
            "INSERT INTO app.job_queue (job_type, submission_id, max_attempts, idempotency_key)"
            " VALUES ('PROCESS_SUBMISSION', %s, 3, %s)",
            (intake.submission_id, f"dup:{intake.submission_id}"),
        )
    report = await (await make_worker(db, harness)).run()
    assert report.succeeded == 1
    assert len(harness.extractor.calls) == calls
    assert await fetch(db, "SELECT count(*) FROM app.webhook_deliveries WHERE lead_id = %s",
                       (intake.lead_id,)) == [(1,)]  # fmt: skip


# ---------------------------------------------------------------- 4: crash recovery


async def test_worker_processes_a_handed_off_lead_with_the_shared_orchestrator(db, harness):
    intake = await handed_off_lead(db)
    worker = await make_worker(db, harness)
    report = await worker.run()

    assert report.exit_reason == EXIT_IDLE
    assert (report.claimed, report.succeeded, report.failed) == (1, 1, 0)
    assert await fetch(db, "SELECT lead_status, processing_status, webhook_status"
                           " FROM app.leads WHERE id = %s", (intake.lead_id,)) == [
        ("AUTO_QUALIFIED", "COMPLETED", "PENDING")
    ]  # fmt: skip
    assert await fetch(db, "SELECT status, attempt_count, locked_by FROM app.job_queue"
                           " WHERE id = %s", (intake.job_id,)) == [
        ("SUCCEEDED", 2, worker.owner)
    ]  # fmt: skip
    assert await fetch(db, "SELECT jobs_succeeded, jobs_failed, exit_reason FROM app.worker_runs"
                           " WHERE id = %s", (report.run_id,)) == [(1, 0, EXIT_IDLE)]  # fmt: skip


async def test_killed_worker_mid_job_is_recovered_without_duplicates(db, harness):
    intake = await handed_off_lead(db)
    started = asyncio.Event()

    class Hanging:
        async def extract(self, raw_text, *, budget_s):
            started.set()
            await asyncio.sleep(3600)

    from app.enrichment.coordinator import EnrichmentCoordinator
    from app.orchestration.pipeline import PipelineOrchestrator

    hanging = PipelineOrchestrator(db, Hanging(), EnrichmentCoordinator(harness.mx, harness.web))
    doomed = Worker(db, [LeadJobHandler(db, hanging, budget_s=5)], config=fast_config())
    task = asyncio.create_task(doomed.run())
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()  # the process is killed: no completion, no failure record
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await fetch(db, "SELECT status FROM app.job_queue WHERE id = %s",
                       (intake.job_id,)) == [("RUNNING",)]  # fmt: skip

    # A second worker cannot take it while the lease is valid...
    early = await (await make_worker(db, harness)).run()
    assert early.claimed == 0
    # ...but resumes it once the lease has expired.
    await expire_lease(db, intake.job_id)
    report = await (await make_worker(db, harness)).run()
    assert (report.claimed, report.succeeded) == (1, 1)
    assert await fetch(db, "SELECT lead_status FROM app.leads WHERE id = %s",
                       (intake.lead_id,)) == [("AUTO_QUALIFIED",)]  # fmt: skip
    assert await fetch(db, "SELECT count(*) FROM app.leads WHERE fingerprint ="
                           " (SELECT fingerprint FROM app.leads WHERE id = %s)",
                       (intake.lead_id,)) == [(1,)]  # fmt: skip
    assert await fetch(db, "SELECT count(*) FROM app.webhook_deliveries WHERE lead_id = %s",
                       (intake.lead_id,)) == [(1,)]  # fmt: skip
    assert await fetch(db, "SELECT count(*) FROM app.extraction_results e JOIN"
                           " app.pipeline_runs r ON r.id = e.pipeline_run_id"
                           " WHERE r.lead_id = %s", (intake.lead_id,)) == [(1,)]  # fmt: skip


async def test_api_crash_job_is_resumed_after_its_lease_expires(db, harness):
    """The sync path's job is created already claimed by the API; if the API dies, the
    worker picks it up after expiry (plan §13.2)."""
    async with db.connection() as conn:
        intake = await accept_submission(
            conn, IntakeRequest("email", unique(ACME), None), channel="API",
            correlation_id="req_c", job_owner="api:dead",
        )  # fmt: skip
    await expire_lease(db, intake.job_id)
    report = await (await make_worker(db, harness)).run()
    assert report.succeeded == 1
    assert await fetch(db, "SELECT processing_status FROM app.leads WHERE id = %s",
                       (intake.lead_id,)) == [("COMPLETED",)]  # fmt: skip


# ---------------------------------------------------------------- 5, 6: attempts and backoff


async def test_failures_back_off_then_exhaust_into_review(db, harness):
    def boom(_):
        raise RuntimeError("provider SDK exploded")

    harness.extractor.script = boom
    intake = await handed_off_lead(db)  # attempt 1 was the API's

    report = await (await make_worker(db, harness)).run()  # attempt 2
    assert (report.claimed, report.failed) == (1, 1)
    (status, attempts, delay) = (await fetch(
        db, "SELECT status, attempt_count, extract(epoch FROM available_at - now())"
            " FROM app.job_queue WHERE id = %s", (intake.job_id,)))[0]  # fmt: skip
    assert (status, attempts) == ("QUEUED", 2)
    assert 55 <= float(delay) <= 60, "second backoff step is 60 s"

    async with db.connection() as conn:  # time travel past the backoff
        await conn.execute("UPDATE app.job_queue SET available_at = now() WHERE id = %s",
                           (intake.job_id,))  # fmt: skip
    report = await (await make_worker(db, harness)).run()  # attempt 3 = max
    assert report.failed == 1
    assert await fetch(db, "SELECT status, attempt_count FROM app.job_queue WHERE id = %s",
                       (intake.job_id,)) == [("FAILED", 3)]  # fmt: skip
    assert await fetch(db, "SELECT lead_status, processing_status FROM app.leads"
                           " WHERE id = %s", (intake.lead_id,)) == [
        ("NEEDS_REVIEW", "FAILED")
    ]  # fmt: skip
    # Nothing more is ever claimed for it.
    report = await (await make_worker(db, harness)).run()
    assert report.claimed == 0


async def test_first_backoff_step_is_15_seconds(db, db_url):
    (job_id,) = make_jobs(db_url, 1)
    async with db.connection() as conn:
        await claim_jobs(conn, LEAD_TYPES, "w1", 1)
        assert await release_for_retry(conn, job_id, "w1", "x", attempt=1) == "QUEUED"
        cur = await conn.execute(
            "SELECT extract(epoch FROM available_at - now()) FROM app.job_queue WHERE id = %s",
            (job_id,),
        )
        assert 10 <= float((await cur.fetchone())[0]) <= 15


async def test_sweep_fails_jobs_whose_last_lease_expired_and_routes_lead_to_review(db, harness):
    async with db.connection() as conn:
        intake = await accept_submission(
            conn, IntakeRequest("email", unique(ACME), None), channel="API",
            correlation_id="req_s", job_owner="w-dead",
        )  # fmt: skip
        await conn.execute(
            "UPDATE app.job_queue SET attempt_count = max_attempts,"
            " lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (intake.job_id,),
        )
    async with db.connection() as conn:
        assert await claim_jobs(conn, LEAD_TYPES, "w", 1) == []  # never reclaimed
    report = await (await make_worker(db, harness)).run()
    assert (report.swept, report.claimed) == (1, 0)
    assert await fetch(db, "SELECT status FROM app.job_queue WHERE id = %s",
                       (intake.job_id,)) == [("FAILED",)]  # fmt: skip
    lead = await fetch(db, "SELECT lead_status, processing_status, routing_reason"
                           " FROM app.leads WHERE id = %s", (intake.lead_id,))  # fmt: skip
    assert lead[0][:2] == ("NEEDS_REVIEW", "FAILED")
    assert "LEASE_EXPIRED" in lead[0][2]
    events = await fetch(db, "SELECT event_type FROM app.audit_events WHERE lead_id = %s",
                         (intake.lead_id,))  # fmt: skip
    assert ("JOB_EXHAUSTED",) in events and ("PIPELINE_UNRECOVERABLE",) in events


async def test_sweep_ignores_job_types_without_a_handler(db, db_url):
    (job_id,) = make_jobs(db_url, 1)
    async with db.connection() as conn, conn.transaction():
        await conn.execute(
            "UPDATE app.job_queue SET status = 'RUNNING', locked_by = 'x', attempt_count = 3,"
            " lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (job_id,),
        )
        assert await sweep_exhausted(conn, ("DELIVER_WEBHOOK",)) == []


# ---------------------------------------------------------------- 10: execution budget


async def test_budget_stops_claiming_and_cancels_overrunning_jobs(db, harness):
    class Slow:
        async def extract(self, raw_text, *, budget_s):
            await asyncio.sleep(3600)

    from app.enrichment.coordinator import EnrichmentCoordinator
    from app.orchestration.pipeline import PipelineOrchestrator

    first = await handed_off_lead(db)
    orchestrator = PipelineOrchestrator(db, Slow(), EnrichmentCoordinator(harness.mx, harness.web))
    worker = Worker(
        db, [LeadJobHandler(db, orchestrator, budget_s=5)],
        config=fast_config(max_runtime_s=1.5, drain_reserve_s=0.7),
    )  # fmt: skip
    loop = asyncio.get_running_loop()
    began = loop.time()
    run = asyncio.create_task(worker.run())
    await asyncio.sleep(1.0)  # past the claim cut-off (0.8 s)
    late = await handed_off_lead(db)
    report = await run
    elapsed = loop.time() - began

    assert report.exit_reason == EXIT_BUDGET
    assert elapsed < 3.0
    assert report.job_ids == [first.job_id], "no job is claimed after the cut-off"
    assert report.cancelled == 1
    # The cancelled job keeps its lease; lease expiry hands it to the next run.
    assert await fetch(db, "SELECT status FROM app.job_queue WHERE id = %s",
                       (first.job_id,)) == [("RUNNING",)]  # fmt: skip
    assert await fetch(db, "SELECT status FROM app.job_queue WHERE id = %s",
                       (late.job_id,)) == [("QUEUED",)]  # fmt: skip
    assert await fetch(db, "SELECT exit_reason, finished_at IS NOT NULL FROM app.worker_runs"
                           " WHERE id = %s", (report.run_id,)) == [(EXIT_BUDGET, True)]  # fmt: skip


# ---------------------------------------------------------------- 11: empty-queue shutdown


async def test_empty_queue_exits_idle_and_records_the_run(db, harness):
    worker = await make_worker(db, harness)
    worker.runner_ref, worker.trigger = "12345", "schedule"
    loop = asyncio.get_running_loop()
    began = loop.time()
    report = await worker.run()
    assert report.exit_reason == EXIT_IDLE
    assert report.claimed == 0
    assert loop.time() - began < 3
    assert await fetch(db, "SELECT runner_ref, trigger, exit_reason, jobs_succeeded,"
                           " finished_at >= started_at FROM app.worker_runs WHERE id = %s",
                       (report.run_id,)) == [("12345", "schedule", EXIT_IDLE, 0, True)]  # fmt: skip


async def test_worker_waits_for_work_that_is_due_soon(db, harness):
    intake = await handed_off_lead(db)
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE app.job_queue SET available_at = now() + interval '1.5 seconds' WHERE id = %s",
            (intake.job_id,),
        )
    report = await (await make_worker(db, harness, due_horizon_s=5)).run()
    assert (report.exit_reason, report.succeeded) == (EXIT_IDLE, 1)


# ---------------------------------------------------------------- 12: scheduled recovery


async def test_scheduled_run_drains_retries_and_orphaned_leases(db, harness):
    retry = await handed_off_lead(db)  # QUEUED by the API's failure path
    async with db.connection() as conn:
        orphan = await accept_submission(
            conn, IntakeRequest("email", unique(ACME), None), channel="API",
            correlation_id="req_o", job_owner="api:gone",
        )  # fmt: skip
    await expire_lease(db, orphan.job_id)

    worker = await make_worker(db, harness)
    worker.trigger = "schedule"
    report = await worker.run()
    assert report.succeeded == 2
    rows = await fetch(db, "SELECT status FROM app.job_queue WHERE id = ANY(%s)",
                       ([retry.job_id, orphan.job_id],))  # fmt: skip
    assert rows == [("SUCCEEDED",), ("SUCCEEDED",)]


# ---------------------------------------------------------------- lane concurrency


async def test_lead_lane_never_runs_more_than_its_concurrency(db, harness):
    active = peak = 0

    class Counting:
        async def extract(self, raw_text, *, budget_s):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.3)
            active -= 1
            return await harness.extractor.extract(raw_text, budget_s=budget_s)

    from app.enrichment.coordinator import EnrichmentCoordinator
    from app.orchestration.pipeline import PipelineOrchestrator

    for _ in range(7):
        await handed_off_lead(db)
    orchestrator = PipelineOrchestrator(
        db, Counting(), EnrichmentCoordinator(harness.mx, harness.web)
    )
    worker = Worker(db, [LeadJobHandler(db, orchestrator, budget_s=5)], config=fast_config())
    report = await worker.run()
    assert report.succeeded == 7
    assert peak == 4


async def test_lanes_only_claim_job_types_with_a_handler(db, harness):
    """DELIVER_WEBHOOK jobs (handler ships in M12) stay QUEUED instead of being failed."""
    harness.extractor.script = qualified
    intake = await handed_off_lead(db)
    report = await (await make_worker(db, harness)).run()
    assert report.succeeded == 1
    deliveries = await fetch(
        db, "SELECT j.status FROM app.job_queue j JOIN app.webhook_deliveries d"
            " ON d.id = j.delivery_id WHERE d.lead_id = %s", (intake.lead_id,))  # fmt: skip
    assert deliveries == [("QUEUED",)]
