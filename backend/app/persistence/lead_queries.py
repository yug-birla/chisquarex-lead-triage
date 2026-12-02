"""Read-side queries for the dashboard (plan §7.4, §7.7).

Every endpoint uses a fixed number of queries regardless of result size (no N+1). Filters are
always parameterized; search patterns escape LIKE wildcards.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row

LEAD_STATUSES = ("AUTO_QUALIFIED", "NEEDS_REVIEW", "APPROVED", "REJECTED")
SOURCES = ("email", "form", "dm", "transcript")
INTENTS = ("SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN")
PROCESSING_STATUSES = ("PENDING", "PROCESSING", "COMPLETED", "FAILED")
WEBHOOK_STATUSES = ("NOT_REQUIRED", "PENDING", "DELIVERED", "FAILED")
SORTS = {
    "created_at_desc": "l.created_at DESC, l.id DESC",
    "created_at_asc": "l.created_at ASC, l.id ASC",
}
EXPORT_MAX_ROWS = 5000

SUMMARY_FIELDS = (
    "id", "lead_status", "processing_status", "webhook_status", "source", "external_id",
    "contact_name", "email", "company_name", "company_domain", "intent", "urgency", "budget",
    "summary", "confidence_score", "domain_valid", "is_free_email", "website_live",
    "website_status_code", "website_title", "routing_reason", "duplicate_count",
    "created_at", "updated_at",
)  # fmt: skip
SUMMARY_COLUMNS = (
    ", ".join(f"l.{f}" for f in SUMMARY_FIELDS)
    + ", l.current_review_version_id IS NOT NULL AS reviewed"
)
_SUMMARY_KEYS = {*SUMMARY_FIELDS, "reviewed"}


@dataclass(frozen=True)
class LeadFilters:
    status: str | None = None
    source: str | None = None
    intent: str | None = None
    processing_status: str | None = None
    webhook_status: str | None = None
    created_from: datetime | None = None
    created_to: datetime | None = None
    q: str | None = None
    sort: str = "created_at_desc"

    def where(self) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("l.lead_status", self.status),
            ("l.source", self.source),
            ("l.intent", self.intent),
            ("l.processing_status", self.processing_status),
            ("l.webhook_status", self.webhook_status),
        ):
            if value is not None:
                clauses.append(f"{column} = %s")
                params.append(value)
        if self.created_from is not None:
            clauses.append("l.created_at >= %s")
            params.append(self.created_from)
        if self.created_to is not None:
            clauses.append("l.created_at <= %s")
            params.append(self.created_to)
        if self.q:
            pattern = "%" + _escape_like(self.q) + "%"
            clauses.append(
                "(l.contact_name ILIKE %s OR l.email ILIKE %s OR l.company_name ILIKE %s"
                " OR l.company_domain ILIKE %s OR l.id::text ILIKE %s)"
            )
            params.extend([pattern] * 4 + [_escape_like(self.q.lower()) + "%"])
        sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return sql, params


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        elif key in ("confidence_score",) and value is not None:
            out[key] = float(value)
        elif isinstance(value, uuid.UUID):
            out[key] = str(value)
        else:
            out[key] = value
    return out


def summary_row(row: dict[str, Any]) -> dict[str, Any]:
    data = _jsonable(row)
    data["lead_id"] = data.pop("id")
    data["status"] = data.pop("lead_status")
    return data


# ------------------------------------------------------------------------------- list / export


async def list_leads(
    conn: AsyncConnection, filters: LeadFilters, *, page: int, page_size: int
) -> tuple[list[dict[str, Any]], int]:
    where, params = filters.where()
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(f"SELECT count(*) AS n FROM app.leads l{where}", params)  # noqa: S608
    total = (await cur.fetchone())["n"]
    await cur.execute(
        f"SELECT {SUMMARY_COLUMNS} FROM app.leads l{where}"  # noqa: S608
        f" ORDER BY {SORTS[filters.sort]} LIMIT %s OFFSET %s",
        [*params, page_size, (page - 1) * page_size],
    )
    return [summary_row(r) for r in await cur.fetchall()], total


async def export_leads(conn: AsyncConnection, filters: LeadFilters) -> list[dict[str, Any]]:
    where, params = filters.where()
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        f"SELECT {SUMMARY_COLUMNS} FROM app.leads l{where}"  # noqa: S608
        f" ORDER BY {SORTS[filters.sort]} LIMIT %s",
        [*params, EXPORT_MAX_ROWS],
    )
    return [summary_row(r) for r in await cur.fetchall()]


# ------------------------------------------------------------------------------- overview


async def overview(conn: AsyncConnection) -> dict[str, Any]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT count(*) AS total,"
        " count(*) FILTER (WHERE lead_status = 'AUTO_QUALIFIED') AS auto_qualified,"
        " count(*) FILTER (WHERE lead_status = 'NEEDS_REVIEW') AS needs_review,"
        " count(*) FILTER (WHERE lead_status = 'APPROVED') AS approved,"
        " count(*) FILTER (WHERE lead_status = 'REJECTED') AS rejected,"
        " count(*) FILTER (WHERE processing_status IN ('PENDING', 'PROCESSING')) AS processing,"
        " count(*) FILTER (WHERE processing_status = 'FAILED') AS processing_failed,"
        " coalesce(sum(duplicate_count), 0)::int AS duplicate_submissions"
        " FROM app.leads"
    )
    counts = await cur.fetchone()

    await cur.execute("SELECT source, count(*) AS n FROM app.leads GROUP BY source")
    by_source = {s: 0 for s in SOURCES} | {r["source"]: r["n"] for r in await cur.fetchall()}

    await cur.execute("SELECT status, count(*) AS n FROM app.webhook_deliveries GROUP BY status")
    webhook = {"pending": 0, "delivered": 0, "failed": 0}
    for row in await cur.fetchall():
        webhook[row["status"].lower()] = row["n"]

    await cur.execute(
        f"SELECT {SUMMARY_COLUMNS} FROM app.leads l ORDER BY l.created_at DESC LIMIT 6"  # noqa: S608
    )
    recent_leads = [summary_row(r) for r in await cur.fetchall()]

    await cur.execute(
        "SELECT id, filename, status, total_rows, valid_rows, invalid_rows, completed_rows,"
        " failed_rows, created_at, completed_at FROM app.batches ORDER BY created_at DESC LIMIT 5"
    )
    recent_batches = [_jsonable(r) for r in await cur.fetchall()]

    await cur.execute(
        "SELECT id, occurred_at, event_type, stage, outcome, lead_id, batch_id, metadata"
        " FROM app.audit_events"
        " WHERE event_type IN ('PIPELINE_ERROR', 'PIPELINE_UNRECOVERABLE')"
        " OR outcome IN ('FAILED', 'ERROR')"
        " ORDER BY id DESC LIMIT 10"
    )
    recent_failures = [_jsonable(r) for r in await cur.fetchall()]

    return {
        "counts": dict(counts),
        "by_source": by_source,
        "webhook": webhook,
        "recent_leads": recent_leads,
        "recent_batches": recent_batches,
        "recent_failures": recent_failures,
    }


# ------------------------------------------------------------------------------- detail / trace


async def lead_detail(conn: AsyncConnection, lead_id: Any) -> dict[str, Any] | None:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        f"SELECT {SUMMARY_COLUMNS}, l.routing_rules, l.current_pipeline_run_id,"  # noqa: S608
        " e.data AS ai_extraction, e.outcome AS extraction_outcome, e.provider, e.model,"
        " e.normalizations, e.validation_errors, e.created_at AS extracted_at,"
        " rv.final_fields AS reviewed_fields,"
        " r.trigger AS run_trigger, r.status AS run_status, r.current_stage AS run_stage,"
        " r.started_at AS run_started_at, r.finished_at AS run_finished_at,"
        " r.error_code AS run_error_code,"
        " (SELECT count(*) FROM app.submissions s WHERE s.lead_id = l.id) AS submission_count,"
        " (SELECT s.raw_text FROM app.submissions s WHERE s.lead_id = l.id"
        "   ORDER BY s.received_at LIMIT 1) AS raw_text,"
        " (SELECT s.channel FROM app.submissions s WHERE s.lead_id = l.id"
        "   ORDER BY s.received_at LIMIT 1) AS channel"
        " FROM app.leads l"
        " LEFT JOIN app.extraction_results e ON e.id = l.current_extraction_id"
        " LEFT JOIN app.review_versions rv ON rv.id = l.current_review_version_id"
        " LEFT JOIN app.pipeline_runs r ON r.id = l.current_pipeline_run_id"
        " WHERE l.id = %s",
        (lead_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return None

    checks: list[dict[str, Any]] = []
    if row["current_pipeline_run_id"] is not None:
        await cur.execute(
            "SELECT check_type, status, target, domain_valid, is_free_email, mx_hosts,"
            " website_live, website_status_code, website_title, final_url, errors, duration_ms,"
            " created_at FROM app.enrichment_results WHERE pipeline_run_id = %s"
            " ORDER BY check_type",
            (row["current_pipeline_run_id"],),
        )
        checks = [_jsonable(r) for r in await cur.fetchall()]

    await cur.execute(
        "SELECT id, event_type, status, attempt_count, last_status_code, last_error_code,"
        " created_at, delivered_at FROM app.webhook_deliveries WHERE lead_id = %s"
        " ORDER BY created_at DESC LIMIT 1",
        (lead_id,),
    )
    delivery = await cur.fetchone()

    await cur.execute(
        "SELECT id, version, action, reviewer_label, changes, previous_lead_status, created_at"
        " FROM app.review_versions WHERE lead_id = %s ORDER BY version DESC LIMIT 1",
        (lead_id,),
    )
    review = await cur.fetchone()

    data = _jsonable(row)
    email = next((c for c in checks if c["check_type"] == "EMAIL_DOMAIN"), {})
    website = next((c for c in checks if c["check_type"] == "WEBSITE"), {})
    errors = [
        f"{i['check']}: {i['code']} - {i['message']}" for c in checks for i in c["errors"] or []
    ]
    return {
        **summary_row({k: row[k] for k in row if k in _SUMMARY_KEYS}),
        "raw_text": data["raw_text"],
        "channel": data["channel"],
        "submission_count": data["submission_count"],
        "extracted": data["reviewed_fields"] or data["ai_extraction"],
        "original_extraction": data["ai_extraction"],
        "reviewed": data["reviewed_fields"] is not None,
        "enrichment": {
            "domain_valid": email.get("domain_valid"),
            "is_free_email": email.get("is_free_email"),
            "website_live": website.get("website_live"),
            "website_status_code": website.get("website_status_code"),
            "website_title": website.get("website_title"),
            "enrichment_errors": errors,
        },
        "enrichment_checks": checks,
        "routing_rules": data["routing_rules"],
        "processing": {
            "pipeline_run_id": data["current_pipeline_run_id"]
            and str(data["current_pipeline_run_id"]),
            "trigger": data["run_trigger"],
            "run_status": data["run_status"],
            "stage": data["run_stage"],
            "started_at": data["run_started_at"],
            "finished_at": data["run_finished_at"],
            "error_code": data["run_error_code"],
            "extraction_outcome": data["extraction_outcome"],
            "provider": data["provider"],
            "model": data["model"],
            "extracted_at": data["extracted_at"],
            "normalizations": data["normalizations"] or [],
            "validation_errors": data["validation_errors"] or [],
        },
        "latest_delivery": _jsonable(delivery) if delivery else None,
        "latest_review": _jsonable(review) if review else None,
        "reviewable": row["lead_status"] == "NEEDS_REVIEW"
        and row["processing_status"] in ("COMPLETED", "FAILED"),
    }


async def lead_trace(conn: AsyncConnection, lead_id: Any) -> dict[str, Any] | None:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT id, lead_status, processing_status, webhook_status, created_at"
        " FROM app.leads WHERE id = %s",
        (lead_id,),
    )
    lead = await cur.fetchone()
    if lead is None:
        return None

    async def rows(sql: str, params: tuple) -> list[dict[str, Any]]:
        await cur.execute(sql, params)
        return [_jsonable(r) for r in await cur.fetchall()]

    submissions = await rows(
        "SELECT id, source, external_id, channel, is_duplicate, duplicate_match_reason,"
        " dedupe_conflict, request_id, received_at FROM app.submissions WHERE lead_id = %s"
        " ORDER BY received_at",
        (lead_id,),
    )
    runs = await rows(
        "SELECT id, submission_id, trigger, status, current_stage, extraction_outcome,"
        " correlation_id, error_code, error_message, started_at, finished_at"
        " FROM app.pipeline_runs WHERE lead_id = %s ORDER BY started_at",
        (lead_id,),
    )
    run_ids = [r["id"] for r in runs]
    llm_calls = await rows(
        "SELECT pipeline_run_id, provider, model, credential_alias, attempt_no, outcome,"
        " http_status, latency_ms, prompt_tokens, completion_tokens, error_message, created_at"
        " FROM app.llm_call_logs WHERE pipeline_run_id = ANY(%s::uuid[])"
        " ORDER BY created_at, attempt_no",
        (run_ids,),
    )
    extractions = await rows(
        "SELECT id, pipeline_run_id, provider, model, outcome, data, normalizations,"
        " validation_errors, created_at FROM app.extraction_results"
        " WHERE pipeline_run_id = ANY(%s::uuid[])",
        (run_ids,),
    )
    checks = await rows(
        "SELECT pipeline_run_id, check_type, status, target, domain_valid, is_free_email,"
        " mx_hosts, website_live, website_status_code, website_title, final_url, errors,"
        " duration_ms, created_at FROM app.enrichment_results"
        " WHERE pipeline_run_id = ANY(%s::uuid[]) ORDER BY created_at, check_type",
        (run_ids,),
    )
    reviews = await rows(
        "SELECT id, version, action, reviewer_label, changes, previous_lead_status, created_at"
        " FROM app.review_versions WHERE lead_id = %s ORDER BY version",
        (lead_id,),
    )
    deliveries = await rows(
        "SELECT id, event_type, status, attempt_count, next_attempt_at, last_status_code,"
        " last_error_code, created_at, delivered_at FROM app.webhook_deliveries"
        " WHERE lead_id = %s ORDER BY created_at",
        (lead_id,),
    )
    attempts = await rows(
        "SELECT delivery_id, attempt_no, trigger, destination_redacted, adapter, status_code,"
        " response_excerpt, error_code, error_message, duration_ms, started_at"
        " FROM app.webhook_attempts WHERE delivery_id = ANY(%s::uuid[])"
        " ORDER BY started_at, attempt_no",
        ([d["id"] for d in deliveries],),
    )
    events = await rows(
        "SELECT id, occurred_at, event_type, stage, outcome, pipeline_run_id, entity_id,"
        " correlation_id, request_id, metadata FROM app.audit_events WHERE lead_id = %s"
        " ORDER BY id",
        (lead_id,),
    )

    run_views = [
        {
            **run,
            "llm_calls": [c for c in llm_calls if c["pipeline_run_id"] == run["id"]],
            "extraction": next((e for e in extractions if e["pipeline_run_id"] == run["id"]), None),
            "enrichment_checks": [c for c in checks if c["pipeline_run_id"] == run["id"]],
        }
        for run in runs
    ]
    delivery_views = [
        {**d, "attempts": [a for a in attempts if a["delivery_id"] == d["id"]]} for d in deliveries
    ]
    return {
        "lead": summary_row({**lead}),
        "submissions": submissions,
        "pipeline_runs": run_views,
        "review_versions": reviews,
        "webhook_deliveries": delivery_views,
        "audit_events": events,
    }
