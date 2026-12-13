"""Mask phones and strip configured secrets before HTML is sent."""

from __future__ import annotations

import re

from pydantic import SecretStr

from app.config import Settings
from app.phone import mask_phone, mask_text

_SECRET_PATTERNS = re.compile(
    r"(?i)\b(?:sk-ant-[A-Za-z0-9_-]{4,}|bearer\s+[A-Za-z0-9._~+/-]{8,})"
)
_SENSITIVE_KEY = re.compile(
    r"(token|secret|password|passwd|credential|transcript|authorization|api[_-]?key|cookie|auth|session|signature)",
    re.IGNORECASE,
)


def known_secrets(settings: Settings) -> tuple[str, ...]:
    found: list[str] = []
    for item in (
        settings.admin_password_hash,
        settings.admin_session_secret,
        settings.twilio_auth_token,
        settings.anthropic_api_key,
    ):
        text = _secret_text(item)
        if text is not None and len(text) >= 8:
            found.append(text)
    return tuple(found)


def sensitive_key(key: object) -> bool:
    return isinstance(key, str) and _SENSITIVE_KEY.search(key) is not None


def present_text(text: str, secrets: tuple[str, ...], *, limit: int = 240) -> str:
    """Mask phones, drop recognizable credentials, and keep one short line."""
    if len(text) > 500:
        return "Details withheld."
    cleaned = _strip_secrets(mask_text(text), secrets)
    cleaned = "".join(char for char in cleaned if char.isprintable())
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def mask_number(number: object) -> str:
    if not isinstance(number, str) or number == "":
        return "—"
    return mask_phone(number)


def scrub_html(html: str, settings: Settings) -> str:
    """Last pass over a rendered page. Contiguous phone numbers are masked."""
    cleaned = mask_text(html)
    for secret in known_secrets(settings):
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def _strip_secrets(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = _SECRET_PATTERNS.sub("[redacted]", text)
    for secret in secrets:
        if len(secret) >= 8 and secret in cleaned:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def _secret_text(value: SecretStr | None) -> str | None:
    if value is None:
        return None
    text = value.get_secret_value()
    if not isinstance(text, str) or text == "":
        return None
    return text
