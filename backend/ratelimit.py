"""
In-memory abuse limits for the anonymous write endpoints (after-visit
check-ins, wrong-info reports).

The client key (the first X-Forwarded-For hop, else the socket peer) lives
only in this process's memory for the length of the window and is never
written to the database or logs. It is a speed bump, not identity: a caller
reaching the Render host directly can vary the header, and a restart clears
the counters. The durable bound is each endpoint's per-church cap, counted in
the database without any client data.
"""
from __future__ import annotations

import threading
import time
from collections import deque

from fastapi import HTTPException, Request


def client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",")[0].strip()
    if first:
        return first
    return request.client.host if request.client else "unknown"


class SlidingWindowLimiter:
    """At most `limit` hits per key in any `window_seconds`."""

    def __init__(self, limit: int, window_seconds: float, *, max_keys: int = 50_000):
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        for key in [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]:
            del self._hits[key]

    def hit(self, key: str, now: float | None = None) -> bool:
        """Record a hit; False (and nothing recorded) when over the limit."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if len(self._hits) >= self.max_keys:
                self._prune(now)
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def check(self, key: str) -> None:
        if not self.hit(key):
            raise HTTPException(429, "Too many submissions from this connection. Try again later.",
                                headers={"Retry-After": str(int(self.window))})

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
