"""JSON logs on stdout with phone numbers masked before formatting."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

from app.phone import mask_text, mask_value

_SECRET = re.compile(r"(?i)\b(?:sk-ant-[A-Za-z0-9_-]{4,}|bearer\s+[A-Za-z0-9._~+/-]{8,})")


def scrub_secrets(text: str) -> str:
    """Remove recognizable API-key and bearer-token shapes from a log line."""
    return _SECRET.sub("[redacted]", text)


def _clean(value: object) -> object:
    cleaned = mask_value(value)
    if isinstance(cleaned, str):
        return scrub_secrets(cleaned)
    return cleaned

_CONFIGURED = False


class PhoneMaskFilter(logging.Filter):
    """Rewrite log messages so phone numbers are masked for every handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = scrub_secrets(mask_text(record.msg))
        if record.args:
            if isinstance(record.args, dict):
                record.args = {key: _clean(item) for key, item in record.args.items()}
            else:
                record.args = tuple(_clean(item) for item in record.args)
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
