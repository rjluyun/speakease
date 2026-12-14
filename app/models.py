"""Persistence model for requests, call legs, allowlisted targets, and jobs.

The Python class for a customer request is ``ServiceRequest`` so it does not
clash with FastAPI's ``Request``. The table name is ``requests``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from app.clock import utcnow
from app.db import Base
from app.enums import (
    CallType,
    CallbackStatus,
    JobStatus,
    JobType,
    Outcome,
    RequestStatus,
    ScenarioType,
)


def _enum(enum_cls: type) -> Enum:
    return Enum(
        enum_cls,
        native_enum=False,
        create_constraint=False,
        length=32,
        values_callable=lambda items: [item.value for item in items],
    )


class Target(Base):
    __tablename__ = "targets"
    __table_args__ = (
        CheckConstraint(
            "target_type IN ('FOOD_ORDER', 'SUPPORT_INQUIRY', 'APPOINTMENT_BOOKING', "
            "'RESTAURANT_RESERVATION', 'ITEM_AVAILABILITY')",
            name="ck_targets_target_type",
        ),
        Index("uq_targets_type_phone", "target_type", "phone_number", unique=True),
        Index("ix_targets_type_active", "target_type", "is_active"),
    )

    target_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    target_name: Mapped[str] = mapped_column(String(120), nullable=False)
    target_type: Mapped[ScenarioType] = mapped_column(_enum(ScenarioType), nullable=False)
    phone_number: Mapped[str] = mapped_column(String(20), nullable=False)
    is_test_target: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )

    requests: Mapped[list[ServiceRequest]] = relationship(back_populates="target")


class ServiceRequest(Base):
    __tablename__ = "requests"
    __table_args__ = (
        CheckConstraint(
            "scenario_type IS NULL OR scenario_type IN ('FOOD_ORDER', 'SUPPORT_INQUIRY', "
            "'APPOINTMENT_BOOKING', 'RESTAURANT_RESERVATION', 'ITEM_AVAILABILITY')",
            name="ck_requests_scenario_type",
        ),
        CheckConstraint(
            "request_status IN ('IN_PROGRESS', 'INCOMPLETE') OR scenario_type IS NOT NULL",
            name="ck_requests_scenario_when_authorized",
        ),
        CheckConstraint(
            "request_status IN ('IN_PROGRESS', 'INCOMPLETE', 'AUTHORIZED', "
            "'CALLING_TARGET', 'COMPLETED')",
            name="ck_requests_request_status",
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('CONFIRMED', 'UNSUCCESSFUL', 'UNCERTAIN')",
            name="ck_requests_outcome",
        ),
        CheckConstraint(
            "(request_status = 'COMPLETED' AND outcome IS NOT NULL) OR "
            "(request_status <> 'COMPLETED' AND outcome IS NULL AND outcome_details IS NULL)",
            name="ck_requests_outcome_consistency",
        ),
        CheckConstraint(
            "callback_status IN ('PENDING', 'IN_PROGRESS', 'SENT', 'FAILED', 'SKIPPED')",
            name="ck_requests_callback_status",
        ),
        CheckConstraint(
            "authorized_budget IS NULL OR authorized_budget >= 0",
            name="ck_requests_budget_nonnegative",
        ),
        Index("ix_requests_request_status", "request_status"),
        Index("ix_requests_scenario_type", "scenario_type"),
        Index("ix_requests_customer_phone", "customer_phone"),
        Index("ix_requests_created_at", "created_at"),
        Index("ix_requests_callback_status", "callback_status"),
        Index("ix_requests_target_id", "target_id"),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_phone: Mapped[str] = mapped_column(String(20), nullable=False)
    target_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("targets.target_id", ondelete="RESTRICT"),
        nullable=True,
    )
    # Null only while the inbound call has not identified a scenario yet.
    scenario_type: Mapped[ScenarioType | None] = mapped_column(_enum(ScenarioType), nullable=True)
    request_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    authorized_budget: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    request_status: Mapped[RequestStatus] = mapped_column(
        _enum(RequestStatus), nullable=False, default=RequestStatus.IN_PROGRESS
    )
    outcome: Mapped[Outcome | None] = mapped_column(_enum(Outcome), nullable=True)
    outcome_details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    callback_status: Mapped[CallbackStatus] = mapped_column(
        _enum(CallbackStatus), nullable=False, default=CallbackStatus.PENDING, server_default="PENDING"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    target: Mapped[Target | None] = relationship(back_populates="requests")
    calls: Mapped[list[CallTransaction]] = relationship(back_populates="request", cascade="all, delete-orphan")
    jobs: Mapped[list[BackgroundJob]] = relationship(back_populates="request", cascade="all, delete-orphan")


class CallTransaction(Base):
    __tablename__ = "call_transactions"
    __table_args__ = (
        CheckConstraint(
            "call_type IN ('CUSTOMER_INBOUND', 'TARGET_OUTBOUND', 'CUSTOMER_CALLBACK')",
            name="ck_call_transactions_call_type",
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('CONFIRMED', 'UNSUCCESSFUL', 'UNCERTAIN')",
            name="ck_call_transactions_outcome",
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="ck_call_transactions_duration_nonnegative",
        ),
        UniqueConstraint("twilio_call_sid", name="uq_call_transactions_twilio_call_sid"),
        Index("ix_call_transactions_request_id", "request_id"),
        Index("ix_call_transactions_call_type", "call_type"),
    )

    call_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("requests.request_id", ondelete="CASCADE"),
        nullable=False,
    )
    twilio_call_sid: Mapped[str] = mapped_column(String(64), nullable=False)
    # Set when ConversationRelay setup accepts the call token. A second setup is rejected.
    relay_nonce: Mapped[str | None] = mapped_column(String(32), nullable=True)
    call_type: Mapped[CallType] = mapped_column(_enum(CallType), nullable=False)
    call_status: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outcome: Mapped[Outcome | None] = mapped_column(_enum(Outcome), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )

    request: Mapped[ServiceRequest] = relationship(back_populates="calls")


class BackgroundJob(Base):
    __tablename__ = "background_jobs"
    __table_args__ = (
        CheckConstraint(
            "job_type IN ('TARGET_OUTBOUND', 'CUSTOMER_CALLBACK')",
            name="ck_background_jobs_job_type",
        ),
        CheckConstraint(
            "job_status IN ('PENDING', 'IN_PROGRESS', 'COMPLETED', 'FAILED', 'CANCELLED')",
            name="ck_background_jobs_job_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_background_jobs_attempt_count"),
        UniqueConstraint("idempotency_key", name="uq_background_jobs_idempotency_key"),
        Index("ix_background_jobs_request_id", "request_id"),
        Index("ix_background_jobs_status_scheduled", "job_status", "scheduled_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("requests.request_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_type: Mapped[JobType] = mapped_column(_enum(JobType), nullable=False)
    job_status: Mapped[JobStatus] = mapped_column(_enum(JobStatus), nullable=False, default=JobStatus.PENDING)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )

    request: Mapped[ServiceRequest] = relationship(back_populates="jobs")
