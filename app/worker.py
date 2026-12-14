"""In-process asyncio worker for target and callback jobs.

Uvicorn is pinned to ``--workers 1`` so this loop and the WebSocket sessions
share one process. Job claiming still uses the database lock, which keeps a
second process from dialing the same row. The loop claims ``TARGET_OUTBOUND``
first, then ``CUSTOMER_CALLBACK``.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.recovery import recover_on_startup
from app.retention import purge_expired_requests
from app.voice.callback_service import process_next_callback
from app.voice.dialer import CallDialer
from app.voice.outbound_service import process_next_outbound

logger = logging.getLogger("speakease.outbound")


class OutboundWorker:
    """Poll for one due target job and one due callback, then wait or stop."""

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
                await asyncio.to_thread(recover_on_startup, self.factory, self.settings)
            except Exception:
                logger.exception("startup recovery failed")
        while not self._stop.is_set():
            try:
                if self.settings.data_retention_days > 0:
                    await asyncio.to_thread(
                        purge_expired_requests,
                        self.factory,
                        retention_days=self.settings.data_retention_days,
                    )
                dialer = self.dialer_provider()
                await asyncio.to_thread(
                    process_next_outbound,
                    self.settings,
                    self.factory,
                    dialer,
                )
                await asyncio.to_thread(
                    process_next_callback,
                    self.settings,
                    self.factory,
                    dialer,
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
