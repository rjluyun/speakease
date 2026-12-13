"""UTC timestamps used by the state machine, jobs, and models."""

from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
