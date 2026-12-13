"""FastAPI application factory.

Importing this module loads settings and fails fast when required environment
variables are missing or invalid.
"""

from fastapi import FastAPI

from app import __version__
from app.api.health import router as health_router
from app.api.voice import router as voice_router
from app.config import get_settings
from app.db import get_engine, get_session_factory
from app.log_setup import configure_logging


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = get_engine(settings.database_url)
    app = FastAPI(title="SpeakEase AI", version=__version__)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = get_session_factory(engine)
    app.state.intake_model = None
    app.state.inbound_sessions = {}
    app.include_router(health_router)
    app.include_router(voice_router)
    return app


app = create_app()
