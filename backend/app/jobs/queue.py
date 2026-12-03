"""Job-queue primitives shared by the API (sync path) and the worker (plan §13.1).

Every state change is conditional on ``locked_by`` (and, when the caller passes it, on the
``attempt_count`` it claimed: a fencing token), so a process whose lease was taken over, even by
the same worker, can never overwrite the new owner's result.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import class_row

from app.persistence.db import Database

logger = logging.getLogger(__name__)

LEASE_SECONDS = 90
HEARTBEAT_SECONDS = 30
LEAD_JOB_MAX_ATTEMPTS = 3
LEAD_JOB_BACKOFF_SECONDS = (15, 60)
LEAD_JOB_TYPES = ("PROCESS_SUBMISSION", "PROCESS_BATCH_ROW")
WEBHOOK_JOB_TYPES = ("DELIVER_WEBHOOK",)
SWEEP_BATCH = 50


@dataclass(frozen=True)
class ClaimedJob:
    id: Any
    job_type: str
    submission_id: Any
    batch_row_id: Any
    delivery_id: Any
    trigger: str
    status: str
    attempt_count: int
    max_attempts: int
    locked_by: str | None
    last_error: str | None
    workspace_id: Any = None


_JOB_COLUMNS = (
    "j.id, j.job_type, j.submission_id, j.batch_row_id, j.delivery_id, j.trigger, j.status,"
    " j.attempt_count, j.max_attempts, j.locked_by, j.last_error, j.workspace_id"
)
# Fencing: ``%(attempt)s IS NULL`` keeps callers that do not track the attempt working.
_OWNED = (
    " j.id = %(id)s AND j.locked_by = %(owner)s AND j.status = 'RUNNING'"
    " AND (%(attempt)s::int IS NULL OR j.attempt_count = %(attempt)s::int)"
)


def process_identity(role: str) -> str:
    return f"{role}:{socket.gethostname()}:{os.getpid()}"


async def insert_claimed_job(
    conn: AsyncConnection,
    *,
    job_type: str,
    owner: str,
    idempotency_key: str,
    submission_id: Any = None,
    batch_row_id: Any = None,
    delivery_id: Any = None,
    max_attempts: int = LEAD_JOB_MAX_ATTEMPTS,
    lease_seconds: int = LEASE_SECONDS,
) -> Any:
    """Create a job already leased by ``owner`` (sync path: the API runs it inline; if the API
    dies, the lease expires and the worker resumes it)."""
    cur = await conn.execute(
        "INSERT INTO app.job_queue (job_type, submission_id, batch_row_id, delivery_id, status,"
        " attempt_count, max_attempts, locked_by, locked_at, lease_expires_at, idempotency_key)"
        " VALUES (%s, %s, %s, %s, 'RUNNING', 1, %s, %s, now(), now() + make_interval(secs => %s),"
        " %s) RETURNING id",
        (job_type, submission_id, batch_row_id, delivery_id, max_attempts, owner,
         lease_seconds, idempotency_key),
    )  # fmt: skip
    return (await cur.fetchone())[0]


async def enqueue_job(
    conn: AsyncConnection,
    *,
    job_type: str,
    idempotency_key: str,
    submission_id: Any = None,
    batch_row_id: Any = None,
    delivery_id: Any = None,
    max_attempts: int = LEAD_JOB_MAX_ATTEMPTS,
    trigger: str = "AUTO",
) -> Any | None:
    """Queue a job; returns None if an active job with the same idempotency key exists."""
    cur = await conn.execute(
        "INSERT INTO app.job_queue (job_type, submission_id, batch_row_id, delivery_id, trigger,"
        " max_attempts, idempotency_key) VALUES (%s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (workspace_id, idempotency_key) WHERE status IN ('QUEUED', 'RUNNING')"
        " DO NOTHING"
        " RETURNING id",
        (job_type, submission_id, batch_row_id, delivery_id, trigger, max_attempts,
         idempotency_key),
    )  # fmt: skip
    row = await cur.fetchone()
    return row[0] if row else None


async def claim_jobs(
    conn: AsyncConnection,
    job_types: Sequence[str],
    owner: str,
    limit: int,
    lease_seconds: int = LEASE_SECONDS,
) -> list[ClaimedJob]:
    """Atomically lease up to ``limit`` due jobs (plan §13.1).

    ``FOR UPDATE SKIP LOCKED`` lets concurrent workers claim disjoint sets without blocking.
    A RUNNING job whose lease expired is reclaimed (its owner is presumed dead); the reclaim
    counts as a new attempt.
    """
    if limit <= 0 or not job_types:
        return []
    cur = conn.cursor(row_factory=class_row(ClaimedJob))
    await cur.execute(
        "WITH c AS ("  # noqa: S608 - only module constants are interpolated
        " SELECT id FROM app.job_queue"
        " WHERE job_type = ANY(%(types)s)"
        "   AND ((status = 'QUEUED' AND available_at <= now())"
        "     OR (status = 'RUNNING' AND lease_expires_at < now()"
        "         AND attempt_count < max_attempts))"
        " ORDER BY available_at, created_at"
        " FOR UPDATE SKIP LOCKED"
        " LIMIT %(limit)s)"
        " UPDATE app.job_queue j SET status = 'RUNNING', locked_by = %(owner)s,"
        " locked_at = now(), lease_expires_at = now() + make_interval(secs => %(lease)s),"
        " attempt_count = j.attempt_count + 1"
        f" FROM c WHERE j.id = c.id RETURNING {_JOB_COLUMNS}",
        {"types": list(job_types), "limit": limit, "owner": owner, "lease": lease_seconds},
    )
    return await cur.fetchall()


async def sweep_exhausted(
    conn: AsyncConnection, job_types: Sequence[str], limit: int = SWEEP_BATCH
) -> list[ClaimedJob]:
    """Fail RUNNING jobs whose lease expired after their last allowed attempt.

    Call inside a transaction together with the per-type terminal handler, so a job is never
    marked FAILED without its lead or delivery being moved to a terminal state too.
    """
    if not job_types:
        return []
    cur = conn.cursor(row_factory=class_row(ClaimedJob))
    await cur.execute(
        "WITH x AS ("  # noqa: S608 - only module constants are interpolated
        " SELECT id FROM app.job_queue"
        " WHERE job_type = ANY(%(types)s) AND status = 'RUNNING'"
        "   AND lease_expires_at < now() AND attempt_count >= max_attempts"
        " FOR UPDATE SKIP LOCKED LIMIT %(limit)s)"
        " UPDATE app.job_queue j SET status = 'FAILED', locked_by = NULL, locked_at = NULL,"
        " lease_expires_at = NULL,"
        " last_error = left('LEASE_EXPIRED: owner stopped heartbeating; '"
        "   || coalesce(j.last_error, ''), 500)"
        f" FROM x WHERE j.id = x.id RETURNING {_JOB_COLUMNS}",
        {"types": list(job_types), "limit": limit},
    )
    return await cur.fetchall()


async def work_due_within(conn: AsyncConnection, job_types: Sequence[str], seconds: float) -> bool:
    """True if a job of these types is (or becomes) claimable within ``seconds``."""
    if not job_types:
        return False
    cur = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM app.job_queue WHERE job_type = ANY(%(types)s) AND ("
        " (status = 'QUEUED' AND available_at <= now() + make_interval(secs => %(s)s))"
        " OR (status = 'RUNNING' AND lease_expires_at <= now() + make_interval(secs => %(s)s))))",
        {"types": list(job_types), "s": seconds},
    )
    return bool((await cur.fetchone())[0])


async def renew_lease(
    conn: AsyncConnection,
    job_id: Any,
    owner: str,
    lease_seconds: int = LEASE_SECONDS,
    *,
    attempt: int | None = None,
) -> bool:
    cur = await conn.execute(
        "UPDATE app.job_queue j SET lease_expires_at = now() + make_interval(secs => %(lease)s)"  # noqa: S608 - only module constants are interpolated
        f" WHERE{_OWNED}",
        {"lease": lease_seconds, "id": job_id, "owner": owner, "attempt": attempt},
    )
    return cur.rowcount == 1


async def complete_job(
    conn: AsyncConnection, job_id: Any, owner: str, *, attempt: int | None = None
) -> bool:
    """Mark the job SUCCEEDED. Idempotent and fenced: a second call, or a call by a process
    that lost the lease, changes nothing and returns False."""
    cur = await conn.execute(
        "UPDATE app.job_queue j SET status = 'SUCCEEDED', lease_expires_at = NULL,"  # noqa: S608 - only module constants are interpolated
        f" last_error = NULL WHERE{_OWNED}",
        {"id": job_id, "owner": owner, "attempt": attempt},
    )
    return cur.rowcount == 1


async def release_for_retry(
    conn: AsyncConnection,
    job_id: Any,
    owner: str,
    error: str,
    *,
    attempt: int | None = None,
    backoff_s: Sequence[int] = LEAD_JOB_BACKOFF_SECONDS,
) -> str | None:
    """Return the job to the queue with backoff, or fail it when attempts are exhausted.

    ``backoff_s[i]`` is the delay after attempt ``i + 1``; the last value repeats.
    Returns the new status ('QUEUED' or 'FAILED'), or None if we no longer own the job.
    """
    cur = await conn.execute(
        "UPDATE app.job_queue j SET"  # noqa: S608 - only module constants are interpolated
        " status = CASE WHEN j.attempt_count >= j.max_attempts THEN 'FAILED' ELSE 'QUEUED' END,"
        " available_at = now() + make_interval(secs => (%(backoff)s::int[])"
        "   [least(j.attempt_count, cardinality(%(backoff)s::int[]))]),"
        " locked_by = NULL, locked_at = NULL, lease_expires_at = NULL,"
        f" last_error = left(%(error)s, 500) WHERE{_OWNED} RETURNING j.status",
        {"backoff": list(backoff_s), "error": error, "id": job_id, "owner": owner,
         "attempt": attempt},
    )  # fmt: skip
    row = await cur.fetchone()
    return row[0] if row else None


async def claim_job_by_id(
    conn: AsyncConnection, job_id: Any, owner: str, lease_seconds: int = LEASE_SECONDS
) -> ClaimedJob | None:
    """Lease one specific due job (PC-02: the API claims the webhook job it just committed).

    Same eligibility and attempt accounting as :func:`claim_jobs`. The row lock makes this race
    safely with a worker: whoever updates first wins, the other re-checks the WHERE clause after
    the lock is released and gets nothing.
    """
    cur = conn.cursor(row_factory=class_row(ClaimedJob))
    await cur.execute(
        "UPDATE app.job_queue j SET status = 'RUNNING', locked_by = %(owner)s,"  # noqa: S608 - only module constants are interpolated
        " locked_at = now(), lease_expires_at = now() + make_interval(secs => %(lease)s),"
        " attempt_count = j.attempt_count + 1"
        " WHERE j.id = %(id)s AND ((j.status = 'QUEUED' AND j.available_at <= now())"
        "   OR (j.status = 'RUNNING' AND j.lease_expires_at < now()"
        "       AND j.attempt_count < j.max_attempts))"
        f" RETURNING {_JOB_COLUMNS}",
        {"id": job_id, "owner": owner, "lease": lease_seconds},
    )
    return await cur.fetchone()


async def lock_owned_job(
    conn: AsyncConnection, job_id: Any, owner: str, *, attempt: int | None
) -> bool:
    """Inside a transaction: row-lock the job if (and only if) we still own this attempt.

    Lets a handler write its outcome and the job transition atomically, with the fencing
    guarantee that a stale owner changes nothing.
    """
    cur = await conn.execute(
        f"SELECT 1 FROM app.job_queue j WHERE{_OWNED} FOR UPDATE",  # noqa: S608 - only module constants are interpolated
        {"id": job_id, "owner": owner, "attempt": attempt},
    )
    return await cur.fetchone() is not None


async def reschedule_job(
    conn: AsyncConnection,
    job_id: Any,
    owner: str,
    *,
    attempt: int | None,
    delay_s: float,
    error: str,
) -> bool:
    """Return an owned job to the queue after an explicit delay (webhook schedule/Retry-After)."""
    cur = await conn.execute(
        "UPDATE app.job_queue j SET status = 'QUEUED',"  # noqa: S608 - only module constants are interpolated
        " available_at = now() + make_interval(secs => %(delay)s),"
        " locked_by = NULL, locked_at = NULL, lease_expires_at = NULL,"
        f" last_error = left(%(error)s, 500) WHERE{_OWNED}",
        {"delay": float(delay_s), "error": error, "id": job_id, "owner": owner,
         "attempt": attempt},
    )  # fmt: skip
    return cur.rowcount == 1


async def fail_job(
    conn: AsyncConnection, job_id: Any, owner: str, *, attempt: int | None, error: str
) -> bool:
    """Terminally fail an owned job (no retry)."""
    cur = await conn.execute(
        "UPDATE app.job_queue j SET status = 'FAILED', locked_by = NULL, locked_at = NULL,"  # noqa: S608 - only module constants are interpolated
        f" lease_expires_at = NULL, last_error = left(%(error)s, 500) WHERE{_OWNED}",
        {"error": error, "id": job_id, "owner": owner, "attempt": attempt},
    )
    return cur.rowcount == 1


@contextlib.asynccontextmanager
async def lease_heartbeat(
    db: Database,
    job_id: Any,
    owner: str,
    interval_s: float = HEARTBEAT_SECONDS,
    *,
    attempt: int | None = None,
    lease_seconds: int = LEASE_SECONDS,
) -> AsyncIterator[None]:
    """Renew the lease in the background while long external calls run."""

    async def beat() -> None:
        while True:
            await asyncio.sleep(interval_s)
            try:
                async with db.connection() as conn:
                    if not await renew_lease(conn, job_id, owner, lease_seconds, attempt=attempt):
                        logger.warning("lease lost", extra={"job_id": str(job_id)})
                        return
            except Exception:  # a missed heartbeat is recoverable; keep trying
                logger.warning("lease renewal failed", exc_info=True)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
