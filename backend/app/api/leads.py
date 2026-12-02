"""Lead read APIs: overview, list, detail, trace and filtered CSV export (plan §7.4, §7.7)."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, date, datetime, time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.api.errors import ApiError
from app.observability.timeline import build_timeline
from app.persistence import lead_queries as q

router = APIRouter(prefix="/api", tags=["leads"])

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 25
MAX_QUERY_CHARS = 100
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

EXPORT_COLUMNS = (
    "lead_id", "created_at", "status", "processing_status", "webhook_status", "source",
    "external_id", "contact_name", "email", "company_name", "company_domain", "intent",
    "urgency", "budget", "confidence_score", "domain_valid", "is_free_email", "website_live",
    "website_status_code", "website_title", "routing_reason", "summary", "reviewed",
    "duplicate_count",
)  # fmt: skip


def _db(request: Request):
    db = request.app.state.db
    if db is None:
        raise ApiError("SERVICE_UNAVAILABLE", "Lead storage is not configured.", 503)
    return db


def _invalid(field: str, message: str) -> ApiError:
    return ApiError("INVALID_FILTER", message, 400, details={"field": field})


def _choice(params, name: str, allowed: tuple[str, ...], *, upper: bool) -> str | None:
    value = params.get(name)
    if value is None or value == "" or value.upper() == "ALL":
        return None
    value = value.upper() if upper else value.lower()
    if value not in allowed:
        raise _invalid(name, f"{name} must be one of: {', '.join(allowed)}.")
    return value


def _timestamp(params, name: str, *, end_of_day: bool) -> datetime | None:
    value = params.get(name)
    if not value:
        return None
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            return datetime.combine(day, time.max if end_of_day else time.min, tzinfo=UTC)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _invalid(name, f"{name} must be an ISO-8601 date or datetime.") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _int(params, name: str, default: int, low: int, high: int | None) -> int:
    value = params.get(name)
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except ValueError as exc:
        raise _invalid(name, f"{name} must be an integer.") from exc
    if number < low or (high is not None and number > high):
        bound = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise _invalid(name, f"{name} must be {bound}.")
    return number


def parse_filters(request: Request) -> q.LeadFilters:
    params = request.query_params
    text = (params.get("q") or "").strip()
    if len(text) > MAX_QUERY_CHARS:
        raise _invalid("q", f"q must be at most {MAX_QUERY_CHARS} characters.")
    sort = params.get("sort") or "created_at_desc"
    if sort not in q.SORTS:
        raise _invalid("sort", f"sort must be one of: {', '.join(q.SORTS)}.")
    created_from = _timestamp(params, "created_from", end_of_day=False)
    created_to = _timestamp(params, "created_to", end_of_day=True)
    if created_from and created_to and created_from > created_to:
        raise _invalid("created_from", "created_from must not be after created_to.")
    return q.LeadFilters(
        status=_choice(params, "status", q.LEAD_STATUSES, upper=True),
        source=_choice(params, "source", q.SOURCES, upper=False),
        intent=_choice(params, "intent", q.INTENTS, upper=True),
        processing_status=_choice(params, "processing_status", q.PROCESSING_STATUSES, upper=True),
        webhook_status=_choice(params, "webhook_status", q.WEBHOOK_STATUSES, upper=True),
        created_from=created_from,
        created_to=created_to,
        q=text or None,
        sort=sort,
    )


def _lead_uuid(lead_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(lead_id)
    except ValueError as exc:
        raise ApiError("NOT_FOUND", "Lead not found.", 404) from exc


# ------------------------------------------------------------------------------- endpoints


@router.get("/overview")
async def get_overview(request: Request) -> dict[str, Any]:
    async with _db(request).connection() as conn:
        return await q.overview(conn)


@router.get("/leads")
async def get_leads(request: Request) -> dict[str, Any]:
    filters = parse_filters(request)
    page = _int(request.query_params, "page", 1, 1, None)
    page_size = _int(request.query_params, "page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    async with _db(request).connection() as conn:
        items, total = await q.list_leads(conn, filters, page=page, page_size=page_size)
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": max(1, -(-total // page_size)),
    }


def csv_safe(value: Any) -> str:
    """Neutralize spreadsheet formula injection (blueprint §15.2)."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(FORMULA_PREFIXES):
        return "'" + text
    return text


@router.get("/leads/export", response_class=Response)
async def export_leads(request: Request) -> Response:
    filters = parse_filters(request)
    async with _db(request).connection() as conn:
        rows = await q.export_leads(conn, filters)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(EXPORT_COLUMNS)
    for row in rows:
        writer.writerow([csv_safe(row.get(column)) for column in EXPORT_COLUMNS])
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="leads-{stamp}.csv"',
            "X-Export-Row-Count": str(len(rows)),
            "X-Export-Truncated": "true" if len(rows) >= q.EXPORT_MAX_ROWS else "false",
            "Cache-Control": "no-store",
        },
    )


@router.get("/leads/{lead_id}")
async def get_lead(lead_id: str, request: Request) -> dict[str, Any]:
    async with _db(request).connection() as conn:
        detail = await q.lead_detail(conn, _lead_uuid(lead_id))
    if detail is None:
        raise ApiError("NOT_FOUND", "Lead not found.", 404)
    return detail


@router.get("/leads/{lead_id}/trace")
async def get_trace(lead_id: str, request: Request) -> dict[str, Any]:
    async with _db(request).connection() as conn:
        trace = await q.lead_trace(conn, _lead_uuid(lead_id))
    if trace is None:
        raise ApiError("NOT_FOUND", "Lead not found.", 404)
    return {**trace, "timeline": build_timeline(trace)}
