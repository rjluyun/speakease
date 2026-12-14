"""Signed admin session and login CSRF tokens.

The cookie value is an HMAC payload. It holds an expiry and a CSRF secret,
not the password, the password hash, or a phone number.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass

from pydantic import SecretStr

from app import clock
from app.config import Settings

SESSION_COOKIE = "speakease_admin_session"
CSRF_COOKIE = "speakease_admin_csrf"
_VERSION = 1
_SESSION_KIND = "session"
_CSRF_KIND = "csrf"
_MAX_TOKEN_LENGTH = 2048
_CSRF_TTL_SECONDS = 1800


@dataclass(frozen=True)
class SessionClaims:
    csrf_token: str
    expires_at: int


def cookie_secure(settings: Settings) -> bool:
    """Secure when the public origin is https, and always in production."""
    if settings.app_env == "production":
        return True
    return settings.public_base_url.startswith("https://")


def secret_text(value: SecretStr | None) -> str | None:
    if value is None:
        return None
    text = value.get_secret_value()
    if not isinstance(text, str) or text == "":
        return None
    return text


def issue_session(secret: str, *, ttl_seconds: int) -> tuple[str, str]:
    """Return ``(cookie value, csrf token)`` for a new admin session."""
    csrf_token = secrets.token_urlsafe(32)
    payload = _payload(_SESSION_KIND, csrf_token, ttl_seconds)
    return _sign(payload, secret), csrf_token


def read_session(token: object, secret: str) -> SessionClaims | None:
    payload = _read(token, secret, _SESSION_KIND)
    if payload is None:
        return None
    csrf_token = payload.get("csrf")
    expires_at = payload.get("exp")
    if not isinstance(csrf_token, str) or not isinstance(expires_at, int) or isinstance(expires_at, bool):
        return None
    return SessionClaims(csrf_token=csrf_token, expires_at=expires_at)


def issue_csrf(secret: str, *, ttl_seconds: int) -> tuple[str, str]:
    """Return ``(cookie value, form token)`` for the login form."""
    form_token = secrets.token_urlsafe(32)
    bounded = min(_CSRF_TTL_SECONDS, ttl_seconds)
    payload = _payload(_CSRF_KIND, form_token, bounded)
    return _sign(payload, secret), form_token


def read_csrf(token: object, secret: str) -> str | None:
    payload = _read(token, secret, _CSRF_KIND)
    if payload is None:
        return None
    form_token = payload.get("csrf")
    if not isinstance(form_token, str):
        return None
    return form_token


def tokens_match(left: object, right: object) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if not left or not right or len(left) > 256 or len(right) > 256 or len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def _payload(kind: str, csrf_token: str, ttl_seconds: int) -> dict[str, object]:
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds < 1:
        raise ValueError("ttl_seconds must be a positive integer")
    moment = clock.utcnow()
    return {
        "v": _VERSION,
        "kind": kind,
        "csrf": csrf_token,
        "exp": int(moment.timestamp()) + ttl_seconds,
    }


def _sign(payload: dict[str, object], secret: str) -> str:
    if not secret:
        raise ValueError("A signing secret is required")
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _b64encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{signature}"


def _read(token: object, secret: str, kind: str) -> dict[str, object] | None:
    if not secret or not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_LENGTH:
        return None
    body, dot, signature = token.partition(".")
    if not dot or not body or not signature or "." in signature:
        return None
    expected = _b64encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    if len(signature) != len(expected) or not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_b64decode(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("v") != _VERSION or payload.get("kind") != kind:
        return None
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return None
    if exp <= int(clock.utcnow().timestamp()):
        return None
    csrf_token = payload.get("csrf")
    if not isinstance(csrf_token, str) or not csrf_token or len(csrf_token) > 128:
        return None
    return payload


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)
