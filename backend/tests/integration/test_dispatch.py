"""M9: worker dispatch debounce and failure handling against PostgreSQL.

GitHub is replaced by an in-process fake client here; these tests prove the debounce and
error semantics, NOT a real GitHub Actions run (that needs the workflow on the remote).
"""

import asyncio

import psycopg
import pytest

from app.config import Settings
from app.jobs.dispatch import DispatchError, WorkerDispatcher
from app.main import create_app
from app.orchestration.services import make_services
from app.persistence.db import Database
from tests.auth_support import DEFAULT_SCOPE, authed_client

from .fakes import Harness

pytestmark = pytest.mark.integration


class FakeGitHub:
    def __init__(self, error: Exception | None = None):
        self.reasons: list[str] = []
        self.error = error

    async def dispatch(self, reason: str) -> None:
        await asyncio.sleep(0.01)
        self.reasons.append(reason)
        if self.error:
            raise self.error


@pytest.fixture(autouse=True)
def reset_signal(db_url):
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("UPDATE app.worker_signals SET last_dispatch_at = 'epoch'")


@pytest.fixture
async def db(db_url):
    database = Database(db_url, default_scope=DEFAULT_SCOPE, max_size=8)
    await database.open()
    await database.pool.wait()
    yield database
    await database.close()


def dispatch_audits(db_url):
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            "SELECT outcome, metadata->>'reason', metadata->>'error' FROM app.audit_events"
            " WHERE event_type = 'WORKER_DISPATCH' ORDER BY id DESC LIMIT 5"
        ).fetchall()


async def test_five_rapid_requests_dispatch_once(db, db_url):
    github = FakeGitHub()
    dispatcher = WorkerDispatcher(db, github, debounce_s=15)
    outcomes = await asyncio.gather(*(dispatcher.request("lead_retry") for _ in range(5)))
    assert sorted(outcomes) == ["DEBOUNCED"] * 4 + ["DISPATCHED"]
    assert github.reasons == ["lead_retry"]
    assert dispatch_audits(db_url)[0] == ("DISPATCHED", "lead_retry", None)


async def test_dispatches_again_after_the_debounce_window(db, db_url):
    github = FakeGitHub()
    dispatcher = WorkerDispatcher(db, github, debounce_s=15)
    assert await dispatcher.request("lead_retry") == "DISPATCHED"
    assert await dispatcher.request("lead_retry") == "DEBOUNCED"
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE app.worker_signals SET last_dispatch_at = now() - interval '16 seconds'"
        )
    assert await dispatcher.request("lead_retry") == "DISPATCHED"
    assert len(github.reasons) == 2


async def test_debounce_is_shared_across_dispatcher_instances(db):
    """Two API instances share worker_signals, so only one of them calls GitHub."""
    a, b = FakeGitHub(), FakeGitHub()
    results = await asyncio.gather(
        WorkerDispatcher(db, a).request("lead_retry"),
        WorkerDispatcher(db, b).request("lead_retry"),
    )
    assert sorted(results) == ["DEBOUNCED", "DISPATCHED"]
    assert len(a.reasons) + len(b.reasons) == 1


async def test_github_failure_is_audited_and_never_raised(db, db_url):
    dispatcher = WorkerDispatcher(db, FakeGitHub(DispatchError("GITHUB_REJECTED", 401)))
    assert await dispatcher.request("lead_retry") == "FAILED"
    assert dispatch_audits(db_url)[0] == ("FAILED", "lead_retry", "GITHUB_REJECTED")


async def test_disabled_dispatcher_touches_nothing(db, db_url):
    dispatcher = WorkerDispatcher(db, None)
    assert await dispatcher.request("lead_retry") == "DISABLED"
    with psycopg.connect(db_url) as conn:
        (at,) = conn.execute("SELECT last_dispatch_at FROM app.worker_signals").fetchone()
    assert at.year == 1970


async def test_reason_must_be_a_fixed_code(db):
    with pytest.raises(ValueError, match="unknown dispatch reason"):
        await WorkerDispatcher(db, FakeGitHub()).request("lead from rohan@acme.io")


def test_ingest_failure_wakes_the_worker_without_delaying_the_response(db_url):
    """The API's failure path queues the job and requests a dispatch in the background."""
    harness = Harness()

    def boom(_):
        raise RuntimeError("provider SDK exploded")

    harness.extractor.script = boom
    github = FakeGitHub()

    def factory():
        async def build(settings, db):
            services = await harness.factory()(settings, db)
            return make_services(
                settings, db, services.orchestrator, dispatcher=WorkerDispatcher(db, github)
            )

        return build

    settings = Settings(_env_file=None, database_url=db_url)
    with authed_client(create_app(settings, services_factory=factory())) as client:
        response = client.post(
            "/api/ingest", json={"source": "email", "raw_text": "Dispatch probe 7f3a for M9."}
        )
        assert response.status_code == 202
    # Leaving the client closes the app, which awaits background dispatches.
    assert github.reasons == ["lead_retry"]


def test_dispatch_is_off_outside_production_unless_enabled():
    common = dict(
        _env_file=None, github_dispatch_token="github_pat_x", github_owner="o", github_repo="r"
    )
    assert Settings(**common).worker_dispatch_active is False
    assert Settings(**common, worker_dispatch_enabled=True).worker_dispatch_active is True
    assert Settings(_env_file=None, worker_dispatch_enabled=True).worker_dispatch_active is False
