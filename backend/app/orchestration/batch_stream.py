"""Server-Sent Events for CSV batch progress (plan §8, C-08, C-09).

PostgreSQL is the only source of events: the stream replays ``app.batch_events`` rows after a
cursor. ``(batch_id, seq)`` is gap-free and commit-ordered (C-09), so ``seq > cursor`` never
skips an event, and the SSE ``id`` is ``seq``. Nothing is kept in process memory, which is why
a reconnect - to this process or to a restarted one - resumes exactly where the client was.

``batch.snapshot`` is generated from the persisted batch and row state on demand and is never
written to ``batch_events``. Its id is the ``event_seq`` read in the same REPEATABLE READ
snapshot as the rows, so events after it are exactly the changes the snapshot does not contain.

Each poll borrows a pooled connection for one short read and returns it before sleeping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from psycopg.rows import dict_row

from app.orchestration.batches import batch_detail
from app.persistence.db import Database

logger = logging.getLogger(__name__)

TERMINAL_EVENTS = frozenset({"batch.completed", "batch.error"})
TERMINAL_BATCH_STATUSES = frozenset({"COMPLETED", "FAILED"})
RETRY_MS = 3000
PAGE_SIZE = 100


@dataclass(frozen=True)
class StreamConfig:
    poll_interval_s: float = 1.0
    heartbeat_s: float = 15.0
    max_lifetime_s: float = 600.0


def parse_cursor(raw: str | None) -> int | None:
    """A non-negative integer cursor, or None (missing or invalid: the client gets a snapshot)."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw.isdigit() or len(raw) > 18:
        return None
    return int(raw)


def format_event(seq: int, event_type: str, data: Any) -> str:
    payload = json.dumps(data, separators=(",", ":"), default=str)
    return f"id: {seq}\nevent: {event_type}\ndata: {payload}\n\n"


async def batch_head(db: Database, batch_id: Any) -> dict[str, Any] | None:
    async with db.connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute("SELECT status, event_seq FROM app.batches WHERE id = %s", (batch_id,))
        return await cur.fetchone()


async def load_snapshot(db: Database, batch_id: Any) -> tuple[int, dict[str, Any]] | None:
    """Batch, rows and the event_seq they correspond to, read from one consistent snapshot."""
    async with db.connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur = await conn.execute("SELECT event_seq FROM app.batches WHERE id = %s", (batch_id,))
        head = await cur.fetchone()
        if head is None:
            return None
        detail = await batch_detail(conn, batch_id)
    seq = int(head[0])
    rows = detail.pop("rows")
    batch = {**detail, "id": detail["batch_id"], "event_seq": seq}
    return seq, {"batch": batch, "rows": rows}


async def fetch_events_after(
    db: Database, batch_id: Any, cursor: int
) -> tuple[list[tuple[int, str, Any]], str | None, int]:
    """Up to PAGE_SIZE events after ``cursor`` plus the batch status and event_seq."""
    async with db.connection() as conn:
        cur = await conn.execute(
            "SELECT seq, event_type, data FROM app.batch_events"
            " WHERE batch_id = %s AND seq > %s ORDER BY seq LIMIT %s",
            (batch_id, cursor, PAGE_SIZE),
        )
        events = [(int(s), t, d) for s, t, d in await cur.fetchall()]
        cur = await conn.execute(
            "SELECT status, event_seq FROM app.batches WHERE id = %s", (batch_id,)
        )
        head = await cur.fetchone()
    status, event_seq = (head[0], int(head[1])) if head else (None, 0)
    return events, status, event_seq


async def stream_batch_events(
    db: Database,
    batch_id: Any,
    cursor: int | None,
    config: StreamConfig,
    *,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> AsyncIterator[str]:
    """Yield SSE frames until the batch ends, the client leaves or the lifetime expires."""
    started = clock()
    yield f"retry: {RETRY_MS}\n\n"
    last_write = clock()

    head = await batch_head(db, batch_id)
    if head is None:
        return
    if cursor is None or cursor > int(head["event_seq"]):
        snap = await load_snapshot(db, batch_id)
        if snap is None:
            return
        cursor, payload = snap
        yield format_event(cursor, "batch.snapshot", payload)
        last_write = clock()
        if payload["batch"]["status"] in TERMINAL_BATCH_STATUSES:
            # The snapshot already holds the final state; the terminal event is at or below
            # its id, so nothing newer can follow.
            return

    while True:
        if is_disconnected is not None and await is_disconnected():
            logger.info("sse client disconnected", extra={"batch_id": str(batch_id)})
            return
        try:
            events, status, event_seq = await fetch_events_after(db, batch_id, cursor)
        except Exception as exc:  # transient DB trouble: keep the stream, retry next tick
            logger.warning("sse poll failed", extra={"batch_id": str(batch_id),
                                                     "error": type(exc).__name__})  # fmt: skip
            events, status, event_seq = [], None, cursor
        for seq, event_type, data in events:
            yield format_event(seq, event_type, data)
            cursor = seq
            last_write = clock()
            if event_type in TERMINAL_EVENTS:
                return
        if len(events) == PAGE_SIZE:
            continue  # more backlog: drain it before sleeping
        if status in TERMINAL_BATCH_STATUSES and event_seq <= cursor:
            return  # the client already has the terminal event (cursor at or past it)
        now = clock()
        if now - started >= config.max_lifetime_s:
            return  # the browser reconnects with Last-Event-ID
        if now - last_write >= config.heartbeat_s:
            yield ": ping\n\n"
            last_write = now
        await sleep(config.poll_interval_s)


class StreamSlots:
    """Concurrent SSE stream limits (plan §5.6: 3 per IP, 20 in total), in process memory."""

    def __init__(self, per_ip: int, total: int) -> None:
        self.per_ip = per_ip
        self.total = total
        self._by_ip: dict[str, int] = {}
        self._count = 0

    @property
    def active(self) -> int:
        return self._count

    def acquire(self, ip: str) -> bool:
        if self._count >= self.total or self._by_ip.get(ip, 0) >= self.per_ip:
            return False
        self._by_ip[ip] = self._by_ip.get(ip, 0) + 1
        self._count += 1
        return True

    def lease(self, ip: str) -> SlotLease | None:
        """Acquire a slot and return a handle whose ``release()`` is safe to call many times."""
        return SlotLease(self, ip) if self.acquire(ip) else None

    def release(self, ip: str) -> None:
        n = self._by_ip.get(ip, 0)
        if n <= 1:
            self._by_ip.pop(ip, None)
        else:
            self._by_ip[ip] = n - 1
        self._count = max(0, self._count - 1)


class SlotLease:
    """One acquired stream slot. ``release()`` is idempotent, so every exit path (generator
    ``finally``, response teardown, an error before the response exists) can call it and the
    slot is returned exactly once."""

    def __init__(self, slots: StreamSlots, ip: str) -> None:
        self._slots = slots
        self._ip = ip
        self._held = True

    @property
    def held(self) -> bool:
        return self._held

    def release(self) -> None:
        if self._held:
            self._held = False
            self._slots.release(self._ip)
