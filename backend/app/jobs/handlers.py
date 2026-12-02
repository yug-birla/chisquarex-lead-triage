"""Job handlers: how each job type runs, fails and ends (plan §13.2).

Handlers contain no pipeline logic of their own. A lead job resolves its pipeline run and calls
the same ``PipelineOrchestrator`` the API's synchronous path uses; failure handling is the same
function the API uses when its inline attempt fails.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from psycopg import AsyncConnection

from app.domain.csv_batch import request_from_record
from app.jobs.queue import LEAD_JOB_BACKOFF_SECONDS, ClaimedJob, release_for_retry
from app.observability.audit import write_audit
from app.orchestration import batches
from app.orchestration.intake import accept_submission
from app.orchestration.pipeline import PipelineOrchestrator, mark_unrecoverable
from app.persistence.db import Database

logger = logging.getLogger(__name__)


class JobHandler(Protocol):
    job_types: tuple[str, ...]

    async def run(self, job: ClaimedJob) -> None:
        """Do the work. Raising hands the job to :meth:`on_error`."""

    async def on_error(
        self, conn: AsyncConnection, job: ClaimedJob, owner: str, exc: BaseException
    ) -> str | None:
        """Inside a transaction: schedule a retry or fail terminally. Returns the new status."""

    async def on_exhausted(self, conn: AsyncConnection, job: ClaimedJob) -> None:
        """Inside a transaction: terminal handling after the last lease expired (sweep)."""


async def record_lead_job_failure(
    conn: AsyncConnection,
    *,
    job_id: Any,
    owner: str,
    attempt: int | None,
    lead_id: Any,
    pipeline_run_id: Any,
    exc: BaseException,
) -> str | None:
    """Retry with backoff, or (attempts exhausted) route the lead to review (C-05).

    Shared by the API's inline attempt and the worker. Call inside a transaction.
    """
    error_type = type(exc).__name__
    new_status = await release_for_retry(
        conn, job_id, owner, f"{error_type}: {exc}", attempt=attempt,
        backoff_s=LEAD_JOB_BACKOFF_SECONDS,
    )  # fmt: skip
    if new_status is None:
        # The lease was taken over; the new owner is responsible for the outcome.
        logger.warning("stale owner: failure not recorded", extra={"job_id": str(job_id)})
        return None
    if pipeline_run_id is not None:
        await conn.execute(
            "UPDATE app.pipeline_runs SET error_code = 'PIPELINE_ERROR',"
            " error_message = left(%s, 500) WHERE id = %s",
            (error_type, pipeline_run_id),
        )
    await write_audit(
        conn,
        "PIPELINE_ERROR",
        entity_type="pipeline_run",
        entity_id=pipeline_run_id,
        lead_id=lead_id,
        pipeline_run_id=pipeline_run_id,
        outcome="RETRY_SCHEDULED" if new_status == "QUEUED" else "FAILED",
        metadata={"error_type": error_type, "job_id": str(job_id), "attempt": attempt},
    )
    if new_status == "FAILED" and pipeline_run_id is not None:
        await mark_unrecoverable(conn, lead_id, pipeline_run_id, error_type)
    return new_status


async def _run_for_submission(conn: AsyncConnection, submission_id: Any) -> tuple[Any, Any, str]:
    """The pipeline run created for this submission: (run_id, lead_id, run_status)."""
    cur = await conn.execute(
        "SELECT id, lead_id, status FROM app.pipeline_runs WHERE submission_id = %s"
        " ORDER BY started_at DESC LIMIT 1",
        (submission_id,),
    )
    row = await cur.fetchone()
    if row is None:
        raise LookupError(f"no pipeline run for submission {submission_id}")
    return row


class LeadJobHandler:
    """PROCESS_SUBMISSION: resume (or start) the submission's pipeline run.

    Re-running is safe: the orchestrator skips stages that have checkpoints and finalize is
    conditional, so a reclaimed job never repeats LLM/DNS/HTTP calls or creates a second
    lead or delivery.
    """

    job_types = ("PROCESS_SUBMISSION",)

    def __init__(self, db: Database, orchestrator: PipelineOrchestrator, *, budget_s: float):
        self._db = db
        self._orchestrator = orchestrator
        self._budget_s = budget_s

    async def run(self, job: ClaimedJob) -> None:
        async with self._db.connection() as conn:
            run_id, _lead_id, status = await _run_for_submission(conn, job.submission_id)
        if status in ("COMPLETED", "FAILED"):
            return  # already finished by an earlier owner: completing the job is enough
        await self._orchestrator.run(run_id, llm_budget_s=self._budget_s)

    async def on_error(
        self, conn: AsyncConnection, job: ClaimedJob, owner: str, exc: BaseException
    ) -> str | None:
        try:
            run_id, lead_id, _ = await _run_for_submission(conn, job.submission_id)
        except LookupError:
            run_id = lead_id = None
        return await record_lead_job_failure(
            conn, job_id=job.id, owner=owner, attempt=job.attempt_count, lead_id=lead_id,
            pipeline_run_id=run_id, exc=exc,
        )  # fmt: skip

    async def on_exhausted(self, conn: AsyncConnection, job: ClaimedJob) -> None:
        try:
            run_id, lead_id, _ = await _run_for_submission(conn, job.submission_id)
        except LookupError:
            logger.error("exhausted job without pipeline run", extra={"job_id": str(job.id)})
            return
        await write_audit(
            conn,
            "JOB_EXHAUSTED",
            entity_type="job",
            entity_id=job.id,
            lead_id=lead_id,
            pipeline_run_id=run_id,
            outcome="FAILED",
            metadata={"job_type": job.job_type, "attempts": job.attempt_count},
        )
        await mark_unrecoverable(conn, lead_id, run_id, "LEASE_EXPIRED")


# ------------------------------------------------------------------------------ CSV batch rows


async def _optional_run(conn: AsyncConnection, submission_id: Any) -> tuple[Any, Any, str] | None:
    if submission_id is None:
        return None
    try:
        return await _run_for_submission(conn, submission_id)
    except LookupError:
        return None  # a duplicate of a healthy lead: nothing to process


def _row_failure_message(exc: BaseException | None, *, terminal: bool, has_lead: bool) -> str:
    cause = type(exc).__name__ if exc is not None else "the worker stopped responding"
    if not terminal:
        return f"Processing attempt failed ({cause}); it will be retried automatically."
    if has_lead:
        return (
            f"Processing failed after repeated attempts ({cause}). The lead was saved and "
            "routed to manual review."
        )
    return f"Processing failed after repeated attempts ({cause}); no lead was created."


class BatchRowJobHandler:
    """PROCESS_BATCH_ROW: one CSV row through the same intake service (dedup, plan §5.8) and the
    same ``PipelineOrchestrator`` as the single-lead API (plan §13.2).

    Steps, each safe to repeat after a crash or a reclaimed lease:

    1. intake (one transaction with the row's PROCESSING transition): skipped when the row is
       already linked to its submission, so a retry never creates a second submission or lead;
    2. the orchestrator, which resumes from its stage checkpoints;
    3. the row's terminal transition (one transaction with counters and events).
    """

    job_types = ("PROCESS_BATCH_ROW",)

    def __init__(self, db: Database, orchestrator: PipelineOrchestrator, *, budget_s: float):
        self._db = db
        self._orchestrator = orchestrator
        self._budget_s = budget_s

    async def run(self, job: ClaimedJob) -> None:
        async with self._db.connection() as conn, conn.transaction():
            row = await batches.lock_batch_of_row(conn, job.batch_row_id)
            if row["status"] in batches.ROW_TERMINAL:
                return  # finished by an earlier owner
            if row["submission_id"] is None:
                intake = await accept_submission(
                    conn,
                    request_from_record(row["raw_record"]),
                    channel="CSV",
                    correlation_id=f"batch:{row['batch_id']}:row:{row['row_number']}",
                    job_owner=job.locked_by or "worker",
                    batch_row_id=row["id"],
                    create_job=False,
                )
                await batches.link_row_to_submission(
                    conn, row["id"], submission_id=intake.submission_id,
                    lead_id=intake.lead_id, is_duplicate=intake.is_duplicate,
                )  # fmt: skip
                await conn.execute(
                    "UPDATE app.job_queue SET submission_id = %s WHERE id = %s",
                    (intake.submission_id, job.id),
                )
                row["submission_id"] = intake.submission_id
            await batches.set_row_state(
                conn, row, "PROCESSING", "row.processing", {"attempt": job.attempt_count}
            )
            run = await _optional_run(conn, row["submission_id"])

        if run is not None and run[2] not in ("COMPLETED", "FAILED"):
            await self._orchestrator.run(run[0], llm_budget_s=self._budget_s)

        async with self._db.connection() as conn, conn.transaction():
            row = await batches.lock_batch_of_row(conn, job.batch_row_id)
            if row["status"] in batches.ROW_TERMINAL:
                return
            cur = await conn.execute(
                "SELECT lead_status, routing_reason, processing_status FROM app.leads"
                " WHERE id = %s",
                (row["lead_id"],),
            )
            lead_status, routing_reason, processing_status = await cur.fetchone()
            run = await _optional_run(conn, row["submission_id"])
            if run is not None and run[2] == "FAILED":
                await batches.set_row_state(
                    conn, row, "FAILED", "row.failed",
                    {"error_code": "PROCESSING_FAILED", "retryable": False,
                     "attempt": job.attempt_count,
                     "error_message": "Processing failed; the lead was routed to manual review."},
                    error_code="PROCESSING_FAILED",
                    error_message="Processing failed; the lead was routed to manual review.",
                )  # fmt: skip
                return
            await batches.set_row_state(
                conn, row, "COMPLETED", "row.completed",
                {"lead_id": str(row["lead_id"]), "submission_id": str(row["submission_id"]),
                 "lead_status": lead_status, "processing_status": processing_status,
                 "duplicate": row["is_duplicate"], "routing_reason": routing_reason},
            )  # fmt: skip

    async def on_error(
        self, conn: AsyncConnection, job: ClaimedJob, owner: str, exc: BaseException
    ) -> str | None:
        try:
            row = await batches.lock_batch_of_row(conn, job.batch_row_id)
        except LookupError:
            row = None
        run = await _optional_run(conn, row["submission_id"]) if row else None
        new_status = await record_lead_job_failure(
            conn, job_id=job.id, owner=owner, attempt=job.attempt_count,
            lead_id=row["lead_id"] if row else None,
            pipeline_run_id=run[0] if run else None, exc=exc,
        )  # fmt: skip
        if new_status is None or row is None or row["status"] in batches.ROW_TERMINAL:
            return new_status
        terminal = new_status == "FAILED"
        code = "PROCESSING_FAILED" if terminal else "PROCESSING_ERROR"
        message = _row_failure_message(exc, terminal=terminal, has_lead=row["lead_id"] is not None)
        await batches.set_row_state(
            conn, row, "FAILED" if terminal else "QUEUED", "row.failed",
            {"error_code": code, "error_message": message, "retryable": not terminal,
             "attempt": job.attempt_count},
            error_code=code, error_message=message,
        )  # fmt: skip
        return new_status

    async def on_exhausted(self, conn: AsyncConnection, job: ClaimedJob) -> None:
        try:
            row = await batches.lock_batch_of_row(conn, job.batch_row_id)
        except LookupError:
            logger.error("exhausted batch job without row", extra={"job_id": str(job.id)})
            return
        run = await _optional_run(conn, row["submission_id"])
        await write_audit(
            conn, "JOB_EXHAUSTED", entity_type="job", entity_id=job.id,
            lead_id=row["lead_id"], pipeline_run_id=run[0] if run else None,
            batch_id=row["batch_id"], outcome="FAILED",
            metadata={"job_type": job.job_type, "attempts": job.attempt_count},
        )  # fmt: skip
        if run is not None:
            await mark_unrecoverable(conn, row["lead_id"], run[0], "LEASE_EXPIRED")
        if row["status"] in batches.ROW_TERMINAL:
            return
        message = _row_failure_message(None, terminal=True, has_lead=row["lead_id"] is not None)
        await batches.set_row_state(
            conn, row, "FAILED", "row.failed",
            {"error_code": "LEASE_EXPIRED", "error_message": message, "retryable": False,
             "attempt": job.attempt_count},
            error_code="LEASE_EXPIRED", error_message=message,
        )  # fmt: skip


# ------------------------------------------------------------------------------ webhooks

# Returned by ``run`` when the handler already moved the job to its final state inside its own
# fenced transaction (the worker must not complete it again).
JOB_SETTLED = "SETTLED"
JOB_STALE = "STALE"


class WebhookJobHandler:
    """DELIVER_WEBHOOK: one delivery attempt through the shared delivery service (AD-11).

    The service records the attempt and transitions delivery, lead ``webhook_status`` and job
    in one fenced transaction, so this handler only translates its result for the worker.
    """

    job_types = ("DELIVER_WEBHOOK",)

    def __init__(self, service) -> None:
        self._service = service

    async def run(self, job: ClaimedJob) -> str:
        result = await self._service.execute(job, job.locked_by)
        return JOB_STALE if result == "STALE" else JOB_SETTLED

    async def on_error(
        self, conn: AsyncConnection, job: ClaimedJob, owner: str, exc: BaseException
    ) -> str | None:
        return await self._service.handle_error(conn, job, owner, exc)

    async def on_exhausted(self, conn: AsyncConnection, job: ClaimedJob) -> None:
        await self._service.handle_exhausted(conn, job)
