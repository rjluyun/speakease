"""Retention deletes old terminal requests and leaves everything else."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.enums import CallType, CallbackStatus, JobStatus, JobType, Outcome, RequestStatus, ScenarioType
from app.db import Base
from app.main import app
from app.models import BackgroundJob, CallTransaction, ServiceRequest, Target
from app.retention import purge_expired_requests


def _stamp(days_ago: int) -> datetime:
    return datetime(2026, 6, 1, tzinfo=timezone.utc) - timedelta(days=days_ago)


def test_purge_is_idempotent_and_keeps_active_rows_and_targets() -> None:
    Base.metadata.create_all(app.state.engine)
    factory = app.state.session_factory
    with factory() as db:
        target = Target(
            target_name="Fictional Pizza Counter",
            target_type=ScenarioType.FOOD_ORDER,
            phone_number="+15555550100",
            is_test_target=True,
            is_active=True,
        )
        db.add(target)
        db.flush()
        old = ServiceRequest(
            customer_phone="+15555550123",
            target_id=target.target_id,
            scenario_type=ScenarioType.FOOD_ORDER,
            request_payload={"menu_item_id": "margherita"},
            authorized_budget=Decimal("20.00"),
            request_status=RequestStatus.COMPLETED,
            outcome=Outcome.CONFIRMED,
            outcome_details={"confirmed_total": "9.50", "eta_minutes": 20},
            callback_status=CallbackStatus.SENT,
            created_at=_stamp(40),
        )
        fresh = ServiceRequest(
            customer_phone="+15555550124",
            scenario_type=ScenarioType.SUPPORT_INQUIRY,
            request_status=RequestStatus.COMPLETED,
            outcome=Outcome.UNSUCCESSFUL,
            outcome_details={"reason": "No answer from the desk."},
            callback_status=CallbackStatus.FAILED,
            created_at=_stamp(1),
        )
        active = ServiceRequest(
            customer_phone="+15555550125",
            scenario_type=ScenarioType.FOOD_ORDER,
            request_status=RequestStatus.IN_PROGRESS,
            created_at=_stamp(90),
        )
        db.add_all([old, fresh, active])
        db.flush()
        db.add(
            CallTransaction(
                request_id=old.request_id,
                twilio_call_sid="CA" + "ab" * 16,
                call_type=CallType.CUSTOMER_INBOUND,
                call_status="completed",
                created_at=_stamp(40),
            )
        )
        db.add(
            BackgroundJob(
                request_id=old.request_id,
                job_type=JobType.CUSTOMER_CALLBACK,
                job_status=JobStatus.COMPLETED,
                scheduled_at=_stamp(40),
                idempotency_key=f"customer-callback:{old.request_id}",
                created_at=_stamp(40),
            )
        )
        old_id = old.request_id
        fresh_id = fresh.request_id
        active_id = active.request_id
        target_id = target.target_id
        db.commit()

    moment = datetime(2026, 6, 1, tzinfo=timezone.utc)
    assert purge_expired_requests(factory, retention_days=0, now=moment) == 0
    assert purge_expired_requests(factory, retention_days=30, now=moment) == 1
    assert purge_expired_requests(factory, retention_days=30, now=moment) == 0

    with factory() as db:
        assert db.get(ServiceRequest, old_id) is None
        assert db.get(ServiceRequest, fresh_id) is not None
        assert db.get(ServiceRequest, active_id) is not None
        assert db.get(Target, target_id) is not None
        assert db.scalar(select(CallTransaction).where(CallTransaction.request_id == old_id)) is None
        assert db.scalar(select(BackgroundJob).where(BackgroundJob.request_id == old_id)) is None
        db.rollback()
