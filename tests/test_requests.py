"""Creating a request validates the scenario payload and the allowlist."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.enums import CallbackStatus, RequestStatus, ScenarioType
from app.models import ServiceRequest
from app.requests import create_service_request
from app.scenarios.errors import ScenarioValidationError
from app.targets import AllowlistError


def test_create_food_request_persists_the_validated_payload(session, target) -> None:
    row = create_service_request(
        session,
        customer_phone="+15555550123",
        scenario_type="FOOD_ORDER",
        target_id=target.target_id,
        request_payload={
            "menu_item_id": "margherita",
            "size": "SMALL",
            "quantity": 1,
            "customer_name": "Ada Lovelace",
            "estimated_total": "0.01",
        },
        authorized_budget=Decimal("20.00"),
    )
    assert row.request_status == RequestStatus.IN_PROGRESS
    assert row.callback_status == CallbackStatus.PENDING
    assert row.scenario_type == ScenarioType.FOOD_ORDER
    assert row.request_payload["menu_item_id"] == "margherita"
    assert Decimal(row.request_payload["estimated_total"]) == Decimal("9.50")
    assert row.authorized_budget == Decimal("20.00")
    assert row.outcome is None


def test_create_rejects_a_non_e164_customer_phone(session) -> None:
    with pytest.raises(ValueError):
        create_service_request(
            session,
            customer_phone="5555550123",
            scenario_type=ScenarioType.SUPPORT_INQUIRY,
        )


def test_create_rejects_phi_before_insert(session) -> None:
    with pytest.raises(ScenarioValidationError) as exc:
        create_service_request(
            session,
            customer_phone="+15555550123",
            scenario_type=ScenarioType.APPOINTMENT_BOOKING,
            request_payload={
                "patient_name": "Ada Lovelace",
                "consultation_type": "DENTAL",
                "window_start": "2026-06-15T14:00:00Z",
                "window_end": "2026-06-15T18:00:00Z",
                "notes": "I have a fever",
            },
        )
    assert exc.value.code == "PHI_SYMPTOM"
    assert session.scalars(select(ServiceRequest)).all() == []


def test_create_rejects_a_target_that_is_not_allowlisted(session, target) -> None:
    target.is_active = False
    session.flush()
    with pytest.raises(AllowlistError):
        create_service_request(
            session,
            customer_phone="+15555550123",
            scenario_type=ScenarioType.FOOD_ORDER,
            target_id=target.target_id,
            request_payload={
                "menu_item_id": "pepperoni",
                "size": "LARGE",
                "quantity": 1,
                "customer_name": "Grace Hopper",
            },
            authorized_budget=Decimal("30"),
        )
