"""Startup reconciliation for jobs left mid-flight by a process restart.

Called from the FastAPI lifespan before the worker loop, and again when the
worker starts. Neither path dials. An outbound or callback attempt whose
acceptance is uncertain is closed instead of placed again.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.retention import purge_expired_requests
from app.voice.attempts import AttemptLookup
from app.voice.callback_service import enqueue_missing_callback_jobs, recover_interrupted_callbacks
from app.voice.dialer import TwilioDialer
from app.voice.outbound_service import recover_interrupted_outbound

logger = logging.getLogger("speakease.recovery")


def recover_on_startup(
    factory: sessionmaker[Session],
    settings: Settings | None = None,
    lookup: AttemptLookup | None = None,
) -> dict[str, int]:
    """Reconcile stuck outbound and callback work. Returns the counts closed.

    Does not dial. A placeholder attempt is matched with ``lookup`` when one
    is passed or when Twilio credentials are configured. Terminal requests
    older than ``DATA_RETENTION_DAYS`` are deleted when that setting is positive.
    """
    active = settings or get_settings()
    resolved = lookup if lookup is not None else _twilio_lookup(active)
    outbound = recover_interrupted_outbound(factory, active, resolved)
    callbacks = recover_interrupted_callbacks(factory, active, resolved)
    healed = enqueue_missing_callback_jobs(factory)
    purged = purge_expired_requests(factory, retention_days=active.data_retention_days)
    if outbound or callbacks or healed or purged:
        logger.info(
            "startup recovery outbound=%s callbacks=%s callback_jobs=%s purged=%s",
            outbound,
            callbacks,
            healed,
            purged,
        )
    return {"outbound": outbound, "callbacks": callbacks, "callback_jobs": healed, "purged": purged}


def _twilio_lookup(settings: Settings) -> AttemptLookup | None:
    account = (settings.twilio_account_sid or "").strip()
    secret = settings.twilio_auth_token
    token = secret.get_secret_value().strip() if secret is not None else ""
    if not account or not token:
        return None
    dialer = TwilioDialer(settings)

    def lookup(attempt: str, to: str, from_number: str) -> str | None:
        return dialer.lookup_attempt(attempt=attempt, to=to, from_number=from_number)

    return lookup
