# ruff: noqa: F811, ASYNC109, ASYNC210
# F811: shared pytest fixtures imported from test_batches. ASYNC210: blocking httpx calls are
# fine here because the server under test runs on its own thread and event loop.
"""M11: SSE batch progress (plan §8) against PostgreSQL.

Streams are read over a real socket from a uvicorn server running the real app, so buffering,
disconnects and reconnects behave as they do for a browser. Rows are processed by the real
worker (only the LLM, DNS and HTTP boundaries are fakes, as in test_batches).
"""

import asyncio
import contextlib
import json
import socket
import threading
import time
import uuid

import httpx
import psycopg
import pytest
import uvicorn

from app.config import Settings
from app.main import create_app
from app.orchestration.batch_stream import StreamConfig, parse_cursor, stream_batch_events
from app.persistence.db import Database
from tests.auth_support import (
    DEFAULT_SCOPE,
    DEFAULT_USER,
    DEFAULT_WS,
    TEST_VERIFIER,
    auth_headers,
)

from .test_batches import (  # noqa: F401 - fixtures
    BILLING,
    NORTHSTAR,
    SPAM,
    csv_bytes,
    db,
    harness,
    isolate_queue,
    make_client,
    query,
    run_worker,
    tag,
    upload,
)

pytestmark = pytest.mark.integration

FAST = dict(sse_poll_interval_s=0.05, sse_heartbeat_s=15.0, sse_max_lifetime_s=20.0)


# ---------------------------------------------------------------- helpers


def parse_sse(text: str) -> tuple[list[dict], list[str]]:
    """Split an SSE body into events ({id, event, data}) and comment lines."""
    events, comments = [], []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev: dict = {}
        for line in block.split("\n"):
            if line.startswith(":"):
                comments.append(line)
            elif line.startswith("id: "):
                ev["id"] = int(line[4:])
            elif line.startswith("event: "):
                ev["event"] = line[7:]
            elif line.startswith("data: "):
                ev["data"] = json.loads(line[6:])
            elif line.startswith("retry: "):
                ev["retry"] = int(line[7:])
        if "event" in ev:
            events.append(ev)
        elif "retry" in ev:
            comments.append(f"retry:{ev['retry']}")
    return events, comments


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    """The real app served by uvicorn on a free local port, in a background thread."""

    def __init__(self, db_url, harness, **settings):
        values = {"database_url": db_url, "batch_uploads_per_window": 1000, **FAST} | settings
        self.app = create_app(Settings(_env_file=None, **values),
                              services_factory=harness.factory(),
                              auth_verifier=TEST_VERIFIER)  # fmt: skip
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on"))  # fmt: skip
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        loop = asyncio.SelectorEventLoop()  # psycopg async cannot use the Windows Proactor loop
        try:
            loop.run_until_complete(self.server.serve())
        finally:
            loop.close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=15)

    def upload(self, data: bytes, filename="leads.csv") -> dict:
        r = httpx.post(
            f"{self.url}/api/batches",
            files={"file": (filename, data, "text/csv")},
            headers=auth_headers(),
        )
        assert r.status_code in (202, 400), r.text
        return r.json()

    def slots_active(self) -> int:
        slots = getattr(self.app.state, "sse_slots", None)
        return slots.active if slots else 0


async def read_stream(url: str, *, last_event_id=None, query="", stop_after=None, timeout=30):
    """Read one SSE connection to its end (or until ``stop_after`` events, then disconnect)."""
    headers = {"Accept": "text/event-stream"}
    # M15: EventSource cannot send Authorization, so the browser first obtains a short-lived
    # stream ticket (authenticated) and passes it in the query string, as done here.
    base = url.rsplit("/events", 1)[0]
    async with httpx.AsyncClient(timeout=timeout) as tc:
        t = await tc.post(f"{base}/stream-ticket", headers=auth_headers())
    assert t.status_code == 200, t.text
    query = (query + "&" if query else "?") + "ticket=" + t.json()["ticket"]
    if last_event_id is not None:
        headers["Last-Event-ID"] = str(last_event_id)
    buf = ""
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("GET", url + query, headers=headers) as r:
            assert r.status_code == 200, await r.aread()
            assert r.headers["content-type"].startswith("text/event-stream")
            assert r.headers["cache-control"] == "no-cache"
            assert r.headers["x-accel-buffering"] == "no"
            async for chunk in r.aiter_text():
                buf += chunk
                if stop_after is not None and len(parse_sse(buf)[0]) >= stop_after:
                    break  # leaving the context closes the socket mid-stream
    return buf


def rows(n: int, t: str) -> list[tuple[str, str, str]]:
    texts = [NORTHSTAR, SPAM, BILLING]
    return [("email", f"{texts[i % 3]} {t} #{i}", "") for i in range(n)]


def persisted(db_url, batch_id):
    return query(db_url, "SELECT seq, event_type FROM app.batch_events WHERE batch_id = %s"
                         " ORDER BY seq", (batch_id,))  # fmt: skip


def event_seq(db_url, batch_id) -> int:
    return query(db_url, "SELECT event_seq FROM app.batches WHERE id = %s", (batch_id,))[0][0]


# ---------------------------------------------------------------- unit-level


def test_parse_cursor():
    assert parse_cursor(None) is None
    assert parse_cursor("") is None
    assert parse_cursor("abc") is None
    assert parse_cursor("-1") is None
    assert parse_cursor("1.5") is None
    assert parse_cursor("9" * 30) is None
    assert parse_cursor("0") == 0
    assert parse_cursor(" 42 ") == 42


# ---------------------------------------------------------------- connection and snapshot


async def test_initial_connection_sends_retry_and_snapshot(db_url, harness):
    t = tag()
    data = csv_bytes([*rows(2, t), ("fax", "bad source", "")])
    with LiveServer(db_url, harness, sse_max_lifetime_s=0.4) as srv:
        body = srv.upload(data, "snap.csv")
        bid = body["batch_id"]
        text = await read_stream(f"{srv.url}/api/batches/{bid}/events")
        detail = httpx.get(f"{srv.url}/api/batches/{bid}", headers=auth_headers()).json()
    assert text.startswith("retry: 3000\n\n")
    events, _ = parse_sse(text)
    snap = events[0]
    assert snap["event"] == "batch.snapshot"
    assert snap["id"] == event_seq(db_url, bid)  # id = current event_seq
    batch = snap["data"]["batch"]
    assert batch["id"] == bid and batch["filename"] == "snap.csv"
    assert batch["created_at"] == detail["created_at"]
    for key in (
        "status",
        "total_rows",
        "valid_rows",
        "invalid_rows",
        "queued_rows",
        "processing_rows",
        "completed_rows",
        "failed_rows",
        "duplicate_rows",
    ):
        assert batch[key] == detail[key], key
    assert (batch["status"], batch["total_rows"], batch["invalid_rows"]) == ("QUEUED", 3, 1)
    snap_rows = {r["row_number"]: r for r in snap["data"]["rows"]}
    for r in detail["rows"]:
        s = snap_rows[r["row_number"]]
        for key in ("status", "error_code", "lead_id", "lead_status", "is_duplicate"):
            assert s[key] == r[key]
    assert snap_rows[3]["status"] == "INVALID" and snap_rows[3]["error_code"] == "INVALID_SOURCE"
    # The snapshot is generated, never stored.
    assert "batch.snapshot" not in {e for _, e in persisted(db_url, bid)}
    # Nothing newer happened (no worker), so the snapshot is the only event.
    assert len(events) == 1


async def test_unknown_or_malformed_batch_is_404(db_url, harness):
    with LiveServer(db_url, harness) as srv:
        h = auth_headers()
        unknown = httpx.post(f"{srv.url}/api/batches/{uuid.uuid4()}/stream-ticket", headers=h)
        assert unknown.status_code == 404  # no ticket for a batch the workspace cannot see
        r = httpx.get(f"{srv.url}/api/batches/not-a-uuid/events", headers=h)
        assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
        # Without a ticket the stream is refused before any database work.
        assert httpx.get(f"{srv.url}/api/batches/{uuid.uuid4()}/events").status_code == 401
        assert srv.slots_active() == 0


# ---------------------------------------------------------------- cursors


async def test_valid_last_event_id_replays_only_newer_events_in_order(db_url, harness, db):
    t = tag()
    with LiveServer(db_url, harness) as srv:
        bid = srv.upload(csv_bytes(rows(3, t)))["batch_id"]
        await run_worker(db, harness)
        stored = persisted(db_url, bid)
        text = await read_stream(f"{srv.url}/api/batches/{bid}/events", last_event_id=2)
        # The ?last_event_id= query parameter is equivalent (used by the first EventSource URL).
        text_q = await read_stream(f"{srv.url}/api/batches/{bid}/events", query="?last_event_id=2")
    events, _ = parse_sse(text)
    assert [(e["id"], e["event"]) for e in events] == [s for s in stored if s[0] > 2]
    assert events[-1]["event"] == "batch.completed"  # and the server closed the stream
    assert parse_sse(text_q)[0] == events


@pytest.mark.parametrize("cursor", ["abc", "-5", "1.5", "999999"])
async def test_invalid_or_future_cursor_recovers_with_snapshot(db_url, harness, db, cursor):
    t = tag()
    with LiveServer(db_url, harness) as srv:
        bid = srv.upload(csv_bytes(rows(2, t)))["batch_id"]
        await run_worker(db, harness)
        text = await read_stream(f"{srv.url}/api/batches/{bid}/events", last_event_id=cursor)
    events, _ = parse_sse(text)
    assert [e["event"] for e in events] == ["batch.snapshot"]
    assert events[0]["id"] == event_seq(db_url, bid)
    assert events[0]["data"]["batch"]["status"] == "COMPLETED"
    assert events[0]["data"]["batch"]["completed_rows"] == 2


async def test_missing_cursor_on_completed_batch_gets_final_snapshot_and_closes(
    db_url, harness, db
):
    """A batch that finished before EventSource connected still delivers its final state."""
    t = tag()
    with LiveServer(db_url, harness) as srv:
        bid = srv.upload(csv_bytes(rows(3, t)))["batch_id"]
        await run_worker(db, harness)
        started = time.monotonic()
        text = await read_stream(f"{srv.url}/api/batches/{bid}/events")
        assert time.monotonic() - started < 3  # closed promptly, not left open
        assert srv.slots_active() == 0
    (snap,) = parse_sse(text)[0]
    assert snap["event"] == "batch.snapshot"
    assert [r["status"] for r in snap["data"]["rows"]] == ["COMPLETED"] * 3
    assert all(r["lead_id"] for r in snap["data"]["rows"])


# ---------------------------------------------------------------- live delivery


async def test_live_stream_with_concurrent_workers_is_ordered_complete_and_unique(
    db_url, harness, db
):
    t = tag()
    with LiveServer(db_url, harness) as srv:
        bid = srv.upload(csv_bytes([*rows(20, t), ("fax", "x", "")]))["batch_id"]
        reader = asyncio.create_task(read_stream(f"{srv.url}/api/batches/{bid}/events"))
        await asyncio.sleep(0.3)  # the stream is open and waiting before work starts
        report = await run_worker(db, harness, concurrency=8)
        text = await asyncio.wait_for(reader, 30)
    assert report.succeeded == 20
    events, _ = parse_sse(text)
    assert events[0]["event"] == "batch.snapshot"
    live = events[1:]
    ids = [e["id"] for e in live]
    assert ids == sorted(ids) and len(ids) == len(set(ids))  # ordered, no duplicates
    assert ids == list(range(events[0]["id"] + 1, event_seq(db_url, bid) + 1))  # no gaps
    assert [(e["id"], e["event"]) for e in live] == [
        s for s in persisted(db_url, bid) if s[0] > events[0]["id"]
    ]
    kinds = [e["event"] for e in live]
    assert kinds.count("row.processing") >= 20 and kinds.count("row.completed") == 20
    assert kinds[-1] == "batch.completed"
    final = live[-1]["data"]
    assert (final["completed_rows"], final["invalid_rows"], final["total_rows"]) == (20, 1, 21)
    last_progress = [e for e in live if e["event"] == "batch.progress"][-1]["data"]
    assert last_progress == {
        "queued": 0,
        "processing": 0,
        "completed": 20,
        "failed": 0,
        "invalid": 1,
        "duplicate": last_progress["duplicate"],
        "total": 21,
    }
    # The database itself holds one row per (batch, seq) - the primary key guarantees it.
    dupes = query(db_url, "SELECT seq FROM app.batch_events WHERE batch_id = %s"
                          " GROUP BY seq HAVING count(*) > 1", (bid,))  # fmt: skip
    assert dupes == []


async def test_heartbeat_is_sent_while_idle(db_url, harness):
    t = tag()
    with LiveServer(db_url, harness, sse_heartbeat_s=0.1, sse_max_lifetime_s=0.6) as srv:
        bid = srv.upload(csv_bytes(rows(1, t)))["batch_id"]
        text = await read_stream(f"{srv.url}/api/batches/{bid}/events")
    _, comments = parse_sse(text)
    assert comments.count(": ping") >= 3


async def test_stream_ends_at_max_lifetime_and_resumes_with_cursor(db_url, harness, db):
    t = tag()
    with LiveServer(db_url, harness, sse_max_lifetime_s=0.3) as srv:
        bid = srv.upload(csv_bytes(rows(2, t)))["batch_id"]
        first = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events"))[0]
        assert [e["event"] for e in first] == ["batch.snapshot"]  # lifetime ended, still QUEUED
        await run_worker(db, harness)
        resumed = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events",
                                              last_event_id=first[-1]["id"]))[0]  # fmt: skip
    assert resumed[0]["id"] == first[-1]["id"] + 1
    assert resumed[-1]["event"] == "batch.completed"


# ---------------------------------------------------------------- terminal batches


async def test_rejected_batch_stream_closes_with_snapshot_or_error(db_url, harness):
    with LiveServer(db_url, harness) as srv:
        body = srv.upload(b"name,text\nx,y\n")  # missing headers -> FAILED batch, no rows
        bid = body["error"]["details"]["batch_id"]
        snap = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events"))[0]
        replay = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events",
                                             last_event_id=0))[0]  # fmt: skip
        assert srv.slots_active() == 0
    assert [e["event"] for e in snap] == ["batch.snapshot"]
    assert snap[0]["data"]["batch"]["status"] == "FAILED"
    assert snap[0]["data"]["batch"]["error_code"] == "CSV_MISSING_HEADERS"
    assert snap[0]["data"]["rows"] == []
    assert [e["event"] for e in replay] == ["batch.error"]
    assert replay[0]["data"]["code"] == "CSV_MISSING_HEADERS"


async def test_failed_rows_are_streamed_and_batch_still_completes(db_url, harness, db):
    t = tag()
    with LiveServer(db_url, harness) as srv:
        bid = srv.upload(csv_bytes([("email", f"BOOM {t}", ""), ("dm", f"{BILLING} {t}", ""),
                                    ("dm", "", "")]))["batch_id"]  # fmt: skip
        reader = asyncio.create_task(read_stream(f"{srv.url}/api/batches/{bid}/events",
                                                 last_event_id=0))  # fmt: skip
        for _ in range(6):  # retries are rescheduled; make them due and run again
            await run_worker(db, harness)
            with psycopg.connect(db_url, autocommit=True) as c:
                c.execute("UPDATE app.job_queue SET available_at = now() WHERE status = 'QUEUED'"
                          " AND batch_row_id IN (SELECT id FROM app.batch_rows"
                          " WHERE batch_id = %s)", (bid,))  # fmt: skip
            if query(db_url, "SELECT status FROM app.batches WHERE id = %s", (bid,))[0][0] \
                    == "COMPLETED":  # fmt: skip
                break
        events = parse_sse(await asyncio.wait_for(reader, 30))[0]
    kinds = [e["event"] for e in events]
    assert kinds[0] == "batch.started" and kinds[-1] == "batch.completed"
    invalid = [e for e in events if e["event"] == "row.failed" and e["data"]["row_number"] == 3]
    assert invalid and invalid[0]["data"]["error_code"] == "INVALID_RAW_TEXT"
    terminal = [e for e in events if e["event"] == "row.failed" and e["data"]["row_number"] == 1
                and not e["data"]["retryable"]]  # fmt: skip
    assert terminal, kinds
    assert events[-1]["data"]["failed_rows"] == 1 and events[-1]["data"]["invalid_rows"] == 1


# ---------------------------------------------------------------- disconnects and restarts


async def test_client_disconnect_releases_stream_and_reconnect_loses_nothing(db_url, harness, db):
    t = tag()
    with LiveServer(db_url, harness) as srv:
        bid = srv.upload(csv_bytes(rows(6, t)))["batch_id"]
        # Drop the connection after the first two events (batch.started, batch.progress).
        first = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events",
                                            last_event_id=0, stop_after=2))[0]  # fmt: skip
        assert [e["id"] for e in first[:2]] == [1, 2]
        for _ in range(100):  # the server notices the dropped socket and frees the slot
            if srv.slots_active() == 0:
                break
            await asyncio.sleep(0.05)
        assert srv.slots_active() == 0
        # Processing never depends on a browser: it runs while nobody is connected.
        await run_worker(db, harness)
        rest = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events",
                                           last_event_id=first[1]["id"]))[0]  # fmt: skip
    seen = [e["id"] for e in first[:2]] + [e["id"] for e in rest]
    assert seen == list(range(1, event_seq(db_url, bid) + 1))
    assert rest[-1]["event"] == "batch.completed"


async def test_repeated_reconnects_during_processing_lose_and_duplicate_nothing(
    db_url, harness, db
):
    """Short-lived streams (lifetime 0.15 s) reconnecting with the last id, while workers run."""
    t = tag()
    with LiveServer(db_url, harness, sse_max_lifetime_s=0.15) as srv:
        bid = srv.upload(csv_bytes(rows(12, t)))["batch_id"]
        worker = asyncio.create_task(run_worker(db, harness, concurrency=4))
        collected, cursor, connections = [], 0, 0
        while True:
            connections += 1
            got = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events",
                                              last_event_id=cursor))[0]  # fmt: skip
            collected += got
            if got:
                cursor = got[-1]["id"]
            if got and got[-1]["event"] == "batch.completed":
                break
            assert connections < 400
        await worker
    ids = [e["id"] for e in collected]
    assert connections > 1
    assert ids == list(range(1, event_seq(db_url, bid) + 1))  # contiguous, unique, ordered


async def test_events_survive_backend_restart(db_url, harness, db):
    t = tag()
    with LiveServer(db_url, harness) as srv:
        bid = srv.upload(csv_bytes(rows(4, t)))["batch_id"]
        before = parse_sse(await read_stream(f"{srv.url}/api/batches/{bid}/events",
                                             last_event_id=0, stop_after=2))[0]  # fmt: skip
    # The API process is gone. The worker keeps processing; events land in PostgreSQL.
    await run_worker(db, harness)
    with LiveServer(db_url, harness) as restarted:  # a brand-new process state, empty memory
        after = parse_sse(await read_stream(f"{restarted.url}/api/batches/{bid}/events",
                                            last_event_id=before[1]["id"]))[0]  # fmt: skip
        snap = parse_sse(await read_stream(f"{restarted.url}/api/batches/{bid}/events"))[0]
    ids = [e["id"] for e in before[:2] + after]
    assert ids == list(range(1, event_seq(db_url, bid) + 1))
    assert after[-1]["event"] == "batch.completed"
    assert snap[0]["data"]["batch"]["completed_rows"] == 4


async def test_concurrent_stream_limit_per_ip(db_url, harness):
    t = tag()
    with LiveServer(db_url, harness, sse_max_streams_per_ip=2, sse_max_lifetime_s=1.5) as srv:
        bid = srv.upload(csv_bytes(rows(1, t)))["batch_id"]
        url = f"{srv.url}/api/batches/{bid}/events"
        third = httpx.post(f"{srv.url}/api/batches/{bid}/stream-ticket", headers=auth_headers())
        held = [asyncio.create_task(read_stream(url)) for _ in range(2)]
        for _ in range(100):
            if srv.slots_active() == 2:
                break
            await asyncio.sleep(0.02)
        r = httpx.get(url, params={"ticket": third.json()["ticket"]})
        assert r.status_code == 429 and r.headers["retry-after"] == "5"
        await asyncio.gather(*held)
        assert srv.slots_active() == 0
        assert httpx.get(f"{srv.url}/api/batches/{bid}", headers=auth_headers()).status_code == 200


# ---------------------------------------------------------------- connection discipline


async def test_no_database_connection_is_held_while_sleeping(db_url, harness):
    t = tag()
    with make_client(db_url, harness) as client:
        bid = upload(client, csv_bytes(rows(1, t))).json()["batch_id"]
    database = Database(db_url, default_scope=DEFAULT_SCOPE, max_size=2)
    await database.open()
    await database.pool.wait()
    in_use_while_sleeping = []

    async def sleep(_):
        # M15: a returned connection first has its tenant context cleared by the pool's reset
        # callback (one round-trip); let that finish before sampling.
        for _ in range(50):
            stats = database.pool.get_stats()
            if stats["pool_size"] == stats["pool_available"]:
                break
            await asyncio.sleep(0.005)
        in_use_while_sleeping.append(stats["pool_size"] - stats["pool_available"])
        await asyncio.sleep(0)

    ticks = iter(range(10_000))
    frames = []
    try:
        async for frame in stream_batch_events(
            database, uuid.UUID(bid), None,
            StreamConfig(poll_interval_s=0, heartbeat_s=1e9, max_lifetime_s=20),
            clock=lambda: next(ticks) * 1.0, sleep=sleep,
        ):  # fmt: skip
            frames.append(frame)
    finally:
        await database.close()
    assert len(in_use_while_sleeping) >= 5
    assert set(in_use_while_sleeping) == {0}
    assert frames[1].startswith("id: ") and "event: batch.snapshot" in frames[1]


# ---------------------------------------------------------------- slot lifecycle (M11 fix)


async def _asgi_stream(app, bid, *, send, receive):
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": f"/api/batches/{bid}/events", "raw_path": b"",
        "query_string": b"ticket=" + app.state.stream_tickets.issue(bid, DEFAULT_WS, DEFAULT_USER).encode(),
        "root_path": "", "client": ("10.9.9.9", 5555),
        "server": ("test", 80), "headers": [(b"accept", b"text/event-stream")],
    }  # fmt: skip
    await app(scope, receive, send)


@pytest.fixture
async def asgi_app(db_url, harness):
    app = create_app(Settings(_env_file=None, database_url=db_url, batch_uploads_per_window=1000,
                              **FAST), services_factory=harness.factory(),
                     auth_verifier=TEST_VERIFIER)  # fmt: skip
    async with app.router.lifespan_context(app):
        yield app


def _active(app) -> int:
    slots = getattr(app.state, "sse_slots", None)
    return slots.active if slots else 0


async def _new_batch(app) -> str:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://t", headers=auth_headers()
    ) as client:
        r = await client.post("/api/batches", files={"file": ("l.csv", csv_bytes(rows(1, tag())),
                                                               "text/csv")})  # fmt: skip
    assert r.status_code == 202, r.text
    return r.json()["batch_id"]


async def test_slot_released_when_client_left_before_headers_were_sent(asgi_app):
    """The client is gone before the first byte: the stream generator never starts."""
    bid = await _new_batch(asgi_app)

    async def send(message):
        raise OSError("client disconnected")  # the very first send (response start) fails

    async def receive():
        return {"type": "http.disconnect"}

    with contextlib.suppress(OSError):  # the middleware may log it as a 500 instead
        await _asgi_stream(asgi_app, bid, send=send, receive=receive)
    assert _active(asgi_app) == 0


async def test_slot_released_when_client_disconnects_before_first_event(asgi_app):
    bid = await _new_batch(asgi_app)
    sent = []

    async def send(message):
        sent.append(message["type"])

    async def receive():
        return {"type": "http.disconnect"}  # disconnected from the start

    await asyncio.wait_for(_asgi_stream(asgi_app, bid, send=send, receive=receive), 10)
    assert _active(asgi_app) == 0


async def test_slot_released_when_the_stream_raises(asgi_app, monkeypatch):
    bid = await _new_batch(asgi_app)
    import app.api.batches as batches_api

    async def broken(*args, **kwargs):
        raise RuntimeError("database exploded mid-stream")
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(batches_api, "stream_batch_events", broken)

    async def send(message):
        pass

    async def receive():
        await asyncio.sleep(3600)

    with contextlib.suppress(RuntimeError):  # logged as a 500 by the middleware
        await _asgi_stream(asgi_app, bid, send=send, receive=receive)
    assert _active(asgi_app) == 0


async def test_slot_released_when_setup_fails_after_acquire(asgi_app, monkeypatch):
    bid = await _new_batch(asgi_app)
    import app.api.batches as batches_api

    def broken_config(**kwargs):
        raise RuntimeError("bad configuration")

    monkeypatch.setattr(batches_api, "StreamConfig", broken_config)

    async def send(message):
        pass

    async def receive():
        return {"type": "http.disconnect"}

    with contextlib.suppress(RuntimeError):  # logged as a 500 by the middleware
        await _asgi_stream(asgi_app, bid, send=send, receive=receive)
    assert _active(asgi_app) == 0


def test_slot_lease_release_is_idempotent():
    from app.orchestration.batch_stream import StreamSlots

    slots = StreamSlots(per_ip=1, total=2)
    lease = slots.lease("a")
    assert lease is not None and slots.lease("a") is None
    other = slots.lease("b")
    for _ in range(3):
        lease.release()
    assert slots.active == 1  # releasing twice never frees someone else's slot
    other.release()
    assert slots.active == 0
