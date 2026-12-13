"""ITEM_AVAILABILITY: stock, optional max price, and an optional same-day hold. No prepay or substitutes."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.enums import Outcome, ScenarioType
from app.scenarios.callback_copy import money_phrase, render_callback
from app.scenarios.errors import ScenarioValidationError
from app.scenarios.guards import (
    assert_no_payment,
    assert_no_substitute,
    parse_model,
    require_fictional_name,
    require_reason,
)
from app.scenarios.registry import Scenario, registry

_SCENARIO = ScenarioType.ITEM_AVAILABILITY
INTAKE_PROMPT = (
    "Collect an item name and a quantity from 1 to 10. Variant, max price, and a "
    "same-day hold under a fictional name are optional. Refuse prepayment and substitutes."
)
OUTBOUND_PROMPT = (
    "State the item, variant, quantity, optional max price, and whether a hold was "
    "requested. Ask for stock and price. Refuse prepayment and substitutes."
)


class ItemAvailabilityPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    item_name: str = Field(min_length=2, max_length=120)
    variant: str | None = Field(default=None, max_length=80)
    quantity: int = Field(ge=1, le=10)
    max_price: Decimal | None = Field(default=None, gt=0, le=Decimal("10000"))
    request_hold: bool = False
    hold_name: str | None = Field(default=None, max_length=80)


class ItemAvailabilityOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    in_stock: bool | None = None
    unit_price: Decimal | None = Field(default=None, gt=0)
    hold_placed: bool | None = None
    reason: str | None = Field(default=None, max_length=500)


CALLBACK_INTRO = (
    "This is SpeakEase, an AI research prototype, calling back about your simulated stock check."
)


def summarize_callback(outcome: Outcome, details: dict | None) -> str:
    """Speak verified stock, price, and hold, or the stored non-success."""
    info = details or {}
    confirmed = None
    if outcome == Outcome.CONFIRMED:
        price = money_phrase(info.get("unit_price"))
        if info.get("in_stock") is True and price is not None:
            if info.get("hold_placed") is True:
                hold = " A same-day hold was confirmed."
            else:
                hold = " No hold was placed."
            confirmed = f"The item is in stock. The verified unit price is {price}.{hold}"
    return render_callback(CALLBACK_INTRO, outcome, confirmed, info)


def summarize_outbound(payload: dict, *, authorized_budget: Decimal | None = None) -> str:
    del authorized_budget
    item = payload.get("item_name") or "the item"
    quantity = payload.get("quantity", 1)
    variant = payload.get("variant")
    variant_text = f", variant {variant}" if variant else ""
    if payload.get("max_price") is None:
        price = ""
    else:
        amount = Decimal(str(payload["max_price"])).quantize(Decimal("0.01"))
        price = f" at or under {amount} dollars"
    if payload.get("request_hold"):
        hold = f" Please hold it today under {payload.get('hold_name') or 'the fictional name'}."
    else:
        hold = " Do not place a hold."
    return (
        f"The approved test request is {quantity} of {item}{variant_text}{price}.{hold} "
        "Can you confirm stock and the price?"
    )


def validate_payload(data: dict, *, authorized_budget: Decimal | None = None) -> ItemAvailabilityPayload:
    del authorized_budget
    payload = parse_model(ItemAvailabilityPayload, data, scenario_type=_SCENARIO, code="INVALID_PAYLOAD")
    assert isinstance(payload, ItemAvailabilityPayload)
    if payload.variant == "":
        payload.variant = None
    assert_no_payment(payload.item_name, scenario_type=_SCENARIO)
    assert_no_payment(payload.variant, scenario_type=_SCENARIO)
    assert_no_substitute(payload.item_name, scenario_type=_SCENARIO)
    assert_no_substitute(payload.variant, scenario_type=_SCENARIO)
    if payload.request_hold:
        if not payload.hold_name:
            raise ScenarioValidationError(
                "A hold requires a fictional name",
                code="HOLD_NAME_REQUIRED",
                scenario_type=_SCENARIO,
            )
        payload.hold_name = require_fictional_name(payload.hold_name, scenario_type=_SCENARIO)
    elif payload.hold_name:
        raise ScenarioValidationError(
            "hold_name is only used when a hold is requested",
            code="HOLD_NOT_REQUESTED",
            scenario_type=_SCENARIO,
        )
    return payload


def validate_outcome(
    data: dict,
    *,
    outcome: Outcome,
    payload: ItemAvailabilityPayload | None = None,
    authorized_budget: Decimal | None = None,
) -> ItemAvailabilityOutcome:
    del authorized_budget
    parsed = parse_model(ItemAvailabilityOutcome, data, scenario_type=_SCENARIO, code="INVALID_OUTCOME")
    assert isinstance(parsed, ItemAvailabilityOutcome)
    assert_no_payment(parsed.reason, scenario_type=_SCENARIO)
    require_reason(outcome, parsed.reason, scenario_type=_SCENARIO)
    if outcome != Outcome.CONFIRMED:
        if parsed.in_stock is True or parsed.unit_price is not None or parsed.hold_placed is True:
            raise ScenarioValidationError(
                "Confirmation details are only stored when the outcome is CONFIRMED",
                code="CONFIRMATION_NOT_ALLOWED",
                scenario_type=_SCENARIO,
            )
        return parsed
    if parsed.in_stock is not True or parsed.unit_price is None:
        raise ScenarioValidationError(
            "CONFIRMED availability requires in-stock and a unit price",
            code="CONFIRMATION_INCOMPLETE",
            scenario_type=_SCENARIO,
        )
    if not isinstance(payload, ItemAvailabilityPayload):
        raise ScenarioValidationError(
            "The approved payload is required to verify price and hold bounds",
            code="PAYLOAD_REQUIRED",
            scenario_type=_SCENARIO,
        )
    if payload.max_price is not None and parsed.unit_price > payload.max_price:
        raise ScenarioValidationError(
            "Confirmed price is above the approved maximum",
            code="PRICE_ABOVE_MAX",
            scenario_type=_SCENARIO,
        )
    if payload.request_hold:
        if parsed.hold_placed is not True:
            raise ScenarioValidationError(
                "A requested hold was not confirmed",
                code="HOLD_NOT_CONFIRMED",
                scenario_type=_SCENARIO,
            )
    elif parsed.hold_placed is True:
        raise ScenarioValidationError(
            "A hold was confirmed but the request did not authorize one",
            code="HOLD_NOT_REQUESTED",
            scenario_type=_SCENARIO,
        )
    return parsed


registry.register(
    Scenario(
        scenario_type=_SCENARIO,
        description="Check stock and an optional same-day hold. No prepayment or substitutes.",
        intake_prompt=INTAKE_PROMPT,
        outbound_prompt=OUTBOUND_PROMPT,
        summarize_outbound=summarize_outbound,
        summarize_callback=summarize_callback,
        payload_model=ItemAvailabilityPayload,
        outcome_model=ItemAvailabilityOutcome,
        validate_payload=validate_payload,
        validate_outcome=validate_outcome,
    )
)
