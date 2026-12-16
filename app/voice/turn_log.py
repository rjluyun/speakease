"""Per-turn voice logs.

A short latency line is always written. The transcript, extracted fields,
merged slots, missing fields, and the question actually spoken are written
only when ``voice_debug`` is on. Phone numbers and recognizable secrets are
masked before the line is emitted.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.phone import mask_text, mask_value

logger = logging.getLogger("speakease.voice")


def log_turn(
    settings: object,
    *,
    leg: str,
    transcript: str,
    extracted: dict[str, Any] | None,
    merged: dict[str, Any] | None,
    missing: list[str],
    question: str,
    latency_ms: float,
    stop_reason: str | None,
    truncated: bool,
    asked: str,
) -> None:
    """Log one voice turn. The debug payload is off unless ``settings.voice_debug`` is set."""
    logger.info(
        "voice turn leg=%s latency_ms=%s stop_reason=%s truncated=%s asked=%s",
        leg,
        round(latency_ms, 1),
        stop_reason or "none",
        bool(truncated),
        asked or "none",
    )
    if not getattr(settings, "voice_debug", False):
        return
    payload = {
        "leg": leg,
        "latency_ms": round(latency_ms, 1),
        "stop_reason": stop_reason,
        "truncated": bool(truncated),
        "asked": asked,
        "transcript": mask_text(transcript or "")[:500],
        "extracted": mask_value(extracted or {}),
        "merged": mask_value(merged or {}),
        "missing": list(missing),
        "question": mask_text(question or "")[:400],
    }
    logger.info("voice turn debug %s", json.dumps(payload, default=str))
