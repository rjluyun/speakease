"""APPOINTMENT_BOOKING: a general consultation inside an approved window. No PHI."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from app.enums import Outcome, ScenarioType
from app.scenarios.callback_copy import render_callback, spoken_fragment, time_phrase
from app.scenarios.errors import ScenarioValidationError
from app.scenarios.guards import (
    assert_no_payment,
    assert_no_phi_in_model,
    assert_slot_in_window,
    parse_model,
    reject_confirmation_fields,
    require_fictional_name,
    require_reason,
    validate_approved_window,
)
from app.scenarios.registry import Scenario, registry

_SCENARIO = ScenarioType.APPOINTMENT_BOOKING
INTAKE_PROMPT = (
    "Collect a fictional name, a consultation type of GENERAL_CHECKUP, DENTAL, VISION, "
    "or PHYSIOTHERAPY, and one day and time. No timezone is required. Dubai time is "
    "assumed when they omit one. Dubai, GST, and UAE time are Dubai time. An end time "
    "is optional. Copy the caller's time words into window_start. Do not invent a "
    "calendar date. Refuse symptoms, diagnoses, history, insurance, and ID numbers."
)
OUTBOUND_PROMPT = (
    "State the fictional name, consultation type, and approved window. Ask for one "
    "slot inside that window. Refuse fees and never share or collect medical or "
    "insurance details."
)


class ConsultationType(str, Enum):
    GENERAL_CHECKUP = "GENERAL_CHECKUP"
    DENTAL = "DENTAL"
    VISION = "VISION"
    PHYSIOTHERAPY = "PHYSIOTHERAPY"


class AppointmentBookingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    patient_name: str = Field(min_length=2, max_length=80)
    consultation_type: ConsultationType
    window_start: datetime
    window_end: datetime
    preferred_time: datetime | None = None
    notes: str | None = Field(default=None, max_length=240)


class AppointmentBookingOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    confirmed_start: datetime | None = None
    consultation_type: ConsultationType | None = None
    reason: str | None = Field(default=None, max_length=500)


CALLBACK_INTRO = (
    "This is SpeakEase, an AI research prototype, calling back about your simulated appointment test."
)


def summarize_callback(outcome: Outcome, details: dict | None) -> str:
    """Speak the verified slot inside the approved window, or the stored non-success."""
    info = details or {}
    confirmed = None
    if outcome == Outcome.CONFIRMED:
        slot = time_phrase(info.get("confirmed_start"))
        kind = spoken_fragment(info.get("consultation_type")).replace("_", " ").lower()
        if slot:
            kind_bit = f" for a {kind}" if kind else ""
            confirmed = f"The appointment was confirmed{kind_bit} at {slot}."
    return render_callback(CALLBACK_INTRO, outcome, confirmed, info)


def summarize_outbound(payload: dict, *, authorized_budget: Decimal | None = None) -> str:
    del authorized_budget
    name = payload.get("patient_name") or "the caller"
    kind = str(payload.get("consultation_type") or "consultation").replace("_", " ").lower()
    start = _spoken_time(payload.get("window_start"))
    end = _spoken_time(payload.get("window_end"))
    return (
        f"The approved test request is a {kind} for {name} between {start} and {end}. "
        "Can you confirm one slot inside that window, with no booking charge?"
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


def validate_payload(data: dict, *, authorized_budget: Decimal | None = None) -> AppointmentBookingPayload:
    del authorized_budget
    payload = parse_model(AppointmentBookingPayload, data, scenario_type=_SCENARIO, code="INVALID_PAYLOAD")
    assert isinstance(payload, AppointmentBookingPayload)
    if payload.notes == "":
        payload.notes = None
    payload.patient_name = require_fictional_name(payload.patient_name, scenario_type=_SCENARIO)
    assert_no_phi_in_model(payload, scenario_type=_SCENARIO)
    assert_no_payment(payload.notes, scenario_type=_SCENARIO)
    validate_approved_window(payload.window_start, payload.window_end, scenario_type=_SCENARIO)
    if payload.preferred_time is not None:
        assert_slot_in_window(
            payload.preferred_time,
            payload.window_start,
            payload.window_end,
            scenario_type=_SCENARIO,
        )
    return payload


def validate_outcome(
    data: dict,
    *,
    outcome: Outcome,
    payload: AppointmentBookingPayload | None = None,
    authorized_budget: Decimal | None = None,
) -> AppointmentBookingOutcome:
    del authorized_budget
    parsed = parse_model(AppointmentBookingOutcome, data, scenario_type=_SCENARIO, code="INVALID_OUTCOME")
    assert isinstance(parsed, AppointmentBookingOutcome)
    assert_no_phi_in_model(parsed, scenario_type=_SCENARIO)
    assert_no_payment(parsed.reason, scenario_type=_SCENARIO)
    require_reason(outcome, parsed.reason, scenario_type=_SCENARIO)
    reject_confirmation_fields(
        parsed,
        ("confirmed_start", "consultation_type"),
        outcome=outcome,
        scenario_type=_SCENARIO,
    )
    if outcome != Outcome.CONFIRMED:
        return parsed
    if parsed.confirmed_start is None:
        raise ScenarioValidationError(
            "CONFIRMED appointments require a slot",
            code="CONFIRMATION_INCOMPLETE",
            scenario_type=_SCENARIO,
        )
    if not isinstance(payload, AppointmentBookingPayload):
        raise ScenarioValidationError(
            "The approved payload is required to verify the slot",
            code="PAYLOAD_REQUIRED",
            scenario_type=_SCENARIO,
        )
    assert_slot_in_window(
        parsed.confirmed_start,
        payload.window_start,
        payload.window_end,
        scenario_type=_SCENARIO,
    )
    if parsed.consultation_type is not None and parsed.consultation_type != payload.consultation_type:
        raise ScenarioValidationError(
            "Confirmed consultation type does not match the approved request",
            code="OUTSIDE_BOUNDS",
            scenario_type=_SCENARIO,
        )
    return parsed


registry.register(
    Scenario(
        scenario_type=_SCENARIO,
        description=(
            "Book a general consultation inside an approved window. "
            "Symptoms, diagnoses, history, insurance, and ID numbers are refused."
        ),
        intake_prompt=INTAKE_PROMPT,
        outbound_prompt=OUTBOUND_PROMPT,
        summarize_outbound=summarize_outbound,
        summarize_callback=summarize_callback,
        payload_model=AppointmentBookingPayload,
        outcome_model=AppointmentBookingOutcome,
        validate_payload=validate_payload,
        validate_outcome=validate_outcome,
    )
)
