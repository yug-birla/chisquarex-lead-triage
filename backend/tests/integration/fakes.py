"""Test doubles for the two external boundaries (LLM provider, live DNS/HTTP).

They feed the *real* normalization, triage, persistence and API code. Production wiring
(`build_production_services`) never uses them.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from app.domain.extraction import (
    build_fallback_extraction,
    normalize_extraction,
    parse_model_output,
)
from app.enrichment.coordinator import EnrichmentCoordinator
from app.enrichment.email_domain import MxLookupError
from app.llm.gateway import ExtractionOutcome
from app.llm.types import LLMCallRecord
from app.orchestration.pipeline import PipelineOrchestrator
from app.orchestration.services import make_services
from app.security.http_client import SecureHttpError, SecureResponse


def model_json(**overrides) -> str:
    extracted = {
        "contact_name": None, "email": None, "company_name": None, "company_domain": None,
        "intent": "UNKNOWN", "urgency": "LOW", "budget": None, "summary": "A message.",
        "confidence_score": 0.5, "missing_fields": [],
    }  # fmt: skip
    actionable = overrides.pop("actionable", True)
    extracted |= overrides
    return json.dumps(
        {"extracted": extracted, "signals": {"actionable_business_request": actionable}}
    )


class FakeExtractor:
    """``script(raw_text)`` returns model JSON text, an ExtractionOutcome, or raises."""

    def __init__(self, script: Callable[[str], object]):
        self.script = script
        self.calls: list[str] = []

    async def extract(self, raw_text: str, *, budget_s: float) -> ExtractionOutcome:
        self.calls.append(raw_text)
        result = self.script(raw_text)
        if isinstance(result, ExtractionOutcome):
            return result
        envelope = parse_model_output(result)
        record = LLMCallRecord("gemini", "fake-model", "gemini-1", 1, "SUCCESS", 200, 5, 10, 5)
        return ExtractionOutcome(
            result=normalize_extraction(envelope, raw_text),
            provider="gemini",
            model="fake-model",
            credential_alias="gemini-1",
            calls=[record],
            raw_output_excerpt=result,
        )


def fallback_outcome() -> ExtractionOutcome:
    calls = [
        LLMCallRecord("gemini", "m", "gemini-1", 1, "TIMEOUT"),
        LLMCallRecord("groq", "m", "default", 2, "AUTH_ERROR", 401),
    ]
    return ExtractionOutcome(result=build_fallback_extraction(2, "AUTH_ERROR"), calls=calls)


class FakeMx:
    def __init__(self, table: dict):
        self.table = table
        self.queries: list[str] = []

    async def mx(self, domain):
        self.queries.append(domain)
        value = self.table.get(domain, MxLookupError("NXDOMAIN", "domain does not exist"))
        if isinstance(value, Exception):
            raise value
        return value


class FakeWeb:
    def __init__(self, table: dict):
        self.table = table
        self.urls: list[str] = []

    async def request(self, method, url, *, total_timeout_s, **_):
        self.urls.append(url)
        value = self.table.get(url, SecureHttpError("DNS_FAILED", "host could not be resolved"))
        if isinstance(value, Exception):
            raise value
        return value

    async def close(self):
        pass


def html(url: str, title: str = "Acme", status: int = 200) -> SecureResponse:
    body = f"<html><title>{title}</title></html>".encode()
    return SecureResponse(status, url, {"content-type": "text/html"}, body, False, [])


class Harness:
    def __init__(self):
        self.extractor = FakeExtractor(lambda text: model_json())
        self.mx = FakeMx({})
        self.web = FakeWeb({})

    def factory(self):
        async def build(settings, db):
            coordinator = EnrichmentCoordinator(self.mx, self.web)
            orchestrator = PipelineOrchestrator(db, self.extractor, coordinator)
            return make_services(settings, db, orchestrator)

        return build
