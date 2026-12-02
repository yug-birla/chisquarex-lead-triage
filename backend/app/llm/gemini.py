"""Gemini adapter (Generative Language REST API, ``generateContent``).

Errors are classified from the google.rpc error body:
- 429 RESOURCE_EXHAUSTED: per-day quota (QuotaFailure quotaId contains ``PerDay``) is
  QUOTA_EXHAUSTED and cools down until the Pacific-midnight reset (owner correction C-2);
  otherwise RATE_LIMITED with the provider ``RetryInfo.retryDelay``.
- API_KEY_INVALID / 401 / 403 -> AUTH_ERROR; other 4xx -> BAD_REQUEST; 5xx -> PROVIDER_ERROR.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.domain.extraction import NULLABLE_FACT_FIELDS
from app.llm.transport import JsonPoster
from app.llm.types import ProviderError, ProviderResponse

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
PACIFIC = ZoneInfo("America/Los_Angeles")
RESET_SAFETY_MARGIN = timedelta(minutes=5)

_NULLABLE_STRING = {"type": "STRING", "nullable": True}
RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "extracted": {
            "type": "OBJECT",
            "properties": {
                "contact_name": _NULLABLE_STRING,
                "email": _NULLABLE_STRING,
                "company_name": _NULLABLE_STRING,
                "company_domain": _NULLABLE_STRING,
                "intent": {
                    "type": "STRING",
                    "enum": ["SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN"],
                },
                "urgency": {"type": "STRING", "enum": ["HIGH", "MEDIUM", "LOW"]},
                "budget": _NULLABLE_STRING,
                "summary": {"type": "STRING"},
                "confidence_score": {"type": "NUMBER"},
                "missing_fields": {
                    "type": "ARRAY",
                    "items": {"type": "STRING", "enum": list(NULLABLE_FACT_FIELDS)},
                },
            },
            "required": [
                "contact_name", "email", "company_name", "company_domain", "intent",
                "urgency", "budget", "summary", "confidence_score", "missing_fields",
            ],
        },
        "signals": {
            "type": "OBJECT",
            "properties": {"actionable_business_request": {"type": "BOOLEAN"}},
            "required": ["actionable_business_request"],
        },
    },
    "required": ["extracted", "signals"],
}  # fmt: skip


class GeminiAdapter:
    name = "gemini"

    def __init__(
        self,
        model: str,
        poster: JsonPoster,
        *,
        max_output_tokens: int = 2048,
        thinking_budget: int | None = None,
    ) -> None:
        self.model = model.removeprefix("models/")
        self._poster = poster
        self._max_output_tokens = max_output_tokens
        self._thinking_budget = thinking_budget

    def next_daily_reset(self, now: datetime) -> datetime:
        """Gemini daily quotas reset at midnight Pacific time."""
        local = now.astimezone(PACIFIC)
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight + RESET_SAFETY_MARGIN

    def build_payload(self, system: str, user: str) -> dict[str, Any]:
        generation: dict[str, Any] = {
            "temperature": 0,
            "maxOutputTokens": self._max_output_tokens,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        }
        if self._thinking_budget is not None:
            generation["thinkingConfig"] = {"thinkingBudget": self._thinking_budget}
        return {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": generation,
        }

    async def generate(
        self, *, system: str, user: str, api_key: str, timeout_s: float
    ) -> ProviderResponse:
        url = f"{BASE_URL}/models/{self.model}:generateContent"
        result = await self._poster(
            url,
            headers={"x-goog-api-key": api_key},
            payload=self.build_payload(system, user),
            timeout_s=timeout_s,
        )
        if result.status != 200:
            raise classify_gemini_error(result.status, result.body)
        return parse_gemini_success(result.body, result.status)


def parse_gemini_success(body: str, status: int) -> ProviderResponse:
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ProviderError("PROVIDER_ERROR", "non-JSON success body", http_status=status) from exc
    feedback = data.get("promptFeedback") or {}
    if feedback.get("blockReason"):
        raise ProviderError(
            "BAD_REQUEST", f"prompt blocked: {feedback['blockReason']}", http_status=status
        )
    candidates = data.get("candidates") or []
    if not candidates:
        raise ProviderError("PROVIDER_ERROR", "no candidates returned", http_status=status)
    candidate = candidates[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    finish = candidate.get("finishReason")
    if finish in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}:
        raise ProviderError("BAD_REQUEST", f"response blocked: {finish}", http_status=status)
    # An empty text (e.g. MAX_TOKENS spent on reasoning) is left for the validator to reject
    # as INVALID_JSON, which triggers the bounded repair retry / provider fallback.
    usage = data.get("usageMetadata") or {}
    return ProviderResponse(
        text=text,
        http_status=status,
        prompt_tokens=usage.get("promptTokenCount"),
        completion_tokens=usage.get("candidatesTokenCount"),
    )


def classify_gemini_error(status: int, body: str) -> ProviderError:
    try:
        error = json.loads(body).get("error") or {}
    except (json.JSONDecodeError, AttributeError):
        error = {}
    message = str(error.get("message") or f"HTTP {status}")[:300]
    rpc_status = error.get("status", "")
    details = error.get("details") or []

    reasons = {d.get("reason") for d in details if isinstance(d, dict)}
    if status in (401, 403) or "API_KEY_INVALID" in reasons or rpc_status == "UNAUTHENTICATED":
        return ProviderError("AUTH_ERROR", message, http_status=status)

    if status == 429 or rpc_status == "RESOURCE_EXHAUSTED":
        retry_after = None
        daily = "per day" in message.lower()
        for detail in details:
            if not isinstance(detail, dict):
                continue
            if detail.get("@type", "").endswith("RetryInfo"):
                retry_after = _parse_duration(detail.get("retryDelay"))
            for violation in detail.get("violations") or []:
                quota_id = str(violation.get("quotaId", "")) + str(violation.get("quotaMetric", ""))
                if "PerDay" in quota_id or "per_day" in quota_id.lower():
                    daily = True
        return ProviderError(
            "QUOTA_EXHAUSTED" if daily else "RATE_LIMITED",
            message,
            http_status=status,
            retry_after_s=retry_after,
            daily_quota=daily,
        )
    if 400 <= status < 500:
        return ProviderError("BAD_REQUEST", message, http_status=status)
    return ProviderError("PROVIDER_ERROR", message, http_status=status)


def _parse_duration(value: Any) -> float | None:
    """google.protobuf.Duration JSON form, e.g. ``"38s"`` or ``"1.5s"``."""
    if not isinstance(value, str) or not value.endswith("s"):
        return None
    try:
        return max(0.0, float(value[:-1]))
    except ValueError:
        return None
