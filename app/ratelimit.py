"""Limite de requisições simples em memória (janela deslizante)."""

from __future__ import annotations

import threading
import time
from collections import deque


_ALL: list[RateLimiter] = []


class RateLimiter:
    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = max(1, limit)
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        _ALL.append(self)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - self.window_s:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            if len(self._hits) > 5000:
                for k in [k for k, v in self._hits.items() if v[-1] <= now - self.window_s]:
                    del self._hits[k]
            return True


def reset_all() -> None:
    """Zera todos os limitadores (usado nos testes)."""
    for limiter in list(_ALL):
        limiter.reset()
