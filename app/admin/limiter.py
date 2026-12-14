"""In-memory per-address limit for failed admin logins.

``X-Forwarded-For`` is ignored unless ``TRUSTED_PROXY_HOPS`` is at least 1.
The client address is then the Nth hop from the right. A shorter or unparsable
header falls back to the socket address, so a spoofed left-hand entry cannot
pick a fresh window.
"""

from __future__ import annotations

import ipaddress
import threading

_MAX_KEYS = 4096


def rate_limit_key(*, socket_host: str | None, forwarded_for: str | None, trusted_hops: int) -> str:
    """Return the address that owns a failed-login window.

    ``trusted_hops`` of 0 uses the socket address and does not read
    ``X-Forwarded-For``. A positive hop count takes that many entries from
    the right, which is the client the closest trusted proxy observed.
    """
    socket = _socket_key(socket_host)
    if isinstance(trusted_hops, bool) or not isinstance(trusted_hops, int) or trusted_hops <= 0:
        return socket
    parts = [part.strip() for part in (forwarded_for or "").split(",") if part.strip()]
    if len(parts) < trusted_hops:
        return socket
    parsed = _ip(parts[-trusted_hops])
    if parsed is None:
        return socket
    return parsed[:128]


def _socket_key(host: str | None) -> str:
    if not isinstance(host, str) or not host.strip():
        return "unknown"
    return host.strip()[:128]


def _ip(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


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
