"""FastAPI application factory.

Importing this module loads settings and fails fast when required environment
variables are missing or invalid. The outbound worker starts in the lifespan
so one process owns both the sockets and the job loop.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.admin.routes import LoginRequired, login_required_handler
from app.admin.routes import router as admin_router
from app.api.callback import router as callback_router
from app.api.health import router as health_router
from app.api.outbound import router as outbound_router
from app.api.voice import router as voice_router
from app.config import get_settings
from app.db import get_engine, get_session_factory
from app.log_setup import configure_logging
from app.recovery import recover_on_startup
from app.voice.dialer import TwilioDialer
from app.worker import OutboundWorker

logger = logging.getLogger("speakease.recovery")


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = None
    settings = app.state.settings
    try:
        await asyncio.to_thread(recover_on_startup, app.state.session_factory, settings)
    except Exception:
        logger.exception("startup recovery failed")
    if settings.outbound_worker_enabled:
        worker = OutboundWorker(
            settings=settings,
            factory=app.state.session_factory,
            dialer_provider=lambda: app.state.outbound_dialer or TwilioDialer(app.state.settings),
        )
        app.state.outbound_worker = worker
        task = asyncio.create_task(worker.run(), name="speakease-outbound-worker")
    try:
        yield
    finally:
        worker = getattr(app.state, "outbound_worker", None)
        if worker is not None:
            await worker.stop()
        if task is not None:
            await task
        app.state.outbound_worker = None


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = get_engine(settings.database_url)
    app = FastAPI(title="SpeakEase AI", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = get_session_factory(engine)
    app.state.intake_model = None
    app.state.inbound_sessions = {}
    app.state.outbound_model = None
    app.state.outbound_sessions = {}
    app.state.outbound_dialer = None
    app.state.outbound_worker = None
    app.include_router(health_router)
    app.include_router(voice_router)
    app.include_router(outbound_router)
    app.include_router(callback_router)
    app.include_router(admin_router)
    app.add_exception_handler(LoginRequired, login_required_handler)
    return app


app = create_app()
