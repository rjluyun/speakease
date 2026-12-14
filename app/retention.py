"""Delete terminal requests that are older than the configured retention window.

``DATA_RETENTION_DAYS`` of 0 disables the sweep. The delete is idempotent:
a second run in the same window removes nothing. In-progress, authorized, and
calling requests are kept, and allowlisted targets are never deleted.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.db import write_lock
from app.enums import RequestStatus
from app.models import BackgroundJob, CallTransaction, ServiceRequest

logger = logging.getLogger("speakease.retention")

_TERMINAL = (RequestStatus.COMPLETED, RequestStatus.INCOMPLETE)


def purge_expired_requests(
    factory: sessionmaker[Session],
    *,
    retention_days: int,
    now: datetime | None = None,
) -> int:
    """Delete terminal requests created before the cutoff. Returns the row count."""
    if not isinstance(retention_days, int) or isinstance(retention_days, bool) or retention_days <= 0:
        return 0
    moment = now or clock.utcnow()
    cutoff = moment - timedelta(days=retention_days)
    with write_lock, factory() as db:
        ids = list(
            db.scalars(
                select(ServiceRequest.request_id)
                .where(ServiceRequest.request_status.in_(_TERMINAL))
                .where(ServiceRequest.created_at < cutoff)
            ).all()
        )
        if not ids:
            db.rollback()
            return 0
        db.execute(delete(CallTransaction).where(CallTransaction.request_id.in_(ids)))
        db.execute(delete(BackgroundJob).where(BackgroundJob.request_id.in_(ids)))
        db.execute(delete(ServiceRequest).where(ServiceRequest.request_id.in_(ids)))
        db.commit()
    logger.info("retention deleted requests=%s older_than_days=%s", len(ids), retention_days)
    return len(ids)
