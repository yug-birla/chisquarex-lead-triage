"""Intake service: persist every submission, deduplicate, and create work (plan §5.8, §6.2.1).

One transaction preserves the raw submission *before* any LLM/DNS/HTTP call and either links it
to an existing canonical lead (duplicate: no new pipeline run, AD-10) or creates the lead, its
pipeline run and its processing job.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from psycopg import AsyncConnection

from app.domain.fingerprint import message_fingerprint
from app.domain.intake import IntakeRequest
from app.jobs.queue import insert_claimed_job
from app.observability.audit import write_audit

Channel = Literal["API", "FORM", "CSV"]


@dataclass(frozen=True)
class IntakeResult:
    lead_id: Any
    submission_id: Any
    created_lead: bool
    duplicate_reason: str | None
    dedupe_conflict: str | None
    pipeline_run_id: Any | None  # set when this submission must be processed
    job_id: Any | None
    lead_processing_status: str

    @property
    def is_duplicate(self) -> bool:
        return self.duplicate_reason is not None


async def accept_submission(
    conn: AsyncConnection,
    request: IntakeRequest,
    *,
    channel: Channel,
    correlation_id: str,
    job_owner: str,
    batch_row_id: Any = None,
    create_job: bool = True,
) -> IntakeResult:
    """``create_job=False``: the caller already holds a job for this work (a CSV row's
    PROCESS_BATCH_ROW job), so no PROCESS_SUBMISSION job is created."""
    fingerprint = message_fingerprint(request.raw_text)
    async with conn.transaction():
        lead_id: Any = None
        duplicate_reason: str | None = None
        conflict: str | None = None

        # 1. Source-scoped external_id.
        if request.external_id is not None:
            cur = await conn.execute(
                "SELECT s.lead_id, l.fingerprint FROM app.submissions s"
                " JOIN app.leads l ON l.id = s.lead_id"
                " WHERE s.source = %s AND s.external_id = %s ORDER BY s.received_at LIMIT 1",
                (request.source, request.external_id),
            )
            row = await cur.fetchone()
            if row is not None:
                if row[1] == fingerprint:
                    lead_id, duplicate_reason = row[0], "EXTERNAL_ID"
                else:
                    # Same external_id, different text: never overwrite canonical data.
                    conflict = "EXTERNAL_ID_TEXT_MISMATCH"

        # 2. Exact message fingerprint (global across sources and channels).
        created = False
        if lead_id is None:
            cur = await conn.execute(
                "INSERT INTO app.leads (fingerprint, source, external_id) VALUES (%s, %s, %s)"
                " ON CONFLICT (workspace_id, fingerprint) DO NOTHING RETURNING id",
                (fingerprint, request.source, request.external_id),
            )
            row = await cur.fetchone()
            if row is not None:
                lead_id, created = row[0], True
            else:  # concurrent or earlier identical submission won the unique index
                cur = await conn.execute(
                    "SELECT id FROM app.leads WHERE fingerprint = %s", (fingerprint,)
                )
                lead_id, duplicate_reason = (await cur.fetchone())[0], "FINGERPRINT"

        # Lock the canonical lead BEFORE inserting the submission. The submission's foreign key
        # takes a share lock on the lead row; upgrading share -> FOR UPDATE afterwards deadlocks
        # when concurrent duplicates hold share locks on the same lead.
        cur = await conn.execute(
            "SELECT processing_status FROM app.leads WHERE id = %s FOR UPDATE", (lead_id,)
        )
        processing_status = (await cur.fetchone())[0]

        cur = await conn.execute(
            "INSERT INTO app.submissions (lead_id, source, external_id, raw_text, fingerprint,"
            " channel, batch_row_id, is_duplicate, duplicate_match_reason, dedupe_conflict,"
            " request_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (lead_id, request.source, request.external_id, request.raw_text, fingerprint,
             channel, batch_row_id, duplicate_reason is not None, duplicate_reason, conflict,
             correlation_id),
        )  # fmt: skip
        submission_id = (await cur.fetchone())[0]

        run_id = job_id = None
        trigger = None
        if created:
            trigger = "INGEST"
        elif processing_status == "FAILED":
            trigger = "RECOVERY"  # a duplicate of an unrecoverable lead retries it (AD-24)
        else:
            await conn.execute(
                "UPDATE app.leads SET duplicate_count = duplicate_count + 1 WHERE id = %s",
                (lead_id,),
            )

        if trigger is not None:
            cur = await conn.execute(
                "INSERT INTO app.pipeline_runs (lead_id, submission_id, trigger, correlation_id)"
                " VALUES (%s, %s, %s, %s) RETURNING id",
                (lead_id, submission_id, trigger, correlation_id),
            )
            run_id = (await cur.fetchone())[0]
            await conn.execute(
                "UPDATE app.leads SET current_pipeline_run_id = %s, processing_status = 'PENDING'"
                " WHERE id = %s",
                (run_id, lead_id),
            )
            processing_status = "PENDING"
        if trigger is not None and create_job:
            job_id = await insert_claimed_job(
                conn,
                job_type="PROCESS_SUBMISSION",
                owner=job_owner,
                idempotency_key=f"process:submission:{submission_id}",
                submission_id=submission_id,
            )

        await write_audit(
            conn,
            "SUBMISSION_RECEIVED",
            entity_type="submission",
            entity_id=submission_id,
            lead_id=lead_id,
            pipeline_run_id=run_id,
            stage="INTAKE",
            outcome="DUPLICATE" if duplicate_reason else "NEW_LEAD" if created else trigger,
            correlation_id=correlation_id,
            metadata={
                "channel": channel,
                "source": request.source,
                "external_id": request.external_id,
                "duplicate_reason": duplicate_reason,
                "dedupe_conflict": conflict,
            },
        )

    return IntakeResult(
        lead_id=lead_id,
        submission_id=submission_id,
        created_lead=created,
        duplicate_reason=duplicate_reason,
        dedupe_conflict=conflict,
        pipeline_run_id=run_id,
        job_id=job_id,
        lead_processing_status=processing_status,
    )
