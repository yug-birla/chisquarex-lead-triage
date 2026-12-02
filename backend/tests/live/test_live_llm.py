"""Live provider checks (DG-5). Excluded from CI (`-m 'not live'`); run manually with real keys:

    pytest -m live tests/live -q

Each test is skipped unless that provider's key and model are configured.
"""

import pytest

from app.config import Settings
from app.llm.gateway import LLMGateway, ProviderSlot
from app.llm.gemini import GeminiAdapter
from app.llm.groq import GroqAdapter
from app.llm.state import InMemoryCredentialStateStore
from app.llm.transport import AiohttpJsonPoster
from app.llm.types import Credential

pytestmark = pytest.mark.live

PS_SAMPLE_1 = (
    "fwd: hi!! got your contact from a friend. we run a 40-person logistics startup called "
    "FreightPulse (freightpulse.com) and our ops team is drowning in manual whatsapp orders. "
    "can we hop on a call this week? need to fix this before Q1. - Neha, neha@freightpulse.com"
)


def _settings() -> Settings:
    return Settings()


async def _run(slot: ProviderSlot, poster: AiohttpJsonPoster):
    gateway = LLMGateway([slot], InMemoryCredentialStateStore())
    try:
        return await gateway.extract(PS_SAMPLE_1, budget_s=60)
    finally:
        await poster.close()


async def test_live_gemini_extracts_ps_sample_1():
    settings = _settings()
    creds = settings.gemini_credentials()
    if not (creds and settings.gemini_model):
        pytest.skip("GEMINI_API_KEYS / GEMINI_MODEL not configured")
    poster = AiohttpJsonPoster()
    adapter = GeminiAdapter(settings.gemini_model, poster,
                            thinking_budget=settings.gemini_thinking_budget)  # fmt: skip
    alias, key = creds[0]
    outcome = await _run(
        ProviderSlot(adapter, [Credential("gemini", alias, key.get_secret_value())]), poster
    )
    assert outcome.result.outcome == "VALID", [(c.outcome, c.error_message) for c in outcome.calls]
    ext = outcome.result.extraction
    assert ext.email == "neha@freightpulse.com"
    assert ext.company_domain == "freightpulse.com"
    assert ext.intent in ("SALES", "PARTNERSHIP")


async def test_live_groq_extracts_ps_sample_1():
    settings = _settings()
    if not (settings.groq_api_key and settings.groq_model):
        pytest.skip("GROQ_API_KEY / GROQ_MODEL not configured")
    poster = AiohttpJsonPoster()
    slot = ProviderSlot(
        GroqAdapter(settings.groq_model, poster),
        [Credential("groq", "default", settings.groq_api_key.get_secret_value())],
    )
    outcome = await _run(slot, poster)
    assert outcome.result.outcome == "VALID", [(c.outcome, c.error_message) for c in outcome.calls]
    assert outcome.result.extraction.email == "neha@freightpulse.com"
