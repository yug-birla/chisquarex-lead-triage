from datetime import UTC, datetime, timedelta

import pytest

from app.llm.state import PostgresCredentialStateStore
from app.persistence.db import Database
from tests.auth_support import DEFAULT_SCOPE

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


async def test_cooldown_and_disable_are_shared_through_postgres(db_url):
    db = Database(db_url, default_scope=DEFAULT_SCOPE)
    await db.open()
    try:
        api_view = PostgresCredentialStateStore(db)
        worker_view = PostgresCredentialStateStore(db)
        alias = f"k-{NOW.timestamp()}"

        assert (await api_view.load("gemini", alias)).eligible(NOW)

        later = NOW + timedelta(hours=17)
        await worker_view.set_cooldown("gemini", alias, later, "QUOTA_EXHAUSTED")
        state = await api_view.load("gemini", alias)
        assert state.cooldown_until == later and not state.eligible(NOW)
        assert state.eligible(later)

        # A shorter cooldown never shortens an existing longer one.
        await api_view.set_cooldown("gemini", alias, NOW + timedelta(seconds=30), "RATE_LIMITED")
        assert (await worker_view.load("gemini", alias)).cooldown_until == later

        await api_view.disable("gemini", alias, "AUTH_ERROR")
        assert not (await worker_view.load("gemini", alias)).eligible(later + timedelta(days=1))
    finally:
        await db.close()
