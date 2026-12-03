from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.auth_support import authed_client

pytestmark = pytest.mark.integration


def client_for(url: str) -> TestClient:
    return authed_client(create_app(Settings(_env_file=None, database_url=url, ready_timeout_s=3)))


def test_ready_with_migrated_database(db_url):
    with client_for(db_url) as client:
        response = client.get("/api/ready")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"]["db"] == "ok"
    assert body["checks"]["migrations"] == "ok"
    assert body["checks"]["webhook_configured"] is False


def test_ready_reports_pending_migrations(db_url):
    """An empty database is reachable but not ready until migrations run."""
    parts = urlsplit(db_url)
    empty_url = urlunsplit(parts._replace(path="/lead_triage_empty"))
    with psycopg.connect(db_url, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS lead_triage_empty")
        admin.execute("CREATE DATABASE lead_triage_empty")
    with client_for(empty_url) as client:
        response = client.get("/api/ready")
    assert response.status_code == 503
    details = response.json()["error"]["details"]
    assert details["db"] == "ok"
    assert details["migrations"].startswith("pending: 0001")
