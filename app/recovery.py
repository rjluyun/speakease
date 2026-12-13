"""Startup reconciliation for jobs left mid-flight by a process restart.

Called from the FastAPI lifespan before the worker loop, and again when the
worker starts. Neither path dials. An outbound or callback attempt whose
acceptance is uncertain is closed instead of placed again.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.voice.callback_service import enqueue_missing_callback_jobs, recover_interrupted_callbacks
from app.voice.outbound_service import recover_interrupted_outbound

logger = logging.getLogger("speakease.recovery")


def recover_on_startup(factory: sessionmaker[Session], settings: Settings | None = None) -> dict[str, int]:
    """Reconcile stuck outbound and callback work. Returns the counts closed."""
    active = settings or get_settings()
    outbound = recover_interrupted_outbound(factory)
    callbacks = recover_interrupted_callbacks(factory, active)
    healed = enqueue_missing_callback_jobs(factory)
    if outbound or callbacks or healed:
        logger.info(
            "startup recovery outbound=%s callbacks=%s callback_jobs=%s",
            outbound,
            callbacks,
            healed,
        )
    return {"outbound": outbound, "callbacks": callbacks, "callback_jobs": healed}
