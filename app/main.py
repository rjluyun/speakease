"""FastAPI application factory.

Importing this module loads settings and fails fast when required environment
variables are missing or invalid. Voice webhooks are intentionally absent.
"""

from fastapi import FastAPI

from app import __version__
from app.api.health import router as health_router
from app.config import get_settings
from app.log_setup import configure_logging


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(title="SpeakEase AI", version=__version__)
    app.state.settings = settings
    app.include_router(health_router)
    return app


app = create_app()
