"""Shared wording for deterministic callback scripts.

Each scenario owns its confirmed sentence. Unsuccessful and uncertain lines
are shared so every callback reports the stored outcome and never invents one.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation

from app.enums import Outcome
from app.voice.when import spoken_dubai_moment

_MAX_FRAGMENT = 240


def spoken_fragment(value: object) -> str:
    """Collapse whitespace and drop non-printable characters. Truncate long notes."""
    if value is None:
        return ""
    text = " ".join(str(value).split())
    text = "".join(ch for ch in text if ch.isprintable())
    if len(text) > _MAX_FRAGMENT:
        return text[: _MAX_FRAGMENT - 3].rstrip() + "..."
    return text


def money_phrase(value: object) -> str | None:
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    if amount <= 0:
        return None
    return f"{amount} dollars"


def time_phrase(value: object) -> str | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        try:
            moment = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        return None
    return spoken_dubai_moment(moment)


def _detail_map(details: dict | None) -> dict:
    return details if isinstance(details, dict) else {}


def _alternative_clause(details: dict) -> str:
    raw = details.get("alternative")
    if raw is None:
        raw = details.get("unbooked_alternative")
    text = spoken_fragment(raw)
    if not text:
        return ""
    return f" An alternative was offered, but it was not booked: {text}."


def unsuccessful_body(details: dict | None) -> str:
    info = _detail_map(details)
    reason = spoken_fragment(info.get("reason")) or "No further reason was recorded."
    return f"The request was unsuccessful. The verified reason is: {reason}.{_alternative_clause(info)}"


def uncertain_body(details: dict | None) -> str:
    """State that acceptance was not verified. Do not claim a successful result."""
    info = _detail_map(details)
    reason = spoken_fragment(info.get("reason"))
    if reason and _sounds_like_acceptance(reason):
        reason = ""
    note = f" Recorded note: {reason}." if reason else ""
    return "The outcome could not be verified. Nothing should be treated as accepted." + note


def _sounds_like_acceptance(text: str) -> bool:
    lowered = text.casefold()
    return "was confirmed" in lowered or "was successful" in lowered


def render_callback(intro: str, outcome: Outcome, confirmed: str | None, details: dict | None) -> str:
    """Join the scenario intro with the sentence for the stored outcome.

    A confirmed outcome with missing verified fields does not invent them.
    Uncertain outcomes use ``uncertain_body`` and do not claim acceptance.
    """
    if outcome == Outcome.CONFIRMED:
        body = confirmed or (
            "A confirmed result was stored without the verified details, "
            "so those details will not be repeated as fact."
        )
    elif outcome == Outcome.UNSUCCESSFUL:
        body = unsuccessful_body(details)
    else:
        body = uncertain_body(details)
    return f"{intro} {body}".strip()
