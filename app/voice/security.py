"""Proxy-aware Twilio signatures and per-call WebSocket tokens.

Twilio signs the public URL it requested. Behind Render that is ``https://``
while the app sees ``http://``. ``PUBLIC_BASE_URL`` is the origin Twilio used.
``X-Forwarded-Proto`` and ``Host`` can upgrade that origin to https when they
name the same host. They cannot point the signature at a different host.

The ConversationRelay token is an HMAC bound to one CallSid. It travels in
TwiML ``<Parameter>`` and is checked on the setup message. It is not a query
parameter.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from twilio.request_validator import RequestValidator, get_signature_algorithm

from app import clock

_TOKEN_VERSION = 1
INBOUND_TOKEN_PURPOSE = "inbound"
OUTBOUND_TOKEN_PURPOSE = "outbound"
_PURPOSES = frozenset({INBOUND_TOKEN_PURPOSE, OUTBOUND_TOKEN_PURPOSE})
_SKEW_SECONDS = 5
_MAX_TOKEN_LENGTH = 500
_TOKEN_QUERY_KEYS = {"token", "calltoken", "call_token", "call-token"}
_NONCE = re.compile(r"^[0-9a-f]{16}$")
_CONSUMED_LIMIT = 4096
_consumed: dict[str, int] = {}
_consumed_lock = threading.Lock()


def first_header(value: str | None) -> str | None:
    if value is None:
        return None
    part = value.split(",", 1)[0].strip()
    return part or None


def _hostname(netloc: str) -> str:
    host = netloc.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end != -1 else host
    return host.split(":", 1)[0]


def _same_host(left: str, right: str) -> bool:
    return _hostname(left) == _hostname(right) and _hostname(left) != ""


def reconstruct_public_url(
    *,
    public_base_url: str,
    path: str,
    query: str,
    forwarded_proto: str | None,
    forwarded_host: str | None,
    host: str | None,
) -> str:
    """Return the external URL Twilio signed.

    ``path`` and ``query`` stay as the application received them. The origin
    comes from ``PUBLIC_BASE_URL``. When ``X-Forwarded-Proto`` is https and
    ``Host`` (or ``X-Forwarded-Host``) is that same host, the scheme is https
    even if ``PUBLIC_BASE_URL`` was entered as http. The scheme is never
    downgraded, and a forwarded host that does not match ``PUBLIC_BASE_URL``
    is ignored.
    """
    if path and not path.startswith("/"):
        path = "/" + path
    proto = (forwarded_proto or "").split(",", 1)[0].strip().lower()
    forwarded = first_header(forwarded_host)
    request_host = forwarded or first_header(host)
    base = (public_base_url or "").strip()
    if base:
        parsed = urlparse(base)
        scheme = parsed.scheme
        netloc = parsed.netloc
        if request_host and _same_host(request_host, netloc) and proto == "https":
            scheme = "https"
        origin = f"{scheme}://{netloc}"
    else:
        scheme = proto or "https"
        netloc = request_host or ""
        origin = f"{scheme}://{netloc}"
    url = f"{origin}{path}"
    if query:
        url = f"{url}?{query}"
    return url


def twilio_signature_is_valid(
    *,
    url: str,
    params: dict[str, str],
    signature: str,
    auth_token: str,
    signature_settings: str | None = None,
) -> bool:
    """Validate ``X-Twilio-Signature`` for a form-encoded webhook.

    A missing token or signature fails closed. When Twilio sends
    ``X-Twilio-Webhooks-Signature-Settings``, the algorithm in that header is
    the one ``RequestValidator`` checks. Otherwise the legacy HMAC-SHA1 auth
    token signature is used.
    """
    if not auth_token or not signature or not url:
        return False
    algorithm = get_signature_algorithm(signature_settings)
    validator = RequestValidator(auth_token)
    return bool(validator.validate(url, params, signature, algorithm=algorithm))


def issue_call_token(
    call_sid: str,
    secret: str,
    *,
    ttl_seconds: int,
    now: datetime | None = None,
    purpose: str = INBOUND_TOKEN_PURPOSE,
) -> str:
    """Sign a short-lived token that is only valid for ``call_sid`` and ``purpose``."""
    if not secret:
        raise ValueError("A signing secret is required")
    if purpose not in _PURPOSES:
        raise ValueError("Unsupported call token purpose")
    moment = now or clock.utcnow()
    payload = {
        "v": _TOKEN_VERSION,
        "sid": call_sid,
        "exp": int(moment.timestamp()) + int(ttl_seconds),
        "pur": purpose,
        "nonce": secrets.token_hex(8),
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    signature = _b64encode(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{signature}"


def call_token_nonce(token: object) -> str | None:
    """Return the nonce from a token body. The caller must already have verified it."""
    if not isinstance(token, str) or "." not in token:
        return None
    body = token.split(".", 1)[0]
    try:
        payload = json.loads(_b64decode(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    nonce = payload.get("nonce")
    if isinstance(nonce, str) and _NONCE.fullmatch(nonce):
        return nonce
    return None


def reset_consumed_call_tokens() -> None:
    """Drop the in-process replay cache. Tests use this between cases."""
    with _consumed_lock:
        _consumed.clear()


def verify_call_token(
    token: object,
    call_sid: object,
    secret: str,
    *,
    now: datetime | None = None,
    purpose: str = INBOUND_TOKEN_PURPOSE,
    consume: bool = False,
) -> bool:
    """Return True when ``token`` is signed, unexpired, and bound to ``call_sid``.

    ``purpose`` keeps an inbound customer token from opening the outbound socket.
    ``consume`` marks the nonce used. A second accept of that nonce fails, including
    a later check that does not consume again. A rejected token is not consumed.
    """
    if not secret or not isinstance(token, str) or not isinstance(call_sid, str):
        return False
    if not token or len(token) > _MAX_TOKEN_LENGTH or "." not in token:
        return False
    body, signature = token.split(".", 1)
    if not body or not signature:
        return False
    expected = _b64encode(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    if len(signature) != len(expected) or not hmac.compare_digest(signature, expected):
        return False
    try:
        payload = json.loads(_b64decode(body))
    except (ValueError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("v") != _TOKEN_VERSION or payload.get("pur") != purpose:
        return False
    if payload.get("sid") != call_sid:
        return False
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or _NONCE.fullmatch(nonce) is None:
        return False
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return False
    moment = now or clock.utcnow()
    now_stamp = int(moment.timestamp())
    if exp < now_stamp - _SKEW_SECONDS:
        return False
    key = f"{purpose}:{nonce}"
    with _consumed_lock:
        _drop_consumed(now_stamp)
        if key in _consumed:
            return False
        if consume:
            _consumed[key] = exp
            _drop_consumed(now_stamp)
    return True


def _drop_consumed(now_stamp: int) -> None:
    expired = [key for key, exp in _consumed.items() if exp < now_stamp - _SKEW_SECONDS]
    for key in expired:
        _consumed.pop(key, None)
    overflow = len(_consumed) - _CONSUMED_LIMIT
    if overflow > 0:
        for key in list(_consumed)[:overflow]:
            _consumed.pop(key, None)


def query_has_call_token(query: str) -> bool:
    """True when the socket URL carries a token. Those requests are rejected."""
    if not query:
        return False
    return any(key.casefold() in _TOKEN_QUERY_KEYS for key in parse_qs(query, keep_blank_values=True))


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)
