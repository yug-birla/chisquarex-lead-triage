"""Provider-neutral types. Pipeline code never branches on provider (blueprint §6.1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

CallOutcome = Literal[
    "SUCCESS",
    "INVALID_JSON",
    "SCHEMA_INVALID",
    "TIMEOUT",
    "RATE_LIMITED",
    "QUOTA_EXHAUSTED",
    "AUTH_ERROR",
    "BAD_REQUEST",
    "PROVIDER_ERROR",
    "NETWORK_ERROR",
    "SKIPPED_COOLDOWN",
]


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    http_status: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class ProviderError(Exception):
    """A classified provider failure. ``category`` is one of the CallOutcome failure values."""

    def __init__(
        self,
        category: CallOutcome,
        message: str,
        *,
        http_status: int | None = None,
        retry_after_s: float | None = None,
        daily_quota: bool = False,
    ):
        super().__init__(message)
        self.category = category
        self.message = message
        self.http_status = http_status
        self.retry_after_s = retry_after_s
        self.daily_quota = daily_quota


class ProviderAdapter(Protocol):
    name: str
    model: str

    async def generate(
        self, *, system: str, user: str, api_key: str, timeout_s: float
    ) -> ProviderResponse: ...

    def next_daily_reset(self, now: datetime) -> datetime | None:
        """Documented daily-quota reset boundary, or None if the provider has none."""


@dataclass(frozen=True)
class Credential:
    provider: str
    alias: str
    api_key: str = field(repr=False)


@dataclass
class LLMCallRecord:
    """One row of ``llm_call_logs``. Never contains the API key."""

    provider: str
    model: str
    credential_alias: str
    attempt_no: int
    outcome: CallOutcome
    http_status: int | None = None
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error_message: str | None = None
