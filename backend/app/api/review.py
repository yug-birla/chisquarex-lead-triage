"""Human review API (plan §7.5): ``POST /api/leads/{id}/review`` and review history."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.api.errors import ApiError
from app.api.ingest import first_webhook_attempt
from app.api.webhooks import _client_ip, _rate_limited, _services
from app.domain.review import ACTIONS, ReviewFieldError, clean_reviewer_label
from app.orchestration.review import (
    ReviewConflict,
    ReviewNotAllowed,
    apply_review,
    check_eligibility,
    review_history,
)

router = APIRouter(prefix="/api", tags=["review"])
logger = logging.getLogger(__name__)


class EditedFields(BaseModel):
    contact_name: str | None = None
    email: str | None = None
    company_name: str | None = None
    company_domain: str | None = None
    intent: Literal["SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN"] | None = None
    urgency: Literal["HIGH", "MEDIUM", "LOW"] | None = None
    budget: str | None = None
    summary: str | None = None


class ReviewRequest(BaseModel):
    action: Literal["APPROVE", "REJECT"]
    reviewer_label: str | None = Field(default=None, max_length=80, examples=["Evaluator"])
    edited_fields: EditedFields | None = Field(
        default=None,
        description="Only the fields being corrected. confidence_score and missing_fields are "
        "not editable; missing_fields is recomputed.",
    )


class ReviewResponse(BaseModel):
    lead_id: str
    status: str
    review_version: int
    review_version_id: str
    changes: list[dict[str, Any]]
    unverified_fields: list[str] = Field(
        description="Human-corrected fields (email/company_domain) that enrichment never checked"
    )
    webhook_status: str
    delivery_id: str | None


def _lead_uuid(lead_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(lead_id)
    except ValueError as exc:
        raise ApiError("NOT_FOUND", "Lead not found.", 404) from exc


def _parse(raw: bytes) -> tuple[str, str, dict[str, Any] | None]:
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError("INVALID_JSON", "Request body must be a valid JSON object.", 400) from exc
    if not isinstance(body, dict):
        raise ApiError("INVALID_JSON", "Request body must be a valid JSON object.", 400)
    extra = sorted(set(body) - {"action", "reviewer_label", "edited_fields"})
    if extra:
        raise ApiError(
            "VALIDATION_ERROR", f"Unknown field(s): {', '.join(extra)}.", 400,
            details={"fields": extra},
        )  # fmt: skip
    action = body.get("action")
    if action not in ACTIONS:
        raise ApiError(
            "VALIDATION_ERROR", "'action' must be APPROVE or REJECT.", 400,
            details={"field": "action"},
        )  # fmt: skip
    edited = body.get("edited_fields")
    if edited is not None and not isinstance(edited, dict):
        raise ApiError(
            "INVALID_REVIEW_FIELDS", "'edited_fields' must be an object.", 400,
            details={"fields": {"edited_fields": "must be an object"}},
        )  # fmt: skip
    try:
        label = clean_reviewer_label(body.get("reviewer_label"))
    except ReviewFieldError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), 400, details={"fields": exc.errors}) from exc
    return action, label, edited


@router.post(
    "/leads/{lead_id}/review",
    response_model=ReviewResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ReviewRequest.model_json_schema()}},
        }
    },
    responses={
        400: {"description": "INVALID_REVIEW_FIELDS, VALIDATION_ERROR or INVALID_JSON"},
        404: {"description": "Lead not found"},
        409: {"description": "REVIEW_NOT_ALLOWED (not NEEDS_REVIEW) or REVIEW_CONFLICT (race)"},
        429: {"description": "Rate limited (30/min per IP)"},
    },
)
async def review_lead(lead_id: str, request: Request) -> JSONResponse:
    services = _services(request)
    key = _lead_uuid(lead_id)
    allowed, retry = services.review_per_ip.check(_client_ip(request))
    if not allowed:
        raise _rate_limited(retry, "Too many review requests; try again shortly.")
    action, label, edited = _parse(await request.body())

    try:
        async with services.db.connection() as conn:
            if await check_eligibility(conn, key) is None:
                raise ApiError("NOT_FOUND", "Lead not found.", 404)
            async with conn.transaction():
                outcome = await apply_review(
                    conn, key, action=action, reviewer_label=label, edited_fields=edited
                )
    except ReviewNotAllowed as exc:
        raise ApiError("REVIEW_NOT_ALLOWED", exc.message, 409) from exc
    except ReviewConflict as exc:
        raise ApiError(
            "REVIEW_CONFLICT", "This lead was reviewed by another request; reload it.", 409
        ) from exc
    except ReviewFieldError as exc:
        raise ApiError(
            "INVALID_REVIEW_FIELDS", "One or more edited fields are invalid.", 400,
            details={"fields": exc.errors},
        ) from exc  # fmt: skip

    logger.info(
        "lead reviewed",
        extra={"action": action, "version": outcome.review_version, "status": outcome.status},
    )
    background = (
        BackgroundTask(first_webhook_attempt, services, outcome.delivery_id)
        if outcome.delivery_id
        else None
    )
    return JSONResponse(
        {
            "lead_id": outcome.lead_id,
            "status": outcome.status,
            "review_version": outcome.review_version,
            "review_version_id": outcome.review_version_id,
            "changes": outcome.changes,
            "unverified_fields": outcome.unverified_fields,
            "webhook_status": outcome.webhook_status,
            "delivery_id": str(outcome.delivery_id) if outcome.delivery_id else None,
        },
        background=background,
    )


@router.get("/leads/{lead_id}/review-history")
async def get_review_history(lead_id: str, request: Request) -> dict[str, Any]:
    services = _services(request)
    key = _lead_uuid(lead_id)
    async with services.db.connection() as conn:
        cur = await conn.execute("SELECT 1 FROM app.leads WHERE id = %s", (key,))
        if await cur.fetchone() is None:
            raise ApiError("NOT_FOUND", "Lead not found.", 404)
        versions = await review_history(conn, key)
    return {"lead_id": str(key), "review_versions": versions}
