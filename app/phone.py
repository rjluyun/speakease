"""E.164 validation and log-safe phone masking.

Numbers are stored in full in the database. Logs and operator-facing text must
go through ``mask_text`` so a phone number never lands in stdout.
"""

from __future__ import annotations

import re

# E.164: leading +, first digit 1-9, 8 to 15 digits total.
_E164 = re.compile(r"\+[1-9]\d{7,14}")
# NANP-style formatted numbers that may appear in free text without a plus.
_FORMATTED = re.compile(
    r"(?<!\d)(?:\+?1[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
)


class InvalidPhoneNumber(ValueError):
    """Raised when a phone number is not E.164."""


def require_e164(number: str) -> str:
    """Return ``number`` when it is a valid E.164 value."""
    if not isinstance(number, str) or _E164.fullmatch(number) is None:
        raise InvalidPhoneNumber("Phone number must be E.164, for example +15555550100")
    return number


# Twilio now sends the word "anonymous" when caller ID is withheld. Older
# trunks spelled that status on the keypad: ANONYMOUS, RESTRICTED, BLOCKED,
# UNKNOWN, UNAVAILABLE. Those digit strings are not a customer we can call back.
_WITHHELD_WORDS = frozenset(
    {"anonymous", "restricted", "unavailable", "unknown", "withheld", "blocked", "private"}
)
_WITHHELD_DIGITS = frozenset({"266696687", "7378742833", "2562533", "8656696", "86282452253"})


def is_reachable_customer_number(number: object) -> bool:
    """True when ``number`` is E.164 and not a withheld or blocked caller id.

    Callbacks dial only this value. A missing, malformed, or withheld number
    is skipped instead of handed to Twilio.
    """
    if not isinstance(number, str):
        return False
    cleaned = number.strip()
    if not cleaned or cleaned.casefold() in _WITHHELD_WORDS:
        return False
    digits = re.sub(r"\D", "", cleaned)
    if digits in _WITHHELD_DIGITS:
        return False
    if len(digits) == 11 and digits.startswith("1") and digits[1:] in _WITHHELD_DIGITS:
        return False
    try:
        require_e164(cleaned)
    except InvalidPhoneNumber:
        return False
    return True


def mask_phone(number: str) -> str:
    """Keep a short prefix and the last four digits. Hide the rest."""
    if isinstance(number, str) and number.startswith("+") and len(number) >= 8:
        hidden = max(len(number) - 8, 1)
        return f"{number[:4]}{'*' * hidden}{number[-4:]}"
    digits = re.sub(r"\D", "", number or "")
    if len(digits) >= 4:
        return f"***{digits[-4:]}"
    return "***"


def mask_text(text: str) -> str:
    """Mask E.164 and formatted phone numbers inside a log message."""
    if not text:
        return text

    def _e164(match: re.Match[str]) -> str:
        return mask_phone(match.group(0))

    def _formatted(match: re.Match[str]) -> str:
        return mask_phone(match.group(0))

    masked = _E164.sub(_e164, text)
    return _FORMATTED.sub(_formatted, masked)


def mask_value(value: object) -> object:
    """Recursively mask phone numbers inside log arguments."""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {key: mask_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(mask_value(item) for item in value)
    return value
