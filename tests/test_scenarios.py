"""Scenario registry schemas and bound checks for all five scenarios."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.enums import Outcome, ScenarioType
from app.scenarios import registry
from app.scenarios.errors import BudgetExceededError, ScenarioValidationError, UnknownScenarioError
from app.scenarios.guards import find_phi_violations, validate_approved_window
from app.scenarios.menu import MENU, PizzaSize

START = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
END = datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc)


def _food(**overrides: object) -> dict:
    payload: dict = {
        "menu_item_id": "margherita",
        "size": "SMALL",
        "quantity": 1,
        "customer_name": "Ada Lovelace",
    }
    payload.update(overrides)
    return payload


def _support(**overrides: object) -> dict:
    payload: dict = {
        "customer_name": "Grace Hopper",
        "question": "What is the status of my open ticket?",
        "reference_id": "REF-1042",
    }
    payload.update(overrides)
    return payload


def _appointment(**overrides: object) -> dict:
    payload: dict = {
        "patient_name": "Ada Lovelace",
        "consultation_type": "GENERAL_CHECKUP",
        "window_start": START,
        "window_end": END,
        "preferred_time": START + timedelta(hours=1),
    }
    payload.update(overrides)
    return payload


def _reservation(**overrides: object) -> dict:
    payload: dict = {
        "guest_name": "Grace Hopper",
        "party_size": 4,
        "window_start": START,
        "window_end": END,
        "dietary_note": "no nuts",
    }
    payload.update(overrides)
    return payload


def _item(**overrides: object) -> dict:
    payload: dict = {
        "item_name": "Sparkling water",
        "variant": "lime 12oz",
        "quantity": 2,
        "max_price": Decimal("4.00"),
        "request_hold": True,
        "hold_name": "Ada Lovelace",
    }
    payload.update(overrides)
    return payload


def test_registry_contains_exactly_the_five_scenarios() -> None:
    registered = {scenario.scenario_type for scenario in registry.all()}
    assert registered == set(ScenarioType)
    assert registry.get("FOOD_ORDER").scenario_type is ScenarioType.FOOD_ORDER
    assert registry.get(ScenarioType.ITEM_AVAILABILITY).payload_model is not None
    for scenario in registry.all():
        assert scenario.intake_prompt.strip()
        assert scenario.outbound_prompt.strip()
        assert callable(scenario.summarize_outbound)
        assert callable(scenario.summarize_callback)
    with pytest.raises(UnknownScenarioError):
        registry.get("PIZZA_NIGHT")


@pytest.mark.parametrize("scenario_type", list(ScenarioType))
def test_payload_rejects_unknown_fields(scenario_type: ScenarioType) -> None:
    scenario = registry.get(scenario_type)
    builders = {
        ScenarioType.FOOD_ORDER: lambda: _food(phone_number="+15555550100"),
        ScenarioType.SUPPORT_INQUIRY: lambda: _support(phone_number="+15555550100"),
        ScenarioType.APPOINTMENT_BOOKING: lambda: _appointment(phone_number="+15555550100"),
        ScenarioType.RESTAURANT_RESERVATION: lambda: _reservation(phone_number="+15555550100"),
        ScenarioType.ITEM_AVAILABILITY: lambda: _item(phone_number="+15555550100"),
    }
    with pytest.raises(ScenarioValidationError) as exc:
        scenario.validate_payload(builders[scenario_type](), authorized_budget=Decimal("40"))
    assert exc.value.code == "INVALID_PAYLOAD"


def test_menu_has_three_pizzas_with_sized_prices() -> None:
    assert len(MENU) == 3
    assert {pizza.item_id for pizza in MENU} == {"margherita", "pepperoni", "veggie"}
    for pizza in MENU:
        assert set(pizza.prices) == set(PizzaSize)
        assert all(price > 0 for price in pizza.prices.values())


def test_food_order_quotes_the_menu_and_ignores_a_client_total() -> None:
    payload = registry.get(ScenarioType.FOOD_ORDER).validate_payload(
        _food(estimated_total="0.01"),
        authorized_budget=Decimal("9.50"),
    )
    assert payload.estimated_total == Decimal("9.50")


def test_food_order_budget_is_inclusive_and_rejects_a_spoofed_low_total() -> None:
    scenario = registry.get(ScenarioType.FOOD_ORDER)
    accepted = scenario.validate_payload(_food(quantity=2), authorized_budget=Decimal("19.00"))
    assert accepted.estimated_total == Decimal("19.00")
    with pytest.raises(BudgetExceededError) as exc:
        scenario.validate_payload(
            _food(quantity=2, estimated_total="1.00"),
            authorized_budget=Decimal("18.99"),
        )
    assert exc.value.code == "BUDGET_EXCEEDED"
    assert exc.value.total == Decimal("19.00")


def test_food_order_requires_a_known_item_and_a_budget() -> None:
    scenario = registry.get(ScenarioType.FOOD_ORDER)
    with pytest.raises(ScenarioValidationError) as unknown:
        scenario.validate_payload(_food(menu_item_id="hawaiian"), authorized_budget=Decimal("30"))
    assert unknown.value.code == "UNKNOWN_MENU_ITEM"
    with pytest.raises(ScenarioValidationError) as budget:
        scenario.validate_payload(_food(), authorized_budget=None)
    assert budget.value.code == "BUDGET_REQUIRED"


@pytest.mark.parametrize(
    "notes, code",
    [
        ("extra cheese", "EXTRAS_REFUSED"),
        ("card number 4111111111111111", "PAYMENT_REFUSED"),
    ],
)
def test_food_order_refuses_extras_and_payment(notes: str, code: str) -> None:
    with pytest.raises(ScenarioValidationError) as exc:
        registry.get(ScenarioType.FOOD_ORDER).validate_payload(
            _food(notes=notes),
            authorized_budget=Decimal("20"),
        )
    assert exc.value.code == code


def test_food_order_allows_a_plain_note() -> None:
    payload = registry.get(ScenarioType.FOOD_ORDER).validate_payload(
        _food(notes="no onions"),
        authorized_budget=Decimal("20"),
    )
    assert payload.notes == "no onions"


def test_food_confirmed_outcome_must_stay_inside_budget() -> None:
    scenario = registry.get(ScenarioType.FOOD_ORDER)
    confirmed = scenario.validate_outcome(
        {"confirmed_total": "9.50", "eta_minutes": 25},
        outcome=Outcome.CONFIRMED,
        authorized_budget=Decimal("9.50"),
    )
    assert confirmed.confirmed_total == Decimal("9.50")
    with pytest.raises(BudgetExceededError):
        scenario.validate_outcome(
            {"confirmed_total": "12.00", "eta_minutes": 25},
            outcome=Outcome.CONFIRMED,
            authorized_budget=Decimal("9.50"),
        )
    with pytest.raises(ScenarioValidationError) as incomplete:
        scenario.validate_outcome({"confirmed_total": "9.50"}, outcome=Outcome.CONFIRMED)
    assert incomplete.value.code == "CONFIRMATION_INCOMPLETE"
    with pytest.raises(ScenarioValidationError) as leaked:
        scenario.validate_outcome(
            {"confirmed_total": "9.50", "reason": "maybe"},
            outcome=Outcome.UNCERTAIN,
        )
    assert leaked.value.code == "CONFIRMATION_NOT_ALLOWED"


def test_support_inquiry_accepts_a_fictional_reference_only() -> None:
    scenario = registry.get(ScenarioType.SUPPORT_INQUIRY)
    payload = scenario.validate_payload(_support(), authorized_budget=None)
    assert payload.reference_id == "REF-1042"
    with pytest.raises(ScenarioValidationError) as bad_ref:
        scenario.validate_payload(_support(reference_id="123-45-6789"))
    assert bad_ref.value.code == "INVALID_REFERENCE"
    with pytest.raises(ScenarioValidationError) as account:
        scenario.validate_payload(_support(question="Please reset my password today"))
    assert account.value.code == "ACCOUNT_CHANGE_REFUSED"
    with pytest.raises(ScenarioValidationError) as fee:
        scenario.validate_payload(_support(question="Please waive the fee on this ticket"))
    assert fee.value.code == "PAYMENT_REFUSED"


def test_support_confirmed_outcome_needs_an_answer_or_ticket() -> None:
    scenario = registry.get(ScenarioType.SUPPORT_INQUIRY)
    confirmed = scenario.validate_outcome(
        {"ticket_number": "TCK-88", "answer": "The ticket is still open."},
        outcome=Outcome.CONFIRMED,
    )
    assert confirmed.ticket_number == "TCK-88"
    with pytest.raises(ScenarioValidationError) as missing:
        scenario.validate_outcome({}, outcome=Outcome.CONFIRMED)
    assert missing.value.code == "CONFIRMATION_INCOMPLETE"
    unsuccessful = scenario.validate_outcome(
        {"reason": "The desk could not find that reference."},
        outcome=Outcome.UNSUCCESSFUL,
    )
    assert unsuccessful.answer is None


def test_phi_helper_refuses_symptoms_diagnoses_insurance_and_ids() -> None:
    assert find_phi_violations("painting the door") == []
    assert find_phi_violations("general checkup") == []
    assert "PHI_SYMPTOM" in find_phi_violations("I have chest pain and a fever")
    assert "PHI_DIAGNOSIS" in find_phi_violations("diagnosed with diabetes")
    assert "PHI_INSURANCE" in find_phi_violations("my insurance member id is 12345678")
    assert "PHI_IDENTIFIER" in find_phi_violations("SSN 123-45-6789")
    assert "PHI_IDENTIFIER" in find_phi_violations("record 123456789")
    assert "PHI_HISTORY" in find_phi_violations("medical history includes surgery")


def test_appointment_booking_accepts_a_general_slot_inside_the_window() -> None:
    payload = registry.get(ScenarioType.APPOINTMENT_BOOKING).validate_payload(_appointment())
    assert payload.consultation_type.value == "GENERAL_CHECKUP"
    assert payload.preferred_time == START + timedelta(hours=1)


@pytest.mark.parametrize(
    "notes, code",
    [
        ("I have a fever", "PHI_SYMPTOM"),
        ("diagnosed with diabetes", "PHI_DIAGNOSIS"),
        ("insurance member id 12345678", "PHI_INSURANCE"),
        ("SSN 123-45-6789", "PHI_IDENTIFIER"),
        ("please take a deposit", "PAYMENT_REFUSED"),
    ],
)
def test_appointment_booking_refuses_phi_and_payment(notes: str, code: str) -> None:
    with pytest.raises(ScenarioValidationError) as exc:
        registry.get(ScenarioType.APPOINTMENT_BOOKING).validate_payload(_appointment(notes=notes))
    assert exc.value.code == code


def test_appointment_window_rules() -> None:
    scenario = registry.get(ScenarioType.APPOINTMENT_BOOKING)
    with pytest.raises(ScenarioValidationError) as outside:
        scenario.validate_payload(_appointment(preferred_time=END + timedelta(minutes=1)))
    assert outside.value.code == "OUTSIDE_WINDOW"
    with pytest.raises(ScenarioValidationError) as inverted:
        scenario.validate_payload(_appointment(window_start=END, window_end=START, preferred_time=None))
    assert inverted.value.code == "WINDOW_INVALID"
    with pytest.raises(ScenarioValidationError) as naive:
        scenario.validate_payload(
            _appointment(
                window_start=datetime(2026, 6, 15, 14, 0),
                window_end=datetime(2026, 6, 15, 18, 0),
                preferred_time=None,
            )
        )
    assert naive.value.code == "TIMEZONE_REQUIRED"
    wide_end = START + timedelta(days=14, seconds=1)
    with pytest.raises(ScenarioValidationError) as wide:
        scenario.validate_payload(_appointment(window_end=wide_end, preferred_time=None))
    assert wide.value.code == "WINDOW_TOO_WIDE"
    validate_approved_window(START, START + timedelta(days=14), scenario_type=ScenarioType.APPOINTMENT_BOOKING)


def test_appointment_confirmed_slot_must_stay_inside_the_approved_window() -> None:
    scenario = registry.get(ScenarioType.APPOINTMENT_BOOKING)
    payload = scenario.validate_payload(_appointment())
    confirmed = scenario.validate_outcome(
        {"confirmed_start": START + timedelta(hours=2), "consultation_type": "GENERAL_CHECKUP"},
        outcome=Outcome.CONFIRMED,
        payload=payload,
    )
    assert confirmed.confirmed_start == START + timedelta(hours=2)
    boundary = scenario.validate_outcome(
        {"confirmed_start": END},
        outcome=Outcome.CONFIRMED,
        payload=payload,
    )
    assert boundary.confirmed_start == END
    with pytest.raises(ScenarioValidationError) as outside:
        scenario.validate_outcome(
            {"confirmed_start": END + timedelta(minutes=5)},
            outcome=Outcome.CONFIRMED,
            payload=payload,
        )
    assert outside.value.code == "OUTSIDE_WINDOW"
    with pytest.raises(ScenarioValidationError) as changed:
        scenario.validate_outcome(
            {"confirmed_start": START, "consultation_type": "DENTAL"},
            outcome=Outcome.CONFIRMED,
            payload=payload,
        )
    assert changed.value.code == "OUTSIDE_BOUNDS"
    with pytest.raises(ScenarioValidationError) as missing_payload:
        scenario.validate_outcome({"confirmed_start": START}, outcome=Outcome.CONFIRMED)
    assert missing_payload.value.code == "PAYLOAD_REQUIRED"


def test_reservation_bounds_party_size_window_and_deposits() -> None:
    scenario = registry.get(ScenarioType.RESTAURANT_RESERVATION)
    payload = scenario.validate_payload(_reservation())
    assert payload.party_size == 4
    with pytest.raises(ScenarioValidationError):
        scenario.validate_payload(_reservation(party_size=13))
    with pytest.raises(ScenarioValidationError) as deposit:
        scenario.validate_payload(_reservation(dietary_note="please take a deposit"))
    assert deposit.value.code == "PAYMENT_REFUSED"
    confirmed = scenario.validate_outcome(
        {"confirmed_start": START + timedelta(hours=1), "party_size": 4},
        outcome=Outcome.CONFIRMED,
        payload=payload,
    )
    assert confirmed.party_size == 4
    with pytest.raises(ScenarioValidationError) as resized:
        scenario.validate_outcome(
            {"confirmed_start": START, "party_size": 5},
            outcome=Outcome.CONFIRMED,
            payload=payload,
        )
    assert resized.value.code == "OUTSIDE_BOUNDS"
    uncertain = scenario.validate_outcome(
        {"reason": "The desk disconnected before confirming."},
        outcome=Outcome.UNCERTAIN,
    )
    assert uncertain.confirmed_start is None


def test_item_availability_hold_price_and_substitutes() -> None:
    scenario = registry.get(ScenarioType.ITEM_AVAILABILITY)
    payload = scenario.validate_payload(_item())
    assert payload.request_hold is True
    assert payload.hold_name == "Ada Lovelace"
    with pytest.raises(ScenarioValidationError) as hold:
        scenario.validate_payload(_item(hold_name=None))
    assert hold.value.code == "HOLD_NAME_REQUIRED"
    with pytest.raises(ScenarioValidationError) as extra_name:
        scenario.validate_payload(_item(request_hold=False, hold_name="Ada Lovelace"))
    assert extra_name.value.code == "HOLD_NOT_REQUESTED"
    with pytest.raises(ScenarioValidationError) as substitute:
        scenario.validate_payload(_item(variant="or similar brand"))
    assert substitute.value.code == "SUBSTITUTE_REFUSED"
    confirmed = scenario.validate_outcome(
        {"in_stock": True, "unit_price": "3.50", "hold_placed": True},
        outcome=Outcome.CONFIRMED,
        payload=payload,
    )
    assert confirmed.hold_placed is True
    with pytest.raises(ScenarioValidationError) as price:
        scenario.validate_outcome(
            {"in_stock": True, "unit_price": "4.50", "hold_placed": True},
            outcome=Outcome.CONFIRMED,
            payload=payload,
        )
    assert price.value.code == "PRICE_ABOVE_MAX"
    with pytest.raises(ScenarioValidationError) as missing_hold:
        scenario.validate_outcome(
            {"in_stock": True, "unit_price": "3.50", "hold_placed": False},
            outcome=Outcome.CONFIRMED,
            payload=payload,
        )
    assert missing_hold.value.code == "HOLD_NOT_CONFIRMED"
    unavailable = scenario.validate_outcome(
        {"in_stock": False, "reason": "None on the shelf today."},
        outcome=Outcome.UNSUCCESSFUL,
    )
    assert unavailable.in_stock is False


def test_unsuccessful_and_uncertain_outcomes_require_a_reason() -> None:
    scenario = registry.get(ScenarioType.RESTAURANT_RESERVATION)
    with pytest.raises(ScenarioValidationError) as exc:
        scenario.validate_outcome({}, outcome=Outcome.UNSUCCESSFUL)
    assert exc.value.code == "REASON_REQUIRED"
    with pytest.raises(ScenarioValidationError):
        scenario.validate_outcome({"reason": "no"}, outcome=Outcome.UNCERTAIN)
