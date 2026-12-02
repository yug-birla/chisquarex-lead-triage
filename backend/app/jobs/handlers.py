"""Job handlers: how each job type runs, fails and ends (plan §13.2).

Handlers contain no pipeline logic of their own. A lead job resolves its pipeline run and calls
the same ``PipelineOrchestrator`` the API's synchronous path uses; failure handling is the same
function the API uses when its inline attempt fails.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from psycopg import AsyncConnection

from app.jobs.queue import LEAD_JOB_BACKOFF_SECONDS, ClaimedJob, release_for_retry
from app.observability.audit import write_audit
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
