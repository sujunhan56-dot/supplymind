"""In-process sliding-window rate limiter (stage 3D-A).

Single-process only: counters live in this process's memory and do
NOT provide distributed protection across instances. Multi-instance
deployments need a gateway/reverse-proxy limiter in front; this
module only bounds abuse against one running process (e.g. session
code enumeration and clarification-start flooding).

Memory bound: expired hits are pruned per key on access, and a
periodic sweep (at most once per window, amortized into allow())
deletes keys whose hits have all expired, so a stream of distinct
client/actor keys cannot grow the dict without bound. Keys that
stay active within the window are never swept.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class SlidingWindowLimiter:
    def __init__(self, *, limit: int, window_seconds: float,
                 clock=time.monotonic):
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()
        self._last_sweep: float | None = None

    def _sweep_expired(self, cutoff: float) -> None:
        """Delete keys with no hits inside the window.

        Caller must hold the lock. Only empty-after-pruning keys are
        removed, so active keys keep their exact sliding-window
        history and thresholds are unchanged.
        """
        for key in list(self._hits):
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if not hits:
                del self._hits[key]

    def allow(self, key: str) -> bool:
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            if self._last_sweep is None:
                self._last_sweep = now
            elif now - self._last_sweep >= self.window_seconds:
                self._sweep_expired(cutoff)
                self._last_sweep = now
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                if not hits:  # e.g. limit <= 0: don't retain the key
                    del self._hits[key]
                return False
            hits.append(now)
            return True

    @property
    def tracked_keys(self) -> int:
        """Number of keys currently retained (observability/tests)."""
        with self._lock:
            return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._last_sweep = None
