"""Live end-to-end ingestion with production wiring (real LLMs, real DNS/HTTP).

Requires LIVE_DATABASE_URL pointing at a *disposable* local database (migrations are applied,
data is not reset). Excluded from CI; run manually: pytest -m live tests/live/test_live_ingest.py
"""

import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.persistence.migrate import apply_migrations, load_migrations

pytestmark = pytest.mark.live

SAMPLES = {
    "ps_request_example": (
        "email",
        "Hey team, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to automate our invoice processing ASAP. Budget around $8k, need something live next month.",
    ),
    "ps_sample_1": (
        "email",
        "fwd: hi!! got your contact from a friend. we run a 40-person logistics startup called FreightPulse (freightpulse.com) and our ops team is drowning in manual whatsapp orders. can we hop on a call this week? need to fix this before Q1. - Neha, neha@freightpulse.com",
    ),
    "ps_sample_2": (
        "dm",
        "hey do u guys build custom ai agents? we might need one for our clinic soon, let me know pricing. reach me at doc.rahul99@gmail.com",
    ),
    "ps_csv_northstar": (
        "email",
        "Hi, I'm Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration by next month, budget $12k. Reach me at aarav@northstar.ai",
    ),
    "ps_csv_spam": ("form", "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!"),
    "ps_csv_support": (
        "dm",
        "looking for help with a billing bug on our account, no email attached",
    ),
}


@pytest.fixture(scope="module")
def live_client():
    url = os.environ.get("LIVE_DATABASE_URL")
    if not url:
        pytest.skip("LIVE_DATABASE_URL not set")
    with psycopg.connect(url, autocommit=True) as conn:
        apply_migrations(conn, load_migrations())
    settings = Settings(database_url=url, app_env="dev", dns_nameservers="1.1.1.1,8.8.8.8")
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.mark.parametrize("name", list(SAMPLES))
def test_live_ps_samples(live_client, name):
    source, raw = SAMPLES[name]
    raw = f"{raw} (test {uuid.uuid4().hex[:6]})"
    response = live_client.post("/api/ingest", json={"source": source, "raw_text": raw})
    assert response.status_code == 201, response.text
    body = response.json()
    print(f"\n{name}: {body['status']} | {body['routing_reason']}")
    print(f"   enrichment={body['enrichment']}")
    expected = {
        "ps_sample_2": {"NEEDS_REVIEW"},
        "ps_csv_spam": {"REJECTED"},
        "ps_csv_support": {"NEEDS_REVIEW"},
    }.get(name, {"AUTO_QUALIFIED", "NEEDS_REVIEW"})  # depends on live DNS/HTTP of the domain
    assert body["status"] in expected
    assert body["extraction_outcome"] == "VALID"
