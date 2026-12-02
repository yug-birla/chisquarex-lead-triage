# ruff: noqa: F811
# F811: shared fixtures imported from test_batches. The receiver and the API test client run
# on their own threads, so blocking calls from the tests do not stall them.
"""M12: outbound webhook delivery, settings and retry against PostgreSQL.

Requests are sent by the real ``WebhookDeliveryService`` through the real ``SecureHttpClient``
to a real local HTTP receiver. Only the address policy differs from production (plain http to
127.0.0.1 is allowed for the receiver); the SSRF tests use the production webhook policy.
"""

import asyncio
import json
import logging
import socket
import threading
import time
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import pytest
from aiohttp.abc import AbstractResolver
from fastapi.testclient import TestClient

from app.config import Settings
from app.enrichment.coordinator import EnrichmentCoordinator
from app.jobs.handlers import BatchRowJobHandler, LeadJobHandler, WebhookJobHandler
from app.jobs.worker import Lane, Worker, WorkerConfig
from app.main import create_app
from app.orchestration.pipeline import PipelineOrchestrator
from app.orchestration.services import make_services
from app.security.http_client import WEBHOOK_POLICY, SecureHttpClient
from app.webhooks import delivery as delivery_mod
from app.webhooks.delivery import USER_AGENT, WebhookDeliveryService

from .test_batches import (  # noqa: F401 - fixtures
    NORTHSTAR,
    SPAM,
    csv_bytes,
    db,
    harness,
    isolate_queue,
    query,
    tag,
    upload,
)

pytestmark = pytest.mark.integration

SECRET = "op-secret-" + "x" * 40  # synthetic test value


# ---------------------------------------------------------------- local receiver


class Receiver:
    """Threaded HTTP server. ``script`` is a list of (status, headers, delay_s, body) consumed
    one per request; when it is empty, requests get 200."""

    def __init__(self):
        self.requests: list[dict] = []
        self.script: list[tuple] = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                receiver.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "json": json.loads(raw) if raw else None,
                    }
                )
                status, headers, delay, body = (
                    receiver.script.pop(0) if receiver.script else (200, {}, 0, b'{"ok":true}')
                )
                if delay:
                    time.sleep(delay)
                try:
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the client gave up (timeout test)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path="/hook/abcd1234") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def respond(self, *statuses, headers=None, delay=0, body=b"{}"):
        for s in statuses:
            self.script.append((s, headers or {}, delay, body))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.close()


def local_sender(port: int, resolver=None) -> SecureHttpClient:
    """The production client with a policy that admits the local receiver (http, its port)."""
    policy = replace(
        WEBHOOK_POLICY,
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({port}),
        address_allowed=lambda ip: True,
    )
    return SecureHttpClient(policy, inner_resolver=resolver, user_agent=USER_AGENT)


class StaticResolver(AbstractResolver):
    def __init__(self, table):
        self.table = table

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host not in self.table:
            raise OSError(f"unknown host {host}")
        return [
            {
                "hostname": host,
                "host": ip,
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for ip in self.table[host]
        ]

    async def close(self):
        pass


PUBLIC_DNS = StaticResolver(
    {
        "webhook.site": ["93.184.215.14"],
        "discord.com": ["162.159.128.233"],
        "hooks.slack.com": ["52.89.214.238"],
        "rebind.example": ["127.0.0.1"],
        "internal.example": ["10.0.0.7"],
        "mixed.example": ["93.184.215.14", "192.168.0.2"],
    }
)


# ---------------------------------------------------------------- app and worker helpers


def set_config(db_url, url, enabled=True):
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.webhook_configs SET url = %s, enabled = %s WHERE id = 1", (url, enabled)
        )


@pytest.fixture(autouse=True)
def reset_webhook_config(db_url):
    set_config(db_url, None, True)
    yield
    set_config(db_url, None, True)


def factory(harness, sender, resolver=None):
    async def build(settings, db):
        orchestrator = PipelineOrchestrator(
            db, harness.extractor, EnrichmentCoordinator(harness.mx, harness.web)
        )
        return make_services(
            settings,
            db,
            orchestrator,
            webhooks=WebhookDeliveryService(db, sender),
            webhook_resolver=resolver,
        )

    return build


def make_client(db_url, harness, sender, resolver=PUBLIC_DNS, **settings):
    values = {
        "database_url": db_url,
        "operator_secret": SECRET,
        "batch_uploads_per_window": 1000,
    } | settings
    app = create_app(
        Settings(_env_file=None, **values), services_factory=factory(harness, sender, resolver)
    )
    return TestClient(app)


def ingest_qualified(client, text=None):
    r = client.post(
        "/api/ingest", json={"source": "email", "raw_text": text or f"{NORTHSTAR} {tag()}"}
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "AUTO_QUALIFIED"
    return body


def delivery_of(db_url, lead_id):
    rows = query(
        db_url,
        "SELECT id, status, attempt_count, last_status_code, last_error_code,"
        " payload, idempotency_key, next_attempt_at FROM app.webhook_deliveries"
        " WHERE lead_id = %s ORDER BY created_at",
        (lead_id,),
    )
    assert len(rows) == 1, rows
    keys = (
        "id",
        "status",
        "attempt_count",
        "last_status_code",
        "last_error_code",
        "payload",
        "idempotency_key",
        "next_attempt_at",
    )
    return dict(zip(keys, rows[0], strict=True))


def attempts_of(db_url, delivery_id):
    rows = query(
        db_url,
        "SELECT attempt_no, trigger, status_code, error_code, adapter,"
        " request_body, destination_redacted FROM app.webhook_attempts"
        " WHERE delivery_id = %s ORDER BY attempt_no",
        (delivery_id,),
    )
    keys = (
        "attempt_no",
        "trigger",
        "status_code",
        "error_code",
        "adapter",
        "request_body",
        "destination",
    )
    return [dict(zip(keys, r, strict=True)) for r in rows]


def job_of(db_url, delivery_id):
    rows = query(
        db_url,
        "SELECT status, attempt_count, max_attempts, trigger,"
        " EXTRACT(EPOCH FROM available_at - now())::int, locked_by"
        " FROM app.job_queue WHERE delivery_id = %s ORDER BY created_at",
        (delivery_id,),
    )
    keys = ("status", "attempt_count", "max_attempts", "trigger", "due_in_s", "locked_by")
    return [dict(zip(keys, r, strict=True)) for r in rows]


def lead_of(db_url, lead_id):
    return query(
        db_url, "SELECT lead_status, webhook_status FROM app.leads WHERE id = %s", (lead_id,)
    )[0]


def make_due(db_url, delivery_id):
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.job_queue SET available_at = now() WHERE delivery_id = %s"
            " AND status = 'QUEUED'",
            (delivery_id,),
        )


async def run_webhook_worker(db, sender, **config):
    service = WebhookDeliveryService(db, sender)
    values = dict(
        lanes=(Lane("webhook", ("DELIVER_WEBHOOK",), 3),),
        max_runtime_s=30.0,
        drain_reserve_s=2.0,
        idle_exit_s=0.2,
        due_horizon_s=0.2,
        poll_interval_s=0.05,
        job_heartbeat_s=0.2,
        run_heartbeat_s=0.5,
    )
    values.update(config)
    return await Worker(db, [WebhookJobHandler(service)], config=WorkerConfig(**values)).run()


# ================================================================ immediate API delivery


def test_auto_qualified_lead_is_delivered_by_the_api_first_attempt(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    # The response is produced before the attempt: it must never claim success.
    assert body["webhook_status"] == "PENDING"
    d = delivery_of(db_url, body["lead_id"])
    assert d["status"] == "DELIVERED" and d["attempt_count"] == 1 and d["last_status_code"] == 200
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "DELIVERED")
    [job] = job_of(db_url, d["id"])
    assert job["status"] == "SUCCEEDED" and job["locked_by"].startswith("api:")  # PC-02
    [attempt] = attempts_of(db_url, d["id"])
    assert attempt["attempt_no"] == 1 and attempt["trigger"] == "AUTO"
    assert attempt["adapter"] == "generic" and attempt["status_code"] == 200
    assert attempt["destination"] == f"http://127.0.0.1:{receiver.port}/…1234"

    [req] = receiver.requests
    assert req["json"] == d["payload"] == attempt["request_body"]  # canonical, unchanged
    assert req["json"]["event_id"] == str(d["id"]) and req["json"]["event_type"] == "lead.qualified"
    assert req["json"]["lead"]["extracted"]["company_name"] == "Northstar Robotics"
    h = req["headers"]
    assert h["idempotency-key"] == h["x-event-id"] == str(d["id"])
    assert h["x-webhook-schema-version"] == "1.0" and h["user-agent"] == USER_AGENT
    assert h["content-type"].startswith("application/json")
    assert d["idempotency_key"] == f"lead:{body['lead_id']}:qualified:{body['pipeline_run_id']}"


def test_non_qualified_leads_create_no_delivery(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        r = client.post("/api/ingest", json={"source": "dm", "raw_text": f"{SPAM} {tag()}"})
    assert r.json()["status"] == "REJECTED" and r.json()["webhook_status"] == "NOT_REQUIRED"
    assert (
        query(
            db_url,
            "SELECT count(*) FROM app.webhook_deliveries WHERE lead_id = %s",
            (r.json()["lead_id"],),
        )[0][0]
        == 0
    )
    assert receiver.requests == []


def test_duplicate_submission_creates_no_second_delivery(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    text = f"{NORTHSTAR} {tag()}"
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        first = ingest_qualified(client, text)
        again = client.post("/api/ingest", json={"source": "form", "raw_text": text})
    assert again.status_code == 200 and again.json()["duplicate"] is True
    delivery_of(db_url, first["lead_id"])  # asserts exactly one delivery
    assert len(receiver.requests) == 1


# ================================================================ retries via the worker


async def test_500_500_200_is_retried_on_schedule_and_delivered(db_url, harness, receiver, db):
    set_config(db_url, receiver.url())
    receiver.respond(500, 500)
    sender = local_sender(receiver.port)
    with make_client(db_url, harness, sender) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    [job] = job_of(db_url, d["id"])
    assert d["status"] == "PENDING" and d["last_error_code"] == "HTTP_500"
    assert job["status"] == "QUEUED" and 25 <= job["due_in_s"] <= 30  # attempt 2 after 30 s
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "PENDING")

    report = await run_webhook_worker(db, local_sender(receiver.port))
    assert report.claimed == 0  # not due yet: the schedule is respected
    make_due(db_url, d["id"])
    await run_webhook_worker(db, local_sender(receiver.port))
    [job] = job_of(db_url, d["id"])
    assert job["status"] == "QUEUED" and 115 <= job["due_in_s"] <= 120  # attempt 3 after 2 min
    make_due(db_url, d["id"])
    await run_webhook_worker(db, local_sender(receiver.port))

    d = delivery_of(db_url, body["lead_id"])
    assert d["status"] == "DELIVERED" and d["attempt_count"] == 3
    assert [(a["attempt_no"], a["status_code"]) for a in attempts_of(db_url, d["id"])] == [
        (1, 500),
        (2, 500),
        (3, 200),
    ]
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "DELIVERED")
    # Same delivery, same snapshot and the same idempotency key on every retry.
    assert len(receiver.requests) == 3
    assert {r["headers"]["idempotency-key"] for r in receiver.requests} == {str(d["id"])}
    assert all(r["json"] == d["payload"] for r in receiver.requests)
    [job] = job_of(db_url, d["id"])
    assert job["status"] == "SUCCEEDED" and job["attempt_count"] == 3


async def test_four_failures_fail_the_delivery_but_never_the_lead(db_url, harness, receiver, db):
    set_config(db_url, receiver.url())
    receiver.respond(503, 500, 503, 502)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    # Attempt 1 by the API: +30 s. Attempts 2 and 3 by the worker: +2 min, then +10 min.
    assert 25 <= job_of(db_url, d["id"])[0]["due_in_s"] <= 30
    for low, high in [(115, 120), (595, 600), (None, None)]:
        make_due(db_url, d["id"])
        await run_webhook_worker(db, local_sender(receiver.port))
        if low is not None:
            assert low <= job_of(db_url, d["id"])[0]["due_in_s"] <= high
    d = delivery_of(db_url, body["lead_id"])
    assert d["status"] == "FAILED" and d["attempt_count"] == 4 and d["last_status_code"] == 502
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "FAILED")
    [job] = job_of(db_url, d["id"])
    assert job["status"] == "FAILED" and job["attempt_count"] == job["max_attempts"] == 4
    assert len(receiver.requests) == 4  # maximum four automatic attempts
    await run_webhook_worker(db, local_sender(receiver.port))
    assert len(receiver.requests) == 4


@pytest.mark.parametrize("status", [400, 404, 401, 422])
def test_other_4xx_are_not_retried(db_url, harness, receiver, status):
    set_config(db_url, receiver.url())
    receiver.respond(status)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    assert d["status"] == "FAILED" and d["last_error_code"] == f"HTTP_{status}"
    assert job_of(db_url, d["id"])[0]["status"] == "FAILED"
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "FAILED")
    assert len(receiver.requests) == 1


@pytest.mark.parametrize("status", [408, 425, 429, 500, 503])
def test_retryable_statuses_schedule_a_retry(db_url, harness, receiver, status):
    set_config(db_url, receiver.url())
    receiver.respond(status)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    [job] = job_of(db_url, d["id"])
    assert d["status"] == "PENDING" and d["last_error_code"] == f"HTTP_{status}"
    assert job["status"] == "QUEUED" and d["next_attempt_at"] is not None


def test_retry_after_is_honoured_and_capped(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    receiver.respond(429, headers={"Retry-After": "300"})
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        first = ingest_qualified(client)
        receiver.respond(503, headers={"Retry-After": "86400"})
        second = ingest_qualified(client)
    assert 295 <= job_of(db_url, delivery_of(db_url, first["lead_id"])["id"])[0]["due_in_s"] <= 300
    assert 895 <= job_of(db_url, delivery_of(db_url, second["lead_id"])["id"])[0]["due_in_s"] <= 900


def test_timeout_is_retryable(db_url, harness, receiver, monkeypatch):
    monkeypatch.setattr(delivery_mod, "TOTAL_TIMEOUT_S", 0.5)
    set_config(db_url, receiver.url())
    receiver.respond(200, delay=2)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    [attempt] = attempts_of(db_url, d["id"])
    assert attempt["error_code"] == "TIMEOUT" and attempt["status_code"] is None
    assert d["status"] == "PENDING" and job_of(db_url, d["id"])[0]["status"] == "QUEUED"


def test_connection_refused_is_retryable(db_url, harness):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed again: nothing listens there
    set_config(db_url, f"http://127.0.0.1:{port}/hook")
    with make_client(db_url, harness, local_sender(port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    assert attempts_of(db_url, d["id"])[0]["error_code"] == "CONNECTION_FAILED"
    assert d["status"] == "PENDING" and job_of(db_url, d["id"])[0]["status"] == "QUEUED"


def test_redirect_is_not_followed_and_not_retried(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    receiver.respond(302, headers={"Location": receiver.url("/elsewhere")})
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    assert d["status"] == "FAILED" and d["last_error_code"] == "HTTP_REDIRECT"
    assert [r["path"] for r in receiver.requests] == ["/hook/abcd1234"]


@pytest.mark.parametrize(
    ("url", "enabled", "code"),
    [(None, True, "WEBHOOK_NOT_CONFIGURED"), ("RECEIVER", False, "WEBHOOK_DISABLED")],
)
def test_unconfigured_or_disabled_fails_without_sending(
    db_url, harness, receiver, url, enabled, code
):
    set_config(db_url, receiver.url() if url else None, enabled)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    [attempt] = attempts_of(db_url, d["id"])
    assert d["status"] == "FAILED" and attempt["error_code"] == code
    assert attempt["request_body"] is None and receiver.requests == []
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "FAILED")


# ================================================================ SSRF at delivery time


def test_dns_rebinding_at_delivery_time_is_blocked(db_url, harness, receiver):
    """Saved while public; resolves to 127.0.0.1 when sending. Production policy."""
    rebinding = StaticResolver({"hooks.example": ["127.0.0.1"]})
    sender = SecureHttpClient(WEBHOOK_POLICY, inner_resolver=rebinding, user_agent=USER_AGENT)
    set_config(db_url, "https://hooks.example/abc")
    with make_client(db_url, harness, sender) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    [attempt] = attempts_of(db_url, d["id"])
    assert attempt["error_code"] == "UNSAFE_DESTINATION" and attempt["status_code"] is None
    assert d["status"] == "FAILED" and job_of(db_url, d["id"])[0]["status"] == "FAILED"
    assert receiver.requests == []


def test_unsafe_stored_destination_is_refused_at_send_time(db_url, harness):
    """A config row that bypassed the API (e.g. edited in SQL) is still re-validated."""
    sender = SecureHttpClient(WEBHOOK_POLICY, user_agent=USER_AGENT)
    set_config(db_url, "https://169.254.169.254/latest/meta-data")
    with make_client(db_url, harness, sender) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    assert attempts_of(db_url, d["id"])[0]["error_code"] == "UNSAFE_DESTINATION"
    assert d["status"] == "FAILED"


# ================================================================ adapters end to end


@pytest.mark.parametrize(
    ("host", "path", "adapter"),
    [
        ("discord.com", "/api/webhooks/1234/tokenWXYZ", "discord"),
        ("hooks.slack.com", "/services/T000/B000/keyQRST", "slack"),
    ],
)
def test_discord_and_slack_receive_their_formats(db_url, harness, receiver, host, path, adapter):
    sender = local_sender(receiver.port, StaticResolver({host: ["127.0.0.1"]}))
    set_config(db_url, f"http://{host}:{receiver.port}{path}")
    with make_client(db_url, harness, sender) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    [attempt] = attempts_of(db_url, d["id"])
    [req] = receiver.requests
    assert attempt["adapter"] == adapter and req["json"] == attempt["request_body"]
    assert d["status"] == "DELIVERED"
    if adapter == "discord":
        assert set(req["json"]) == {"content", "embeds", "allowed_mentions"}
        assert "Northstar Robotics" in req["json"]["content"]
    else:
        assert set(req["json"]) == {"text", "blocks"}
        assert "Northstar Robotics" in req["json"]["text"]
    assert req["headers"]["idempotency-key"] == str(d["id"])
    assert attempt["destination"].endswith("…" + path[-4:])


# ================================================================ reliability


async def test_snapshot_is_reused_after_lead_and_destination_change(db_url, harness, receiver, db):
    set_config(db_url, receiver.url("/old/aaaa"))
    receiver.respond(500)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.leads SET company_name = 'Renamed Corp' WHERE id = %s", (body["lead_id"],)
        )
    set_config(db_url, receiver.url("/new/bbbb"))
    make_due(db_url, d["id"])
    await run_webhook_worker(db, local_sender(receiver.port))
    old, new = receiver.requests
    assert (old["path"], new["path"]) == ("/old/aaaa", "/new/bbbb")  # current destination
    assert old["json"] == new["json"] == d["payload"]  # same snapshot, same event_id
    assert new["json"]["lead"]["extracted"]["company_name"] == "Northstar Robotics"


async def test_api_and_worker_racing_for_one_job_send_once(db_url, harness, receiver, db):
    set_config(db_url, None)  # first API attempt fails terminally: we only want the row
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    # Re-open it as a fresh AUTO job (as finalize leaves it) and point at the receiver.
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.webhook_deliveries SET status = 'PENDING' WHERE id = %s", (d["id"],)
        )
        conn.execute(
            "INSERT INTO app.job_queue (job_type, delivery_id, max_attempts,"
            " idempotency_key) VALUES ('DELIVER_WEBHOOK', %s, 4, %s)",
            (d["id"], f"deliver:{d['id']}"),
        )
        dup = conn.execute(
            "INSERT INTO app.job_queue (job_type, delivery_id, max_attempts,"
            " idempotency_key) VALUES ('DELIVER_WEBHOOK', %s, 4, %s)"
            " ON CONFLICT DO NOTHING RETURNING id",
            (d["id"], f"deliver:{d['id']}"),
        ).fetchone()
    assert dup is None  # only one active job per delivery
    set_config(db_url, receiver.url())
    service = WebhookDeliveryService(db, local_sender(receiver.port))
    results = await asyncio.gather(*[service.run_now(d["id"], f"api:racer{i}") for i in range(5)])
    assert sum(r == "DELIVERED" for r in results) == 1 and results.count(None) == 4
    assert len(receiver.requests) == 1


class StealingSender:
    """While the first owner's request is in flight, its lease expires and another worker
    reclaims the job and delivers it. The first owner then gets a 500."""

    def __init__(self, db_url, db, inner, delivery_id):
        self.db_url, self.db, self.inner, self.delivery_id = db_url, db, inner, delivery_id
        self.calls = 0
        self.thief_result = None

    async def request(self, method, url, **kwargs):
        self.calls += 1
        if self.calls == 1:
            with psycopg.connect(self.db_url, autocommit=True) as conn:
                conn.execute(
                    "UPDATE app.job_queue SET lease_expires_at = now() - interval '1s'"
                    " WHERE delivery_id = %s AND status = 'RUNNING'",
                    (self.delivery_id,),
                )
            thief = WebhookDeliveryService(self.db, self.inner)
            self.thief_result = await thief.run_now(self.delivery_id, "worker:thief")
            return await self.inner.request(method, url, **kwargs)  # receiver answers 500
        return await self.inner.request(method, url, **kwargs)


async def test_stale_worker_cannot_overwrite_a_newer_result(db_url, harness, receiver, db):
    set_config(db_url, None)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.webhook_deliveries SET status = 'PENDING' WHERE id = %s", (d["id"],)
        )
        conn.execute(
            "INSERT INTO app.job_queue (job_type, delivery_id, max_attempts,"
            " idempotency_key) VALUES ('DELIVER_WEBHOOK', %s, 4, %s)",
            (d["id"], f"deliver:{d['id']}"),
        )
    set_config(db_url, receiver.url())
    receiver.respond(200, 500)  # thief gets 200; the stale owner's own request gets 500
    sender = StealingSender(db_url, db, local_sender(receiver.port), d["id"])
    stale = WebhookDeliveryService(db, sender)
    assert await stale.run_now(d["id"], "worker:stale") == "STALE"
    assert sender.thief_result == "DELIVERED"
    after = delivery_of(db_url, body["lead_id"])
    assert after["status"] == "DELIVERED" and after["last_status_code"] == 200
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "DELIVERED")
    jobs = job_of(db_url, d["id"])
    assert jobs[-1]["status"] == "SUCCEEDED"
    # Both requests really happened, so both are in the history (honest audit).
    codes = {a["status_code"] for a in attempts_of(db_url, d["id"]) if a["status_code"]}
    assert codes == {200, 500}


async def test_api_crash_after_claim_is_recovered_by_the_worker(db_url, harness, receiver, db):
    set_config(db_url, receiver.url())
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        # Simulate the API dying right after it leased the job: the attempt never happens.
        orig = delivery_mod.WebhookDeliveryService.run_now

        async def crash_after_claim(self, delivery_id, owner):
            await self.claim_for_delivery(delivery_id, owner)
            return "CRASHED"

        delivery_mod.WebhookDeliveryService.run_now = crash_after_claim
        try:
            body = ingest_qualified(client)
        finally:
            delivery_mod.WebhookDeliveryService.run_now = orig
    d = delivery_of(db_url, body["lead_id"])
    [job] = job_of(db_url, d["id"])
    assert job["status"] == "RUNNING" and job["locked_by"].startswith("api:")
    assert receiver.requests == []
    report = await run_webhook_worker(db, local_sender(receiver.port))
    assert report.claimed == 0  # the lease is still live: no double delivery
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.job_queue SET lease_expires_at = now() - interval '1s'"
            " WHERE delivery_id = %s",
            (d["id"],),
        )
    await run_webhook_worker(db, local_sender(receiver.port))
    d = delivery_of(db_url, body["lead_id"])
    assert d["status"] == "DELIVERED" and d["attempt_count"] == 1
    [job] = job_of(db_url, d["id"])
    assert job["status"] == "SUCCEEDED" and job["attempt_count"] == 2  # the lease expiry counts
    assert len(receiver.requests) == 1


async def test_crash_mid_attempt_on_last_lease_fails_delivery_via_sweep(db_url, harness, db):
    set_config(db_url, None)
    with make_client(db_url, harness, local_sender(1)) as client:
        body = ingest_qualified(client)
    d = delivery_of(db_url, body["lead_id"])
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.webhook_deliveries SET status = 'PENDING' WHERE id = %s", (d["id"],)
        )
        conn.execute(
            "UPDATE app.leads SET webhook_status = 'PENDING' WHERE id = %s", (body["lead_id"],)
        )
        conn.execute(
            "INSERT INTO app.job_queue (job_type, delivery_id, max_attempts,"
            " idempotency_key, status, attempt_count, locked_by, locked_at,"
            " lease_expires_at) VALUES ('DELIVER_WEBHOOK', %s, 4, %s, 'RUNNING', 4,"
            " 'worker:dead', now(), now() - interval '1s')",
            (d["id"], f"deliver:{d['id']}"),
        )
    report = await run_webhook_worker(db, local_sender(1))
    assert report.swept == 1
    after = delivery_of(db_url, body["lead_id"])
    assert after["status"] == "FAILED" and after["last_error_code"] == "ATTEMPTS_EXHAUSTED"
    assert lead_of(db_url, body["lead_id"]) == ("AUTO_QUALIFIED", "FAILED")


# ================================================================ manual retry


def test_manual_retry_only_for_failed_and_reuses_the_delivery(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    receiver.respond(404)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
        lead_id = body["lead_id"]
        d = delivery_of(db_url, lead_id)
        assert d["status"] == "FAILED"

        r = client.post(f"/api/leads/{lead_id}/webhook/retry")  # destination fixed: 200 next
        assert r.status_code == 202, r.text
        assert r.json()["delivery_id"] == str(d["id"]) and r.json()["webhook_status"] == "PENDING"
        after = delivery_of(db_url, lead_id)
        assert after["status"] == "DELIVERED" and after["id"] == d["id"]
        attempts = attempts_of(db_url, d["id"])
        assert [(a["attempt_no"], a["trigger"], a["status_code"]) for a in attempts] == [
            (1, "AUTO", 404),
            (2, "MANUAL", 200),
        ]
        assert receiver.requests[0]["json"] == receiver.requests[1]["json"]
        assert {q["headers"]["idempotency-key"] for q in receiver.requests} == {str(d["id"])}
        manual = job_of(db_url, d["id"])[-1]
        assert manual["trigger"] == "MANUAL" and manual["max_attempts"] == 1

        again = client.post(f"/api/leads/{lead_id}/webhook/retry")
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "WEBHOOK_RETRY_NOT_ALLOWED"
        assert client.post(f"/api/leads/{uuid.uuid4()}/webhook/retry").status_code == 404
        assert client.post("/api/leads/not-a-uuid/webhook/retry").status_code == 404
        spam = client.post("/api/ingest", json={"source": "dm", "raw_text": f"{SPAM} {tag()}"})
        no_delivery = client.post(f"/api/leads/{spam.json()['lead_id']}/webhook/retry")
        assert no_delivery.status_code == 409
    assert lead_of(db_url, lead_id) == ("AUTO_QUALIFIED", "DELIVERED")


async def test_manual_retry_rejected_while_pending(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    receiver.respond(503)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
        r = client.post(f"/api/leads/{body['lead_id']}/webhook/retry")
    assert r.status_code == 409 and "PENDING" in r.json()["error"]["message"]


def test_attempt_history_endpoint(db_url, harness, receiver):
    set_config(db_url, receiver.url())
    receiver.respond(400, body=b'{"error":"bad","token":"leaky-value"}')
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        body = ingest_qualified(client)
        r = client.get(f"/api/leads/{body['lead_id']}/webhook/attempts")
        assert client.get(f"/api/leads/{uuid.uuid4()}/webhook/attempts").status_code == 404
    data = r.json()
    assert r.status_code == 200 and data["webhook_status"] == "FAILED"
    [entry] = data["deliveries"]
    assert entry["delivery"]["status"] == "FAILED" and entry["delivery"]["retry_allowed"] is True
    assert entry["delivery"]["attempt_in_progress"] is False
    [attempt] = entry["attempts"]
    assert attempt["status_code"] == 400 and attempt["error_code"] == "HTTP_400"
    assert attempt["destination_redacted"].endswith("…1234")
    assert "leaky-value" not in attempt["response_excerpt"]


# ================================================================ settings API


def put(client, body, secret=SECRET):
    headers = {} if secret is None else {"X-Operator-Secret": secret}
    return client.put("/api/settings/webhook", json=body, headers=headers)


def test_get_settings_redacts_and_reports_stats(db_url, harness, receiver):
    set_config(db_url, "https://discord.com/api/webhooks/123/SECRETtoken9876")
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        r = client.get("/api/settings/webhook")
    data = r.json()
    assert r.status_code == 200
    assert data["configured"] is True and data["enabled"] is True and data["adapter"] == "discord"
    assert data["destination_redacted"] == "https://discord.com/…9876"
    assert "SECRETtoken" not in r.text
    assert {"pending", "delivered", "failed", "total", "attempts"} <= set(data["recent_deliveries"])


def test_put_requires_a_valid_operator_secret(db_url, harness, receiver):
    good = {"url": "https://webhook.site/abc-1234", "enabled": True}
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        missing = put(client, good, secret=None)
        wrong = put(client, good, secret="not-the-secret")
        empty = put(client, good, secret="")
    assert (missing.status_code, missing.json()["error"]["code"]) == (
        401,
        "OPERATOR_SECRET_REQUIRED",
    )
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (403, "OPERATOR_SECRET_INVALID")
    assert empty.status_code == 401
    assert query(db_url, "SELECT url FROM app.webhook_configs")[0][0] is None


def test_failed_secrets_are_throttled(db_url, harness, receiver):
    good = {"url": "https://webhook.site/abc-1234", "enabled": True}
    with make_client(
        db_url, harness, local_sender(receiver.port), webhook_settings_per_minute=100
    ) as client:
        codes = [put(client, good, secret=f"wrong-{i}").status_code for i in range(6)]
        after = put(client, good)  # even the right secret waits out the lockout
    assert codes == [403] * 5 + [429]
    assert after.status_code == 429 and "retry-after" in after.headers


def test_put_rate_limit(db_url, harness, receiver):
    good = {"url": "https://webhook.site/abc-1234", "enabled": True}
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        codes = [put(client, good).status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


def test_put_valid_destination(db_url, harness, receiver):
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        r = put(client, {"url": "https://webhook.site/abc-1234", "enabled": False})
        r2 = put(client, {"url": "https://hooks.slack.com/services/T0/B0/zzzz", "enabled": True})
        cleared = put(client, {"url": None, "enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["destination_redacted"] == "https://webhook.site/…1234"
    assert r.json()["enabled"] is False and r.json()["adapter"] == "generic"
    assert r2.json()["adapter"] == "slack"
    assert cleared.json()["configured"] is False
    audit = query(
        db_url,
        "SELECT metadata FROM app.audit_events WHERE event_type ="
        " 'WEBHOOK_CONFIG_UPDATED' ORDER BY id DESC LIMIT 3",
    )
    assert audit[2][0]["destination"] == "https://webhook.site/…1234"
    assert all("abc-1234" not in json.dumps(a[0]) for a in audit)


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("http://webhook.site/x", "WEBHOOK_URL_INVALID"),
        ("https://webhook.site:8443/x", "WEBHOOK_URL_UNSAFE"),
        ("https://10.0.0.1/x", "WEBHOOK_URL_UNSAFE"),
        ("https://127.0.0.1/x", "WEBHOOK_URL_UNSAFE"),
        ("https://[::1]/x", "WEBHOOK_URL_UNSAFE"),
        ("https://localhost/x", "WEBHOOK_URL_UNSAFE"),
        ("https://rebind.example/x", "WEBHOOK_URL_UNSAFE"),  # host resolves to loopback
        ("https://internal.example/x", "WEBHOOK_URL_UNSAFE"),  # host resolves to 10/8
        ("https://mixed.example/x", "WEBHOOK_URL_UNSAFE"),  # one private answer is enough
        ("https://nxdomain.example/x", "WEBHOOK_URL_INVALID"),
        ("https://u:p@webhook.site/x", "WEBHOOK_URL_UNSAFE"),
        (123, "WEBHOOK_URL_INVALID"),
    ],
)
def test_put_rejects_unsafe_or_invalid_urls(db_url, harness, receiver, url, code):
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        r = put(client, {"url": url, "enabled": True})
    assert r.status_code == 400 and r.json()["error"]["code"] == code, r.text
    assert query(db_url, "SELECT url FROM app.webhook_configs")[0][0] is None


@pytest.mark.parametrize(
    "body",
    [
        {"url": "https://webhook.site/x"},
        {"url": None},
        {"url": None, "enabled": "yes"},
        {"url": None, "enabled": True, "secret": "x"},
        [1],
    ],
)
def test_put_validates_the_body(db_url, harness, receiver, body):
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        r = put(client, body)
    assert r.status_code == 400


def test_put_without_url_keeps_the_saved_destination(db_url, harness, receiver):
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        assert (
            put(client, {"url": "https://webhook.site/abc-1234", "enabled": True}).status_code
            == 200
        )
        r = put(client, {"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert r.json()["destination_redacted"] == "https://webhook.site/…1234"
    assert query(db_url, "SELECT url, enabled FROM app.webhook_configs") == [
        ("https://webhook.site/abc-1234", False)
    ]


def test_put_without_server_secret_is_unavailable(db_url, harness, receiver):
    with make_client(db_url, harness, local_sender(receiver.port), operator_secret=None) as client:
        r = put(client, {"url": "https://webhook.site/x", "enabled": True})
    assert r.status_code == 503


def test_operator_secret_never_reaches_db_logs_or_responses(db_url, harness, receiver, caplog):
    caplog.set_level(logging.DEBUG)
    with make_client(db_url, harness, local_sender(receiver.port)) as client:
        ok = put(client, {"url": "https://webhook.site/abc-1234", "enabled": True})
        bad = put(
            client,
            {"url": "https://webhook.site/abc-1234", "enabled": True},
            secret=SECRET + "-wrong",
        )
        got = client.get("/api/settings/webhook")
    assert ok.status_code == 200 and bad.status_code == 403
    for response in (ok, bad, got):
        assert SECRET not in response.text
    assert SECRET not in caplog.text
    with psycopg.connect(db_url) as conn:
        for table in ("webhook_configs", "audit_events", "webhook_attempts", "job_queue"):
            dump = conn.execute(
                f"SELECT coalesce(string_agg(t::text, ''), '') FROM app.{table} t"
            ).fetchone()[0]
            assert SECRET not in dump, table


# ================================================================ M11/M10 regression


async def test_batch_rows_qualify_and_webhooks_flow_without_breaking_batch_events(
    db_url, harness, receiver, db
):
    """Lead lane and webhook lane run together in one worker; batch events stay gap-free."""
    set_config(db_url, receiver.url())
    t = tag()
    rows = [
        ("email", f"{NORTHSTAR} {t} #{i}", "") if i % 2 == 0 else ("dm", f"{SPAM} {t} #{i}", "")
        for i in range(8)
    ]
    sender = local_sender(receiver.port)
    with make_client(db_url, harness, sender) as client:
        r = upload(client, csv_bytes(rows))
    bid = r.json()["batch_id"]
    services = await factory(harness, sender)(Settings(_env_file=None), db)
    handlers = [
        LeadJobHandler(db, services.orchestrator, budget_s=5),
        BatchRowJobHandler(db, services.orchestrator, budget_s=5),
        WebhookJobHandler(WebhookDeliveryService(db, local_sender(receiver.port))),
    ]
    config = WorkerConfig(
        lanes=(
            Lane("lead", ("PROCESS_SUBMISSION", "PROCESS_BATCH_ROW"), 4),
            Lane("webhook", ("DELIVER_WEBHOOK",), 3),
        ),
        max_runtime_s=60.0,
        drain_reserve_s=5.0,
        idle_exit_s=0.5,
        due_horizon_s=0.5,
        poll_interval_s=0.05,
        job_heartbeat_s=0.2,
        run_heartbeat_s=0.5,
    )
    report = await Worker(db, handlers, config=config).run()
    await services.aclose()
    assert report.stale == 0
    status, completed = query(
        db_url, "SELECT status, completed_rows FROM app.batches WHERE id = %s", (bid,)
    )[0]
    assert (status, completed) == ("COMPLETED", 8)
    seqs = [
        s
        for (s,) in query(
            db_url, "SELECT seq FROM app.batch_events WHERE batch_id = %s ORDER BY seq", (bid,)
        )
    ]
    assert seqs == list(range(1, len(seqs) + 1))
    delivered = query(
        db_url,
        "SELECT d.status, count(*) FROM app.webhook_deliveries d"
        " JOIN app.batch_rows r ON r.lead_id = d.lead_id"
        " WHERE r.batch_id = %s GROUP BY d.status",
        (bid,),
    )
    assert delivered == [("DELIVERED", 4)]
    assert len(receiver.requests) == 4
