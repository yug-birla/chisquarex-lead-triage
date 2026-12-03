"""Pipeline Orchestrator (blueprint §5.3, plan §13.2).

Stages: EXTRACTION -> ENRICHMENT -> TRIAGE/FINALIZE. Each stage persists its result before the
next starts (checkpoint), so a resumed run reuses stored outputs instead of repeating LLM,
DNS or HTTP calls (AD-24). No database connection is held during external calls.

The orchestrator coordinates the already-tested components; it contains no extraction,
enrichment or routing rules of its own.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.domain.extraction import (
    ExtractionV1,
    NormalizedExtraction,
    Signals,
)
from app.enrichment.coordinator import EnrichmentCoordinator, EnrichmentOutcome
from app.enrichment.types import EmailDomainResult, EnrichmentIssue, WebsiteResult
from app.llm.gateway import ExtractionOutcome
from app.observability.audit import write_audit
from app.persistence.db import Database
from app.triage import triage
from app.webhooks.payload import build_payload, qualified_idempotency_key

logger = logging.getLogger(__name__)

DELIVERY_MAX_ATTEMPTS = 4


class Extractor(Protocol):
    async def extract(self, raw_text: str, *, budget_s: float) -> ExtractionOutcome: ...


@dataclass(frozen=True)
class RunResult:
    lead_id: Any
    pipeline_run_id: Any
    lead_status: str
    delivery_id: Any | None


class PipelineOrchestrator:
    def __init__(
        self, db: Database, extractor: Extractor, enrichment: EnrichmentCoordinator
    ) -> None:
        self._db = db
        self._extractor = extractor
        self._enrichment = enrichment

    async def run(self, pipeline_run_id: Any, *, llm_budget_s: float) -> RunResult:
        async with self._db.connection() as conn:
            context = await _load_run(conn, pipeline_run_id)
            await conn.execute(
                "UPDATE app.pipeline_runs SET status = 'PROCESSING' WHERE id = %s"
                " AND status IN ('PENDING', 'PROCESSING')",
                (pipeline_run_id,),
            )
            await conn.execute(
                "UPDATE app.leads SET processing_status = 'PROCESSING'"
                " WHERE id = %s AND current_pipeline_run_id = %s",
                (context["lead_id"], pipeline_run_id),
            )
            stored_extraction = await _load_extraction(conn, pipeline_run_id)

        correlation_id = context["correlation_id"]
        raw_text = context["raw_text"]

        # ---------------------------------------------------------------- extraction
        if stored_extraction is not None:
            extraction_id, normalized = stored_extraction
        else:
            outcome = await self._extractor.extract(raw_text, budget_s=llm_budget_s)
            async with self._db.connection() as conn, conn.transaction():
                extraction_id = await _persist_extraction(conn, pipeline_run_id, outcome)
                await write_audit(
                    conn,
                    "EXTRACTION_COMPLETED",
                    entity_type="pipeline_run",
                    entity_id=pipeline_run_id,
                    lead_id=context["lead_id"],
                    pipeline_run_id=pipeline_run_id,
                    stage="EXTRACTION",
                    outcome=outcome.result.outcome,
                    correlation_id=correlation_id,
                    metadata={
                        "provider": outcome.provider,
                        "model": outcome.model,
                        "calls": len([c for c in outcome.calls if c.outcome != "SKIPPED_COOLDOWN"]),
                        "normalizations": [n.code for n in outcome.result.normalizations],
                    },
                )
            normalized = outcome.result

        # ---------------------------------------------------------------- enrichment
        async with self._db.connection() as conn:
            stored_email, stored_website = await _load_enrichment(conn, pipeline_run_id)
        enrichment = await self._enrichment.enrich(
            normalized.extraction, reuse_email=stored_email, reuse_website=stored_website
        )
        async with self._db.connection() as conn, conn.transaction():
            if stored_email is None:
                await _persist_email_check(conn, pipeline_run_id, enrichment.email)
            if stored_website is None:
                await _persist_website_check(conn, pipeline_run_id, enrichment.website)
            await conn.execute(
                "UPDATE app.pipeline_runs SET current_stage = 'TRIAGE' WHERE id = %s",
                (pipeline_run_id,),
            )
            if stored_email is None or stored_website is None:
                await write_audit(
                    conn,
                    "ENRICHMENT_COMPLETED",
                    entity_type="pipeline_run",
                    entity_id=pipeline_run_id,
                    lead_id=context["lead_id"],
                    pipeline_run_id=pipeline_run_id,
                    stage="ENRICHMENT",
                    outcome=f"email={enrichment.email.status},website={enrichment.website.status}",
                    correlation_id=correlation_id,
                    metadata={"errors": enrichment.summary.enrichment_errors},
                )

        # ---------------------------------------------------------------- triage + finalize
        decision = triage(
            raw_text=raw_text,
            extraction=normalized.extraction,
            signals=normalized.signals,
            outcome=normalized.outcome,
            enrichment=enrichment.summary,
        )
        async with self._db.connection() as conn, conn.transaction():
            delivery_id = await _finalize(
                conn,
                context=context,
                pipeline_run_id=pipeline_run_id,
                extraction_id=extraction_id,
                normalized=normalized,
                enrichment=enrichment,
                status=decision.status,
                reason=decision.reason,
                rules=decision.rules_as_json(),
            )
        return RunResult(context["lead_id"], pipeline_run_id, decision.status, delivery_id)


# ------------------------------------------------------------------------------- persistence


async def _load_run(conn: AsyncConnection, run_id: Any) -> dict[str, Any]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT r.id, r.lead_id, r.submission_id, r.correlation_id, s.raw_text, s.source,"
        " s.external_id FROM app.pipeline_runs r JOIN app.submissions s ON s.id = r.submission_id"
        " WHERE r.id = %s",
        (run_id,),
    )
    row = await cur.fetchone()
    if row is None:
        raise LookupError(f"pipeline run {run_id} not found")
    return row


async def _load_extraction(
    conn: AsyncConnection, run_id: Any
) -> tuple[Any, NormalizedExtraction] | None:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT id, outcome, data, signals FROM app.extraction_results WHERE pipeline_run_id = %s",
        (run_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    signals = Signals(**row["signals"]) if row["signals"] else None
    return row["id"], NormalizedExtraction(
        extraction=ExtractionV1.model_validate(row["data"]),
        signals=signals,
        outcome=row["outcome"],
    )


async def _persist_extraction(
    conn: AsyncConnection, run_id: Any, outcome: ExtractionOutcome
) -> Any:
    for call in outcome.calls:
        await conn.execute(
            "INSERT INTO app.llm_call_logs (pipeline_run_id, provider, model, credential_alias,"
            " attempt_no, outcome, http_status, latency_ms, prompt_tokens, completion_tokens,"
            " error_message) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (run_id, call.provider, call.model, call.credential_alias, call.attempt_no,
             call.outcome, call.http_status, call.latency_ms, call.prompt_tokens,
             call.completion_tokens, call.error_message),
        )  # fmt: skip
    result = outcome.result
    cur = await conn.execute(
        "INSERT INTO app.extraction_results (pipeline_run_id, provider, model, credential_alias,"
        " outcome, data, signals, normalizations, validation_errors, raw_output_excerpt)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            run_id,
            outcome.provider,
            outcome.model,
            outcome.credential_alias,
            result.outcome,
            Jsonb(result.extraction.model_dump()),
            Jsonb(result.signals.model_dump() if result.signals else {}),
            Jsonb([n.as_dict() for n in result.normalizations]),
            Jsonb(outcome.validation_errors),
            outcome.raw_output_excerpt,
        ),
    )
    extraction_id = (await cur.fetchone())[0]
    await conn.execute(
        "UPDATE app.pipeline_runs SET current_stage = 'ENRICHMENT', extraction_outcome = %s"
        " WHERE id = %s",
        (result.outcome, run_id),
    )
    return extraction_id


def _issues_from_json(items: list[dict[str, str]]) -> list[EnrichmentIssue]:
    return [EnrichmentIssue(i["check"], i["code"], i["message"]) for i in items or []]


async def _load_enrichment(
    conn: AsyncConnection, run_id: Any
) -> tuple[EmailDomainResult | None, WebsiteResult | None]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute("SELECT * FROM app.enrichment_results WHERE pipeline_run_id = %s", (run_id,))
    email = website = None
    for row in await cur.fetchall():
        if row["check_type"] == "EMAIL_DOMAIN":
            email = EmailDomainResult(
                status=row["status"],
                domain=row["target"],
                domain_valid=row["domain_valid"],
                is_free_email=row["is_free_email"],
                mx_hosts=row["mx_hosts"] or [],
                issues=_issues_from_json(row["errors"]),
                duration_ms=row["duration_ms"] or 0,
            )
        else:
            website = WebsiteResult(
                status=row["status"],
                domain=row["target"],
                website_live=row["website_live"],
                status_code=row["website_status_code"],
                title=row["website_title"],
                final_url=row["final_url"],
                issues=_issues_from_json(row["errors"]),
                duration_ms=row["duration_ms"] or 0,
            )
    return email, website


async def _persist_email_check(conn: AsyncConnection, run_id: Any, r: EmailDomainResult) -> None:
    await conn.execute(
        "INSERT INTO app.enrichment_results (pipeline_run_id, check_type, status, target,"
        " domain_valid, is_free_email, mx_hosts, errors, duration_ms)"
        " VALUES (%s, 'EMAIL_DOMAIN', %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (pipeline_run_id, check_type) DO NOTHING",
        (run_id, r.status, r.domain, r.domain_valid, r.is_free_email, Jsonb(r.mx_hosts),
         Jsonb([i.as_dict() for i in r.issues]), r.duration_ms),
    )  # fmt: skip


async def _persist_website_check(conn: AsyncConnection, run_id: Any, r: WebsiteResult) -> None:
    await conn.execute(
        "INSERT INTO app.enrichment_results (pipeline_run_id, check_type, status, target,"
        " website_live, website_status_code, website_title, final_url, errors, duration_ms)"
        " VALUES (%s, 'WEBSITE', %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (pipeline_run_id, check_type) DO NOTHING",
        (run_id, r.status, r.domain, r.website_live, r.status_code, r.title, r.final_url,
         Jsonb([i.as_dict() for i in r.issues]), r.duration_ms),
    )  # fmt: skip


async def _finalize(
    conn: AsyncConnection,
    *,
    context: dict[str, Any],
    pipeline_run_id: Any,
    extraction_id: Any,
    normalized: NormalizedExtraction,
    enrichment: EnrichmentOutcome,
    status: str,
    reason: str,
    rules: list[dict[str, Any]],
) -> Any | None:
    """Status transition + (for AUTO_QUALIFIED) durable webhook delivery and job, atomically.

    Conditional on the run still being the lead's current, unfinished run, so a repeated
    finalize (crash after commit, duplicate worker) is a no-op.
    """
    ext = normalized.extraction
    summary = enrichment.summary
    qualified = status == "AUTO_QUALIFIED"
    cur = await conn.execute(
        "UPDATE app.leads SET lead_status = %s, processing_status = 'COMPLETED',"
        " webhook_status = %s, current_extraction_id = %s, routing_reason = %s,"
        " routing_rules = %s, contact_name = %s, email = %s, company_name = %s,"
        " company_domain = %s, intent = %s, urgency = %s, budget = %s, summary = %s,"
        " confidence_score = %s, domain_valid = %s, is_free_email = %s, website_live = %s,"
        " website_status_code = %s, website_title = %s"
        " WHERE id = %s AND current_pipeline_run_id = %s AND processing_status <> 'COMPLETED'"
        " RETURNING id",
        (status, "PENDING" if qualified else "NOT_REQUIRED", extraction_id, reason,
         Jsonb(rules), ext.contact_name, ext.email, ext.company_name, ext.company_domain,
         ext.intent, ext.urgency, ext.budget, ext.summary, ext.confidence_score,
         summary.domain_valid, summary.is_free_email, summary.website_live,
         summary.website_status_code, summary.website_title, context["lead_id"],
         pipeline_run_id),
    )  # fmt: skip
    if await cur.fetchone() is None:
        logger.info("finalize skipped: run already finalized or superseded")
        return None

    await conn.execute(
        "UPDATE app.pipeline_runs SET status = 'COMPLETED', current_stage = 'DONE',"
        " finished_at = now() WHERE id = %s",
        (pipeline_run_id,),
    )
    await write_audit(
        conn,
        "LEAD_ROUTED",
        entity_type="lead",
        entity_id=context["lead_id"],
        lead_id=context["lead_id"],
        pipeline_run_id=pipeline_run_id,
        stage="TRIAGE",
        outcome=status,
        correlation_id=context["correlation_id"],
        metadata={"routing_reason": reason, "extraction_outcome": normalized.outcome},
    )
    if not qualified:
        return None

    lead_id = str(context["lead_id"])
    cur = await conn.execute("SELECT gen_random_uuid()")
    delivery_id = (await cur.fetchone())[0]
    payload = build_payload(
        delivery_id=str(delivery_id),
        event_type="lead.qualified",
        occurred_at=datetime.now(UTC),
        lead_id=lead_id,
        status=status,
        source=context["source"],
        external_id=context["external_id"],
        raw_text=context["raw_text"],
        extracted=ext.model_dump(),
        enrichment=summary.model_dump(),
        routing_reason=reason,
    )
    cur = await conn.execute(
        "INSERT INTO app.webhook_deliveries (id, lead_id, event_type, pipeline_run_id, payload,"
        " idempotency_key) VALUES (%s, %s, 'lead.qualified', %s, %s, %s)"
        " ON CONFLICT (workspace_id, idempotency_key) DO NOTHING RETURNING id",
        (delivery_id, context["lead_id"], pipeline_run_id, Jsonb(payload),
         qualified_idempotency_key(lead_id, str(pipeline_run_id))),
    )  # fmt: skip
    if await cur.fetchone() is None:
        return None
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
        lead_id=context["lead_id"],
        pipeline_run_id=pipeline_run_id,
        stage="FINALIZE",
        outcome="PENDING",
        correlation_id=context["correlation_id"],
        metadata={"event_type": "lead.qualified"},
    )
    return delivery_id


async def mark_unrecoverable(
    conn: AsyncConnection, lead_id: Any, pipeline_run_id: Any, error_code: str
) -> None:
    """C-05: when automatic attempts are exhausted the lead still reaches a human.

    The run is FAILED (infrastructure-level), but the lead is routed to NEEDS_REVIEW with an
    honest reason instead of being left without a status.
    """
    await conn.execute(
        "UPDATE app.pipeline_runs SET status = 'FAILED', finished_at = now(),"
        " error_code = COALESCE(error_code, %s)"
        " WHERE id = %s AND status IN ('PENDING', 'PROCESSING')",
        (error_code, pipeline_run_id),
    )
    await conn.execute(
        "UPDATE app.leads SET processing_status = 'FAILED',"
        " lead_status = COALESCE(lead_status, 'NEEDS_REVIEW'),"
        " routing_reason = COALESCE(routing_reason, %s)"
        " WHERE id = %s AND current_pipeline_run_id = %s",
        (
            "NEEDS_REVIEW: automated processing failed after repeated attempts "
            f"({error_code}); manual review required.",
            lead_id,
            pipeline_run_id,
        ),
    )
    await write_audit(
        conn,
        "PIPELINE_UNRECOVERABLE",
        entity_type="pipeline_run",
        entity_id=pipeline_run_id,
        lead_id=lead_id,
        pipeline_run_id=pipeline_run_id,
        outcome="NEEDS_REVIEW",
        metadata={"error_code": error_code},
    )
