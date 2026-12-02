"""CSV batch records, row state machine and batch events (plan §6.2.4, §7.3, §8).

Every row state change happens in one transaction together with the batch counters, the
batch status and the ``batch_events`` it emits (``app.append_batch_event`` allocates a gap-free
per-batch sequence, which M11's SSE stream reads).

Lock order, used by every writer here: ``batches`` row -> ``batch_rows`` row -> ``leads`` row.
Counters are recomputed from ``batch_rows`` under the batch lock (at most 200 rows), so they
cannot drift from the row statuses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.domain.csv_batch import ParsedCsv
from app.jobs.queue import enqueue_job
from app.observability.audit import write_audit

ROW_TERMINAL = ("COMPLETED", "FAILED", "INVALID")
BATCH_COUNTERS = (
    "total_rows", "valid_rows", "invalid_rows", "queued_rows", "processing_rows",
    "completed_rows", "failed_rows", "duplicate_rows",
)  # fmt: skip


@dataclass(frozen=True)
class CreatedBatch:
    batch_id: Any
    status: str
    total_rows: int
    valid_rows: int
    invalid_rows: int
    invalid_row_errors: list[dict[str, Any]]
    job_count: int


async def append_event(conn: AsyncConnection, batch_id: Any, event_type: str, data: dict) -> int:
    cur = await conn.execute(
        "SELECT app.append_batch_event(%s, %s, %s)", (batch_id, event_type, Jsonb(data))
    )
    return (await cur.fetchone())[0]


# ------------------------------------------------------------------------------- creation


async def record_rejected_batch(
    conn: AsyncConnection, *, filename: str | None, code: str, message: str
) -> Any:
    """A structurally invalid upload: stored as FAILED for audit, with no rows and no jobs."""
    async with conn.transaction():
        cur = await conn.execute(
            "INSERT INTO app.batches (filename, status, error_code, error_message, completed_at)"
            " VALUES (%s, 'FAILED', %s, left(%s, 500), now()) RETURNING id",
            (filename, code, message),
        )
        batch_id = (await cur.fetchone())[0]
        await append_event(conn, batch_id, "batch.error", {"code": code, "message": message})
        await write_audit(
            conn, "BATCH_REJECTED", entity_type="batch", entity_id=batch_id, batch_id=batch_id,
            outcome="FAILED", metadata={"error_code": code, "filename": filename},
        )  # fmt: skip
    return batch_id


async def create_batch(
    conn: AsyncConnection, *, filename: str | None, parsed: ParsedCsv, correlation_id: str
) -> CreatedBatch:
    """Batch, rows and one PROCESS_BATCH_ROW job per valid row, in one transaction."""
    valid = len(parsed.valid_rows)
    invalid = len(parsed.invalid_rows)
    total = len(parsed.rows)
    status = "QUEUED" if valid else "COMPLETED"
    jobs = 0
    async with conn.transaction():
        cur = await conn.execute(
            "INSERT INTO app.batches (filename, status, total_rows, valid_rows, invalid_rows,"
            " queued_rows, completed_at) VALUES (%s, %s, %s, %s, %s, %s,"
            " CASE WHEN %s = 'COMPLETED' THEN now() END) RETURNING id",
            (filename, status, total, valid, invalid, valid, status),
        )
        batch_id = (await cur.fetchone())[0]
        await append_event(conn, batch_id, "batch.started",
                           {"batch_id": str(batch_id), "total_rows": total,
                            "valid_rows": valid, "invalid_rows": invalid})  # fmt: skip

        for row in parsed.rows:
            cur = await conn.execute(
                "INSERT INTO app.batch_rows (batch_id, row_number, line_number, raw_record,"
                " status, error_code, error_message) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " RETURNING id",
                (batch_id, row.row_number, row.line_number, Jsonb(row.raw_record),
                 "QUEUED" if row.valid else "INVALID", row.error_code, row.error_message),
            )  # fmt: skip
            row_id = (await cur.fetchone())[0]
            if row.valid:
                await enqueue_job(
                    conn, job_type="PROCESS_BATCH_ROW", batch_row_id=row_id,
                    idempotency_key=f"process:batch_row:{row_id}",
                )  # fmt: skip
                jobs += 1
            else:
                await append_event(conn, batch_id, "row.failed", {
                    "batch_row_id": str(row_id), "row_number": row.row_number,
                    "error_code": row.error_code, "error_message": row.error_message,
                    "retryable": False, "attempt": 0,
                })  # fmt: skip

        counters = await _recount(conn, batch_id)
        await append_event(conn, batch_id, "batch.progress", _progress(counters))
        if status == "COMPLETED":
            await append_event(conn, batch_id, "batch.completed", _completed(counters))
        await write_audit(
            conn, "BATCH_ACCEPTED", entity_type="batch", entity_id=batch_id, batch_id=batch_id,
            outcome=status, correlation_id=correlation_id,
            metadata={"filename": filename, "total_rows": total, "valid_rows": valid,
                      "invalid_rows": invalid, "extra_columns": parsed.extra_columns},
        )  # fmt: skip

    errors = [
        {"row_number": r.row_number, "error_code": r.error_code, "error_message": r.error_message}
        for r in parsed.invalid_rows
    ]
    return CreatedBatch(batch_id, status, total, valid, invalid, errors, jobs)


# ------------------------------------------------------------------------------- row states


async def lock_batch_of_row(conn: AsyncConnection, batch_row_id: Any) -> dict[str, Any]:
    """Lock the batch, then the row (the documented lock order). Call inside a transaction."""
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute("SELECT batch_id FROM app.batch_rows WHERE id = %s", (batch_row_id,))
    found = await cur.fetchone()
    if found is None:
        raise LookupError(f"batch row {batch_row_id} not found")
    await cur.execute("SELECT id FROM app.batches WHERE id = %s FOR UPDATE", (found["batch_id"],))
    await cur.execute(
        "SELECT id, batch_id, row_number, raw_record, status, submission_id, lead_id,"
        " is_duplicate FROM app.batch_rows WHERE id = %s FOR UPDATE",
        (batch_row_id,),
    )
    return await cur.fetchone()


async def set_row_state(
    conn: AsyncConnection,
    row: dict[str, Any],
    status: str,
    event_type: str,
    event_data: dict[str, Any],
    *,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    """Move a locked row to ``status``, refresh counters and batch status, emit events.

    Call inside a transaction after :func:`lock_batch_of_row`. Returns the new counters.
    """
    await conn.execute(
        "UPDATE app.batch_rows SET status = %s, error_code = %s, error_message = left(%s, 500)"
        " WHERE id = %s",
        (status, error_code, error_message, row["id"]),
    )
    batch_id = row["batch_id"]
    await append_event(conn, batch_id, event_type,
                       {"batch_row_id": str(row["id"]), "row_number": row["row_number"],
                        **event_data})  # fmt: skip
    counters = await _recount(conn, batch_id)
    await append_event(conn, batch_id, "batch.progress", _progress(counters))
    if counters["status"] == "COMPLETED" and counters["status_changed"]:
        await append_event(conn, batch_id, "batch.completed", _completed(counters))
        await write_audit(
            conn, "BATCH_COMPLETED", entity_type="batch", entity_id=batch_id, batch_id=batch_id,
            outcome="COMPLETED", metadata={k: counters[k] for k in BATCH_COUNTERS},
        )  # fmt: skip
    return counters


async def link_row_to_submission(
    conn: AsyncConnection, row_id: Any, *, submission_id: Any, lead_id: Any, is_duplicate: bool
) -> None:
    await conn.execute(
        "UPDATE app.batch_rows SET submission_id = %s, lead_id = %s, is_duplicate = %s"
        " WHERE id = %s",
        (submission_id, lead_id, is_duplicate, row_id),
    )


async def _recount(conn: AsyncConnection, batch_id: Any) -> dict[str, Any]:
    """Recompute counters from the rows and derive the batch status. Batch must be locked."""
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "WITH c AS (SELECT count(*) AS total_rows,"
        "   count(*) FILTER (WHERE status <> 'INVALID') AS valid_rows,"
        "   count(*) FILTER (WHERE status = 'INVALID') AS invalid_rows,"
        "   count(*) FILTER (WHERE status = 'QUEUED') AS queued_rows,"
        "   count(*) FILTER (WHERE status = 'PROCESSING') AS processing_rows,"
        "   count(*) FILTER (WHERE status = 'COMPLETED') AS completed_rows,"
        "   count(*) FILTER (WHERE status = 'FAILED') AS failed_rows,"
        "   count(*) FILTER (WHERE is_duplicate) AS duplicate_rows"
        "   FROM app.batch_rows WHERE batch_id = %(id)s),"
        " old AS (SELECT status FROM app.batches WHERE id = %(id)s)"
        " UPDATE app.batches b SET"
        "   total_rows = c.total_rows, valid_rows = c.valid_rows, invalid_rows = c.invalid_rows,"
        "   queued_rows = c.queued_rows, processing_rows = c.processing_rows,"
        "   completed_rows = c.completed_rows, failed_rows = c.failed_rows,"
        "   duplicate_rows = c.duplicate_rows,"
        "   status = CASE WHEN b.status = 'FAILED' THEN 'FAILED'"
        "     WHEN c.queued_rows + c.processing_rows = 0 THEN 'COMPLETED'"
        "     WHEN b.started_at IS NOT NULL OR c.processing_rows > 0"
        "       OR c.completed_rows + c.failed_rows > 0 THEN 'PROCESSING'"
        "     ELSE 'QUEUED' END,"
        "   started_at = CASE WHEN c.processing_rows > 0 OR c.completed_rows + c.failed_rows > 0"
        "     THEN coalesce(b.started_at, now()) ELSE b.started_at END,"
        "   completed_at = CASE WHEN c.queued_rows + c.processing_rows = 0"
        "     THEN coalesce(b.completed_at, now()) ELSE NULL END"
        " FROM c, old WHERE b.id = %(id)s"
        " RETURNING b.status, b.completed_at, old.status AS old_status, c.*",
        {"id": batch_id},
    )
    row = await cur.fetchone()
    row["status_changed"] = row["status"] != row.pop("old_status")
    return row


def _progress(c: dict[str, Any]) -> dict[str, int]:
    return {
        "queued": c["queued_rows"], "processing": c["processing_rows"],
        "completed": c["completed_rows"], "failed": c["failed_rows"],
        "invalid": c["invalid_rows"], "duplicate": c["duplicate_rows"], "total": c["total_rows"],
    }  # fmt: skip


def _completed(c: dict[str, Any]) -> dict[str, Any]:
    completed_at = c.get("completed_at")
    return {
        **{k: c[k] for k in BATCH_COUNTERS},
        "completed_at": completed_at.isoformat() if completed_at else None,
    }


# ------------------------------------------------------------------------------- reads


BATCH_SUMMARY_COLUMNS = (
    "id, filename, status, " + ", ".join(BATCH_COUNTERS) + ", error_code, error_message,"
    " created_at, started_at, completed_at"
)


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for key, value in row.items():
        if hasattr(value, "isoformat"):
            out[key] = value.isoformat()
        elif value is not None and key.endswith("id") and not isinstance(value, (int, str)):
            out[key] = str(value)
        else:
            out[key] = value
    return out


def batch_summary(row: dict[str, Any]) -> dict[str, Any]:
    out = _jsonable(row)
    out["batch_id"] = out.pop("id")
    out["events_url"] = f"/api/batches/{out['batch_id']}/events"
    out["detail_url"] = f"/api/batches/{out['batch_id']}"
    return out


async def list_batches(
    conn: AsyncConnection, *, page: int, page_size: int
) -> tuple[list[dict[str, Any]], int]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute("SELECT count(*) AS n FROM app.batches")
    total = (await cur.fetchone())["n"]
    await cur.execute(
        f"SELECT {BATCH_SUMMARY_COLUMNS} FROM app.batches"  # noqa: S608 - constant columns
        " ORDER BY created_at DESC, id LIMIT %s OFFSET %s",
        (page_size, (page - 1) * page_size),
    )
    return [batch_summary(r) for r in await cur.fetchall()], total


async def batch_detail(conn: AsyncConnection, batch_id: Any) -> dict[str, Any] | None:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        f"SELECT {BATCH_SUMMARY_COLUMNS} FROM app.batches WHERE id = %s",  # noqa: S608
        (batch_id,),
    )
    batch = await cur.fetchone()
    if batch is None:
        return None
    await cur.execute(
        "SELECT r.id AS batch_row_id, r.row_number, r.line_number, r.status, r.error_code,"
        " r.error_message, r.lead_id, r.submission_id, r.is_duplicate, r.updated_at,"
        " r.raw_record->>'source' AS source, r.raw_record->>'external_id' AS external_id,"
        " left(r.raw_record->>'raw_text', 160) AS raw_text_preview,"
        " l.lead_status, l.processing_status, l.routing_reason, l.contact_name, l.company_name"
        " FROM app.batch_rows r LEFT JOIN app.leads l ON l.id = r.lead_id"
        " WHERE r.batch_id = %s ORDER BY r.row_number LIMIT 200",
        (batch_id,),
    )
    rows = [_jsonable(r) for r in await cur.fetchall()]
    return {**batch_summary(batch), "rows": rows}
