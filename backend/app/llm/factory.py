"""Builds the production gateway from settings. Only real providers are wired here."""

from __future__ import annotations

from app.config import Settings
from app.llm.gateway import LLMGateway, ProviderSlot
from app.llm.gemini import GeminiAdapter
from app.llm.groq import GroqAdapter
from app.llm.ratelimit import TokenBucket
from app.llm.state import CredentialStateStore
from app.llm.transport import JsonPoster
from app.llm.types import Credential


def build_gateway(
    settings: Settings, state: CredentialStateStore, poster: JsonPoster
) -> LLMGateway:
    slots: list[ProviderSlot] = []
    gemini_creds = settings.gemini_credentials()
    if gemini_creds and settings.gemini_model:
        slots.append(
            ProviderSlot(
                GeminiAdapter(
                    settings.gemini_model, poster, thinking_budget=settings.gemini_thinking_budget
                ),
                [
                    Credential("gemini", alias, key.get_secret_value())
                    for alias, key in gemini_creds
                ],
                TokenBucket(settings.gemini_rpm),
            )
        )
    if settings.groq_api_key and settings.groq_model:
        slots.append(
            ProviderSlot(
                GroqAdapter(
                    settings.groq_model, poster, reasoning_effort=settings.groq_reasoning_effort
                ),
                [Credential("groq", "default", settings.groq_api_key.get_secret_value())],
                TokenBucket(settings.groq_rpm),
            )
        )
    return LLMGateway(slots, state, call_timeout_s=settings.llm_call_timeout_s)
