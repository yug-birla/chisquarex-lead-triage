"""LLM Gateway: bounded, budgeted extraction with provider fallback (plan §11.2).

Order: eligible Gemini credentials -> Groq -> schema-valid FALLBACK extraction. Per provider
at most 2 attempts (original + one repair or transient retry); at most 4 provider calls per
extraction; total wall-clock budget (30 s sync / 60 s worker). The lead is never dropped.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.domain.extraction import (
    ExtractionValidationError,
    NormalizedExtraction,
    build_fallback_extraction,
    normalize_extraction,
    parse_model_output,
)
from app.llm.prompt import SYSTEM_PROMPT, build_user_message
from app.llm.ratelimit import BudgetExhausted, TokenBucket
from app.llm.state import CredentialStateStore
from app.llm.types import Credential, LLMCallRecord, ProviderAdapter, ProviderError

logger = logging.getLogger(__name__)

DEFAULT_RATE_LIMIT_COOLDOWN = timedelta(seconds=60)
DEFAULT_DAILY_COOLDOWN = timedelta(hours=24)
MIN_USEFUL_CALL_S = 1.0
RAW_OUTPUT_EXCERPT_CHARS = 4000


@dataclass(frozen=True)
class ProviderSlot:
    adapter: ProviderAdapter
    credentials: list[Credential]
    rate_limiter: TokenBucket | None = None


@dataclass
class ExtractionOutcome:
    result: NormalizedExtraction
    provider: str | None = None
    model: str | None = None
    credential_alias: str | None = None
    calls: list[LLMCallRecord] = field(default_factory=list)
    validation_errors: list[str] = field(default_factory=list)
    raw_output_excerpt: str | None = None


def compute_cooldown_until(
    error: ProviderError, adapter: ProviderAdapter, now: datetime
) -> datetime:
    """Owner correction C-2: daily quotas wait for the provider's reset, never a fixed hour."""
    if error.daily_quota:
        boundary = adapter.next_daily_reset(now)
        if boundary is not None:
            return boundary
        if error.retry_after_s is not None:
            return now + timedelta(seconds=error.retry_after_s)
        return now + DEFAULT_DAILY_COOLDOWN
    if error.retry_after_s is not None:
        return now + timedelta(seconds=error.retry_after_s)
    return now + DEFAULT_RATE_LIMIT_COOLDOWN


class LLMGateway:
    def __init__(
        self,
        slots: list[ProviderSlot],
        state: CredentialStateStore,
        *,
        call_timeout_s: float = 15.0,
        attempts_per_provider: int = 2,
        max_calls: int = 4,
        max_in_flight: int = 2,
        clock: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = lambda: random.uniform(-0.25, 0.25),  # noqa: S311
    ) -> None:
        self._slots = slots
        self._state = state
        self._call_timeout_s = call_timeout_s
        self._attempts_per_provider = attempts_per_provider
        self._max_calls = max_calls
        self._in_flight = asyncio.Semaphore(max_in_flight)
        self._clock = clock
        self._utcnow = utcnow
        self._sleep = sleep
        self._jitter = jitter

    async def extract(self, raw_text: str, *, budget_s: float) -> ExtractionOutcome:
        deadline = self._clock() + budget_s
        calls: list[LLMCallRecord] = []
        last_error: str | None = None
        last_validation: list[str] = []
        last_excerpt: str | None = None

        for slot in self._slots:
            adapter = slot.adapter
            provider_attempts = 0
            move_to_next_provider = False
            for credential in slot.credentials:
                if move_to_next_provider:
                    break
                state = await self._state.load(adapter.name, credential.alias)
                if not state.eligible(self._utcnow()):
                    calls.append(
                        LLMCallRecord(
                            adapter.name, adapter.model, credential.alias, 0, "SKIPPED_COOLDOWN",
                            error_message=state.disabled_reason or state.cooldown_reason,
                        )
                    )  # fmt: skip
                    continue
                repair: list[str] | None = None
                while provider_attempts < self._attempts_per_provider:
                    if self._total_calls(calls) >= self._max_calls:
                        return self._fallback(calls, last_error, last_validation, last_excerpt)
                    remaining = deadline - self._clock()
                    if remaining < MIN_USEFUL_CALL_S:
                        return self._fallback(
                            calls, "BUDGET_EXHAUSTED", last_validation, last_excerpt
                        )
                    if slot.rate_limiter is not None:
                        try:
                            await slot.rate_limiter.acquire(deadline - MIN_USEFUL_CALL_S)
                        except BudgetExhausted:
                            return self._fallback(
                                calls, "BUDGET_EXHAUSTED", last_validation, last_excerpt
                            )
                    provider_attempts += 1
                    attempt_no = self._total_calls(calls) + 1
                    timeout = min(self._call_timeout_s, deadline - self._clock())
                    record = LLMCallRecord(
                        adapter.name, adapter.model, credential.alias, attempt_no, "SUCCESS"
                    )
                    calls.append(record)
                    started = self._clock()
                    try:
                        async with self._in_flight:
                            response = await adapter.generate(
                                system=SYSTEM_PROMPT,
                                user=build_user_message(raw_text, repair),
                                api_key=credential.api_key,
                                timeout_s=timeout,
                            )
                    except ProviderError as err:
                        record.latency_ms = int((self._clock() - started) * 1000)
                        record.outcome = err.category
                        record.http_status = err.http_status
                        record.error_message = err.message[:300]
                        last_error = err.category
                        if err.category in ("RATE_LIMITED", "QUOTA_EXHAUSTED"):
                            until = compute_cooldown_until(err, adapter, self._utcnow())
                            await self._state.set_cooldown(
                                adapter.name, credential.alias, until, err.category
                            )
                            break  # next credential
                        if err.category == "AUTH_ERROR":
                            await self._state.disable(adapter.name, credential.alias, "AUTH_ERROR")
                            break  # next credential
                        if err.category == "BAD_REQUEST":
                            move_to_next_provider = True
                            break
                        if err.category == "INVALID_JSON":
                            repair = [err.message]
                            continue
                        # TIMEOUT / NETWORK_ERROR / PROVIDER_ERROR: one short backoff retry.
                        backoff = max(0.0, 1.0 + self._jitter())
                        left_after = deadline - self._clock() - backoff
                        if (
                            provider_attempts < self._attempts_per_provider
                            and left_after >= MIN_USEFUL_CALL_S
                        ):
                            await self._sleep(backoff)
                        continue

                    record.latency_ms = int((self._clock() - started) * 1000)
                    record.http_status = response.http_status
                    record.prompt_tokens = response.prompt_tokens
                    record.completion_tokens = response.completion_tokens
                    last_excerpt = response.text[:RAW_OUTPUT_EXCERPT_CHARS]
                    try:
                        envelope = parse_model_output(response.text)
                    except ExtractionValidationError as err:
                        record.outcome = err.category
                        record.error_message = "; ".join(err.errors)[:300]
                        last_error = err.category
                        last_validation = err.errors
                        repair = err.errors
                        continue
                    return ExtractionOutcome(
                        result=normalize_extraction(envelope, raw_text),
                        provider=adapter.name,
                        model=adapter.model,
                        credential_alias=credential.alias,
                        calls=calls,
                        raw_output_excerpt=last_excerpt,
                    )
        return self._fallback(calls, last_error, last_validation, last_excerpt)

    @staticmethod
    def _total_calls(calls: list[LLMCallRecord]) -> int:
        return sum(1 for c in calls if c.outcome != "SKIPPED_COOLDOWN")

    def _fallback(
        self,
        calls: list[LLMCallRecord],
        last_error: str | None,
        validation: list[str],
        excerpt: str | None,
    ) -> ExtractionOutcome:
        attempts = self._total_calls(calls)
        logger.warning(
            "llm extraction fell back", extra={"attempts": attempts, "last_error": last_error}
        )
        return ExtractionOutcome(
            result=build_fallback_extraction(attempts, last_error or "NO_ELIGIBLE_PROVIDER"),
            calls=calls,
            validation_errors=validation,
            raw_output_excerpt=excerpt,
        )
