"""Queue worker: ``python -m app.jobs.worker [--max-runtime 600]`` (plan §5.3, §13).

One process, two lanes with fixed concurrency (lead jobs 4, webhook jobs 3). Each loop:

1. sweep: jobs whose last lease expired get their terminal handler (C-05 for lead jobs);
2. claim: ``FOR UPDATE SKIP LOCKED`` fills free lane slots;
3. execute: each job runs under a lease heartbeat; completion is fenced by owner + attempt.

The run stops claiming ``drain_reserve_s`` before ``max_runtime_s``, lets in-flight jobs finish
until the budget ends, then cancels what is left (those leases expire and the next run resumes
them from their checkpoints). It also exits early once the queue has been idle for
``idle_exit_s`` with nothing due within ``due_horizon_s``.

A lane only claims job types that have a registered handler, so a job type whose handler ships
in a later milestone stays QUEUED instead of being failed by a worker that cannot run it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import secrets
import signal
import socket
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.jobs.handlers import (
    JOB_SETTLED,
    JOB_STALE,
    BatchRowJobHandler,
    JobHandler,
    LeadJobHandler,
    WebhookJobHandler,
)
from app.jobs.queue import (
    HEARTBEAT_SECONDS,
    LEAD_JOB_TYPES,
    LEASE_SECONDS,
    WEBHOOK_JOB_TYPES,
    ClaimedJob,
    claim_jobs,
    complete_job,
    lease_heartbeat,
    sweep_exhausted,
    work_due_within,
)
from app.persistence.db import Database
from app.persistence.tenant import (
    SYSTEM_SCOPE,
    enter_workspace_locally,
    use_scope,
    workspace_scope,
)

logger = logging.getLogger("app.worker")

EXIT_IDLE = "IDLE"
EXIT_BUDGET = "BUDGET"
EXIT_SIGNAL = "SIGNAL"
EXIT_ERROR = "ERROR"


@dataclass(frozen=True)
class Lane:
    name: str
    job_types: tuple[str, ...]
    concurrency: int


@dataclass(frozen=True)
class WorkerConfig:
    lanes: tuple[Lane, ...] = (
        Lane("lead", LEAD_JOB_TYPES, 4),
        Lane("webhook", WEBHOOK_JOB_TYPES, 3),
    )
    max_runtime_s: float = 600.0
    drain_reserve_s: float = 90.0
    idle_exit_s: float = 20.0
    due_horizon_s: float = 60.0
    poll_interval_s: float = 2.0
    lease_seconds: int = LEASE_SECONDS
    job_heartbeat_s: float = HEARTBEAT_SECONDS
    run_heartbeat_s: float = 30.0

    @classmethod
    def from_settings(cls, settings, *, max_runtime_s: float | None = None) -> WorkerConfig:
        return cls(
            lanes=(
                Lane("lead", LEAD_JOB_TYPES, settings.worker_lead_concurrency),
                Lane("webhook", WEBHOOK_JOB_TYPES, settings.worker_webhook_concurrency),
            ),
            max_runtime_s=max_runtime_s or settings.worker_max_runtime_s,
            drain_reserve_s=settings.worker_drain_reserve_s,
            idle_exit_s=settings.worker_idle_exit_s,
            due_horizon_s=settings.worker_due_horizon_s,
            poll_interval_s=settings.worker_poll_interval_s,
            run_heartbeat_s=settings.worker_heartbeat_s,
        )


@dataclass
class WorkerReport:
    run_id: Any = None
    exit_reason: str | None = None
    claimed: int = 0
    succeeded: int = 0
    failed: int = 0  # attempts that raised (retried or terminal)
    stale: int = 0  # completions rejected because the lease had moved on
    swept: int = 0
    cancelled: int = 0
    job_ids: list[Any] = field(default_factory=list)


def worker_identity() -> str:
    """Unique per process *and* per run, so two runs on one host never share an owner."""
    run = os.environ.get("GITHUB_RUN_ID", "local")
    return f"worker:{socket.gethostname()}:{os.getpid()}:{run}:{secrets.token_hex(3)}"


class Worker:
    def __init__(
        self,
        db: Database,
        handlers: Sequence[JobHandler],
        *,
        config: WorkerConfig | None = None,
        owner: str | None = None,
        runner_ref: str | None = None,
        trigger: str = "local",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db = db
        self.config = config or WorkerConfig()
        self.owner = owner or worker_identity()
        self.runner_ref = runner_ref
        self.trigger = trigger
        self._clock = clock
        self._handlers: dict[str, JobHandler] = {t: h for h in handlers for t in h.job_types}
        self._lanes = [
            (lane, tuple(t for t in lane.job_types if t in self._handlers))
            for lane in self.config.lanes
        ]
        self._handled_types = tuple(self._handlers)
        self._running: dict[str, set[asyncio.Task]] = {
            lane.name: set() for lane in self.config.lanes
        }
        self._stop = asyncio.Event()
        self.report = WorkerReport()

    def stop(self) -> None:
        """Stop claiming; in-flight jobs finish within the remaining budget."""
        self._stop.set()

    def _now(self) -> float:
        return self._clock() if self._clock else asyncio.get_running_loop().time()

    def _in_flight(self) -> set[asyncio.Task]:
        return set().union(*self._running.values())

    # ------------------------------------------------------------------------------ run

    async def run(self) -> WorkerReport:
        start = self._now()
        claim_until = start + max(0.0, self.config.max_runtime_s - self.config.drain_reserve_s)
        hard_deadline = start + self.config.max_runtime_s
        await self._open_run()
        heartbeat = asyncio.create_task(self._run_heartbeat())
        reason = EXIT_ERROR
        try:
            reason = await self._loop(claim_until)
            await self._drain(hard_deadline)
        except asyncio.CancelledError:
            # Killed from outside: abandon in-flight jobs; their leases expire and the next
            # run resumes them from their checkpoints.
            for task in self._in_flight():
                task.cancel()
            raise
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            self.report.exit_reason = reason
            await self._close_run(reason)
        logger.info(
            "worker finished",
            extra={
                "exit_reason": reason, "claimed": self.report.claimed,
                "succeeded": self.report.succeeded, "failed": self.report.failed,
                "stale": self.report.stale, "swept": self.report.swept,
                "cancelled": self.report.cancelled,
            },
        )  # fmt: skip
        return self.report

    async def _loop(self, claim_until: float) -> str:
        idle_since: float | None = None
        while True:
            if self._stop.is_set():
                return EXIT_SIGNAL
            if self._now() >= claim_until:
                return EXIT_BUDGET
            await self._sweep()
            claimed = await self._fill_lanes()
            if claimed or self._in_flight():
                idle_since = None
            else:
                idle_since = idle_since if idle_since is not None else self._now()
                if self._now() - idle_since >= self.config.idle_exit_s and not await self._due():
                    return EXIT_IDLE
            await self._wait()

    async def _wait(self) -> None:
        """Wake on a finished job (a slot opened), a stop request, or the poll interval."""
        stop = asyncio.create_task(self._stop.wait())
        try:
            await asyncio.wait(
                {*self._in_flight(), stop},
                timeout=self.config.poll_interval_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop

    async def _drain(self, hard_deadline: float) -> None:
        pending = self._in_flight()
        if pending:
            remaining = max(0.0, hard_deadline - self._now())
            _, pending = await asyncio.wait(pending, timeout=remaining)
        for task in pending:  # leases expire; the next run resumes from checkpoints
            task.cancel()
        if pending:
            self.report.cancelled += len(pending)
            await asyncio.gather(*pending, return_exceptions=True)

    # ---------------------------------------------------------------------------- queue

    async def _sweep(self) -> None:
        try:
            with use_scope(SYSTEM_SCOPE):
                async with self.db.connection() as conn, conn.transaction():
                    for job in await sweep_exhausted(conn, self._handled_types):
                        # Settle the lead/delivery inside the job's own workspace (RLS), local
                        # to this transaction; system scope never sees tenant tables.
                        await enter_workspace_locally(conn, job.workspace_id)
                        await self._handlers[job.job_type].on_exhausted(conn, job)
                        self.report.swept += 1
                        logger.warning(
                            "job exhausted after lease expiry",
                            extra={"job_id": str(job.id), "job_type": job.job_type},
                        )
        except Exception:
            logger.exception("sweep failed; will retry next loop")

    async def _fill_lanes(self) -> int:
        total = 0
        for lane, types in self._lanes:
            free = lane.concurrency - len(self._running[lane.name])
            if free <= 0 or not types:
                continue
            try:
                with use_scope(SYSTEM_SCOPE):
                    async with self.db.connection() as conn:
                        jobs = await claim_jobs(
                            conn, types, self.owner, free, self.config.lease_seconds
                        )
            except Exception:
                logger.exception("claim failed", extra={"lane": lane.name})
                continue
            for job in jobs:
                if job.workspace_id is None:  # cannot happen (NOT NULL); never run unscoped
                    logger.error("claimed job without workspace", extra={"job_id": str(job.id)})
                    continue
                # The task copies the context at creation: it runs in the job's workspace only.
                with use_scope(workspace_scope(job.workspace_id)):
                    task = asyncio.create_task(self._execute(job), name=f"job:{job.id}")
                self._running[lane.name].add(task)
                task.add_done_callback(self._running[lane.name].discard)
            total += len(jobs)
            self.report.claimed += len(jobs)
            self.report.job_ids.extend(j.id for j in jobs)
        return total

    async def _due(self) -> bool:
        try:
            with use_scope(SYSTEM_SCOPE):
                async with self.db.connection() as conn:
                    return await work_due_within(
                        conn, self._handled_types, self.config.due_horizon_s
                    )
        except Exception:
            logger.exception("due-work check failed")
            return True  # unsure: keep running rather than strand work

    async def _execute(self, job: ClaimedJob) -> None:
        handler = self._handlers[job.job_type]
        log_extra = {"job_id": str(job.id), "job_type": job.job_type, "attempt": job.attempt_count}
        logger.info("job started", extra=log_extra)
        try:
            async with lease_heartbeat(
                self.db, job.id, self.owner, self.config.job_heartbeat_s,
                attempt=job.attempt_count, lease_seconds=self.config.lease_seconds,
            ):  # fmt: skip
                outcome = await handler.run(job)
            if outcome == JOB_STALE:
                self.report.stale += 1
                logger.warning("job result discarded: lease was taken over", extra=log_extra)
                return
            if outcome == JOB_SETTLED:  # the handler settled the job in its own transaction
                completed = True
            else:
                async with self.db.connection() as conn:
                    completed = await complete_job(
                        conn, job.id, self.owner, attempt=job.attempt_count
                    )
            if completed:
                self.report.succeeded += 1
                logger.info("job succeeded", extra=log_extra)
            else:
                self.report.stale += 1
                logger.warning("completion rejected: lease was taken over", extra=log_extra)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.report.failed += 1
            logger.warning("job failed", extra={**log_extra, "error": type(exc).__name__})
            try:
                async with self.db.connection() as conn, conn.transaction():
                    status = await handler.on_error(conn, job, self.owner, exc)
                logger.info("job failure recorded", extra={**log_extra, "new_status": status})
            except Exception:
                logger.exception("could not record job failure; lease expiry will recover it")

    # ----------------------------------------------------------------------- worker_runs

    async def _open_run(self) -> None:
        async with self.db.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO app.worker_runs (runner_ref, trigger) VALUES (%s, %s) RETURNING id",
                (self.runner_ref, self.trigger),
            )
            self.report.run_id = (await cur.fetchone())[0]

    async def _run_heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.config.run_heartbeat_s)
            try:
                await self._write_progress()
            except Exception:
                logger.warning("worker heartbeat failed", exc_info=True)

    async def _write_progress(self, *, finished_reason: str | None = None) -> None:
        async with self.db.connection() as conn:
            await conn.execute(
                "UPDATE app.worker_runs SET last_heartbeat_at = now(), jobs_succeeded = %s,"
                " jobs_failed = %s, exit_reason = COALESCE(%s, exit_reason),"
                " finished_at = CASE WHEN %s::text IS NULL THEN finished_at ELSE now() END"
                " WHERE id = %s",
                (self.report.succeeded, self.report.failed, finished_reason, finished_reason,
                 self.report.run_id),
            )  # fmt: skip

    async def _close_run(self, reason: str) -> None:
        try:
            await self._write_progress(finished_reason=reason)
        except Exception:
            logger.exception("could not close worker run record")


# ------------------------------------------------------------------------------ entrypoint


def _install_signal_handlers(worker: Worker) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except (NotImplementedError, RuntimeError):  # Windows event loops
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(worker.stop))


async def main_async(max_runtime_s: float | None) -> int:
    from app.config import Settings
    from app.observability.logging import configure_logging
    from app.orchestration.services import (
        build_production_orchestrator,
        build_webhook_service,
    )

    settings = Settings(app_role="worker")
    configure_logging(settings.log_level)
    if settings.database_url is None:
        logger.error("DATABASE_URL is not configured; the worker cannot run")
        return 2
    if not settings.llm_configured:
        # The orchestrator still produces a safe FALLBACK extraction, but say so loudly.
        logger.warning("no LLM provider configured; leads will be routed to review")

    db = Database(
        settings.database_url.get_secret_value(),
        max_size=settings.db_pool_max_size,
        connect_timeout_s=settings.db_connect_timeout_s,
        application_name="lead-triage-worker",
        expected_role=settings.expected_db_role,
    )
    await db.open()
    try:
        await db.pool.wait(timeout=settings.db_connect_timeout_s * 3)
    except Exception:
        identity = db.last_identity
        if identity is not None and identity.problems:
            logger.error(
                "worker refuses to run: database runtime role rejected",
                extra={"db_role": identity.public()},
            )
            await db.close()
            return 3
        logger.exception("worker could not connect to the database")
        await db.close()
        return 1
    if db.last_identity is not None:
        logger.info("worker database identity", extra={"db_role": db.last_identity.public()})
    orchestrator, closers = build_production_orchestrator(settings, db)
    webhook_service, close_webhooks = build_webhook_service(db)
    closers.append(close_webhooks)
    worker = Worker(
        db,
        [
            LeadJobHandler(db, orchestrator, budget_s=settings.llm_worker_budget_s),
            BatchRowJobHandler(db, orchestrator, budget_s=settings.llm_worker_budget_s),
            WebhookJobHandler(webhook_service),
        ],
        config=WorkerConfig.from_settings(settings, max_runtime_s=max_runtime_s),
        runner_ref=os.environ.get("GITHUB_RUN_ID"),
        trigger=os.environ.get("GITHUB_EVENT_NAME", "local"),
    )
    _install_signal_handlers(worker)
    try:
        await worker.run()
    except Exception:
        logger.exception("worker crashed; unfinished jobs are recovered after lease expiry")
        return 1
    finally:
        for close in closers:
            await close()
        await db.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lead triage queue worker")
    parser.add_argument(
        "--max-runtime", type=float, default=None, help="seconds (default WORKER_MAX_RUNTIME_S)"
    )
    args = parser.parse_args(argv)
    if sys.platform == "win32":  # psycopg async needs a selector loop on Windows
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(main_async(args.max_runtime))


if __name__ == "__main__":
    sys.exit(main())
