"""Database constraints keep status, outcome, and identifiers consistent."""

from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.enums import CallType, CallbackStatus, JobStatus, JobType, Outcome, RequestStatus, ScenarioType
from app.models import BackgroundJob, CallTransaction, ServiceRequest
from app.state import apply_request_transition


def test_outcome_cannot_be_stored_before_completion(session, service_request) -> None:
    service_request.outcome = Outcome.CONFIRMED
    with pytest.raises(IntegrityError):
        session.flush()


def test_negative_budget_is_rejected(session) -> None:
    session.add(
        ServiceRequest(
            customer_phone="+15555550123",
            scenario_type=ScenarioType.FOOD_ORDER,
            authorized_budget=Decimal("-1.00"),
            request_status=RequestStatus.IN_PROGRESS,
            callback_status=CallbackStatus.PENDING,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_state_machine_completion_satisfies_the_outcome_check(session, service_request) -> None:
    apply_request_transition(service_request, RequestStatus.AUTHORIZED)
    apply_request_transition(service_request, RequestStatus.CALLING_TARGET)
    apply_request_transition(
        service_request,
        RequestStatus.COMPLETED,
        outcome=Outcome.UNCERTAIN,
        failure_reason="line dropped",
    )
    session.flush()
    assert service_request.outcome == Outcome.UNCERTAIN


def test_call_sid_and_idempotency_key_are_unique(session, service_request) -> None:
    session.add(
        CallTransaction(
            request_id=service_request.request_id,
            twilio_call_sid="CA123",
            call_type=CallType.CUSTOMER_INBOUND,
            call_status="completed",
        )
    )
    session.flush()
    session.add(
        CallTransaction(
            request_id=service_request.request_id,
            twilio_call_sid="CA123",
            call_type=CallType.TARGET_OUTBOUND,
            call_status="queued",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_duplicate_idempotency_key_is_rejected(session, service_request) -> None:
    session.rollback()
    from datetime import datetime, timezone

    moment = datetime(2026, 6, 1, tzinfo=timezone.utc)
    request = ServiceRequest(
        customer_phone="+15555550123",
        scenario_type=ScenarioType.SUPPORT_INQUIRY,
        request_status=RequestStatus.AUTHORIZED,
        callback_status=CallbackStatus.PENDING,
    )
    session.add(request)
    session.flush()
    session.add(
        BackgroundJob(
            request_id=request.request_id,
            job_type=JobType.TARGET_OUTBOUND,
            job_status=JobStatus.PENDING,
            attempt_count=0,
            scheduled_at=moment,
            idempotency_key="same-key",
        )
    )
    session.flush()
    session.add(
        BackgroundJob(
            request_id=request.request_id,
            job_type=JobType.TARGET_OUTBOUND,
            job_status=JobStatus.PENDING,
            attempt_count=0,
            scheduled_at=moment,
            idempotency_key="same-key",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_negative_duration_is_rejected(session, service_request) -> None:
    session.rollback()
    request = ServiceRequest(
        customer_phone="+15555550123",
        scenario_type=ScenarioType.SUPPORT_INQUIRY,
        request_status=RequestStatus.IN_PROGRESS,
        callback_status=CallbackStatus.PENDING,
    )
    session.add(request)
    session.flush()
    session.add(
        CallTransaction(
            request_id=request.request_id,
            twilio_call_sid="CA999",
            call_type=CallType.CUSTOMER_INBOUND,
            call_status="completed",
            duration_seconds=-5,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
