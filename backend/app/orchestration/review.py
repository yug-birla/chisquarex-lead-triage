"""Human review transaction (plan §6.2.3, §7.5, AD-12).

One transaction: conditional status update (row lock), append-only ``review_versions`` insert,
canonical lead fields, audit events and — on approval — the ``lead.approved`` webhook delivery
and its ``DELIVER_WEBHOOK`` job. The original AI extraction (``extraction_results``) and the
pipeline's enrichment evidence (``enrichment_results``) are never modified.

Concurrency: the conditional ``UPDATE … WHERE lead_status = 'NEEDS_REVIEW'`` takes the row
lock. A concurrent reviewer blocks on it and then re-evaluates the predicate against the
committed row, matches zero rows and gets ``REVIEW_CONFLICT``. Exactly one review wins, so
there is at most one approval and one delivery.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.domain.review import ReviewedFields, apply_edits
from app.observability.audit import write_audit
from app.orchestration.lead_view import load_lead_result
from app.orchestration.pipeline import DELIVERY_MAX_ATTEMPTS
from app.webhooks.payload import approved_idempotency_key, build_payload

logger = logging.getLogger(__name__)

REVIEWABLE_PROCESSING = ("COMPLETED", "FAILED")
NEW_STATUS = {"APPROVE": "APPROVED", "REJECT": "REJECTED"}


class ReviewNotAllowed(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ReviewConflict(Exception):
    pass


@dataclass(frozen=True)
class ReviewOutcome:
    lead_id: str
    status: str
    review_version: int
    review_version_id: str
    changes: list[dict[str, Any]]
    unverified_fields: list[str]
    webhook_status: str
    delivery_id: Any | None


async def check_eligibility(conn: AsyncConnection, lead_id: Any) -> dict[str, Any] | None:
    """Read-only pre-check. Returns None if the lead does not exist; raises ReviewNotAllowed."""
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT lead_status, processing_status FROM app.leads WHERE id = %s", (lead_id,)
    )
    row = await cur.fetchone()
    if row is None:
        return None
    status, processing = row["lead_status"], row["processing_status"]
    if status != "NEEDS_REVIEW" or processing not in REVIEWABLE_PROCESSING:
        raise ReviewNotAllowed(
            f"Only NEEDS_REVIEW leads with completed or failed processing can be reviewed "
            f"(lead_status={row['lead_status']}, processing_status={row['processing_status']})."
        )
    return row


async def _base_fields(conn: AsyncConnection, lead_id: Any) -> tuple[dict[str, Any], Any]:
    """Current final fields (latest review, else the AI extraction) and the AI extraction id."""
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT l.current_extraction_id, e.data AS ai, rv.final_fields AS reviewed,"
        " l.contact_name, l.email, l.company_name, l.company_domain, l.intent, l.urgency,"
        " l.budget, l.summary, l.confidence_score"
        " FROM app.leads l"
        " LEFT JOIN app.extraction_results e ON e.id = l.current_extraction_id"
        " LEFT JOIN app.review_versions rv ON rv.id = l.current_review_version_id"
        " WHERE l.id = %s",
        (lead_id,),
    )
    row = await cur.fetchone()
    base = row["reviewed"] or row["ai"]
    if base is None:  # C-05 last resort before any extraction was stored
        base = {
            "contact_name": row["contact_name"],
            "email": row["email"],
            "company_name": row["company_name"],
            "company_domain": row["company_domain"],
            "intent": row["intent"] or "UNKNOWN",
            "urgency": row["urgency"] or "LOW",
            "budget": row["budget"],
            "summary": row["summary"] or "No AI extraction is available; reviewed manually.",
            "confidence_score": float(row["confidence_score"] or 0.0),
            "missing_fields": [],
        }
    return dict(base), row["current_extraction_id"]


async def apply_review(
    conn: AsyncConnection,
    lead_id: Any,
    *,
    action: str,
    reviewer_label: str,
    edited_fields: dict[str, Any] | None,
) -> ReviewOutcome:
    """Run inside the caller's transaction. Raises ReviewFieldError / ReviewConflict."""
    new_status = NEW_STATUS[action]
    approve = action == "APPROVE"

    cur = await conn.execute(
        "UPDATE app.leads SET lead_status = %s WHERE id = %s AND lead_status = 'NEEDS_REVIEW'"
        " AND processing_status = ANY(%s) RETURNING lead_status",
        (new_status, lead_id, list(REVIEWABLE_PROCESSING)),
    )
    if await cur.fetchone() is None:
        raise ReviewConflict()

    base, extraction_id = await _base_fields(conn, lead_id)
    reviewed: ReviewedFields = apply_edits(base, edited_fields)  # raises -> rollback
    final = reviewed.final

    cur = await conn.execute(
        "INSERT INTO app.review_versions (lead_id, version, action, reviewer_label,"
        " base_extraction_id, final_fields, changes, previous_lead_status)"
        " SELECT %s, COALESCE(max(version), 0) + 1, %s, %s, %s, %s, %s, 'NEEDS_REVIEW'"
        " FROM app.review_versions WHERE lead_id = %s"
        " RETURNING id, version, created_at",
        (lead_id, action, reviewer_label, extraction_id, Jsonb(final),
         Jsonb(reviewed.changes), lead_id),
    )  # fmt: skip
    version_id, version, reviewed_at = await cur.fetchone()

    await conn.execute(
        "UPDATE app.leads SET current_review_version_id = %s, contact_name = %s, email = %s,"
        " company_name = %s, company_domain = %s, intent = %s, urgency = %s, budget = %s,"
        " summary = %s, webhook_status = %s WHERE id = %s",
        (version_id, final["contact_name"], final["email"], final["company_name"],
         final["company_domain"], final["intent"], final["urgency"], final["budget"],
         final["summary"], "PENDING" if approve else "NOT_REQUIRED", lead_id),
    )  # fmt: skip
    await write_audit(
        conn,
        "LEAD_REVIEWED",
        entity_type="review_version",
        entity_id=version_id,
        lead_id=lead_id,
        stage="REVIEW",
        outcome=new_status,
        metadata={
            "action": action,
            "version": version,
            "reviewer_label": reviewer_label,
            "previous_lead_status": "NEEDS_REVIEW",
            "changed_fields": reviewed.changed_fields,
            "unverified_fields": reviewed.unverified_fields,
        },
    )

    delivery_id = None
    if approve:
        delivery_id = await _create_approved_delivery(
            conn,
            lead_id=lead_id,
            version_id=version_id,
            final=final,
            review={
                "version": version,
                "reviewer_label": reviewer_label,
                "reviewed_at": reviewed_at.isoformat(),
                "changed_fields": reviewed.changed_fields,
                "unverified_fields": reviewed.unverified_fields,
            },
        )

    return ReviewOutcome(
        lead_id=str(lead_id),
        status=new_status,
        review_version=version,
        review_version_id=str(version_id),
        changes=reviewed.changes,
        unverified_fields=reviewed.unverified_fields,
        webhook_status="PENDING" if approve else "NOT_REQUIRED",
        delivery_id=delivery_id,
    )


async def _create_approved_delivery(
    conn: AsyncConnection,
    *,
    lead_id: Any,
    version_id: Any,
    final: dict[str, Any],
    review: dict[str, Any],
) -> Any:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT l.source, l.external_id, l.routing_reason,"
        " (SELECT s.raw_text FROM app.submissions s WHERE s.lead_id = l.id"
        "   ORDER BY s.received_at LIMIT 1) AS raw_text"
        " FROM app.leads l WHERE l.id = %s",
        (lead_id,),
    )
    lead = await cur.fetchone()
    # Enrichment evidence is the pipeline run's, unchanged; corrected fields are flagged
    # in review.unverified_fields so the receiver never mistakes them for verified values.
    view = await load_lead_result(conn, lead_id)
    enrichment = view["enrichment"] if view else {}

    cur = await conn.execute("SELECT gen_random_uuid()")
    delivery_id = (await cur.fetchone())[0]
    payload = build_payload(
        delivery_id=str(delivery_id),
        event_type="lead.approved",
        occurred_at=datetime.now(UTC),
        lead_id=str(lead_id),
        status="APPROVED",
        source=lead["source"],
        external_id=lead["external_id"],
        raw_text=lead["raw_text"] or "",
        extracted=final,
        enrichment=enrichment,
        routing_reason=lead["routing_reason"] or "",
        review=review,
    )
    await conn.execute(
        "INSERT INTO app.webhook_deliveries (id, lead_id, event_type, review_version_id, payload,"
        " idempotency_key) VALUES (%s, %s, 'lead.approved', %s, %s, %s)",
        (delivery_id, lead_id, version_id, Jsonb(payload),
         approved_idempotency_key(str(lead_id), str(version_id))),
    )  # fmt: skip
    await conn.execute(
        "INSERT INTO app.job_queue (job_type, delivery_id, max_attempts, idempotency_key)"
        " VALUES ('DELIVER_WEBHOOK', %s, %s, %s)",
        (delivery_id, DELIVERY_MAX_ATTEMPTS, f"deliver:{delivery_id}"),
    )
    await write_audit(
        conn,
        "WEBHOOK_DELIVERY_CREATED",
        entity_type="webhook_delivery",
        entity_id=delivery_id,
        lead_id=lead_id,
        stage="REVIEW",
        outcome="PENDING",
        metadata={"event_type": "lead.approved", "review_version_id": str(version_id)},
    )
    return delivery_id


async def review_history(conn: AsyncConnection, lead_id: Any) -> list[dict[str, Any]]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT rv.id, rv.version, rv.action, rv.reviewer_label, rv.base_extraction_id,"
        " rv.final_fields, rv.changes, rv.previous_lead_status, rv.created_at,"
        " d.id AS delivery_id, d.status AS delivery_status"
        " FROM app.review_versions rv"
        " LEFT JOIN app.webhook_deliveries d ON d.review_version_id = rv.id"
        " WHERE rv.lead_id = %s ORDER BY rv.version DESC",
        (lead_id,),
    )
    out = []
    for r in await cur.fetchall():
        out.append(
            {
                "id": str(r["id"]),
                "version": r["version"],
                "action": r["action"],
                "reviewer_label": r["reviewer_label"],
                "base_extraction_id": r["base_extraction_id"] and str(r["base_extraction_id"]),
                "final_fields": r["final_fields"],
                "changes": r["changes"],
                "previous_lead_status": r["previous_lead_status"],
                "created_at": r["created_at"].isoformat(),
                "delivery_id": r["delivery_id"] and str(r["delivery_id"]),
                "delivery_status": r["delivery_status"],
            }
        )
    return out
