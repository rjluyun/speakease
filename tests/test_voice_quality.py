"""Slot filling, spoken numbers, and ConversationRelay speech settings."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from app.db import Base
from app.enums import Outcome, ScenarioType
from app.log_setup import PhoneMaskFilter
from app.main import app
from app.seed import seed_test_targets
from app.voice.intake import IntakeState, apply_extraction, missing_field_names, note_unintelligible
from app.voice.outbound_turn import decide_outbound_turn
from app.voice.twiml import conversation_relay_twiml, outbound_conversation_relay_twiml
from tests.voice_fakes import ScriptedModel

AUTH = "test-auth-token"
PHONE = "+15555550123"
PUBLIC = "https://speakease.example.com/twilio/voice/inbound"
INBOUND_PATH = "/twilio/voice/inbound"

FOOD = {
    "menu_item_id": "pepperoni",
    "size": "LARGE",
    "quantity": 1,
    "customer_name": "Alex Example",
    "authorized_budget": "30.00",
}


def _empty() -> IntakeState:
    return IntakeState(phase="collecting", scenario=None, draft={}, budget=None, payload_input=None)


def _food_payload() -> dict:
    return {
        "menu_item_id": "pepperoni",
        "size": "LARGE",
        "quantity": 1,
        "customer_name": "Ada Lovelace",
    }


def test_partial_capture_acknowledges_what_was_heard_and_asks_one_field() -> None:
    effect = apply_extraction(
        _empty(),
        scenario=ScenarioType.FOOD_ORDER,
        fields={
            "menu_item_id": "pepperoni",
            "size": "LARGE",
            "quantity": "one",
            "customer_name": "Alex",
        },
        say="What is your name, the size, and which pizza?",
        utterance="One large pepperoni for Alex.",
    )
    assert effect.speech.lower().startswith("got it — one large pepperoni for alex.")
    assert "thirty dollars" in effect.speech.lower()
    assert "what fictional name" not in effect.speech.lower()
    assert "which pizza" not in effect.speech.lower()
    assert missing_field_names(effect.state) == ["authorized_budget"]


def test_one_sentence_goes_straight_to_summary() -> None:
    effect = apply_extraction(
        _empty(),
        scenario=ScenarioType.FOOD_ORDER,
        fields={
            "menu_item_id": "pepperoni",
            "size": "large pizza",
            "quantity": "one",
            "customer_name": "Alex",
            "authorized_budget": "thirty dollars",
        },
        say="What size, what name, and what budget?",
        utterance="One large pepperoni for Alex, budget thirty dollars.",
    )
    assert effect.state.phase == "confirming"
    assert effect.state.draft["size"] == "LARGE"
    assert effect.state.draft["quantity"] == 1
    assert effect.state.draft["customer_name"] == "Alex"
    assert effect.state.budget == Decimal("30.00")
    assert "approve" in effect.speech.lower()
    assert "which pizza" not in effect.speech.lower()
    assert "what size" not in effect.speech.lower()
    assert "for example" not in effect.speech.lower()


def test_fields_in_any_order_ask_only_the_first_missing_one() -> None:
    first = apply_extraction(
        _empty(),
        scenario=ScenarioType.FOOD_ORDER,
        fields={"quantity": "two", "customer_name": "Alex Example"},
        say="What is your name, the size, and how many?",
        utterance="Two pizzas for Alex Example.",
    )
    assert first.state.draft["quantity"] == 2
    assert first.state.draft["customer_name"] == "Alex Example"
    assert missing_field_names(first.state)[0] == "menu_item_id"
    assert "which pizza" in first.speech.lower()
    assert "how many" not in first.speech.lower()
    assert "what fictional name" not in first.speech.lower()
    assert "alex example" in first.speech.lower()

    second = apply_extraction(
        first.state,
        scenario=ScenarioType.FOOD_ORDER,
        fields={"size": "LARGE", "authorized_budget": "40"},
        say="Which pizza, what size, and what budget?",
        utterance="Large, budget forty dollars.",
    )
    assert second.state.draft["quantity"] == 2
    assert second.state.draft["customer_name"] == "Alex Example"
    assert second.state.draft["size"] == "LARGE"
    assert missing_field_names(second.state) == ["menu_item_id"]
    assert "which pizza" in second.speech.lower()
    assert "what size" not in second.speech.lower()
    assert "budget" not in second.speech.lower() or "got it" in second.speech.lower()


def test_correction_overwrites_and_null_does_not_erase() -> None:
    filled = apply_extraction(
        _empty(),
        scenario=ScenarioType.FOOD_ORDER,
        fields=dict(FOOD),
        say="What size?",
        utterance="One large pepperoni for Alex Example, budget 30.",
    )
    assert filled.state.phase == "confirming"
    kept = apply_extraction(
        filled.state,
        scenario=ScenarioType.FOOD_ORDER,
        fields={"quantity": None, "size": "", "customer_name": None},
        say="What is the quantity?",
        utterance="Hello again.",
    )
    assert kept.state.draft["quantity"] == 1
    assert kept.state.draft["size"] == "LARGE"
    assert kept.state.draft["customer_name"] == "Alex Example"
    assert kept.state.phase == "confirming"

    corrected = apply_extraction(
        kept.state,
        scenario=ScenarioType.FOOD_ORDER,
        fields={"size": "MEDIUM"},
        say="What size was that?",
        utterance="No, medium not large.",
    )
    assert corrected.state.draft["size"] == "MEDIUM"
    assert corrected.state.draft["quantity"] == 1
    assert "medium" in corrected.speech.lower()
    assert "large" not in corrected.speech.lower()

    ignored = apply_extraction(
        corrected.state,
        scenario=ScenarioType.FOOD_ORDER,
        fields={"size": "SMALL", "customer_name": "Sam Example"},
        say="What size and name?",
        utterance="The name is Sam Example.",
    )
    assert ignored.state.draft["size"] == "MEDIUM"
    assert ignored.state.draft["customer_name"] == "Sam Example"


def test_empty_turns_reprompt_then_offer_a_choice() -> None:
    partial = apply_extraction(
        _empty(),
        scenario=ScenarioType.FOOD_ORDER,
        fields={
            "menu_item_id": "pepperoni",
            "quantity": 1,
            "customer_name": "Alex Example",
            "authorized_budget": "30",
        },
        say="",
        utterance="One pepperoni for Alex Example, budget 30.",
    )
    assert missing_field_names(partial.state) == ["size"]
    missed = apply_extraction(
        partial.state,
        scenario=ScenarioType.FOOD_ORDER,
        fields={},
        say="",
        utterance="uh",
    )
    assert "didn't catch" in missed.speech.lower()
    assert "size" in missed.speech.lower()
    assert "large" in missed.speech.lower()
    assert missed.state.draft["menu_item_id"] == "pepperoni"
    choice = note_unintelligible(missed.state)
    assert choice.speech == "Say small, medium, or large."
    assert choice.state.draft["customer_name"] == "Alex Example"
    assert choice.state.miss_count == 2


def test_spoken_numbers_names_and_weekday_times() -> None:
    effect = apply_extraction(
        _empty(),
        scenario=ScenarioType.FOOD_ORDER,
        fields={
            "menu_item_id": "veggie pizza",
            "size": "medium",
            "quantity": "four",
            "customer_name": "Sam Example",
            "authorized_budget": "thirty dollars",
        },
        say="",
        utterance="Four medium veggie for Sam Example, thirty dollars.",
    )
    assert effect.state.draft["menu_item_id"] == "veggie"
    assert effect.state.draft["size"] == "MEDIUM"
    assert effect.state.draft["quantity"] == 4
    assert effect.state.draft["customer_name"] == "Sam Example"
    assert effect.state.budget == Decimal("30.00")

    when = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
    from app.voice.intake import _aware_datetime

    assert _aware_datetime("Saturday 7 PM", now=when) == "2026-12-19T19:00:00+04:00"
    assert _aware_datetime("Saturday at seven PM", now=when) == "2026-12-19T19:00:00+04:00"
    assert _aware_datetime("2026-06-15T14:00:00+00:00") == "2026-06-15T14:00:00+00:00"
    assert _aware_datetime("Saturday 7 PM EST", now=when) is None


def test_outbound_keeps_total_and_eta_and_ignores_soft_refusals() -> None:
    payload = _food_payload()
    greeting = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="No problem.",
        extraction={"fields": {}},
        clarified=False,
    )
    assert greeting.action == "clarify"
    assert greeting.outcome is None
    hearing = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="Sorry, I can't hear you well.",
        extraction={"fields": {}},
        clarified=False,
    )
    assert hearing.action == "clarify"
    assert hearing.outcome is None

    total = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="The total is thirty dollars.",
        extraction={"fields": {}},
        clarified=False,
    )
    assert total.action == "clarify"
    assert total.slots is not None
    assert total.slots["confirmed_total"] == "30.00"
    assert "eta" in total.speech.lower()
    assert "what are those" not in total.speech.lower()
    assert "what is the total" not in total.speech.lower()

    eta = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="Twenty minutes.",
        extraction={"fields": {}},
        clarified=False,
        prior_fields=total.slots,
    )
    assert eta.slots is not None
    assert eta.slots["confirmed_total"] == "30.00"
    assert eta.slots["eta_minutes"] == 20
    assert "what is the total" not in eta.speech.lower()
    assert "what is the eta" not in eta.speech.lower()
    assert "yes" in eta.speech.lower()

    confirmed = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="Yes, that is confirmed.",
        extraction={"fields": {}},
        clarified=False,
        prior_fields=eta.slots,
    )
    assert confirmed.outcome == Outcome.CONFIRMED
    assert confirmed.outcome_details is not None
    assert confirmed.outcome_details["confirmed_total"] == "30.00"
    assert confirmed.outcome_details["eta_minutes"] == 20

    declined = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="No, we are sold out and cannot do that order.",
        extraction={"fields": {}},
        clarified=False,
    )
    assert declined.outcome == Outcome.UNSUCCESSFUL
    hard_no = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="No, we cannot do that.",
        extraction={"fields": {}},
        clarified=False,
    )
    assert hard_no.outcome == Outcome.UNSUCCESSFUL
    combined = decide_outbound_turn(
        scenario_type=ScenarioType.FOOD_ORDER,
        payload=payload,
        authorized_budget=Decimal("40"),
        utterance="No problem. Yes we can. The total is thirty dollars and the ETA is twenty minutes.",
        extraction={"fields": {}},
        clarified=False,
    )
    assert combined.outcome == Outcome.CONFIRMED
    assert combined.outcome_details is not None
    assert combined.outcome_details["confirmed_total"] == "30.00"
    assert combined.outcome_details["eta_minutes"] == 20


_WINDOW = {
    "window_start": "2026-06-15T14:00:00+00:00",
    "window_end": "2026-06-15T18:00:00+00:00",
}
_SUPPORT_PAYLOAD = {
    "customer_name": "Ada Lovelace",
    "question": "When does the fictional shipment leave?",
    "reference_id": "REF12A",
}
_ITEM_PAYLOAD = {
    "item_name": "Sparkling water",
    "variant": "lime 12oz",
    "quantity": 2,
    "max_price": "4.00",
    "request_hold": True,
    "hold_name": "Ada Lovelace",
}
_APPOINTMENT_PAYLOAD = {
    "patient_name": "Ada Lovelace",
    "consultation_type": "GENERAL_CHECKUP",
    "window_start": _WINDOW["window_start"],
    "window_end": _WINDOW["window_end"],
}
_RESERVATION_PAYLOAD = {
    "guest_name": "Ada Lovelace",
    "party_size": 4,
    "window_start": _WINDOW["window_start"],
    "window_end": _WINDOW["window_end"],
}
_YES_LINES = [
    "yes",
    "Yes.",
    "YES!",
    "Yes please",
    "Yes, that's correct",
    "Yes, that is correct",
    "Yes, thats correct",
    "Yes, that\u2019s correct",
    "Yeah.",
    "Yep!",
    "Uh, yes.",
    "Yes! Yes!",
    "YES YES",
]


@dataclass(frozen=True)
class _ReadyYes:
    scenario: ScenarioType
    payload: dict
    budget: Decimal | None
    slots: dict
    awaiting: bool
    details: dict


@dataclass(frozen=True)
class _PhraseCase:
    scenario: ScenarioType
    payload: dict
    budget: Decimal | None
    utterance: str
    details: dict


def _outbound(
    scenario: ScenarioType,
    payload: dict,
    budget: Decimal | None,
    utterance: str,
    *,
    prior: dict | None = None,
    awaiting: bool = False,
    clarified: bool = False,
    extraction: dict | None = None,
):
    return decide_outbound_turn(
        scenario_type=scenario,
        payload=payload,
        authorized_budget=budget,
        utterance=utterance,
        extraction={"fields": {}} if extraction is None else extraction,
        clarified=clarified,
        prior_fields=prior,
        awaiting_confirmation=awaiting,
    )


def _food_awaiting_yes() -> _ReadyYes:
    payload = _food_payload()
    budget = Decimal("40")
    total = _outbound(ScenarioType.FOOD_ORDER, payload, budget, "The total is thirty dollars.")
    assert total.outcome is None
    assert total.awaiting_confirmation is False
    eta = _outbound(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        "Twenty minutes.",
        prior=total.slots,
        awaiting=total.awaiting_confirmation,
    )
    assert eta.outcome is None
    assert eta.awaiting_confirmation is True
    assert eta.speech == "I have the total and the ETA. Say yes if you confirm this test request."
    assert eta.slots is not None
    return _ReadyYes(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        eta.slots,
        eta.awaiting_confirmation,
        {"confirmed_total": "30.00", "eta_minutes": 20},
    )


def _support_awaiting_yes() -> _ReadyYes:
    heard = _outbound(
        ScenarioType.SUPPORT_INQUIRY,
        _SUPPORT_PAYLOAD,
        None,
        "The answer is the shipment leaves on Tuesday.",
    )
    assert heard.outcome is None
    assert heard.awaiting_confirmation is True
    assert heard.speech == "I have those details. Say yes if you confirm this test request."
    assert heard.slots is not None
    assert heard.slots["answer"] == "the shipment leaves on Tuesday"
    return _ReadyYes(
        ScenarioType.SUPPORT_INQUIRY,
        _SUPPORT_PAYLOAD,
        None,
        heard.slots,
        heard.awaiting_confirmation,
        {"answer": "the shipment leaves on Tuesday"},
    )


def _item_awaiting_yes() -> _ReadyYes:
    holding = _outbound(ScenarioType.ITEM_AVAILABILITY, _ITEM_PAYLOAD, None, "Holding it.")
    assert holding.outcome is None
    assert holding.awaiting_confirmation is False
    assert holding.slots is not None
    assert holding.slots["hold_placed"] is True
    stock = _outbound(
        ScenarioType.ITEM_AVAILABILITY,
        _ITEM_PAYLOAD,
        None,
        "It is in stock.",
        prior=holding.slots,
        awaiting=holding.awaiting_confirmation,
    )
    assert stock.outcome is None
    assert stock.awaiting_confirmation is False
    assert stock.slots is not None
    assert stock.slots["in_stock"] is True
    price = _outbound(
        ScenarioType.ITEM_AVAILABILITY,
        _ITEM_PAYLOAD,
        None,
        "Three dollars.",
        prior=stock.slots,
        awaiting=stock.awaiting_confirmation,
    )
    assert price.outcome is None
    assert price.awaiting_confirmation is True
    assert price.speech == "I have those details. Say yes if you confirm this test request."
    assert price.slots is not None
    assert price.slots["unit_price"] == "3.00"
    return _ReadyYes(
        ScenarioType.ITEM_AVAILABILITY,
        _ITEM_PAYLOAD,
        None,
        price.slots,
        price.awaiting_confirmation,
        {"in_stock": True, "unit_price": "3.00", "hold_placed": True},
    )


def _ready_yes(scenario: str) -> _ReadyYes:
    if scenario == "food":
        return _food_awaiting_yes()
    if scenario == "support":
        return _support_awaiting_yes()
    return _item_awaiting_yes()


@pytest.mark.parametrize("utterance", _YES_LINES)
@pytest.mark.parametrize("scenario", ["food", "support", "item"])
def test_plain_yes_after_the_confirmation_prompt_confirms(scenario: str, utterance: str) -> None:
    ready = _ready_yes(scenario)
    decision = _outbound(
        ready.scenario,
        ready.payload,
        ready.budget,
        utterance,
        prior=ready.slots,
        awaiting=ready.awaiting,
    )
    assert decision.outcome == Outcome.CONFIRMED
    assert decision.outcome_details is not None
    for key, value in ready.details.items():
        assert decision.outcome_details[key] == value
    assert "recorded that confirmation" in decision.speech


_PHRASE_CASES = [
    _PhraseCase(
        ScenarioType.FOOD_ORDER,
        _food_payload(),
        Decimal("40"),
        "Confirmed. The total is eighteen dollars and the ETA is twenty minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 20},
    ),
    _PhraseCase(
        ScenarioType.FOOD_ORDER,
        _food_payload(),
        Decimal("40"),
        "We confirm. The total is eighteen dollars and the ETA is twenty minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 20},
    ),
    _PhraseCase(
        ScenarioType.FOOD_ORDER,
        _food_payload(),
        Decimal("40"),
        "I confirm. The total is eighteen dollars and the ETA is twenty minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 20},
    ),
    _PhraseCase(
        ScenarioType.FOOD_ORDER,
        _food_payload(),
        Decimal("40"),
        "That works. The total is eighteen dollars and the ETA is twenty minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 20},
    ),
    _PhraseCase(
        ScenarioType.FOOD_ORDER,
        _food_payload(),
        Decimal("40"),
        "That works, but the total is eighteen dollars and the ETA is twenty minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 20},
    ),
    _PhraseCase(
        ScenarioType.FOOD_ORDER,
        _food_payload(),
        Decimal("40"),
        "We can do that. The total is eighteen dollars and the ETA is twenty minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 20},
    ),
    _PhraseCase(
        ScenarioType.FOOD_ORDER,
        _food_payload(),
        Decimal("40"),
        "Yes we can. The total is eighteen dollars and the ETA is twenty minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 20},
    ),
    _PhraseCase(
        ScenarioType.APPOINTMENT_BOOKING,
        _APPOINTMENT_PAYLOAD,
        None,
        "Booked for 3:00 PM.",
        {"consultation_type": "GENERAL_CHECKUP"},
    ),
    _PhraseCase(
        ScenarioType.RESTAURANT_RESERVATION,
        _RESERVATION_PAYLOAD,
        None,
        "Reserved for 4 people at 3:00 PM.",
        {"party_size": 4},
    ),
    _PhraseCase(
        ScenarioType.ITEM_AVAILABILITY,
        _ITEM_PAYLOAD,
        None,
        "In stock at 3 dollars and the hold is placed.",
        {"in_stock": True, "unit_price": "3.00", "hold_placed": True},
    ),
    _PhraseCase(
        ScenarioType.ITEM_AVAILABILITY,
        _ITEM_PAYLOAD,
        None,
        "We'll hold it. In stock at 3 dollars.",
        {"in_stock": True, "unit_price": "3.00", "hold_placed": True},
    ),
    _PhraseCase(
        ScenarioType.ITEM_AVAILABILITY,
        _ITEM_PAYLOAD,
        None,
        "We will hold it. In stock at 3 dollars.",
        {"in_stock": True, "unit_price": "3.00", "hold_placed": True},
    ),
]


@pytest.mark.parametrize("case", _PHRASE_CASES, ids=[case.utterance.split(".", 1)[0] for case in _PHRASE_CASES])
def test_existing_confirmation_phrases_still_confirm(case: _PhraseCase) -> None:
    decision = _outbound(case.scenario, case.payload, case.budget, case.utterance)
    assert decision.outcome == Outcome.CONFIRMED
    assert decision.outcome_details is not None
    for key, value in case.details.items():
        assert decision.outcome_details[key] == value


def test_yes_before_details_are_complete_does_not_confirm() -> None:
    payload = _food_payload()
    budget = Decimal("40")
    early = _outbound(ScenarioType.FOOD_ORDER, payload, budget, "Yes.")
    assert early.outcome != Outcome.CONFIRMED
    assert early.awaiting_confirmation is False

    total = _outbound(ScenarioType.FOOD_ORDER, payload, budget, "The total is eighteen dollars.")
    missing_eta = _outbound(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        "YES!",
        prior=total.slots,
        awaiting=True,
    )
    assert missing_eta.outcome != Outcome.CONFIRMED
    assert "eta" in missing_eta.speech.lower()

    same_turn = _outbound(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        "Yes. The total is eighteen dollars and the ETA is twenty minutes.",
    )
    assert same_turn.outcome != Outcome.CONFIRMED
    assert same_turn.awaiting_confirmation is True
    assert same_turn.slots is not None
    assert same_turn.slots["confirmed_total"] == "18.00"
    assert same_turn.slots["eta_minutes"] == 20
    followed = _outbound(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        "Yes.",
        prior=same_turn.slots,
        awaiting=same_turn.awaiting_confirmation,
    )
    assert followed.outcome == Outcome.CONFIRMED

    question = _outbound(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        "The total is eighteen dollars and the ETA is twenty minutes. What name is on this?",
    )
    assert question.action == "speak"
    assert question.awaiting_confirmation is False
    after_question = _outbound(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        "Yes",
        prior=question.slots,
        awaiting=question.awaiting_confirmation,
    )
    assert after_question.outcome != Outcome.CONFIRMED
    assert after_question.awaiting_confirmation is True

    support = _outbound(ScenarioType.SUPPORT_INQUIRY, _SUPPORT_PAYLOAD, None, "Yes please")
    assert support.outcome != Outcome.CONFIRMED
    support_partial = _outbound(
        ScenarioType.SUPPORT_INQUIRY,
        _SUPPORT_PAYLOAD,
        None,
        "Yeah.",
        prior={},
        awaiting=True,
    )
    assert support_partial.outcome != Outcome.CONFIRMED

    item = _outbound(
        ScenarioType.ITEM_AVAILABILITY,
        _ITEM_PAYLOAD,
        None,
        "Yes",
        prior={"in_stock": True, "hold_placed": True},
        awaiting=True,
    )
    assert item.outcome != Outcome.CONFIRMED
    assert "price" in item.speech.lower()

    forced = _outbound(
        ScenarioType.FOOD_ORDER,
        payload,
        budget,
        "Yes",
        prior=_food_awaiting_yes().slots,
        awaiting=False,
        extraction={"intent": "confirm", "explicit_confirmation": True, "fields": {}},
    )
    assert forced.outcome != Outcome.CONFIRMED


def test_support_yes_confirms_a_stored_ticket() -> None:
    heard = _outbound(ScenarioType.SUPPORT_INQUIRY, _SUPPORT_PAYLOAD, None, "Ticket AB12cd.")
    assert heard.awaiting_confirmation is True
    assert heard.slots is not None
    assert heard.slots["ticket_number"] == "AB12cd"
    yes = _outbound(
        ScenarioType.SUPPORT_INQUIRY,
        _SUPPORT_PAYLOAD,
        None,
        "Yes.",
        prior=heard.slots,
        awaiting=heard.awaiting_confirmation,
    )
    assert yes.outcome == Outcome.CONFIRMED
    assert yes.outcome_details is not None
    assert yes.outcome_details["ticket_number"] == "AB12cd"


@pytest.mark.parametrize("scenario", ["food", "support", "item"])
@pytest.mark.parametrize(
    "utterance",
    [
        "yes, but it's sold out",
        "Yes, but it's sold out!",
        "yes, plus a delivery fee",
        "Yes please, plus a delivery fee",
        "no",
        "No.",
        "nope",
        "yes, but only if you change the size",
        "Yes, that's correct, but it's sold out",
        "Yes, that's correct, if we change the quantity",
        "Yes?",
        "not confirmed",
    ],
)
def test_conditional_or_negative_replies_do_not_confirm(scenario: str, utterance: str) -> None:
    ready = _ready_yes(scenario)
    decision = _outbound(
        ready.scenario,
        ready.payload,
        ready.budget,
        utterance,
        prior=ready.slots,
        awaiting=ready.awaiting,
    )
    assert decision.outcome != Outcome.CONFIRMED
    if utterance in {"yes, but it's sold out", "Yes, but it's sold out!", "Yes, that's correct, but it's sold out"}:
        assert decision.outcome == Outcome.UNSUCCESSFUL
    if utterance in {"yes, plus a delivery fee", "Yes please, plus a delivery fee", "no", "No.", "nope"}:
        assert decision.outcome == Outcome.UNSUCCESSFUL
    if utterance == "yes, but only if you change the size":
        assert decision.outcome is None
        repeated = _outbound(
            ready.scenario,
            ready.payload,
            ready.budget,
            utterance,
            prior=ready.slots,
            awaiting=ready.awaiting,
            clarified=True,
        )
        assert repeated.outcome == Outcome.UNCERTAIN


def test_yes_does_not_bypass_backend_validation() -> None:
    food = _food_awaiting_yes()
    over_budget = _outbound(
        food.scenario,
        food.payload,
        food.budget,
        "Yes",
        prior={"confirmed_total": "50.00", "eta_minutes": 20},
        awaiting=True,
    )
    assert over_budget.outcome == Outcome.UNSUCCESSFUL
    assert over_budget.outcome != Outcome.CONFIRMED

    item = _item_awaiting_yes()
    over_max = _outbound(
        item.scenario,
        item.payload,
        item.budget,
        "Yes.",
        prior={"in_stock": True, "unit_price": "9.00", "hold_placed": True},
        awaiting=True,
    )
    assert over_max.outcome == Outcome.UNSUCCESSFUL
    assert over_max.outcome != Outcome.CONFIRMED


def test_conversation_relay_uses_documented_turn_and_interrupt_settings() -> None:
    inbound = conversation_relay_twiml(public_base_url="https://speakease.example.com", token="token")
    outbound = outbound_conversation_relay_twiml(public_base_url="https://speakease.example.com", token="token")
    for xml in (inbound, outbound):
        assert 'turnDetection="true"' in xml
        assert 'turnMinSilence="1000"' in xml
        assert 'speechTimeout="2000"' in xml
        assert 'interruptSensitivity="medium"' in xml
        assert 'ignoreBackchannel="true"' in xml
        assert 'transcriptionProvider="Deepgram"' in xml
        assert 'language="en-US"' in xml
        assert "speechModel=" not in xml
        assert "reportInputDuringAgentSpeech=" not in xml
        assert 'interruptible="any"' in xml


def _sid(number: int) -> str:
    return "CA" + f"{number:032x}"


def _form(call_sid: str) -> dict[str, str]:
    return {
        "CallSid": call_sid,
        "From": PHONE,
        "To": "+15555550199",
        "CallStatus": "ringing",
        "Direction": "inbound",
        "AccountSid": "ACaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    }


def _sign(params: dict[str, str]) -> str:
    return RequestValidator(AUTH).compute_signature(PUBLIC, params)


def _post(client: TestClient, params: dict[str, str]):
    return client.post(
        INBOUND_PATH,
        data=params,
        headers={"X-Twilio-Signature": _sign(params), "X-Forwarded-Proto": "https"},
    )


def _token(body: str) -> str:
    marker = 'name="callToken" value="'
    start = body.index(marker) + len(marker)
    return body[start : body.index('"', start)]


def _speech(messages: list[dict]) -> str:
    return "".join(message.get("token", "") for message in messages if message.get("type") == "text")


def _collect(ws, *, limit: int = 40) -> list[dict]:
    messages: list[dict] = []
    for _ in range(limit):
        message = ws.receive_json()
        messages.append(message)
        if message.get("type") == "end":
            break
        if message.get("type") == "text" and message.get("last") is True:
            break
    return messages


def _setup(ws, call_sid: str, token: str) -> None:
    ws.send_json(
        {
            "type": "setup",
            "sessionId": "VX" + "ab" * 16,
            "callSid": call_sid,
            "from": PHONE,
            "to": "+15555550199",
            "direction": "inbound",
            "customParameters": {"callToken": token},
        }
    )


def _prompt(ws, text: str) -> None:
    ws.send_json({"type": "prompt", "voicePrompt": text, "lang": "en-US", "last": True})


def _reply(scenario: str | None, fields: dict) -> str:
    return "SAY: What size is the name?\n---\n" + json.dumps({"scenario": scenario, "fields": fields, "missing": []})


def voice():
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    settings = app.state.settings
    saved = (
        settings.emergency_outbound_kill_switch,
        settings.outbound_worker_enabled,
        settings.max_concurrent_calls,
        settings.public_base_url,
        settings.voice_debug,
    )
    settings.emergency_outbound_kill_switch = False
    settings.outbound_worker_enabled = False
    settings.max_concurrent_calls = 1
    settings.public_base_url = "https://speakease.example.com"
    settings.voice_debug = False
    with app.state.session_factory() as db:
        seed_test_targets(db, settings)
        db.commit()
    model = ScriptedModel()
    app.state.intake_model = model
    app.state.inbound_sessions.clear()
    try:
        with TestClient(app) as client:
            yield client, model
    finally:
        app.state.intake_model = None
        app.state.inbound_sessions.clear()
        (
            settings.emergency_outbound_kill_switch,
            settings.outbound_worker_enabled,
            settings.max_concurrent_calls,
            settings.public_base_url,
            settings.voice_debug,
        ) = saved
        Base.metadata.drop_all(app.state.engine)


def test_live_turns_ask_one_field_and_keep_a_barged_in_extraction(voice_client=None) -> None:
    if voice_client is None:
        generator = voice()
        client, model = next(generator)
    else:
        generator = None
        client, model = voice_client
    try:
        _run_scripted_turns(client, model)
    finally:
        if generator is not None:
            generator.close()


def _run_scripted_turns(client: TestClient, model: ScriptedModel) -> None:
    model.scripts.append(_reply("FOOD_ORDER", {"customer_name": "Alex Example", "quantity": "two"}))
    model.scripts.append(
        _reply(
            "FOOD_ORDER",
            {
                "menu_item_id": "pepperoni",
                "size": "LARGE",
                "authorized_budget": "40",
            },
        )
    )
    call_sid = _sid(120)
    opened = _post(client, _form(call_sid))
    with client.websocket_connect("/twilio/conversation-relay") as ws:
        _setup(ws, call_sid, _token(opened.text))
        _prompt(ws, "Two pizzas for Alex Example.")
        heard = _speech(_collect(ws))
        assert "which pizza" in heard.lower()
        assert "what fictional name" not in heard.lower()
        assert "how many" not in heard.lower()
        assert "Known fields" in model.messages[0][0]["content"]
        assert "Alex Example" in model.messages[0][0]["content"] or "customer_name" in model.messages[0][0]["content"]
        _prompt(ws, "Pepperoni, large, budget forty dollars.")
        summary = _speech(_collect(ws))
        assert "approve" in summary.lower()
        assert "alex example" in summary.lower()
        assert "which pizza" not in summary.lower()
    assert "untrusted" in model.systems[0]
    assert "thirty dollars" in model.systems[0]


def test_empty_audio_then_choice_and_debug_log_is_masked() -> None:
    generator = voice()
    client, model = next(generator)
    lines: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = _Capture()
    handler.addFilter(PhoneMaskFilter())
    logging.getLogger("speakease").addHandler(handler)
    app.state.settings.voice_debug = True
    try:
        model.scripts.append(
            _reply(
                "FOOD_ORDER",
                {
                    "menu_item_id": "pepperoni",
                    "quantity": 1,
                    "customer_name": "Alex Example",
                    "authorized_budget": "30",
                },
            )
        )
        call_sid = _sid(121)
        opened = _post(client, _form(call_sid))
        with client.websocket_connect("/twilio/conversation-relay") as ws:
            _setup(ws, call_sid, _token(opened.text))
            _prompt(ws, "One pepperoni for Alex Example, budget thirty dollars.")
            _collect(ws)
            ws.send_json({"type": "prompt", "voicePrompt": "", "lang": "en-US", "last": True})
            first = _speech(_collect(ws))
            assert "didn't catch" in first.lower()
            assert "size" in first.lower()
            assert "large" in first.lower()
            ws.send_json({"type": "prompt", "voicePrompt": "   ", "lang": "en-US", "last": True})
            second = _speech(_collect(ws))
            assert second == "Say small, medium, or large."
        debug = "\n".join(line for line in lines if "voice turn debug" in line)
        assert "Alex Example" in debug or "pepperoni" in debug
        assert "which pizza" in debug.lower() or "size" in debug.lower() or "What size" in debug
        assert PHONE not in debug
        assert "sk-ant" not in debug
        assert any("latency_ms=" in line for line in lines)
    finally:
        logging.getLogger("speakease").removeHandler(handler)
        generator.close()


def test_interrupt_still_keeps_the_extraction() -> None:
    generator = voice()
    client, _model = next(generator)

    class _Gate:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.calls = 0

        async def stream_text(self, *, system: str, messages: list[dict[str, str]]):
            self.calls += 1
            if self.calls == 1:
                self.started.set()
                await asyncio.to_thread(self.release.wait, 2)
            text = _reply(
                "FOOD_ORDER",
                {"customer_name": "Alex Example"} if self.calls == 1 else {"menu_item_id": "pepperoni", "size": "LARGE", "quantity": 1, "authorized_budget": "30"},
            )
            yield text

    gate = _Gate()
    app.state.intake_model = gate
    try:
        call_sid = _sid(122)
        opened = _post(client, _form(call_sid))
        with client.websocket_connect("/twilio/conversation-relay") as ws:
            _setup(ws, call_sid, _token(opened.text))
            _prompt(ws, "My name is Alex Example.")
            assert gate.started.wait(2)
            ws.send_json({"type": "interrupt", "utteranceUntilInterrupt": "My name", "durationUntilInterruptMs": 200})
            threading.Event().wait(0.05)
            gate.release.set()
            _prompt(ws, "One large pepperoni, budget 30.")
            heard = _speech(_collect(ws))
            assert "approve" in heard.lower()
            assert "alex example" in heard.lower()
            assert "what fictional name" not in heard.lower()
        assert gate.calls >= 2
    finally:
        generator.close()
