"""RESTAURANT_RESERVATION: party size and an approved window. No deposits."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from app.enums import Outcome, ScenarioType
from app.scenarios.callback_copy import render_callback, time_phrase
from app.scenarios.errors import ScenarioValidationError
from app.scenarios.guards import (
    assert_no_payment,
    assert_slot_in_window,
    parse_model,
    reject_confirmation_fields,
    require_fictional_name,
    require_reason,
    validate_approved_window,
)
from app.scenarios.registry import Scenario, registry

_SCENARIO = ScenarioType.RESTAURANT_RESERVATION
INTAKE_PROMPT = (
    "Collect a fictional name, a party size from 1 to 12, and one day and time. "
    "No timezone is required. Dubai time is assumed when they omit one. "
    "Dubai, GST, and UAE time are Dubai time. An end time is optional. "
    "Copy the caller's time words into window_start. Do not invent a calendar date. "
    "Seating and a dietary note are optional. Refuse deposits."
)
OUTBOUND_PROMPT = (
    "State the fictional name, party size, and approved window. Ask for a slot inside "
    "that window for that party size. Refuse deposits and a different party size."
)


class SeatingPreference(str, Enum):
    INDOOR = "INDOOR"
    OUTDOOR = "OUTDOOR"
    BAR = "BAR"
    ANY = "ANY"


class RestaurantReservationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    guest_name: str = Field(min_length=2, max_length=80)
    party_size: int = Field(ge=1, le=12)
    window_start: datetime
    window_end: datetime
    seating_preference: SeatingPreference | None = None
    dietary_note: str | None = Field(default=None, max_length=200)


class RestaurantReservationOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    confirmed_start: datetime | None = None
    party_size: int | None = Field(default=None, ge=1, le=12)
    reason: str | None = Field(default=None, max_length=500)


CALLBACK_INTRO = (
    "This is SpeakEase, an AI research prototype, "
    "calling back about your simulated restaurant reservation."
)


def summarize_callback(outcome: Outcome, details: dict | None) -> str:
    """Speak the verified party size and slot, or the stored non-success."""
    info = details or {}
    confirmed = None
    if outcome == Outcome.CONFIRMED:
        slot = time_phrase(info.get("confirmed_start"))
        party = info.get("party_size")
        if isinstance(party, str) and party.isdigit():
            party = int(party)
        if slot and isinstance(party, int):
            confirmed = f"The reservation was confirmed for a party of {party} at {slot}."
    return render_callback(CALLBACK_INTRO, outcome, confirmed, info)


def summarize_outbound(payload: dict, *, authorized_budget: Decimal | None = None) -> str:
    del authorized_budget
    name = payload.get("guest_name") or "the caller"
    party = payload.get("party_size", "the approved")
    start = _spoken_time(payload.get("window_start"))
    end = _spoken_time(payload.get("window_end"))
    seating = payload.get("seating_preference")
    seat = f" Seating preference is {str(seating).lower()}." if seating else ""
    return (
        f"The approved test request is a table for {party} under {name} between {start} and {end}."
        f"{seat} Can you confirm that party size and a slot inside the window?"
    )


def _spoken_time(value: object) -> str:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return value
    else:
        return "the approved time"
    if moment.tzinfo is None:
        return value if isinstance(value, str) else "the approved time"
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def validate_payload(data: dict, *, authorized_budget: Decimal | None = None) -> RestaurantReservationPayload:
    del authorized_budget
    payload = parse_model(RestaurantReservationPayload, data, scenario_type=_SCENARIO, code="INVALID_PAYLOAD")
    assert isinstance(payload, RestaurantReservationPayload)
    if payload.dietary_note == "":
        payload.dietary_note = None
    payload.guest_name = require_fictional_name(payload.guest_name, scenario_type=_SCENARIO)
    assert_no_payment(payload.dietary_note, scenario_type=_SCENARIO)
    validate_approved_window(payload.window_start, payload.window_end, scenario_type=_SCENARIO)
    return payload


def validate_outcome(
    data: dict,
    *,
    outcome: Outcome,
    payload: RestaurantReservationPayload | None = None,
    authorized_budget: Decimal | None = None,
) -> RestaurantReservationOutcome:
    del authorized_budget
    parsed = parse_model(RestaurantReservationOutcome, data, scenario_type=_SCENARIO, code="INVALID_OUTCOME")
    assert isinstance(parsed, RestaurantReservationOutcome)
    assert_no_payment(parsed.reason, scenario_type=_SCENARIO)
    require_reason(outcome, parsed.reason, scenario_type=_SCENARIO)
    reject_confirmation_fields(
        parsed,
        ("confirmed_start", "party_size"),
        outcome=outcome,
        scenario_type=_SCENARIO,
    )
    if outcome != Outcome.CONFIRMED:
        return parsed
    if parsed.confirmed_start is None or parsed.party_size is None:
        raise ScenarioValidationError(
            "CONFIRMED reservations require a slot and a party size",
            code="CONFIRMATION_INCOMPLETE",
            scenario_type=_SCENARIO,
        )
    if not isinstance(payload, RestaurantReservationPayload):
        raise ScenarioValidationError(
            "The approved payload is required to verify the reservation",
            code="PAYLOAD_REQUIRED",
            scenario_type=_SCENARIO,
        )
    assert_slot_in_window(
        parsed.confirmed_start,
        payload.window_start,
        payload.window_end,
        scenario_type=_SCENARIO,
    )
    if parsed.party_size != payload.party_size:
        raise ScenarioValidationError(
            "Confirmed party size does not match the approved request",
            code="OUTSIDE_BOUNDS",
            scenario_type=_SCENARIO,
        )
    return parsed


registry.register(
    Scenario(
        scenario_type=_SCENARIO,
        description="Reserve a table for a party size inside an approved window. No deposits.",
        intake_prompt=INTAKE_PROMPT,
        outbound_prompt=OUTBOUND_PROMPT,
        summarize_outbound=summarize_outbound,
        summarize_callback=summarize_callback,
        payload_model=RestaurantReservationPayload,
        outcome_model=RestaurantReservationOutcome,
        validate_payload=validate_payload,
        validate_outcome=validate_outcome,
    )
)
