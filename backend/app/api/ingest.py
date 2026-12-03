"""POST /api/ingest: synchronous single-lead ingestion (PS §2.1, plan §7.2, AD-01).

The caller receives the completed extraction/enrichment/triage result. Invalid input never
reaches the LLM or enrichment. Once a submission is persisted it is never dropped: if processing
fails unexpectedly the job is released for the worker and the persisted state is returned (202).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.api.auth_middleware import principal_of
from app.api.errors import ApiError
from app.domain.intake import IntakeValidationError, validate_intake
from app.jobs.handlers import record_lead_job_failure
from app.jobs.queue import complete_job, lease_heartbeat
from app.observability.context import current_request_id
from app.orchestration.intake import accept_submission
from app.orchestration.lead_view import load_lead_result
from app.orchestration.services import PipelineServices

router = APIRouter(prefix="/api", tags=["ingestion"])
logger = logging.getLogger(__name__)

DUPLICATE_POLL_S = 0.5


# ---------------------------------------------------------------- OpenAPI documentation models
class IngestRequestDoc(BaseModel):
    source: str = Field(description="One of: email, form, dm, transcript", examples=["email"])
    raw_text: str = Field(description="Unstructured inbound message (max 10 000 chars)")
    external_id: str | None = Field(default=None, description="Optional source-scoped ID")


class ExtractedDoc(BaseModel):
    contact_name: str | None
    email: str | None
    company_name: str | None
    company_domain: str | None
    intent: str = Field(examples=["SALES"])
    urgency: str = Field(examples=["HIGH"])
    budget: str | None
    summary: str
    confidence_score: float
    missing_fields: list[str]


class EnrichmentDoc(BaseModel):
    domain_valid: bool | None
    is_free_email: bool | None
    website_live: bool | None
    website_status_code: int | None
    website_title: str | None
    enrichment_errors: list[str]


class IngestResponseDoc(BaseModel):
    lead_id: str
    status: str | None = Field(description="AUTO_QUALIFIED | NEEDS_REVIEW | REJECTED (APPROVED "
                               "only for a duplicate of an approved lead)")  # fmt: skip
    extracted: ExtractedDoc | None
    enrichment: EnrichmentDoc
    routing_reason: str | None
    submission_id: str
    pipeline_run_id: str | None
    processing_status: str
    webhook_status: str
    duplicate: bool
    duplicate_match_reason: str | None
    extraction_outcome: str | None
    request_id: str


# ---------------------------------------------------------------- endpoint


@router.post(
    "/ingest",
    status_code=201,
    response_model=None,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": IngestRequestDoc.model_json_schema()}},
        }
    },
    responses={
        200: {"model": IngestResponseDoc, "description": "Duplicate of an existing lead"},
        201: {"model": IngestResponseDoc, "description": "New lead processed"},
        202: {"model": IngestResponseDoc, "description": "Accepted; processing still running"},
        400: {"description": "Invalid JSON, raw_text, source or external_id"},
        413: {"description": "Body or raw_text too large"},
        429: {"description": "Rate limited"},
        503: {"description": "Database unavailable"},
    },
)
async def ingest(request: Request) -> JSONResponse:
    services: PipelineServices | None = getattr(request.app.state, "pipeline", None)
    if services is None:
        raise ApiError("SERVICE_UNAVAILABLE", "Lead storage is not configured.", 503)
    settings = request.app.state.settings

    _enforce_rate_limits(services, request)
    intake_request = _parse(await request.body())
    channel = "FORM" if request.headers.get("x-intake-channel", "").lower() == "form" else "API"

    if services.sync_slots.locked():
        raise ApiError(
            "RATE_LIMITED", "Too many leads are being processed; retry shortly.", 429,
            headers={"Retry-After": "5"},
        )  # fmt: skip
    async with services.sync_slots:
        request_id = current_request_id() or "unknown"
        try:
            async with services.db.connection(timeout=settings.ready_timeout_s) as conn:
                intake = await accept_submission(
                    conn,
                    intake_request,
                    channel=channel,
                    correlation_id=request_id,
                    job_owner=services.owner,
                )
        except (PoolTimeout, psycopg.OperationalError) as exc:
            logger.warning("database unavailable at intake", extra={"error": type(exc).__name__})
            raise ApiError(
                "SERVICE_UNAVAILABLE", "Lead storage is temporarily unavailable.", 503
            ) from exc

        delivery_id = None
        if intake.pipeline_run_id is not None:
            delivery_id = await _run_pipeline(services, intake, settings.llm_sync_budget_s)
        elif intake.lead_processing_status not in ("COMPLETED", "FAILED"):
            await _wait_for_canonical(services, intake.lead_id, settings.duplicate_wait_s)

        async with services.db.connection() as conn:
            result = await load_lead_result(conn, intake.lead_id)

    body: dict[str, Any] = {
        **result,
        "submission_id": str(intake.submission_id),
        "duplicate": intake.is_duplicate,
        "duplicate_match_reason": intake.duplicate_reason,
        "request_id": request_id,
    }
    kind = principal_of(request).kind
    if kind == "public" and intake.is_duplicate:
        # Anonymous ingestion never echoes an existing lead's contents: a resubmission is
        # acknowledged (with ids only), and its details stay behind the normal lead routes.
        body = {
            "accepted": True,
            "duplicate": True,
            "duplicate_match_reason": intake.duplicate_reason,
            "lead_id": str(intake.lead_id),
            "submission_id": body["submission_id"],
            "request_id": request_id,
        }
        status_code = 200
    elif kind == "ingest_key":
        # Tenant-bound website keys are create-only: never echo lead data (a duplicate would
        # otherwise reveal an existing lead's extraction).
        body = {"accepted": True, "submission_id": body["submission_id"], "request_id": request_id}
        status_code = 202
    elif result["processing_status"] not in ("COMPLETED", "FAILED") or result["status"] is None:
        status_code = 202
    elif intake.is_duplicate:
        status_code = 200
    else:
        status_code = 201
    # PC-02: the delivery and its job were committed by finalize; attempt #1 runs right after
    # the response through the normal lease, so the reported webhook_status stays PENDING.
    background = (
        BackgroundTask(first_webhook_attempt, services, delivery_id) if delivery_id else None
    )
    return JSONResponse(body, status_code=status_code, background=background)


async def first_webhook_attempt(services: PipelineServices, delivery_id) -> None:
    """Claim the committed DELIVER_WEBHOOK job and make attempt #1 in this process (PC-02).

    If the job is already leased elsewhere nothing happens. If this process dies mid-attempt
    the lease expires and the worker resumes the job. Never raises.
    """
    try:
        result = await services.webhooks.run_now(delivery_id, services.owner)
    except Exception:
        logger.exception("first webhook attempt could not run; the worker will deliver it")
        result = None
    if result in ("RETRY_SCHEDULED", None):
        services.dispatcher.request_in_background("webhook_retry")


def _parse(raw: bytes):
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError("INVALID_JSON", "Request body must be a valid JSON object.", 400) from exc
    try:
        return validate_intake(payload)
    except IntakeValidationError as exc:
        raise ApiError(exc.code, exc.message, exc.http_status, exc.details) from exc


def _enforce_rate_limits(services: PipelineServices, request: Request) -> None:
    client = request.client.host if request.client else "unknown"
    for limiter, key in ((services.ingest_per_ip, client), (services.ingest_global, "global")):
        allowed, retry_after = limiter.check(key)
        if not allowed:
            raise ApiError(
                "RATE_LIMITED",
                "Rate limit exceeded for lead ingestion.",
                429,
                headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
            )


async def _run_pipeline(services: PipelineServices, intake, budget_s: float):
    """Run the lead job inline; returns the webhook delivery ID it created, if any."""
    attempt = 1  # the API's inline run is the job's first attempt (insert_claimed_job)
    try:
        async with lease_heartbeat(services.db, intake.job_id, services.owner, attempt=attempt):
            result = await services.orchestrator.run(intake.pipeline_run_id, llm_budget_s=budget_s)
        async with services.db.connection() as conn:
            await complete_job(conn, intake.job_id, services.owner, attempt=attempt)
        return result.delivery_id
    except Exception as exc:
        # The submission is already persisted: never drop it. Hand the job to the worker
        # (or, when attempts are exhausted, route the lead to human review).
        logger.exception("pipeline failed", extra={"lead_id": str(intake.lead_id)})
        try:
            async with services.db.connection() as conn, conn.transaction():
                new_status = await record_lead_job_failure(
                    conn, job_id=intake.job_id, owner=services.owner, attempt=attempt,
                    lead_id=intake.lead_id, pipeline_run_id=intake.pipeline_run_id, exc=exc,
                )  # fmt: skip
        except Exception:
            logger.exception("could not record pipeline failure; lease expiry will recover it")
            new_status = None
        if new_status == "QUEUED":
            services.dispatcher.request_in_background("lead_retry")
        return None


async def _wait_for_canonical(services: PipelineServices, lead_id, timeout_s: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        async with services.db.connection() as conn:
            cur = await conn.execute(
                "SELECT processing_status FROM app.leads WHERE id = %s", (lead_id,)
            )
            if (await cur.fetchone())[0] in ("COMPLETED", "FAILED"):
                return
        await asyncio.sleep(DUPLICATE_POLL_S)
