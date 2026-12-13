"""JSON logs on stdout with phone numbers masked before formatting."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from app.phone import mask_text, mask_value

_CONFIGURED = False


class PhoneMaskFilter(logging.Filter):
    """Rewrite log messages so phone numbers are masked for every handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {key: mask_value(item) for key, item in record.args.items()}
            else:
                record.args = tuple(mask_value(item) for item in record.args)
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, suitable for Render log search."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Attach a single JSON handler to the ``speakease`` logger tree."""
    global _CONFIGURED
    logger = logging.getLogger("speakease")
    logger.setLevel(level.upper())
    if _CONFIGURED:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(PhoneMaskFilter())
    logger.addHandler(handler)
    logger.propagate = False
    _CONFIGURED = True
