"""Durable background jobs and dialect-specific claiming.

Postgres claims with ``FOR UPDATE SKIP LOCKED`` so two web processes (or a
restart that overlaps an in-flight claim) cannot take the same row. SQLite,
used by unit tests, has no row-level skip lock. It claims with one
``UPDATE ... WHERE job_id = (SELECT ... LIMIT 1) RETURNING`` statement, which
is atomic under SQLite's writer lock, and the ``job_status = PENDING`` predicate
makes a losing writer update zero rows.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.enums import JobStatus, JobType
from app.models import BackgroundJob

JOB_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({JobStatus.IN_PROGRESS, JobStatus.CANCELLED}),
    # PENDING is used to schedule a callback retry or a target no-answer retry.
    # attempt_count is kept.
    JobStatus.IN_PROGRESS: frozenset({JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.PENDING}),
    JobStatus.COMPLETED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}


class InvalidJobTransition(Exception):
    def __init__(self, current: JobStatus, target: JobStatus) -> None:
        self.current = current
        self.target = target
        super().__init__(f"Invalid job transition {current.value} -> {target.value}")


class JobIdempotencyConflict(Exception):
    """The idempotency key already belongs to a different request or job type."""


def postgres_claim_statement(now: datetime, job_type: JobType | None = None):
    """SELECT used to claim the next due job on PostgreSQL.

    ``job_type`` limits the claim to one kind of work. The outbound worker
    passes ``TARGET_OUTBOUND`` so a later callback job stays pending.
    """
    statement = (
        select(BackgroundJob)
        .where(BackgroundJob.job_status == JobStatus.PENDING)
        .where(BackgroundJob.scheduled_at <= now)
        .order_by(BackgroundJob.scheduled_at.asc(), BackgroundJob.job_id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if job_type is not None:
        statement = statement.where(BackgroundJob.job_type == job_type)
    return statement


def enqueue_job(
    session: Session,
    *,
    request_id: uuid.UUID,
    job_type: JobType,
    idempotency_key: str,
    scheduled_at: datetime | None = None,
) -> BackgroundJob:
    """Insert a pending job, or return the existing row for ``idempotency_key``.

    A repeated webhook can call this again. The unique key guarantees a second
    insert cannot create a second dial.
    """
    key = idempotency_key.strip()
    if not key or len(key) > 200:
        raise ValueError("idempotency_key must be 1 to 200 characters")
    if not isinstance(job_type, JobType):
        raise TypeError("job_type must be a JobType")

    existing = session.scalar(select(BackgroundJob).where(BackgroundJob.idempotency_key == key))
    if existing is not None:
        _assert_same_job(existing, request_id, job_type)
        return existing

    job = BackgroundJob(
        request_id=request_id,
        job_type=job_type,
        job_status=JobStatus.PENDING,
        attempt_count=0,
        scheduled_at=scheduled_at or utcnow(),
        idempotency_key=key,
    )
    try:
        with session.begin_nested():
            session.add(job)
            session.flush()
    except IntegrityError:
        raced = session.scalar(select(BackgroundJob).where(BackgroundJob.idempotency_key == key))
        if raced is None:
            raise
        _assert_same_job(raced, request_id, job_type)
        return raced
    return job


def claim_next_job(
    session: Session,
    *,
    now: datetime | None = None,
    job_type: JobType | None = None,
) -> BackgroundJob | None:
    """Claim the oldest due PENDING job, or return None.

    The caller owns the transaction. On PostgreSQL the row lock is held until
    commit, and skip-locked lets the next worker take a different job.
    ``job_type`` keeps a worker from claiming a different kind of job.
    """
    moment = now or utcnow()
    # Status changes made earlier in this transaction must hit the database
    # before the claim query, or a cancelled row can be selected again.
    session.flush()
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return _claim_postgresql(session, moment, job_type)
    if dialect == "sqlite":
        return _claim_sqlite(session, moment, job_type)
    raise RuntimeError(f"Unsupported database dialect for job claiming: {dialect}")


def transition_job(job: BackgroundJob, target: JobStatus, *, now: datetime | None = None) -> None:
    current = job.job_status
    if target not in JOB_TRANSITIONS[current]:
        raise InvalidJobTransition(current, target)
    job.job_status = target
    job.updated_at = now or utcnow()


def complete_job(job: BackgroundJob, *, now: datetime | None = None) -> None:
    transition_job(job, JobStatus.COMPLETED, now=now)


def fail_job(job: BackgroundJob, *, now: datetime | None = None) -> None:
    transition_job(job, JobStatus.FAILED, now=now)


def cancel_job(job: BackgroundJob, *, now: datetime | None = None) -> None:
    transition_job(job, JobStatus.CANCELLED, now=now)


def reschedule_job(job: BackgroundJob, *, scheduled_at: datetime, now: datetime | None = None) -> None:
    """Put an in-progress job back to PENDING at ``scheduled_at``.

    Used for callback backoff and the single target no-answer retry.
    ``attempt_count`` stays where the claim left it so the next claim is the
    next attempt, not a reset.
    """
    transition_job(job, JobStatus.PENDING, now=now)
    job.scheduled_at = scheduled_at


def customer_callback_idempotency_key(request_id: uuid.UUID) -> str:
    """One callback job per request. Duplicate outcome writes reuse this key."""
    return f"customer-callback:{request_id}"


def _claim_postgresql(
    session: Session,
    now: datetime,
    job_type: JobType | None,
) -> BackgroundJob | None:
    job = session.scalars(postgres_claim_statement(now, job_type)).first()
    if job is None:
        return None
    job.attempt_count += 1
    transition_job(job, JobStatus.IN_PROGRESS, now=now)
    session.flush()
    return job


def _claim_sqlite(
    session: Session,
    now: datetime,
    job_type: JobType | None,
) -> BackgroundJob | None:
    due = (
        select(BackgroundJob.job_id)
        .where(BackgroundJob.job_status == JobStatus.PENDING)
        .where(BackgroundJob.scheduled_at <= now)
        .order_by(BackgroundJob.scheduled_at.asc(), BackgroundJob.job_id.asc())
        .limit(1)
    )
    if job_type is not None:
        due = due.where(BackgroundJob.job_type == job_type)
    due_id = due.scalar_subquery()
    claimed = (
        update(BackgroundJob)
        .where(BackgroundJob.job_id == due_id)
        .where(BackgroundJob.job_status == JobStatus.PENDING)
    )
    if job_type is not None:
        claimed = claimed.where(BackgroundJob.job_type == job_type)
    claimed_id = session.execute(
        claimed
        .values(
            job_status=JobStatus.IN_PROGRESS,
            attempt_count=BackgroundJob.attempt_count + 1,
            updated_at=now,
        )
        .returning(BackgroundJob.job_id)
    ).scalar_one_or_none()
    if claimed_id is None:
        return None
    if not isinstance(claimed_id, uuid.UUID):
        claimed_id = uuid.UUID(str(claimed_id))
    job = session.get(BackgroundJob, claimed_id)
    if job is None:
        return None
    session.refresh(job)
    return job


def _assert_same_job(existing: BackgroundJob, request_id: uuid.UUID, job_type: JobType) -> None:
    if existing.request_id != request_id or existing.job_type != job_type:
        raise JobIdempotencyConflict(
            "idempotency_key is already used by a different request or job type"
        )


def postgres_claim_sql(now: datetime) -> str:
    """Compile the Postgres claim statement. Used to lock the SKIP LOCKED shape."""
    return str(
        postgres_claim_statement(now).compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": False},
        )
    )
