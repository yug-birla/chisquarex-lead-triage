"""Groq adapter (OpenAI-compatible chat completions, JSON mode).

Daily limits (RPD/TPD) honour the provider ``retry-after`` header; without one the gateway
uses a conservative 24 h cooldown (owner correction C-2). ``json_validate_failed`` (Groq
rejected the model's own non-JSON output) is treated as INVALID_JSON so the repair retry runs.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.llm.transport import JsonPoster, parse_retry_after
from app.llm.types import ProviderError, ProviderResponse

URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqAdapter:
    name = "groq"

    def __init__(
        self,
        model: str,
        poster: JsonPoster,
        *,
        max_tokens: int = 2048,
        reasoning_effort: str | None = None,
    ) -> None:
        self.model = model
        self._poster = poster
        # Reasoning models spend completion tokens on hidden reasoning before the JSON answer.
        self._max_tokens = max_tokens
        self._reasoning_effort = reasoning_effort

    def next_daily_reset(self, now: datetime) -> None:
        return None  # no documented fixed boundary; rely on retry-after or a 24 h cooldown

    def build_payload(self, system: str, user: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": self._max_tokens,
            "response_format": {"type": "json_object"},
        }
        if self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort
        return payload

    async def generate(
        self, *, system: str, user: str, api_key: str, timeout_s: float
    ) -> ProviderResponse:
        result = await self._poster(
            URL,
            headers={"Authorization": f"Bearer {api_key}"},
            payload=self.build_payload(system, user),
            timeout_s=timeout_s,
        )
        if result.status != 200:
            raise classify_groq_error(result.status, result.body, result.headers)
        try:
            data = json.loads(result.body)
            text = data["choices"][0]["message"]["content"] or ""
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError(
                "PROVIDER_ERROR", "unexpected response shape", http_status=result.status
            ) from exc
        usage = data.get("usage") or {}
        return ProviderResponse(
            text=text,
            http_status=result.status,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )


def classify_groq_error(status: int, body: str, headers: dict[str, str]) -> ProviderError:
    try:
        error = json.loads(body).get("error") or {}
    except (json.JSONDecodeError, AttributeError):
        error = {}
    message = str(error.get("message") or f"HTTP {status}")[:300]
    code = str(error.get("code") or "")
    retry_after = parse_retry_after(headers.get("retry-after"))

    if status in (401, 403) or code == "invalid_api_key":
        return ProviderError("AUTH_ERROR", message, http_status=status)
    if status == 429:
        lowered = message.lower()
        daily = "per day" in lowered or "(rpd)" in lowered or "(tpd)" in lowered
        return ProviderError(
            "QUOTA_EXHAUSTED" if daily else "RATE_LIMITED",
            message,
            http_status=status,
            retry_after_s=retry_after,
            daily_quota=daily,
        )
    if code == "json_validate_failed":
        return ProviderError("INVALID_JSON", message, http_status=status)
    if 400 <= status < 500:
        return ProviderError("BAD_REQUEST", message, http_status=status)
    return ProviderError("PROVIDER_ERROR", message, http_status=status, retry_after_s=retry_after)
