"""Small in-process sliding-window rate limiter (no external dependency, bounded memory)."""
from __future__ import annotations

import threading
import time
from collections import deque


class SlidingWindowLimiter:
    """Allow at most `limit` hits per `window_seconds` for each key.

    State is per process (Render runs a single web instance), so this is a brake against
    token guessing and download hammering, not a distributed quota.
    """

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 4096, clock=time.monotonic):
        self.limit = max(1, int(limit))
        self.window = float(window_seconds)
        self.max_keys = max(16, int(max_keys))
        self._clock = clock
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, int]:
        """Record one hit. Returns (allowed, retry_after_seconds)."""
        now = self._clock()
        cutoff = now - self.window
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self.max_keys:
                    self._evict(cutoff)
                hits = self._hits[key] = deque()
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                return False, max(1, int(hits[0] + self.window - now) + 1)
            hits.append(now)
            return True, 0

    def _evict(self, cutoff: float) -> None:
        for key in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
            del self._hits[key]
        if len(self._hits) >= self.max_keys:  # still full: drop the oldest-touched key
            oldest = min(self._hits, key=lambda k: self._hits[k][-1])
            del self._hits[oldest]
