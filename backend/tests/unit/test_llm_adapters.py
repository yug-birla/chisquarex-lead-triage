import json
from datetime import UTC, datetime

import pytest

from app.llm.gemini import GeminiAdapter, classify_gemini_error
from app.llm.groq import GroqAdapter, classify_groq_error
from app.llm.transport import HttpResult
from app.llm.types import ProviderError


class FakePoster:
    def __init__(self, result: HttpResult):
        self.result = result
        self.calls = []

    async def __call__(self, url, *, headers, payload, timeout_s):
        self.calls.append(
            {"url": url, "headers": headers, "payload": payload, "timeout": timeout_s}
        )
        return self.result


def gemini_error(code, status, message, details=()):
    return json.dumps(
        {"error": {"code": code, "status": status, "message": message, "details": list(details)}}
    )


# ---------------------------------------------------------------- Gemini


async def test_gemini_request_shape_keeps_key_out_of_url():
    body = {
        "candidates": [
            {
                "content": {"parts": [{"text": "thinking...", "thought": True}, {"text": "{}"}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 40},
    }
    poster = FakePoster(HttpResult(200, {}, json.dumps(body)))
    adapter = GeminiAdapter("models/gemini-test", poster)
    response = await adapter.generate(system="SYS", user="USER", api_key="AIzaSECRET", timeout_s=9)

    call = poster.calls[0]
    assert "AIzaSECRET" not in call["url"]
    assert call["url"].endswith("/models/gemini-test:generateContent")
    assert call["headers"] == {"x-goog-api-key": "AIzaSECRET"}
    config = call["payload"]["generationConfig"]
    assert config["temperature"] == 0
    assert config["responseMimeType"] == "application/json"
    assert config["responseSchema"]["required"] == ["extracted", "signals"]
    assert "thinkingConfig" not in config
    assert call["payload"]["systemInstruction"]["parts"][0]["text"] == "SYS"
    assert response.text == "{}"  # thought parts are excluded
    assert (response.prompt_tokens, response.completion_tokens) == (120, 40)


async def test_gemini_optional_thinking_budget():
    poster = FakePoster(
        HttpResult(200, {}, json.dumps({"candidates": [{"content": {"parts": []}}]}))
    )
    await GeminiAdapter("m", poster, thinking_budget=0).generate(
        system="s", user="u", api_key="k", timeout_s=1
    )
    assert poster.calls[0]["payload"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


async def test_gemini_blocked_prompt_is_bad_request():
    poster = FakePoster(
        HttpResult(200, {}, json.dumps({"promptFeedback": {"blockReason": "SAFETY"}}))
    )
    with pytest.raises(ProviderError) as info:
        await GeminiAdapter("m", poster).generate(system="s", user="u", api_key="k", timeout_s=1)
    assert info.value.category == "BAD_REQUEST"


def test_gemini_per_minute_rate_limit_uses_retry_delay():
    err = classify_gemini_error(
        429,
        gemini_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded", [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "38s"},
        ]),
    )  # fmt: skip
    assert err.category == "RATE_LIMITED"
    assert err.retry_after_s == 38.0
    assert err.daily_quota is False


def test_gemini_daily_quota_is_detected():
    err = classify_gemini_error(
        429,
        gemini_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded", [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
        ]),
    )  # fmt: skip
    assert err.category == "QUOTA_EXHAUSTED"
    assert err.daily_quota is True


@pytest.mark.parametrize(
    ("status", "body", "category"),
    [
        (400, gemini_error(400, "INVALID_ARGUMENT", "API key not valid.",
                           [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                             "reason": "API_KEY_INVALID"}]), "AUTH_ERROR"),
        (403, gemini_error(403, "PERMISSION_DENIED", "denied"), "AUTH_ERROR"),
        (400, gemini_error(400, "FAILED_PRECONDITION", "User location is not supported"),
         "BAD_REQUEST"),
        (404, gemini_error(404, "NOT_FOUND", "model not found"), "BAD_REQUEST"),
        (500, gemini_error(500, "INTERNAL", "oops"), "PROVIDER_ERROR"),
        (503, "<html>unavailable</html>", "PROVIDER_ERROR"),
    ],
)  # fmt: skip
def test_gemini_error_classification(status, body, category):
    assert classify_gemini_error(status, body).category == category


def test_gemini_daily_reset_is_next_pacific_midnight_plus_margin():
    adapter = GeminiAdapter("m", FakePoster(HttpResult(200, {}, "{}")))
    now = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)  # 07:00 PST
    assert adapter.next_daily_reset(now) == datetime(2026, 12, 3, 8, 5, tzinfo=UTC)
    late = datetime(2026, 12, 3, 7, 59, tzinfo=UTC)  # 23:59 PST same Pacific day
    assert adapter.next_daily_reset(late) == datetime(2026, 12, 3, 8, 5, tzinfo=UTC)


# ---------------------------------------------------------------- Groq


async def test_groq_request_shape_and_parsing():
    body = {
        "choices": [{"message": {"content": '{"a": 1}'}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    poster = FakePoster(HttpResult(200, {}, json.dumps(body)))
    response = await GroqAdapter("llama-test", poster).generate(
        system="SYS", user="USER", api_key="gsk_SECRET", timeout_s=5
    )
    call = poster.calls[0]
    assert call["headers"] == {"Authorization": "Bearer gsk_SECRET"}
    assert "gsk_SECRET" not in call["url"]
    assert call["payload"]["response_format"] == {"type": "json_object"}
    assert call["payload"]["temperature"] == 0
    assert call["payload"]["messages"][0] == {"role": "system", "content": "SYS"}
    assert response.text == '{"a": 1}'
    assert response.prompt_tokens == 10


async def test_groq_unexpected_shape_is_provider_error():
    poster = FakePoster(HttpResult(200, {}, json.dumps({"choices": []})))
    with pytest.raises(ProviderError) as info:
        await GroqAdapter("m", poster).generate(system="s", user="u", api_key="k", timeout_s=1)
    assert info.value.category == "PROVIDER_ERROR"


def groq_error(message, code=""):
    return json.dumps({"error": {"message": message, "type": "x", "code": code}})


def test_groq_daily_limit_with_retry_after():
    err = classify_groq_error(
        429,
        groq_error("Rate limit reached for model on tokens per day (TPD): Limit 100000"),
        {"retry-after": "1800"},
    )
    assert err.category == "QUOTA_EXHAUSTED"
    assert err.daily_quota and err.retry_after_s == 1800


@pytest.mark.parametrize(
    ("status", "body", "category"),
    [
        (429, groq_error("Rate limit reached on requests per minute (RPM)"), "RATE_LIMITED"),
        (401, groq_error("Invalid API Key", "invalid_api_key"), "AUTH_ERROR"),
        (400, groq_error("Failed to generate JSON", "json_validate_failed"), "INVALID_JSON"),
        (400, groq_error("model decommissioned", "model_decommissioned"), "BAD_REQUEST"),
        (503, groq_error("over capacity"), "PROVIDER_ERROR"),
    ],
)
def test_groq_error_classification(status, body, category):
    assert classify_groq_error(status, body, {}).category == category


async def test_groq_reasoning_effort_is_sent_only_when_configured():
    body = json.dumps({"choices": [{"message": {"content": "{}"}}]})
    plain = FakePoster(HttpResult(200, {}, body))
    await GroqAdapter("m", plain).generate(system="s", user="u", api_key="k", timeout_s=1)
    assert "reasoning_effort" not in plain.calls[0]["payload"]
    reasoning = FakePoster(HttpResult(200, {}, body))
    await GroqAdapter("m", reasoning, reasoning_effort="low").generate(
        system="s", user="u", api_key="k", timeout_s=1
    )
    assert reasoning.calls[0]["payload"]["reasoning_effort"] == "low"
