"""Job enqueue is idempotent and a claim cannot be taken twice."""

from datetime import datetime, timedelta, timezone
import threading
import uuid

import pytest
from sqlalchemy.orm import Session

from app.db import Base, get_engine, get_session_factory
from app.enums import CallbackStatus, JobStatus, JobType, RequestStatus, ScenarioType
from app.jobs import (
    InvalidJobTransition,
    JobIdempotencyConflict,
    cancel_job,
    claim_next_job,
    complete_job,
    enqueue_job,
    fail_job,
    postgres_claim_sql,
)
from app.models import ServiceRequest

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def _request(session: Session) -> ServiceRequest:
    row = ServiceRequest(
        customer_phone="+15555550123",
        scenario_type=ScenarioType.FOOD_ORDER,
        request_status=RequestStatus.AUTHORIZED,
        callback_status=CallbackStatus.PENDING,
    )
    session.add(row)
    session.flush()
    return row


def test_postgres_claim_statement_uses_skip_locked() -> None:
    sql = postgres_claim_sql(NOW).upper()
    assert "FOR UPDATE" in sql
    assert "SKIP LOCKED" in sql
    assert "SCHEDULED_AT" in sql


def test_enqueue_is_idempotent_and_claim_is_ordered(session: Session) -> None:
    request = _request(session)
    first = enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.TARGET_OUTBOUND,
        idempotency_key=f"{request.request_id}:TARGET_OUTBOUND",
        scheduled_at=NOW + timedelta(minutes=5),
    )
    again = enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.TARGET_OUTBOUND,
        idempotency_key=first.idempotency_key,
        scheduled_at=NOW,
    )
    assert again.job_id == first.job_id
    earlier = enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.CUSTOMER_CALLBACK,
        idempotency_key=f"{request.request_id}:CUSTOMER_CALLBACK",
        scheduled_at=NOW - timedelta(minutes=1),
    )
    session.flush()
    claimed = claim_next_job(session, now=NOW)
    assert claimed is not None
    assert claimed.job_id == earlier.job_id
    assert claimed.job_status == JobStatus.IN_PROGRESS
    assert claimed.attempt_count == 1
    second = claim_next_job(session, now=NOW)
    assert second is None
    later = claim_next_job(session, now=NOW + timedelta(minutes=5))
    assert later is not None
    assert later.job_id == first.job_id
    assert claim_next_job(session, now=NOW + timedelta(hours=1)) is None


def test_idempotency_key_cannot_change_owner(session: Session) -> None:
    first = _request(session)
    second = _request(session)
    enqueue_job(
        session,
        request_id=first.request_id,
        job_type=JobType.TARGET_OUTBOUND,
        idempotency_key="shared-key",
        scheduled_at=NOW,
    )
    with pytest.raises(JobIdempotencyConflict):
        enqueue_job(
            session,
            request_id=second.request_id,
            job_type=JobType.TARGET_OUTBOUND,
            idempotency_key="shared-key",
            scheduled_at=NOW,
        )


def test_terminal_jobs_are_not_reclaimed(session: Session) -> None:
    request = _request(session)
    job = enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.TARGET_OUTBOUND,
        idempotency_key="once",
        scheduled_at=NOW,
    )
    claimed = claim_next_job(session, now=NOW)
    assert claimed is not None
    fail_job(claimed, now=NOW)
    assert claimed.job_status == JobStatus.FAILED
    assert claim_next_job(session, now=NOW) is None
    with pytest.raises(InvalidJobTransition):
        complete_job(claimed)
    pending = enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.CUSTOMER_CALLBACK,
        idempotency_key="cancel-me",
        scheduled_at=NOW,
    )
    cancel_job(pending, now=NOW)
    assert pending.job_status == JobStatus.CANCELLED
    assert claim_next_job(session, now=NOW) is None
    with pytest.raises(InvalidJobTransition):
        complete_job(job)


def test_claim_can_filter_by_job_type(session: Session) -> None:
    request = _request(session)
    callback = enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.CUSTOMER_CALLBACK,
        idempotency_key="callback-first",
        scheduled_at=NOW - timedelta(minutes=5),
    )
    target = enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.TARGET_OUTBOUND,
        idempotency_key="target-second",
        scheduled_at=NOW,
    )
    session.flush()
    claimed = claim_next_job(session, now=NOW, job_type=JobType.TARGET_OUTBOUND)
    assert claimed is not None
    assert claimed.job_id == target.job_id
    assert callback.job_status == JobStatus.PENDING
    assert claim_next_job(session, now=NOW, job_type=JobType.TARGET_OUTBOUND) is None


def test_completed_job_stays_completed(session: Session) -> None:
    request = _request(session)
    enqueue_job(
        session,
        request_id=request.request_id,
        job_type=JobType.TARGET_OUTBOUND,
        idempotency_key="done",
        scheduled_at=NOW,
    )
    claimed = claim_next_job(session, now=NOW)
    assert claimed is not None
    complete_job(claimed, now=NOW)
    assert claimed.job_status == JobStatus.COMPLETED
    assert claimed.attempt_count == 1


def test_concurrent_sqlite_claims_cannot_double_process(tmp_path) -> None:
    url = f"sqlite:///{tmp_path}/jobs.db"
    engine = get_engine(url)
    Base.metadata.create_all(engine)
    factory = get_session_factory(engine)
    with factory() as session:
        request = ServiceRequest(
            customer_phone="+15555550123",
            scenario_type=ScenarioType.FOOD_ORDER,
            request_status=RequestStatus.AUTHORIZED,
            callback_status=CallbackStatus.PENDING,
        )
        session.add(request)
        session.flush()
        enqueue_job(
            session,
            request_id=request.request_id,
            job_type=JobType.TARGET_OUTBOUND,
            idempotency_key="race",
            scheduled_at=NOW,
        )
        session.commit()

    barrier = threading.Barrier(2)
    claimed: list[uuid.UUID | None] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            with factory() as session:
                with session.begin():
                    job = claim_next_job(session, now=NOW)
                    claimed.append(None if job is None else job.job_id)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert errors == []
    winners = [job_id for job_id in claimed if job_id is not None]
    assert len(winners) == 1
    with factory() as session:
        from sqlalchemy import select

        from app.models import BackgroundJob

        row = session.scalar(select(BackgroundJob))
        assert row is not None
        assert row.job_status == JobStatus.IN_PROGRESS
        assert row.attempt_count == 1
    engine.dispose()
