"""In-process asyncio worker for TARGET_OUTBOUND jobs.

Uvicorn is pinned to ``--workers 1`` so this loop and the WebSocket sessions
share one process. Job claiming still uses the database lock, which keeps a
second process from dialing the same row.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.voice.dialer import CallDialer
from app.voice.outbound_service import process_next_outbound, recover_interrupted_outbound

logger = logging.getLogger("speakease.outbound")


class OutboundWorker:
    """Poll for one due target job, then wait until the next interval or stop."""

    def __init__(
        self,
        *,
        settings: Settings,
        factory: sessionmaker[Session],
        dialer_provider,
    ) -> None:
        self.settings = settings
        self.factory = factory
        self.dialer_provider = dialer_provider
        self._stop = asyncio.Event()

    async def run(self) -> None:
        if not self._stop.is_set():
            try:
                await asyncio.to_thread(recover_interrupted_outbound, self.factory)
            except Exception:
                logger.exception("outbound recovery failed")
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(
                    process_next_outbound,
                    self.settings,
                    self.factory,
                    self.dialer_provider(),
                )
            except Exception:
                logger.exception("outbound worker tick failed")
            if self._stop.is_set():
                return
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=float(self.settings.outbound_poll_seconds))
            except TimeoutError:
                continue

    async def stop(self) -> None:
        self._stop.set()
