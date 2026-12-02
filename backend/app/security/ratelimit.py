"""In-memory sliding-window rate limiting (plan §5.6).

Correct for the single-process API (one uvicorn worker per instance, plan §14.4). Memory is
bounded: idle keys are pruned and the number of tracked keys is capped.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable


class SlidingWindowLimiter:
    def __init__(
        self,
        limit: int,
        window_s: float,
        *,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self._max_keys = max_keys
        self._clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str) -> tuple[bool, float]:
        """Record a hit for ``key`` if allowed. Returns (allowed, retry_after_seconds)."""
        now = self._clock()
        hits = self._hits.get(key)
        if hits is None:
            hits = deque()
            self._hits[key] = hits
            if len(self._hits) > self._max_keys:
                self._hits.popitem(last=False)
        else:
            self._hits.move_to_end(key)
        while hits and hits[0] <= now - self.window_s:
            hits.popleft()
        if len(hits) >= self.limit:
            return False, max(0.0, hits[0] + self.window_s - now)
        hits.append(now)
        return True, 0.0

    def blocked(self, key: str) -> tuple[bool, float]:
        """Whether ``key`` is at its limit, without recording a hit. Returns (blocked, retry)."""
        now = self._clock()
        hits = self._hits.get(key)
        if not hits:
            return False, 0.0
        while hits and hits[0] <= now - self.window_s:
            hits.popleft()
        if len(hits) >= self.limit:
            return True, max(0.0, hits[0] + self.window_s - now)
        return False, 0.0
