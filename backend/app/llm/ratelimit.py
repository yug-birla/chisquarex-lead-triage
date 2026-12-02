"""Per-process token bucket per provider (plan §5.1: about 80 % of the observed RPM)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


class BudgetExhausted(Exception):
    """Waiting for a token would exceed the caller's extraction deadline."""


class TokenBucket:
    def __init__(
        self,
        rate_per_minute: float,
        *,
        burst: int = 2,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if rate_per_minute <= 0:
            raise ValueError("rate_per_minute must be positive")
        self._per_second = rate_per_minute / 60.0
        self._capacity = float(max(1, burst))
        self._tokens = self._capacity
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()
        self._lock = asyncio.Lock()

    async def acquire(self, deadline: float) -> None:
        """Take one token, waiting if needed; raise BudgetExhausted if the wait passes deadline."""
        async with self._lock:
            now = self._clock()
            self._tokens = min(
                self._capacity, self._tokens + (now - self._updated) * self._per_second
            )
            self._updated = now
            wait = 0.0 if self._tokens >= 1 else (1 - self._tokens) / self._per_second
            if now + wait > deadline:
                raise BudgetExhausted
            self._tokens -= 1  # reserve now; tokens may go negative while we wait
        if wait:  # sleep outside the lock so other callers can reserve their own slot
            await self._sleep(wait)
