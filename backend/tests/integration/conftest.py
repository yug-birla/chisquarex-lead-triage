import os
import uuid

import psycopg
import pytest

from app.persistence.migrate import apply_migrations, load_migrations
from tests.auth_support import DEFAULT_WS, create_workspace, with_workspace


def _reset_schema(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS app CASCADE")


@pytest.fixture(scope="session")
def db_url() -> str:
    """A freshly migrated throwaway database (TEST_DATABASE_URL is wiped)."""
    url = os.environ["TEST_DATABASE_URL"]
    _reset_schema(url)
    with psycopg.connect(url, autocommit=True) as conn:
        apply_migrations(conn, load_migrations())
    # M15: every test runs in one default workspace owned by the default test user; direct
    # fixture connections are bound to it so their inserts get its workspace_id.
    create_workspace(url, workspace_id=DEFAULT_WS)
    return with_workspace(url, DEFAULT_WS)


@pytest.fixture
def conn(db_url):
    with psycopg.connect(db_url, autocommit=True) as connection:
        yield connection


def fingerprint() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex


def insert_lead(conn, **overrides) -> uuid.UUID:
    values = {"fingerprint": fingerprint(), "source": "email"} | overrides
    columns = ", ".join(values)
    placeholders = ", ".join(["%s"] * len(values))
    row = conn.execute(
        f"INSERT INTO app.leads ({columns}) VALUES ({placeholders}) RETURNING id",
        tuple(values.values()),
    ).fetchone()
    return row[0]


def insert_submission(conn, lead_id) -> uuid.UUID:
    return conn.execute(
        "INSERT INTO app.submissions (lead_id, source, raw_text, fingerprint, channel) "
        "VALUES (%s, 'email', 'hello', %s, 'API') RETURNING id",
        (lead_id, fingerprint()),
    ).fetchone()[0]


def insert_batch(conn) -> uuid.UUID:
    return conn.execute(
        "INSERT INTO app.batches (filename) VALUES ('t.csv') RETURNING id"
    ).fetchone()[0]
