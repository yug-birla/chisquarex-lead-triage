"""Webhook settings, delivery history and manual retry (plan §7.6, AD-29, AD-11).

``PUT /api/settings/webhook`` requires the ``X-Operator-Secret`` header. The secret is compared
in constant time against the server's ``OPERATOR_SECRET``; it is never stored, logged or
returned. Repeated wrong secrets from one IP are throttled (5 per 15 minutes, then 429).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.api.errors import ApiError
from app.observability.audit import write_audit
from app.orchestration.services import PipelineServices
from app.webhooks.adapters import detect_adapter, redact_destination
from app.webhooks.delivery import RetryNotAllowed, schedule_manual_retry
from app.webhooks.destination import DestinationError, validate_destination

router = APIRouter(prefix="/api", tags=["webhooks"])
logger = logging.getLogger(__name__)

SECRET_HEADER = "x-operator-secret"  # noqa: S105 - a header name, not a secret


# ------------------------------------------------------------------ OpenAPI documentation


class WebhookSettingsUpdate(BaseModel):
    url: str | None = Field(
        default=None,
        description="https:// destination on port 443 with a public host; null removes it; "
        "omit the field to keep the saved destination (e.g. to only toggle 'enabled')",
        examples=["https://webhook.site/your-unique-id"],
    )
    enabled: bool = Field(description="Deliver qualified leads to the destination")


class DeliveryStats(BaseModel):
    pending: int
    delivered: int
    failed: int
    total: int
    attempts: int
    last_attempt_at: str | None
    last_delivered_at: str | None


class WebhookSettingsView(BaseModel):
    configured: bool
    enabled: bool
    destination_redacted: str | None = Field(
        description="scheme://host/…last4 — the full URL is never returned"
    )
    adapter: str | None = Field(description="generic | discord | slack")
    updated_at: str | None
    recent_deliveries: DeliveryStats


class RetryAccepted(BaseModel):
    delivery_id: str
    job_id: str
    webhook_status: str


# ------------------------------------------------------------------ helpers


def _services(request: Request) -> PipelineServices:
    services: PipelineServices | None = getattr(request.app.state, "pipeline", None)
    if services is None:
        raise ApiError("SERVICE_UNAVAILABLE", "Lead storage is not configured.", 503)
    return services


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _rate_limited(retry_after: float, message: str) -> ApiError:
    return ApiError(
        "RATE_LIMITED", message, 429, headers={"Retry-After": str(max(1, int(retry_after + 0.999)))}
    )


def secret_matches(given: str, expected: str) -> bool:
    """Constant-time comparison of fixed-length digests (plan §5.9)."""
    return hmac.compare_digest(
        hashlib.sha256(given.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )


async def load_settings_view(conn) -> dict[str, Any]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute("SELECT url, enabled, updated_at FROM app.webhook_configs WHERE id = 1")
    config = await cur.fetchone() or {"url": None, "enabled": False, "updated_at": None}
    await cur.execute(
        "SELECT count(*) FILTER (WHERE status = 'PENDING') AS pending,"
        " count(*) FILTER (WHERE status = 'DELIVERED') AS delivered,"
        " count(*) FILTER (WHERE status = 'FAILED') AS failed, count(*) AS total,"
        " max(delivered_at) AS last_delivered_at FROM app.webhook_deliveries"
    )
    stats = await cur.fetchone()
    await cur.execute(
        "SELECT count(*) AS attempts, max(started_at) AS last_attempt_at FROM app.webhook_attempts"
    )
    attempts = await cur.fetchone()
    url = config["url"]
    iso = lambda v: v.isoformat() if v is not None else None  # noqa: E731
    return {
        "configured": url is not None,
        "enabled": bool(config["enabled"]),
        "destination_redacted": redact_destination(url),
        "adapter": detect_adapter(url) if url else None,
        "updated_at": iso(config["updated_at"]),
        "recent_deliveries": {
            "pending": stats["pending"],
            "delivered": stats["delivered"],
            "failed": stats["failed"],
            "total": stats["total"],
            "attempts": attempts["attempts"],
            "last_attempt_at": iso(attempts["last_attempt_at"]),
            "last_delivered_at": iso(stats["last_delivered_at"]),
        },
    }


def _check_operator_secret(request: Request, services: PipelineServices) -> None:
    ip = _client_ip(request)
    blocked, retry = services.settings_bad_secret_per_ip.blocked(ip)
    if blocked:
        raise _rate_limited(retry, "Too many failed operator-secret attempts; try again later.")
    expected = request.app.state.settings.operator_secret
    if expected is None or not expected.get_secret_value():
        raise ApiError(
            "SERVICE_UNAVAILABLE",
            "Webhook settings are read-only: OPERATOR_SECRET is not configured on the server.",
            503,
        )
    given = request.headers.get(SECRET_HEADER)
    if given and secret_matches(given, expected.get_secret_value()):
        return
    services.settings_bad_secret_per_ip.check(ip)  # count the failure
    logger.warning(
        "operator secret rejected", extra={"reason": "missing" if not given else "mismatch"}
    )
    if not given:
        raise ApiError(
            "OPERATOR_SECRET_REQUIRED",
            "The X-Operator-Secret header is required to change webhook settings.",
            401,
        )
    raise ApiError("OPERATOR_SECRET_INVALID", "The operator secret is not valid.", 403)


_KEEP = object()  # "url" omitted: keep the saved destination (e.g. only toggling enabled)


def _parse_update(raw: bytes) -> tuple[Any, bool]:
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError("INVALID_JSON", "Request body must be a valid JSON object.", 400) from exc
    if not isinstance(body, dict):
        raise ApiError("INVALID_JSON", "Request body must be a valid JSON object.", 400)
    extra = sorted(set(body) - {"url", "enabled"})
    if extra:
        raise ApiError(
            "VALIDATION_ERROR", f"Unknown field(s): {', '.join(extra)}.", 400,
            details={"fields": extra},
        )  # fmt: skip
    if not isinstance(body.get("enabled"), bool):
        raise ApiError(
            "VALIDATION_ERROR", "'enabled' (boolean) is required.", 400,
            details={"field": "enabled"},
        )  # fmt: skip
    if "url" not in body:
        return _KEEP, body["enabled"]
    url = body["url"]
    if url is not None and not isinstance(url, str):
        raise ApiError(
            "WEBHOOK_URL_INVALID", "'url' must be a string or null.", 400, details={"field": "url"}
        )
    return url, body["enabled"]


def _lead_uuid(lead_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(lead_id)
    except ValueError as exc:
        raise ApiError("NOT_FOUND", "Lead not found.", 404) from exc


# ------------------------------------------------------------------ endpoints


@router.get("/settings/webhook", response_model=WebhookSettingsView)
async def get_webhook_settings(request: Request) -> dict[str, Any]:
    services = _services(request)
    async with services.db.connection() as conn:
        return await load_settings_view(conn)


@router.put(
    "/settings/webhook",
    response_model=WebhookSettingsView,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": WebhookSettingsUpdate.model_json_schema()}},
        },
        "parameters": [
            {
                "name": "X-Operator-Secret",
                "in": "header",
                "required": True,
                "schema": {"type": "string", "format": "password"},
                "description": "Operator secret (AD-29). Never stored or logged.",
            }
        ],
    },
    responses={
        400: {"description": "WEBHOOK_URL_INVALID, WEBHOOK_URL_UNSAFE or VALIDATION_ERROR"},
        401: {"description": "OPERATOR_SECRET_REQUIRED"},
        403: {"description": "OPERATOR_SECRET_INVALID"},
        429: {"description": "Rate limited (5/min, or 5 failed secrets per 15 min)"},
    },
)
async def put_webhook_settings(request: Request) -> dict[str, Any]:
    services = _services(request)
    allowed, retry = services.settings_put_per_ip.check(_client_ip(request))
    if not allowed:
        raise _rate_limited(retry, "Too many settings changes; try again shortly.")
    _check_operator_secret(request, services)  # before reading the body: nothing leaks
    url, enabled = _parse_update(await request.body())
    if url is _KEEP:
        async with services.db.connection() as conn:
            cur = await conn.execute("SELECT url FROM app.webhook_configs WHERE id = 1")
            row = await cur.fetchone()
        url = row[0] if row else None
    elif url is not None:
        try:
            url = await validate_destination(url, resolver=services.webhook_resolver)
        except DestinationError as exc:
            raise ApiError(exc.code, exc.message, 400, details={"field": "url"}) from exc

    async with services.db.connection() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO app.webhook_configs (id, url, enabled, updated_by_label, updated_at)"
            " VALUES (1, %s, %s, 'operator', now()) ON CONFLICT (id) DO UPDATE SET"
            " url = EXCLUDED.url, enabled = EXCLUDED.enabled,"
            " updated_by_label = EXCLUDED.updated_by_label, updated_at = now()",
            (url, enabled),
        )
        await write_audit(
            conn,
            "WEBHOOK_CONFIG_UPDATED",
            entity_type="webhook_config",
            stage="SETTINGS",
            outcome="UPDATED",
            metadata={
                "destination": redact_destination(url),
                "enabled": enabled,
                "adapter": detect_adapter(url) if url else None,
            },
        )
        view = await load_settings_view(conn)
    logger.info(
        "webhook settings updated",
        extra={"destination": view["destination_redacted"], "enabled": enabled},
    )
    return view


@router.get("/leads/{lead_id}/webhook/attempts")
async def get_webhook_attempts(lead_id: str, request: Request) -> dict[str, Any]:
    services = _services(request)
    key = _lead_uuid(lead_id)
    async with services.db.connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute("SELECT webhook_status FROM app.leads WHERE id = %s", (key,))
        lead = await cur.fetchone()
        if lead is None:
            raise ApiError("NOT_FOUND", "Lead not found.", 404)
        await cur.execute(
            "SELECT id, event_type, status, attempt_count, next_attempt_at, last_status_code,"
            " last_error_code, idempotency_key, created_at, delivered_at, updated_at"
            " FROM app.webhook_deliveries WHERE lead_id = %s ORDER BY created_at DESC",
            (key,),
        )
        deliveries = await cur.fetchall()
        await cur.execute(
            "SELECT delivery_id, attempt_no, trigger, destination_redacted, adapter, status_code,"
            " response_excerpt, error_code, error_message, duration_ms, started_at"
            " FROM app.webhook_attempts WHERE delivery_id = ANY(%s::uuid[])"
            " ORDER BY attempt_no DESC",
            ([d["id"] for d in deliveries],),
        )
        attempts = await cur.fetchall()
        await cur.execute(
            "SELECT delivery_id FROM app.job_queue WHERE job_type = 'DELIVER_WEBHOOK'"
            " AND status IN ('QUEUED', 'RUNNING') AND delivery_id = ANY(%s::uuid[])",
            ([d["id"] for d in deliveries],),
        )
        active = {r["delivery_id"] for r in await cur.fetchall()}

    def jsonable(row: dict[str, Any]) -> dict[str, Any]:
        return {
            k: (
                v.isoformat()
                if hasattr(v, "isoformat")
                else str(v)
                if isinstance(v, uuid.UUID)
                else v
            )
            for k, v in row.items()
        }

    return {
        "lead_id": str(key),
        "webhook_status": lead["webhook_status"],
        "deliveries": [
            {
                "delivery": {
                    **jsonable(d),
                    "attempt_in_progress": d["id"] in active,
                    "retry_allowed": d["status"] == "FAILED" and d is deliveries[0],
                },
                "attempts": [
                    jsonable({k: v for k, v in a.items() if k != "delivery_id"})
                    for a in attempts
                    if a["delivery_id"] == d["id"]
                ],
            }
            for d in deliveries
        ],
    }


@router.post(
    "/leads/{lead_id}/webhook/retry",
    status_code=202,
    response_model=RetryAccepted,
    responses={
        404: {"description": "Lead not found"},
        409: {"description": "WEBHOOK_RETRY_NOT_ALLOWED: the latest delivery is not FAILED"},
        429: {"description": "Rate limited (10/min per IP)"},
    },
)
async def retry_webhook(lead_id: str, request: Request) -> JSONResponse:
    services = _services(request)
    key = _lead_uuid(lead_id)
    allowed, retry = services.webhook_retry_per_ip.check(_client_ip(request))
    if not allowed:
        raise _rate_limited(retry, "Too many retry requests; try again shortly.")
    async with services.db.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT 1 FROM app.leads WHERE id = %s", (key,))
        if await cur.fetchone() is None:
            raise ApiError("NOT_FOUND", "Lead not found.", 404)
        try:
            delivery_id, job_id = await schedule_manual_retry(conn, key)
        except LookupError as exc:
            raise ApiError(
                "WEBHOOK_RETRY_NOT_ALLOWED", "This lead has no webhook delivery to retry.", 409
            ) from exc
        except RetryNotAllowed as exc:
            raise ApiError("WEBHOOK_RETRY_NOT_ALLOWED", exc.message, 409) from exc

    async def attempt_now() -> None:  # same lease mechanism as PC-02
        try:
            result = await services.webhooks.run_now(delivery_id, services.owner)
        except Exception:
            logger.exception("manual webhook attempt could not run; the worker will run it")
            result = None
        if result is None:
            services.dispatcher.request_in_background("webhook_retry")

    return JSONResponse(
        {"delivery_id": str(delivery_id), "job_id": str(job_id), "webhook_status": "PENDING"},
        status_code=202,
        background=BackgroundTask(attempt_now),
    )
