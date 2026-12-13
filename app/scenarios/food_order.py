"""FOOD_ORDER: a pizza from the fixed fictional menu, bounded by authorized_budget."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.enums import Outcome, ScenarioType
from app.scenarios.callback_copy import money_phrase, render_callback
from app.scenarios.errors import BudgetExceededError, ScenarioValidationError
from app.scenarios.guards import (
    assert_no_menu_extras,
    assert_no_payment,
    parse_model,
    reject_confirmation_fields,
    require_fictional_name,
    require_reason,
)
from app.scenarios.menu import MENU_BY_ID, PizzaSize, quote_total
from app.scenarios.registry import Scenario, registry

_SCENARIO = ScenarioType.FOOD_ORDER
INTAKE_PROMPT = (
    "Collect a fictional name, one of margherita, pepperoni, or veggie, a size "
    "SMALL, MEDIUM, or LARGE, a quantity from 1 to 5, and an authorized budget. "
    "Estimated menu prices are a ceiling. Refuse extras, substitutions, and any payment."
)
OUTBOUND_PROMPT = (
    "State the approved pizza, size, quantity, fictional name, and authorized budget. "
    "Ask for an explicit confirmation with a total at or under that budget and an ETA. "
    "Refuse substitutions, extras, and any higher total. Do not collect payment."
)


class FoodOrderPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    menu_item_id: str = Field(min_length=1, max_length=40)
    size: PizzaSize
    quantity: int = Field(ge=1, le=5)
    customer_name: str = Field(min_length=2, max_length=80)
    notes: str | None = Field(default=None, max_length=200)
    estimated_total: Decimal | None = None

    @model_validator(mode="before")
    @classmethod
    def drop_client_total(cls, data: object) -> object:
        # The total is computed from the menu. A caller-supplied total is ignored.
        if isinstance(data, dict) and "estimated_total" in data:
            return {key: value for key, value in data.items() if key != "estimated_total"}
        return data


class FoodOrderOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    confirmed_total: Decimal | None = Field(default=None, gt=0)
    eta_minutes: int | None = Field(default=None, ge=0, le=240)
    reason: str | None = Field(default=None, max_length=500)


CALLBACK_INTRO = (
    "This is SpeakEase, an AI research prototype, calling back about your simulated food order test."
)


def summarize_callback(outcome: Outcome, details: dict | None) -> str:
    """Speak only the verified food-order outcome. No model is involved."""
    info = details or {}
    confirmed = None
    if outcome == Outcome.CONFIRMED:
        total = money_phrase(info.get("confirmed_total"))
        eta = info.get("eta_minutes")
        if isinstance(eta, str) and eta.isdigit():
            eta = int(eta)
        if total is not None and isinstance(eta, int):
            confirmed = (
                f"The order was confirmed. The verified total is {total} and the ETA is {eta} minutes."
            )
    return render_callback(CALLBACK_INTRO, outcome, confirmed, info)


def summarize_outbound(payload: dict, *, authorized_budget: Decimal | None = None) -> str:
    """Spoken summary of the approved order. Uses only stored fields."""
    item_id = str(payload.get("menu_item_id") or "pizza")
    pizza = MENU_BY_ID.get(item_id)
    item = pizza.name if pizza is not None else item_id
    size = str(payload.get("size") or "").lower()
    quantity = payload.get("quantity", 1)
    name = payload.get("customer_name") or "the customer"
    if authorized_budget is None:
        budget = "the authorized budget"
    else:
        budget = f"{Decimal(authorized_budget).quantize(Decimal('0.01'))} dollars"
    return (
        f"The approved test request is {quantity} {size} {item} for {name}. "
        f"The authorized budget is {budget}. "
        "Can you confirm the total and an ETA, with no substitutions or extras?"
    )


def validate_payload(data: dict, *, authorized_budget: Decimal | None = None) -> FoodOrderPayload:
    payload = parse_model(FoodOrderPayload, data, scenario_type=_SCENARIO, code="INVALID_PAYLOAD")
    assert isinstance(payload, FoodOrderPayload)
    if payload.notes == "":
        payload.notes = None
    payload.customer_name = require_fictional_name(payload.customer_name, scenario_type=_SCENARIO)
    assert_no_payment(payload.notes, scenario_type=_SCENARIO)
    assert_no_menu_extras(payload.notes, scenario_type=_SCENARIO)
    pizza = MENU_BY_ID.get(payload.menu_item_id)
    if pizza is None or payload.size not in pizza.prices:
        raise ScenarioValidationError(
            "Menu item is not on the fictional menu",
            code="UNKNOWN_MENU_ITEM",
            scenario_type=_SCENARIO,
        )
    total = quote_total(payload.menu_item_id, payload.size, payload.quantity)
    payload.estimated_total = total
    if authorized_budget is None:
        raise ScenarioValidationError(
            "FOOD_ORDER requires an authorized budget",
            code="BUDGET_REQUIRED",
            scenario_type=_SCENARIO,
        )
    budget = Decimal(authorized_budget)
    if total > budget:
        raise BudgetExceededError(total, budget)
    return payload


def validate_outcome(
    data: dict,
    *,
    outcome: Outcome,
    payload: FoodOrderPayload | None = None,
    authorized_budget: Decimal | None = None,
) -> FoodOrderOutcome:
    del payload  # The menu quote is checked against the budget, not a second copy of the order.
    parsed = parse_model(FoodOrderOutcome, data, scenario_type=_SCENARIO, code="INVALID_OUTCOME")
    assert isinstance(parsed, FoodOrderOutcome)
    assert_no_payment(parsed.reason, scenario_type=_SCENARIO)
    require_reason(outcome, parsed.reason, scenario_type=_SCENARIO)
    reject_confirmation_fields(
        parsed,
        ("confirmed_total", "eta_minutes"),
        outcome=outcome,
        scenario_type=_SCENARIO,
    )
    if outcome == Outcome.CONFIRMED:
        if parsed.confirmed_total is None or parsed.eta_minutes is None:
            raise ScenarioValidationError(
                "CONFIRMED food orders require a total and an ETA",
                code="CONFIRMATION_INCOMPLETE",
                scenario_type=_SCENARIO,
            )
        budget = authorized_budget
        if budget is not None and parsed.confirmed_total > Decimal(budget):
            raise BudgetExceededError(parsed.confirmed_total, budget)
    return parsed


registry.register(
    Scenario(
        scenario_type=_SCENARIO,
        description="Order one fictional pizza within an authorized budget. No extras or payment.",
        intake_prompt=INTAKE_PROMPT,
        outbound_prompt=OUTBOUND_PROMPT,
        summarize_outbound=summarize_outbound,
        summarize_callback=summarize_callback,
        payload_model=FoodOrderPayload,
        outcome_model=FoodOrderOutcome,
        validate_payload=validate_payload,
        validate_outcome=validate_outcome,
    )
)
