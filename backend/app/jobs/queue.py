"""Job-queue primitives shared by the API (sync path) and the worker.

Every state change is conditional on ``locked_by`` so a process whose lease was taken over can
never overwrite the new owner's result.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import AsyncIterator
from typing import Any

from psycopg import AsyncConnection

from app.persistence.db import Database

logger = logging.getLogger(__name__)

LEASE_SECONDS = 90
HEARTBEAT_SECONDS = 30
LEAD_JOB_MAX_ATTEMPTS = 3
LEAD_JOB_BACKOFF_SECONDS = (15, 60)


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
        " ON CONFLICT (idempotency_key) WHERE status IN ('QUEUED', 'RUNNING') DO NOTHING"
        " RETURNING id",
        (job_type, submission_id, batch_row_id, delivery_id, trigger, max_attempts,
         idempotency_key),
    )  # fmt: skip
    row = await cur.fetchone()
    return row[0] if row else None


async def renew_lease(
    conn: AsyncConnection, job_id: Any, owner: str, lease_seconds: int = LEASE_SECONDS
) -> bool:
    cur = await conn.execute(
        "UPDATE app.job_queue SET lease_expires_at = now() + make_interval(secs => %s)"
        " WHERE id = %s AND locked_by = %s AND status = 'RUNNING'",
        (lease_seconds, job_id, owner),
    )
    return cur.rowcount == 1


async def complete_job(conn: AsyncConnection, job_id: Any, owner: str) -> bool:
    cur = await conn.execute(
        "UPDATE app.job_queue SET status = 'SUCCEEDED', lease_expires_at = NULL, last_error = NULL"
        " WHERE id = %s AND locked_by = %s AND status = 'RUNNING'",
        (job_id, owner),
    )
    return cur.rowcount == 1


async def release_for_retry(
    conn: AsyncConnection, job_id: Any, owner: str, error: str
) -> str | None:
    """Return the job to the queue with backoff, or fail it when attempts are exhausted.

    Returns the new status ('QUEUED' or 'FAILED'), or None if we no longer own the job.
    """
    cur = await conn.execute(
        "UPDATE app.job_queue SET"
        " status = CASE WHEN attempt_count >= max_attempts THEN 'FAILED' ELSE 'QUEUED' END,"
        " available_at = now() + make_interval(secs => CASE WHEN attempt_count <= 1 THEN %s"
        " ELSE %s END),"
        " locked_by = NULL, locked_at = NULL, lease_expires_at = NULL, last_error = left(%s, 500)"
        " WHERE id = %s AND locked_by = %s AND status = 'RUNNING' RETURNING status",
        (*LEAD_JOB_BACKOFF_SECONDS, error, job_id, owner),
    )
    row = await cur.fetchone()
    return row[0] if row else None


@contextlib.asynccontextmanager
async def lease_heartbeat(
    db: Database, job_id: Any, owner: str, interval_s: float = HEARTBEAT_SECONDS
) -> AsyncIterator[None]:
    """Renew the lease in the background while long external calls run."""

    async def beat() -> None:
        while True:
            await asyncio.sleep(interval_s)
            try:
                async with db.connection() as conn:
                    if not await renew_lease(conn, job_id, owner):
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
