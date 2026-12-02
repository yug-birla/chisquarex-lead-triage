"""Minimal JSON-over-HTTPS transport for trusted provider APIs.

Provider endpoints are fixed, trusted HTTPS URLs (not user-controlled), so the SSRF-hardened
Secure HTTP Client (M6) is not needed here. Keys travel in headers, never in URLs.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Protocol

import aiohttp

from app.llm.types import ProviderError
from app.security.http_read import read_capped

MAX_RESPONSE_BYTES = 256 * 1024


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: dict[str, str]
    body: str


class JsonPoster(Protocol):
    async def __call__(
        self, url: str, *, headers: dict[str, str], payload: dict[str, Any], timeout_s: float
    ) -> HttpResult: ...


class AiohttpJsonPoster:
    """Production transport. One shared session per process."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                trust_env=False, cookie_jar=aiohttp.DummyCookieJar()
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def __call__(
        self, url: str, *, headers: dict[str, str], payload: dict[str, Any], timeout_s: float
    ) -> HttpResult:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=timeout_s, connect=min(5.0, timeout_s))
        try:
            async with session.post(
                url,
                data=json.dumps(payload),
                headers={"Content-Type": "application/json", **headers},
                timeout=timeout,
                allow_redirects=False,
            ) as response:
                raw, truncated = await read_capped(response.content, MAX_RESPONSE_BYTES)
                if truncated:
                    raise ProviderError("PROVIDER_ERROR", "provider response too large")
                return HttpResult(
                    status=response.status,
                    headers={k.lower(): v for k, v in response.headers.items()},
                    body=raw.decode("utf-8", errors="replace"),
                )
        except TimeoutError as exc:
            raise ProviderError("TIMEOUT", f"no response within {timeout_s:.1f}s") from exc
        except asyncio.CancelledError:
            raise
        except aiohttp.ClientError as exc:
            raise ProviderError("NETWORK_ERROR", type(exc).__name__) from exc


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None
