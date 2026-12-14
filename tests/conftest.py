"""Test defaults are installed before the application is imported."""

from __future__ import annotations

import os

os.environ["PUBLIC_BASE_URL"] = "https://speakease.example.com"
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["EMERGENCY_OUTBOUND_KILL_SWITCH"] = "true"
os.environ["TEST_TARGET_PHONE"] = "+15555550100"
os.environ["APP_ENV"] = "test"
os.environ["LOG_LEVEL"] = "INFO"
os.environ["TWILIO_AUTH_TOKEN"] = "test-auth-token"
os.environ["ANTHROPIC_API_KEY"] = "sk-ant-test"
os.environ["ANTHROPIC_MODEL"] = "claude-haiku-4-5"

import pytest
from sqlalchemy.orm import Session

from app.voice.security import reset_consumed_call_tokens

import app.scenarios  # noqa: F401  (registers all five scenarios)
from app.db import Base, get_engine, get_session_factory
from app.enums import CallbackStatus, RequestStatus, ScenarioType
from app.models import ServiceRequest, Target


@pytest.fixture(autouse=True)
def _reset_call_token_replay() -> None:
    reset_consumed_call_tokens()
    yield
    reset_consumed_call_tokens()


@pytest.fixture
def engine():
    database = get_engine("sqlite://")
    Base.metadata.create_all(database)
    yield database
    database.dispose()


@pytest.fixture
def session(engine) -> Session:
    factory = get_session_factory(engine)
    with factory() as db:
        yield db
        db.rollback()


@pytest.fixture
def target(session: Session) -> Target:
    row = Target(
        target_name="Fictional Pizza Counter",
        target_type=ScenarioType.FOOD_ORDER,
        phone_number="+15555550100",
        is_test_target=True,
        is_active=True,
    )
    session.add(row)
    session.flush()
    return row


@pytest.fixture
def service_request(session: Session) -> ServiceRequest:
    row = ServiceRequest(
        customer_phone="+15555550123",
        scenario_type=ScenarioType.SUPPORT_INQUIRY,
        request_status=RequestStatus.IN_PROGRESS,
        callback_status=CallbackStatus.PENDING,
    )
    session.add(row)
    session.flush()
    return row
