"""In-memory per-address limit for failed admin logins.

The key is the connecting address, not a forwarded header. A client that can
spoof ``X-Forwarded-For`` cannot reset someone else's window.
"""

from __future__ import annotations

import threading

_MAX_KEYS = 4096


class LoginRateLimiter:
    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()

    def blocked(self, key: str, *, now: float, limit: int, window: float) -> bool:
        with self._lock:
            return len(self._live(key, now, window)) >= limit

    def record_failure(self, key: str, *, now: float, limit: int, window: float) -> bool:
        """Record one failure. Return True once the key has reached ``limit``."""
        with self._lock:
            stamps = self._live(key, now, window)
            stamps.append(now)
            self._failures[key] = stamps
            self._shrink(now, window)
            return len(stamps) >= limit

    def retry_after(self, key: str, *, now: float, window: float) -> int:
        with self._lock:
            stamps = self._live(key, now, window)
            if not stamps:
                return 1
            remaining = window - (now - min(stamps))
            return max(1, int(remaining) + 1)

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def _live(self, key: str, now: float, window: float) -> list[float]:
        return [stamp for stamp in self._failures.get(key, []) if now - stamp < window]

    def _shrink(self, now: float, window: float) -> None:
        if len(self._failures) <= _MAX_KEYS:
            return
        for key, stamps in list(self._failures.items()):
            live = [stamp for stamp in stamps if now - stamp < window]
            if live:
                self._failures[key] = live
            else:
                self._failures.pop(key, None)
        overflow = len(self._failures) - _MAX_KEYS
        if overflow > 0:
            for key in list(self._failures)[:overflow]:
                self._failures.pop(key, None)


login_limiter = LoginRateLimiter()
