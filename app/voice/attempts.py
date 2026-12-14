"""Dial attempts persisted before Twilio is asked to place the call.

The worker inserts a ``call_transactions`` row whose ``twilio_call_sid`` is
``PD`` plus a random token, commits, and only then calls the Calls API. The
TwiML and status URLs carry ``attempt=<token>``. If the process dies after
Twilio accepts the call and before the real CallSid is stored, the next
signed webhook (or a lookup of calls whose URL contains that token) rewrites
the placeholder. A definite client error deletes the placeholder so a rejected
dial can still follow the existing retry rules.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from urllib.parse import parse_qs, urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.db import write_lock
from app.enums import CallType
from app.models import CallTransaction

logger = logging.getLogger("speakease.voice")

_ATTEMPT = re.compile(r"^[0-9a-f]{32}$")
_CALL_SID = re.compile(r"^CA[0-9a-fA-F]{32}$")
_PENDING = re.compile(r"^PD[0-9a-f]{32}$")

AttemptLookup = Callable[[str, str, str], str | None]


def new_attempt_token() -> str:
    return secrets.token_hex(16)


def pending_sid(token: str) -> str:
    return "PD" + token


def is_pending_sid(value: object) -> bool:
    return isinstance(value, str) and _PENDING.fullmatch(value) is not None


def attempt_from_pending(value: str) -> str:
    return value[2:]


def attempt_from_query(query: str) -> str | None:
    if not query:
        return None
    values = parse_qs(query, keep_blank_values=False).get("attempt") or []
    if len(values) != 1:
        return None
    token = values[0].strip().lower()
    if _ATTEMPT.fullmatch(token) is None:
        return None
    return token


def attempt_urls(base: str, twiml_path: str, status_path: str, token: str) -> tuple[str, str]:
    query = urlencode({"attempt": token})
    return f"{base}{twiml_path}?{query}", f"{base}{status_path}?{query}"


def bind_attempt(
    db: Session,
    *,
    call_sid: str,
    query: str,
    call_type: CallType,
) -> CallTransaction | None:
    """Attach ``call_sid`` to the placeholder row named by ``attempt``, if any."""
    if _CALL_SID.fullmatch(call_sid) is None:
        return None
    existing = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
    if existing is not None:
        if existing.call_type != call_type:
            return None
        return existing
    token = attempt_from_query(query)
    if token is None:
        return None
    pending = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == pending_sid(token)))
    if pending is None or pending.call_type != call_type:
        return None
    pending.twilio_call_sid = call_sid
    pending.updated_at = clock.utcnow()
    return pending


def remember_attempt_sid(
    factory: sessionmaker[Session],
    *,
    call_sid: str,
    query: str,
    call_type: CallType,
) -> None:
    """Commit a placeholder-to-CallSid bind. A miss leaves the database unchanged."""
    if not query or "attempt=" not in query:
        return
    with write_lock, factory() as db:
        bound = bind_attempt(db, call_sid=call_sid, query=query, call_type=call_type)
        if bound is None:
            db.rollback()
            return
        db.commit()


def lookup_sid(lookup: AttemptLookup | None, attempt: str, to: str, from_number: str | None) -> str | None:
    """Return a CallSid from ``lookup``, or None when the lookup misses or fails."""
    if lookup is None or not from_number or not to:
        return None
    try:
        found = lookup(attempt, to, from_number)
    except Exception:
        logger.exception("call attempt lookup failed")
        return None
    if isinstance(found, str) and _CALL_SID.fullmatch(found):
        return found
    return None
