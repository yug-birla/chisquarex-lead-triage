"""Builds the PS ingest response for a lead from persisted state (plan §7.2)."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from app.domain.enrichment import EnrichmentSummary
from app.enrichment.types import EnrichmentIssue


async def load_lead_result(conn: AsyncConnection, lead_id: Any) -> dict[str, Any] | None:
    """PS fields (``lead_id, status, extracted, enrichment, routing_reason``) plus additive
    lifecycle fields. ``extracted`` is the final version: reviewed fields when reviewed."""
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT l.id, l.lead_status, l.processing_status, l.webhook_status, l.routing_reason,"
        " l.current_pipeline_run_id, e.data AS extraction, e.outcome AS extraction_outcome,"
        " rv.final_fields AS reviewed"
        " FROM app.leads l"
        " LEFT JOIN app.extraction_results e ON e.id = l.current_extraction_id"
        " LEFT JOIN app.review_versions rv ON rv.id = l.current_review_version_id"
        " WHERE l.id = %s",
        (lead_id,),
    )
    lead = await cur.fetchone()
    if lead is None:
        return None

    enrichment = EnrichmentSummary()
    if lead["current_pipeline_run_id"] is not None:
        await cur.execute(
            "SELECT check_type, domain_valid, is_free_email, website_live, website_status_code,"
            " website_title, errors FROM app.enrichment_results WHERE pipeline_run_id = %s",
            (lead["current_pipeline_run_id"],),
        )
        values: dict[str, Any] = {"enrichment_errors": []}
        rows = sorted(await cur.fetchall(), key=lambda r: r["check_type"])  # EMAIL before WEB
        for row in rows:
            if row["check_type"] == "EMAIL_DOMAIN":
                values["domain_valid"] = row["domain_valid"]
                values["is_free_email"] = row["is_free_email"]
            else:
                values["website_live"] = row["website_live"]
                values["website_status_code"] = row["website_status_code"]
                values["website_title"] = row["website_title"]
            values["enrichment_errors"].extend(
                EnrichmentIssue(i["check"], i["code"], i["message"]).as_text()
                for i in row["errors"] or []
            )
        enrichment = EnrichmentSummary(**values)

    return {
        "lead_id": str(lead["id"]),
        "status": lead["lead_status"],
        "extracted": lead["reviewed"] or lead["extraction"],
        "enrichment": enrichment.model_dump(),
        "routing_reason": lead["routing_reason"],
        "pipeline_run_id": str(lead["current_pipeline_run_id"])
        if lead["current_pipeline_run_id"]
        else None,
        "processing_status": lead["processing_status"],
        "webhook_status": lead["webhook_status"],
        "extraction_outcome": lead["extraction_outcome"],
    }
