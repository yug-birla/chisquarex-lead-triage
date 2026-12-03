"""Outbound webhook delivery engine (AD-11, PC-02, plan §5.5, §10).

One function, :meth:`WebhookDeliveryService.execute`, performs one attempt of one leased
``DELIVER_WEBHOOK`` job. The API (first attempt, PC-02) and the worker (retries and recovery)
both call it, so there is a single implementation of the rules below.

An attempt runs in three steps. No database connection is held during the HTTP call.

1. **Reserve** (one transaction, fenced by job ownership and attempt): lock the job and the
   delivery. If the delivery is no longer PENDING, the job is settled and nothing is sent.
   Otherwise the delivery's ``attempt_count`` is incremented; the new value is this attempt's
   number. The destination is read now, so a retry goes to the *currently configured* URL.
2. **Send** the stored payload snapshot (never rebuilt) through the Secure HTTP Client with the
   webhook policy: https, port 443, public addresses only (re-resolved and re-validated for
   this request, closing DNS rebinding), no redirects, connect 3 s and total 10 s timeouts.
3. **Record** (one transaction): the attempt row is always appended, because the request really
   happened. The delivery, the lead's ``webhook_status`` and the job are changed only if this
   process still owns the job and the delivery is still PENDING. A stale worker therefore
   cannot overwrite a newer result.

``lead_status`` is never touched here (AD-11, AD-14).

Delivery semantics are **at least once**. If the receiver accepted a request but its response
was lost (timeout, reset connection), the attempt is recorded as failed and retried. Every
request carries ``Idempotency-Key`` and ``X-Event-Id`` (both the delivery ID, stable across
retries) so receivers can drop duplicates. Discord and Slack do not deduplicate, so a lost
acknowledgement there can produce a duplicate chat message.
"""

from __future__ import annotations

import email.utils
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.jobs.queue import (
    ClaimedJob,
    claim_job_by_id,
    complete_job,
    enqueue_job,
    fail_job,
    lock_owned_job,
    reschedule_job,
)
from app.observability.audit import write_audit
from app.observability.logging import redact_text
from app.persistence.db import Database
from app.security.http_client import SecureHttpError, SecureResponse
from app.webhooks.adapters import detect_adapter, redact_destination, render
from app.webhooks.payload import SCHEMA_VERSION

logger = logging.getLogger(__name__)

AUTO_MAX_ATTEMPTS = 4
MANUAL_MAX_ATTEMPTS = 1
RETRY_DELAYS_S = (30, 120, 600)  # after attempts 1, 2 and 3 (plan §5.5)
RETRY_AFTER_CAP_S = 900  # Retry-After is honoured up to 15 minutes
CONNECT_TIMEOUT_S = 3.0
TOTAL_TIMEOUT_S = 10.0
RESPONSE_EXCERPT_MAX = 2048
USER_AGENT = "LeadTriage-Webhook/1.0"
RETRYABLE_STATUS = frozenset({408, 425, 429})
RETRYABLE_ERRORS = frozenset({"TIMEOUT", "CONNECTION_FAILED", "DNS_FAILED", "TLS_ERROR"})
UNSAFE_ERRORS = frozenset({"UNSAFE_URL", "BLOCKED_ADDRESS", "TOO_MANY_REDIRECTS"})

Kind = Literal["success", "retry", "fatal"]
Result = Literal["DELIVERED", "RETRY_SCHEDULED", "FAILED", "SKIPPED", "STALE"]

_SECRETISH_JSON = re.compile(
    r'(?i)("[^"]*(?:key|secret|token|password|authorization)[^"]*"\s*:\s*)"[^"]*"'
)


class WebhookSender(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        total_timeout_s: float,
        connect_timeout_s: float = 3.0,
    ) -> SecureResponse: ...


@dataclass(frozen=True)
class Classification:
    kind: Kind
    error_code: str | None
    error_message: str | None
    retry_after_s: float | None = None


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header (delta-seconds or HTTP-date), or None."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(int(value))
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


def classify_response(status: int, headers: dict[str, str]) -> Classification:
    if 200 <= status < 300:
        return Classification("success", None, None)
    if 300 <= status < 400:
        return Classification(
            "fatal", "HTTP_REDIRECT", f"HTTP {status}: redirects are not followed for webhooks"
        )
    if status in RETRYABLE_STATUS or 500 <= status < 600:
        return Classification(
            "retry",
            f"HTTP_{status}",
            f"HTTP {status} from destination",
            parse_retry_after(headers.get("retry-after")),
        )
    return Classification("fatal", f"HTTP_{status}", f"HTTP {status} from destination")


def classify_error(exc: SecureHttpError) -> Classification:
    if exc.code in UNSAFE_ERRORS:
        return Classification("fatal", "UNSAFE_DESTINATION", f"{exc.code}: {exc.message}")
    if exc.code in RETRYABLE_ERRORS:
        return Classification("retry", exc.code, exc.message)
    return Classification("fatal", exc.code, exc.message)


def retry_delay_s(attempt: int, retry_after_s: float | None) -> float:
    """Delay before the next automatic attempt after attempt number ``attempt`` (1-based).

    The schedule is a floor; a longer ``Retry-After`` is honoured up to 15 minutes.
    """
    base = RETRY_DELAYS_S[min(max(attempt, 1), len(RETRY_DELAYS_S)) - 1]
    if retry_after_s is None:
        return float(base)
    return float(max(base, min(retry_after_s, RETRY_AFTER_CAP_S)))


def response_excerpt(body: bytes) -> str:
    text = body.decode("utf-8", errors="replace")
    text = _SECRETISH_JSON.sub(r'\1"***"', redact_text(text))
    return text[:RESPONSE_EXCERPT_MAX]


def delivery_headers(delivery_id: str) -> dict[str, str]:
    return {
        "X-Event-Id": delivery_id,
        "Idempotency-Key": delivery_id,
        "X-Webhook-Schema-Version": SCHEMA_VERSION,
    }


async def sync_lead_webhook_status(
    conn: AsyncConnection, lead_id: Any, delivery_id: Any, status: str
) -> None:
    """Mirror a delivery's status onto the lead, only if it is the lead's newest delivery.

    ``lead_status`` is deliberately not in this statement (AD-11, AD-14).
    """
    await conn.execute(
        "UPDATE app.leads l SET webhook_status = %(status)s WHERE l.id = %(lead)s"
        " AND NOT EXISTS (SELECT 1 FROM app.webhook_deliveries d, app.webhook_deliveries me"
        "   WHERE me.id = %(delivery)s AND d.lead_id = l.id AND d.id <> me.id"
        "   AND d.created_at > me.created_at)",
        {"status": status, "lead": lead_id, "delivery": delivery_id},
    )


@dataclass(frozen=True)
class _Reserved:
    delivery_id: Any
    lead_id: Any
    attempt_no: int
    payload: dict[str, Any]
    url: str | None
    enabled: bool


class WebhookDeliveryService:
    def __init__(self, db: Database, sender: WebhookSender) -> None:
        self._db = db
        self._sender = sender

    # ------------------------------------------------------------------ one attempt

    async def execute(self, job: ClaimedJob, owner: str) -> Result:
        reserved = await self._reserve(job, owner)
        if isinstance(reserved, str):
            return reserved  # type: ignore[return-value]

        trigger = "MANUAL" if job.trigger == "MANUAL" else "AUTO"
        adapter = detect_adapter(reserved.url) if reserved.url else None
        body: Any = None
        response: SecureResponse | None = None
        started = datetime.now(UTC)
        clock = time.monotonic()
        if not reserved.url:
            verdict = Classification(
                "fatal", "WEBHOOK_NOT_CONFIGURED", "No webhook destination is configured."
            )
        elif not reserved.enabled:
            verdict = Classification(
                "fatal", "WEBHOOK_DISABLED", "Webhook delivery is disabled in Settings."
            )
        else:
            body = render(adapter, reserved.payload)
            try:
                response = await self._sender.request(
                    "POST",
                    reserved.url,
                    headers=delivery_headers(str(reserved.delivery_id)),
                    json_body=body,
                    total_timeout_s=TOTAL_TIMEOUT_S,
                    connect_timeout_s=CONNECT_TIMEOUT_S,
                )
                verdict = classify_response(response.status, response.headers)
            except SecureHttpError as exc:
                verdict = classify_error(exc)
            except Exception as exc:  # never lose the reserved attempt: record and retry
                logger.exception("unexpected webhook send failure")
                verdict = Classification("retry", "INTERNAL_ERROR", type(exc).__name__)
        duration_ms = int((time.monotonic() - clock) * 1000)

        return await self._record(
            job,
            owner,
            reserved,
            trigger=trigger,
            adapter=adapter,
            body=body,
            response=response,
            verdict=verdict,
            started=started,
            duration_ms=duration_ms,
        )

    async def _reserve(self, job: ClaimedJob, owner: str) -> _Reserved | Result:
        async with self._db.connection() as conn, conn.transaction():
            if not await lock_owned_job(conn, job.id, owner, attempt=job.attempt_count):
                return "STALE"
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT id, lead_id, status, payload FROM app.webhook_deliveries"
                " WHERE id = %s FOR UPDATE",
                (job.delivery_id,),
            )
            delivery = await cur.fetchone()
            if delivery is None or delivery["status"] != "PENDING":
                # Already settled (e.g. the API delivered it and crashed before completing the
                # job): never send twice.
                await complete_job(conn, job.id, owner, attempt=job.attempt_count)
                return "SKIPPED"
            await cur.execute(
                "UPDATE app.webhook_deliveries SET attempt_count = attempt_count + 1,"
                " next_attempt_at = NULL WHERE id = %s RETURNING attempt_count",
                (job.delivery_id,),
            )
            attempt_no = (await cur.fetchone())["attempt_count"]
            await cur.execute(
                "SELECT url, enabled FROM app.webhook_configs"
                " WHERE workspace_id = app.current_workspace_id()"
            )
            config = await cur.fetchone() or {"url": None, "enabled": False}
        return _Reserved(
            delivery["id"],
            delivery["lead_id"],
            attempt_no,
            delivery["payload"],
            config["url"],
            bool(config["enabled"]),
        )

    async def _record(
        self,
        job: ClaimedJob,
        owner: str,
        reserved: _Reserved,
        *,
        trigger: str,
        adapter: str | None,
        body: Any,
        response: SecureResponse | None,
        verdict: Classification,
        started: datetime,
        duration_ms: int,
    ) -> Result:
        status_code = response.status if response is not None else None
        excerpt = response_excerpt(response.body) if response is not None else None
        destination = redact_destination(reserved.url)
        async with self._db.connection() as conn, conn.transaction():
            # Lock order matches _reserve (job, then delivery) so the two cannot deadlock.
            owned = await lock_owned_job(conn, job.id, owner, attempt=job.attempt_count)
            cur = await conn.execute(
                "SELECT status FROM app.webhook_deliveries WHERE id = %s FOR UPDATE",
                (reserved.delivery_id,),
            )
            current = (await cur.fetchone())[0]
            # The request really happened, so its attempt row is written even when stale.
            await conn.execute(
                "INSERT INTO app.webhook_attempts (delivery_id, attempt_no, trigger,"
                " destination_redacted, adapter, request_body, status_code, response_excerpt,"
                " error_code, error_message, duration_ms, started_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, left(%s, 500), %s, %s)",
                (
                    reserved.delivery_id,
                    reserved.attempt_no,
                    trigger,
                    destination,
                    adapter,
                    Jsonb(body) if body is not None else None,
                    status_code,
                    excerpt,
                    verdict.error_code,
                    verdict.error_message,
                    duration_ms,
                    started,
                ),
            )
            if not owned or current != "PENDING":
                await self._audit(conn, reserved, "STALE", verdict, status_code, destination)
                logger.warning(
                    "stale webhook attempt: result recorded, state unchanged",
                    extra={"delivery_id": str(reserved.delivery_id)},
                )
                return "STALE"

            result = await self._transition(conn, job, owner, reserved, verdict, status_code)
            await self._audit(conn, reserved, result, verdict, status_code, destination)
        logger.info(
            "webhook attempt recorded",
            extra={
                "delivery_id": str(reserved.delivery_id),
                "attempt": reserved.attempt_no,
                "result": result,
                "status_code": status_code,
                "error_code": verdict.error_code,
            },
        )
        return result

    async def _transition(
        self,
        conn: AsyncConnection,
        job: ClaimedJob,
        owner: str,
        reserved: _Reserved,
        verdict: Classification,
        status_code: int | None,
    ) -> Result:
        if verdict.kind == "success":
            await conn.execute(
                "UPDATE app.webhook_deliveries SET status = 'DELIVERED', delivered_at = now(),"
                " last_status_code = %s, last_error_code = NULL WHERE id = %s",
                (status_code, reserved.delivery_id),
            )
            await sync_lead_webhook_status(
                conn, reserved.lead_id, reserved.delivery_id, "DELIVERED"
            )
            await complete_job(conn, job.id, owner, attempt=job.attempt_count)
            return "DELIVERED"

        error = f"{verdict.error_code}: {verdict.error_message}"
        if verdict.kind == "retry" and job.attempt_count < job.max_attempts:
            delay = retry_delay_s(job.attempt_count, verdict.retry_after_s)
            await conn.execute(
                "UPDATE app.webhook_deliveries SET last_status_code = %s, last_error_code = %s,"
                " next_attempt_at = now() + make_interval(secs => %s) WHERE id = %s",
                (status_code, verdict.error_code, delay, reserved.delivery_id),
            )
            await reschedule_job(
                conn, job.id, owner, attempt=job.attempt_count, delay_s=delay, error=error
            )
            return "RETRY_SCHEDULED"

        await mark_delivery_failed(
            conn,
            reserved.delivery_id,
            reserved.lead_id,
            status_code=status_code,
            error_code=verdict.error_code,
        )
        await fail_job(conn, job.id, owner, attempt=job.attempt_count, error=error)
        return "FAILED"

    async def _audit(
        self,
        conn: AsyncConnection,
        reserved: _Reserved,
        result: str,
        verdict: Classification,
        status_code: int | None,
        destination: str | None,
    ) -> None:
        await write_audit(
            conn,
            "WEBHOOK_ATTEMPT",
            entity_type="webhook_delivery",
            entity_id=reserved.delivery_id,
            lead_id=reserved.lead_id,
            stage="WEBHOOK",
            outcome=result,
            metadata={
                "attempt_no": reserved.attempt_no,
                "status_code": status_code,
                "error_code": verdict.error_code,
                "destination": destination,
            },
        )

    # ------------------------------------------------------- job lifecycle hooks

    async def claim_for_delivery(self, delivery_id: Any, owner: str) -> ClaimedJob | None:
        """PC-02: lease the delivery's active job (only after its transaction committed)."""
        async with self._db.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM app.job_queue WHERE delivery_id = %s"
                " AND job_type = 'DELIVER_WEBHOOK' AND status IN ('QUEUED', 'RUNNING')"
                " ORDER BY created_at DESC LIMIT 1",
                (delivery_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return await claim_job_by_id(conn, row[0], owner)

    async def run_now(self, delivery_id: Any, owner: str) -> Result | None:
        """Claim and run one attempt in this process; None if another process has the job."""
        job = await self.claim_for_delivery(delivery_id, owner)
        if job is None:
            return None
        try:
            return await self.execute(job, owner)
        except Exception as exc:
            logger.exception("webhook attempt failed unexpectedly")
            async with self._db.connection() as conn, conn.transaction():
                await self.handle_error(conn, job, owner, exc)
            return None

    async def handle_error(
        self, conn: AsyncConnection, job: ClaimedJob, owner: str, exc: BaseException
    ) -> str | None:
        """An infrastructure failure outside a recorded attempt (e.g. DB down while reserving).

        Retried on the normal schedule while attempts remain; otherwise terminal.
        """
        error = f"{type(exc).__name__}: {exc}"
        if job.attempt_count < job.max_attempts:
            ok = await reschedule_job(
                conn,
                job.id,
                owner,
                attempt=job.attempt_count,
                delay_s=retry_delay_s(job.attempt_count, None),
                error=error,
            )
            return "QUEUED" if ok else None
        if not await fail_job(conn, job.id, owner, attempt=job.attempt_count, error=error):
            return None
        await self.handle_exhausted(conn, job)
        return "FAILED"

    async def handle_exhausted(self, conn: AsyncConnection, job: ClaimedJob) -> None:
        """The last lease expired (owner crashed on its final attempt): fail the delivery."""
        cur = await conn.execute(
            "SELECT lead_id, status FROM app.webhook_deliveries WHERE id = %s FOR UPDATE",
            (job.delivery_id,),
        )
        row = await cur.fetchone()
        if row is None or row[1] != "PENDING":
            return
        await mark_delivery_failed(
            conn, job.delivery_id, row[0], status_code=None, error_code="ATTEMPTS_EXHAUSTED"
        )
        await write_audit(
            conn,
            "JOB_EXHAUSTED",
            entity_type="job",
            entity_id=job.id,
            lead_id=row[0],
            stage="WEBHOOK",
            outcome="FAILED",
            metadata={
                "job_type": job.job_type,
                "attempts": job.attempt_count,
                "delivery_id": str(job.delivery_id),
            },
        )


async def mark_delivery_failed(
    conn: AsyncConnection,
    delivery_id: Any,
    lead_id: Any,
    *,
    status_code: int | None,
    error_code: str | None,
) -> None:
    await conn.execute(
        "UPDATE app.webhook_deliveries SET status = 'FAILED', next_attempt_at = NULL,"
        " last_status_code = COALESCE(%s, last_status_code), last_error_code = %s"
        " WHERE id = %s",
        (status_code, error_code, delivery_id),
    )
    await sync_lead_webhook_status(conn, lead_id, delivery_id, "FAILED")


# --------------------------------------------------------------------------- manual retry


class RetryNotAllowed(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


async def schedule_manual_retry(conn: AsyncConnection, lead_id: Any) -> tuple[Any, Any]:
    """Inside a transaction: re-open the lead's latest FAILED delivery with one MANUAL job.

    The same delivery ID, idempotency key and payload snapshot are reused. Returns
    (delivery_id, job_id). Raises LookupError (no delivery) or RetryNotAllowed.
    """
    cur = await conn.execute(
        "SELECT id, status FROM app.webhook_deliveries WHERE lead_id = %s"
        " ORDER BY created_at DESC LIMIT 1 FOR UPDATE",
        (lead_id,),
    )
    row = await cur.fetchone()
    if row is None:
        raise LookupError("no webhook delivery for this lead")
    delivery_id, status = row
    if status != "FAILED":
        raise RetryNotAllowed(
            f"The latest delivery is {status}; only FAILED deliveries can be retried."
        )
    job_id = await enqueue_job(
        conn,
        job_type="DELIVER_WEBHOOK",
        idempotency_key=f"deliver:{delivery_id}",
        delivery_id=delivery_id,
        max_attempts=MANUAL_MAX_ATTEMPTS,
        trigger="MANUAL",
    )
    if job_id is None:  # an active job exists (cannot happen while FAILED, but stay safe)
        raise RetryNotAllowed("A delivery attempt is already queued or running.")
    await conn.execute(
        "UPDATE app.webhook_deliveries SET status = 'PENDING', next_attempt_at = now()"
        " WHERE id = %s",
        (delivery_id,),
    )
    await sync_lead_webhook_status(conn, lead_id, delivery_id, "PENDING")
    await write_audit(
        conn,
        "WEBHOOK_RETRY_REQUESTED",
        entity_type="webhook_delivery",
        entity_id=delivery_id,
        lead_id=lead_id,
        stage="WEBHOOK",
        outcome="PENDING",
        metadata={"job_id": str(job_id), "trigger": "MANUAL"},
    )
    return delivery_id, job_id
