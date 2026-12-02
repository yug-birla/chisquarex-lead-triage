"""CSV batch intake: ``POST /api/batches``, ``GET /api/batches``, ``GET /api/batches/{id}``
(plan §5.2, §7.3).

The upload is parsed and validated in the API process. A structurally invalid file is rejected
with 400/413 before any job exists (the attempt is still stored as a FAILED batch for audit).
Otherwise the batch, its rows and one PROCESS_BATCH_ROW job per valid row are created in one
transaction and processed by the queue worker; rows with errors are recorded as INVALID and do
not affect the others.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import Any

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from app.api.errors import ApiError
from app.domain.csv_batch import (
    MAX_DATA_ROWS,
    MAX_FILE_BYTES,
    CsvFileError,
    parse_batch_csv,
    sanitize_filename,
)
from app.observability.context import current_request_id
from app.orchestration import batches as b
from app.orchestration.batch_stream import (
    SlotLease,
    StreamConfig,
    StreamSlots,
    batch_head,
    parse_cursor,
    stream_batch_events,
)
from app.orchestration.services import PipelineServices

router = APIRouter(prefix="/api", tags=["batches"])
logger = logging.getLogger(__name__)

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20


# ---------------------------------------------------------------- OpenAPI documentation models
class InvalidRowDoc(BaseModel):
    row_number: int
    error_code: str = Field(examples=["INVALID_SOURCE"])
    error_message: str


class BatchAcceptedDoc(BaseModel):
    batch_id: str
    status: str = Field(examples=["QUEUED"], description="QUEUED, or COMPLETED if no row is valid")
    total_rows: int
    valid_rows: int
    invalid_rows: int
    invalid_row_errors: list[InvalidRowDoc]
    events_url: str = Field(examples=["/api/batches/{batch_id}/events"])
    detail_url: str = Field(examples=["/api/batches/{batch_id}"])


class BatchRowDoc(BaseModel):
    batch_row_id: str
    row_number: int
    line_number: int | None
    status: str = Field(description="INVALID | QUEUED | PROCESSING | COMPLETED | FAILED")
    error_code: str | None
    error_message: str | None
    lead_id: str | None
    lead_status: str | None
    processing_status: str | None
    is_duplicate: bool
    routing_reason: str | None
    source: str | None
    external_id: str | None
    raw_text_preview: str | None


class BatchSummaryDoc(BaseModel):
    batch_id: str
    filename: str | None
    status: str = Field(description="QUEUED | PROCESSING | COMPLETED | FAILED")
    total_rows: int
    valid_rows: int
    invalid_rows: int
    queued_rows: int
    processing_rows: int
    completed_rows: int
    failed_rows: int
    duplicate_rows: int
    error_code: str | None
    error_message: str | None
    created_at: str
    started_at: str | None
    completed_at: str | None
    events_url: str
    detail_url: str


class BatchDetailDoc(BatchSummaryDoc):
    rows: list[BatchRowDoc]


class BatchListDoc(BaseModel):
    items: list[BatchSummaryDoc]
    page: int
    page_size: int
    total: int
    total_pages: int


_UPLOAD_SCHEMA = {
    "type": "object",
    "required": ["file"],
    "properties": {
        "file": {
            "type": "string",
            "format": "binary",
            "description": (
                f"UTF-8 CSV, at most {MAX_FILE_BYTES // 1024} KiB and {MAX_DATA_ROWS} data rows. "
                "Columns: source, raw_text (required), external_id (optional)."
            ),
        }
    },
}


# ---------------------------------------------------------------- endpoints


def _services(request: Request) -> PipelineServices:
    services: PipelineServices | None = getattr(request.app.state, "pipeline", None)
    if services is None:
        raise ApiError("SERVICE_UNAVAILABLE", "Lead storage is not configured.", 503)
    return services


@router.post(
    "/batches",
    status_code=202,
    response_model=None,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": _UPLOAD_SCHEMA}},
        }
    },
    responses={
        202: {"model": BatchAcceptedDoc, "description": "Batch accepted for processing"},
        400: {"description": "INVALID_CSV_FILE, CSV_ENCODING_UNSUPPORTED, CSV_MISSING_HEADERS, "
                             "CSV_DUPLICATE_HEADERS, CSV_EMPTY or CSV_TOO_MANY_ROWS"},
        413: {"description": "File larger than 1 MiB"},
        429: {"description": "Rate limited (5 uploads per 10 minutes per IP)"},
        503: {"description": "Database unavailable"},
    },
)  # fmt: skip
async def upload_batch(request: Request) -> JSONResponse:
    services = _services(request)
    client = request.client.host if request.client else "unknown"
    allowed, retry_after = services.batch_per_ip.check(client)
    if not allowed:
        raise ApiError(
            "RATE_LIMITED", "Too many CSV uploads; retry later.", 429,
            headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
        )  # fmt: skip

    filename, data = await _read_upload(request)
    request_id = current_request_id() or "unknown"
    try:
        parsed = parse_batch_csv(data)
    except CsvFileError as exc:
        batch_id = await _store_rejection(services, filename, exc)
        details = exc.details if isinstance(exc.details, dict) else {}
        raise ApiError(
            exc.code, exc.message, exc.http_status,
            {**details, "batch_id": str(batch_id) if batch_id else None},
        ) from exc  # fmt: skip

    try:
        async with services.db.connection() as conn:
            created = await b.create_batch(
                conn, filename=filename, parsed=parsed, correlation_id=request_id
            )
    except (PoolTimeout, psycopg.OperationalError) as exc:
        logger.warning("database unavailable at batch upload", extra={"error": type(exc).__name__})
        raise ApiError(
            "SERVICE_UNAVAILABLE", "Lead storage is temporarily unavailable.", 503
        ) from exc

    if created.job_count:
        services.dispatcher.request_in_background("batch_upload")
    logger.info(
        "batch accepted",
        extra={"batch_id": str(created.batch_id), "valid_rows": created.valid_rows,
               "invalid_rows": created.invalid_rows},
    )  # fmt: skip
    batch_id = str(created.batch_id)
    return JSONResponse(
        {
            "batch_id": batch_id,
            "status": created.status,
            "total_rows": created.total_rows,
            "valid_rows": created.valid_rows,
            "invalid_rows": created.invalid_rows,
            "invalid_row_errors": created.invalid_row_errors,
            "events_url": f"/api/batches/{batch_id}/events",
            "detail_url": f"/api/batches/{batch_id}",
        },
        status_code=202,
    )


@router.get("/batches", response_model=BatchListDoc)
async def get_batches(request: Request) -> dict[str, Any]:
    page = _int(request, "page", 1, 1, 10_000)
    page_size = _int(request, "page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    async with _services(request).db.connection() as conn:
        items, total = await b.list_batches(conn, page=page, page_size=page_size)
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": max(1, -(-total // page_size)),
    }


@router.get("/batches/{batch_id}", response_model=BatchDetailDoc)
async def get_batch(batch_id: str, request: Request) -> dict[str, Any]:
    try:
        key = uuid.UUID(batch_id)
    except ValueError as exc:
        raise ApiError("NOT_FOUND", "Batch not found.", 404) from exc
    async with _services(request).db.connection() as conn:
        detail = await b.batch_detail(conn, key)
    if detail is None:
        raise ApiError("NOT_FOUND", "Batch not found.", 404)
    return detail


_EVENTS_DESCRIPTION = """Server-Sent Events stream of batch progress (plan §8).

Resume with the `Last-Event-ID` header (sent by the browser on reconnect) or `?last_event_id=`.
A missing, invalid or future cursor first yields `batch.snapshot`. Events: `batch.snapshot`,
`batch.started`, `row.processing`, `row.completed`, `row.failed`, `batch.progress`,
`batch.completed`, `batch.error`. A `: ping` comment is sent every 15 s; the stream closes after
`batch.completed` / `batch.error`, or after 10 minutes (the client then reconnects).
"""


def _slots(request: Request) -> StreamSlots:
    slots = getattr(request.app.state, "sse_slots", None)
    if slots is None:
        settings = request.app.state.settings
        slots = StreamSlots(settings.sse_max_streams_per_ip, settings.sse_max_streams_global)
        request.app.state.sse_slots = slots
    return slots


@router.get(
    "/batches/{batch_id}/events",
    response_class=StreamingResponse,
    description=_EVENTS_DESCRIPTION,
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "Event stream"},
        404: {"description": "Batch not found"},
        429: {"description": "Too many concurrent streams (3 per IP, 20 in total)"},
        503: {"description": "Database unavailable"},
    },
)
async def batch_events(batch_id: str, request: Request) -> StreamingResponse:
    try:
        key = uuid.UUID(batch_id)
    except ValueError as exc:
        raise ApiError("NOT_FOUND", "Batch not found.", 404) from exc
    services = _services(request)
    try:
        head = await batch_head(services.db, key)
    except (PoolTimeout, psycopg.OperationalError) as exc:
        raise ApiError(
            "SERVICE_UNAVAILABLE", "Lead storage is temporarily unavailable.", 503
        ) from exc
    if head is None:
        raise ApiError("NOT_FOUND", "Batch not found.", 404)

    raw_cursor = request.headers.get("last-event-id")
    if raw_cursor is None:
        raw_cursor = request.query_params.get("last_event_id")
    cursor = parse_cursor(raw_cursor)

    client = request.client.host if request.client else "unknown"
    lease = _slots(request).lease(client)
    if lease is None:
        raise ApiError(
            "RATE_LIMITED", "Too many open progress streams; close another tab and retry.", 429,
            headers={"Retry-After": "5"},
        )  # fmt: skip

    try:
        settings = request.app.state.settings
        config = StreamConfig(
            poll_interval_s=settings.sse_poll_interval_s,
            heartbeat_s=settings.sse_heartbeat_s,
            max_lifetime_s=settings.sse_max_lifetime_s,
        )

        async def body():
            try:
                async for frame in stream_batch_events(
                    services.db, key, cursor, config, is_disconnected=request.is_disconnected
                ):
                    yield frame
            finally:
                lease.release()

        return _SlotStreamingResponse(
            body(),
            lease,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except BaseException:
        lease.release()  # nothing will ever run the stream: give the slot back now
        raise


class _SlotStreamingResponse(StreamingResponse):
    """Releases the stream slot however the response ends.

    The generator's ``finally`` only runs once the generator has started. If the client is
    already gone when the server sends the response headers (or the send fails for any other
    reason), Starlette never starts the generator, so without this the slot would leak until
    the process restarts.
    """

    def __init__(self, content, lease: SlotLease, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self._lease = lease

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._lease.release()
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()


# ---------------------------------------------------------------- helpers


async def _read_upload(request: Request) -> tuple[str | None, bytes]:
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise ApiError(
            "INVALID_CSV_FILE",
            "Upload the CSV as multipart/form-data in a field named 'file'.",
            400,
        )
    try:
        form = await request.form(max_files=1, max_fields=10)
    except MultiPartException as exc:
        raise ApiError(
            "INVALID_CSV_FILE", f"The upload could not be read: {exc.message}", 400
        ) from exc
    try:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise ApiError(
                "INVALID_CSV_FILE",
                "No file was uploaded. Send the CSV in a field named 'file'.",
                400,
            )
        data = await upload.read(MAX_FILE_BYTES + 1)
        return sanitize_filename(upload.filename), data
    finally:
        await form.close()


async def _store_rejection(services: PipelineServices, filename: str | None, exc: CsvFileError):
    try:
        async with services.db.connection() as conn:
            return await b.record_rejected_batch(
                conn, filename=filename, code=exc.code, message=exc.message
            )
    except Exception:  # the rejection itself must still reach the caller
        logger.exception("could not store rejected batch")
        return None


def _int(request: Request, name: str, default: int, low: int, high: int) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ApiError("INVALID_FILTER", f"{name} must be an integer.", 400) from exc
    if not low <= value <= high:
        raise ApiError("INVALID_FILTER", f"{name} must be between {low} and {high}.", 400)
    return value
