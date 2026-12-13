"""SUPPORT_INQUIRY: one approved question and a fictional reference. No account changes or fees."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.enums import Outcome, ScenarioType
from app.scenarios.callback_copy import render_callback, spoken_fragment
from app.scenarios.errors import ScenarioValidationError
from app.scenarios.guards import (
    assert_no_account_change,
    assert_no_payment,
    parse_model,
    reject_confirmation_fields,
    require_fictional_name,
    require_fictional_reference,
    require_reason,
)
from app.scenarios.registry import Scenario, registry

_SCENARIO = ScenarioType.SUPPORT_INQUIRY
INTAKE_PROMPT = (
    "Collect a fictional name, one question, and a short fictional reference id that "
    "contains a letter. Refuse account changes, password resets, and fees."
)
OUTBOUND_PROMPT = (
    "State the approved question and fictional reference. Ask for a verified answer "
    "or a ticket number. Refuse account changes and fees."
)


class SupportInquiryPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    customer_name: str = Field(min_length=2, max_length=80)
    question: str = Field(min_length=10, max_length=500)
    reference_id: str = Field(min_length=4, max_length=20)


class SupportInquiryOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    answer: str | None = Field(default=None, max_length=500)
    ticket_number: str | None = Field(default=None, max_length=20)
    reason: str | None = Field(default=None, max_length=500)


CALLBACK_INTRO = (
    "This is SpeakEase, an AI research prototype, calling back about your simulated support inquiry."
)


def summarize_callback(outcome: Outcome, details: dict | None) -> str:
    """Speak the verified answer or ticket number, or the stored non-success."""
    info = details or {}
    confirmed = None
    if outcome == Outcome.CONFIRMED:
        answer = spoken_fragment(info.get("answer"))
        ticket = spoken_fragment(info.get("ticket_number"))
        parts: list[str] = []
        if answer:
            parts.append(f"The verified answer is: {answer}.")
        if ticket:
            parts.append(f"The verified reference number is {ticket}.")
        if parts:
            confirmed = "The inquiry was confirmed. " + " ".join(parts)
    return render_callback(CALLBACK_INTRO, outcome, confirmed, info)


def summarize_outbound(payload: dict, *, authorized_budget: Decimal | None = None) -> str:
    del authorized_budget
    name = payload.get("customer_name") or "the caller"
    reference = payload.get("reference_id") or "the fictional reference"
    question = payload.get("question") or "the approved question"
    return (
        f"The approved test question from {name}, reference {reference}, is: {question} "
        "Can you confirm an answer or a ticket number, with no account changes?"
    )


def validate_payload(data: dict, *, authorized_budget: Decimal | None = None) -> SupportInquiryPayload:
    del authorized_budget
    payload = parse_model(SupportInquiryPayload, data, scenario_type=_SCENARIO, code="INVALID_PAYLOAD")
    assert isinstance(payload, SupportInquiryPayload)
    payload.customer_name = require_fictional_name(payload.customer_name, scenario_type=_SCENARIO)
    payload.reference_id = require_fictional_reference(payload.reference_id, scenario_type=_SCENARIO)
    assert_no_payment(payload.question, scenario_type=_SCENARIO)
    assert_no_account_change(payload.question, scenario_type=_SCENARIO)
    return payload


def validate_outcome(
    data: dict,
    *,
    outcome: Outcome,
    payload: SupportInquiryPayload | None = None,
    authorized_budget: Decimal | None = None,
) -> SupportInquiryOutcome:
    del payload, authorized_budget
    parsed = parse_model(SupportInquiryOutcome, data, scenario_type=_SCENARIO, code="INVALID_OUTCOME")
    assert isinstance(parsed, SupportInquiryOutcome)
    for text in (parsed.answer, parsed.ticket_number, parsed.reason):
        assert_no_payment(text, scenario_type=_SCENARIO)
        assert_no_account_change(text, scenario_type=_SCENARIO)
    require_reason(outcome, parsed.reason, scenario_type=_SCENARIO)
    reject_confirmation_fields(
        parsed,
        ("answer", "ticket_number"),
        outcome=outcome,
        scenario_type=_SCENARIO,
    )
    if outcome == Outcome.CONFIRMED:
        if parsed.ticket_number:
            parsed.ticket_number = require_fictional_reference(parsed.ticket_number, scenario_type=_SCENARIO)
        if not (parsed.answer and parsed.answer.strip()) and not parsed.ticket_number:
            raise ScenarioValidationError(
                "CONFIRMED support inquiries require an answer or a ticket number",
                code="CONFIRMATION_INCOMPLETE",
                scenario_type=_SCENARIO,
            )
    return parsed


registry.register(
    Scenario(
        scenario_type=_SCENARIO,
        description="Ask one approved support question with a fictional reference. No account changes or fees.",
        intake_prompt=INTAKE_PROMPT,
        outbound_prompt=OUTBOUND_PROMPT,
        summarize_outbound=summarize_outbound,
        summarize_callback=summarize_callback,
        payload_model=SupportInquiryPayload,
        outcome_model=SupportInquiryOutcome,
        validate_payload=validate_payload,
        validate_outcome=validate_outcome,
    )
)
