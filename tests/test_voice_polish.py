"""Scenario acknowledgement, name recovery, and the per-field loop breaker."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.db import Base
from app.enums import RequestStatus, ScenarioType
from app.main import app
from app.seed import seed_test_targets
from app.voice.intake import (
    LOOP_END_SPEECH,
    IntakeState,
    apply_extraction,
    missing_field_names,
    name_from_transcript,
    note_unintelligible,
)
from tests.test_inbound import (
    _collect,
    _form,
    _jobs,
    _post,
    _prompt,
    _request_for,
    _setup,
    _sid,
    _speech,
    _token,
)
from tests.voice_fakes import ScriptedModel

_SCENARIO_ONLY = [
    (ScenarioType.FOOD_ORDER, "I'd like to place a food order", "I got your food order request.", "which pizza"),
    (ScenarioType.SUPPORT_INQUIRY, "I need support", "I got your support request.", "fictional name"),
    (ScenarioType.APPOINTMENT_BOOKING, "I want to book an appointment", "I got your appointment request.", "fictional name"),
    (
        ScenarioType.RESTAURANT_RESERVATION,
        "I want a restaurant reservation",
        "I got your restaurant reservation request.",
        "fictional name",
    ),
    (ScenarioType.ITEM_AVAILABILITY, "Check item availability", "I got your item check request.", "which item"),
]


def _empty() -> IntakeState:
    return IntakeState(phase="collecting", scenario=None, draft={}, budget=None, payload_input=None)


def _asking_name(scenario: ScenarioType) -> IntakeState:
    if scenario == ScenarioType.APPOINTMENT_BOOKING:
        draft: dict = {}
    elif scenario == ScenarioType.RESTAURANT_RESERVATION:
        draft = {}
    elif scenario == ScenarioType.ITEM_AVAILABILITY:
        draft = {"item_name": "sparkling water", "quantity": 1, "request_hold": True}
    else:
        draft = {}
        if scenario == ScenarioType.FOOD_ORDER:
            draft = {
                "menu_item_id": "pepperoni",
                "size": "LARGE",
                "quantity": 1,
            }
    return IntakeState(phase="collecting", scenario=scenario, draft=draft, budget=None, payload_input=None)


@pytest.mark.parametrize(("scenario", "utterance", "ack", "question"), _SCENARIO_ONLY)
def test_scenario_only_turn_acknowledges_and_asks_the_first_field(
    scenario: ScenarioType,
    utterance: str,
    ack: str,
    question: str,
) -> None:
    effect = apply_extraction(
        _empty(),
        scenario=scenario,
        fields={},
        say="I didn't catch that.",
        utterance=utterance,
    )
    assert effect.speech.startswith(ack)
    assert question in effect.speech.lower()
    assert "didn't catch" not in effect.speech.lower()
    assert effect.state.scenario == scenario
    assert effect.state.miss_count == 0
    assert effect.state.miss_field is None
    assert missing_field_names(effect.state)
    assert effect.hangup is False


def test_scenario_ack_resets_prior_scenario_misses() -> None:
    missed = note_unintelligible(_empty())
    assert missed.state.miss_count == 1
    effect = apply_extraction(
        missed.state,
        scenario=ScenarioType.FOOD_ORDER,
        fields={},
        say="",
        utterance="I'd like to place a food order",
    )
    assert effect.speech.startswith("I got your food order request.")
    assert effect.state.miss_count == 0
    assert "which pizza" in effect.speech.lower()


def test_later_empty_turn_still_counts_as_a_miss() -> None:
    identified = apply_extraction(
        _empty(),
        scenario=ScenarioType.FOOD_ORDER,
        fields={},
        say="",
        utterance="I'd like to place a food order",
    )
    missed = apply_extraction(
        identified.state,
        scenario=ScenarioType.FOOD_ORDER,
        fields={},
        say="",
        utterance="uh",
    )
    assert "didn't catch" in missed.speech.lower()
    assert missed.state.miss_count == 1


@pytest.mark.parametrize(
    ("scenario", "generic_key", "name_field"),
    [
        (ScenarioType.FOOD_ORDER, "name", "customer_name"),
        (ScenarioType.SUPPORT_INQUIRY, "customer", "customer_name"),
        (ScenarioType.APPOINTMENT_BOOKING, "name", "patient_name"),
        (ScenarioType.APPOINTMENT_BOOKING, "patient", "patient_name"),
        (ScenarioType.RESTAURANT_RESERVATION, "guest", "guest_name"),
        (ScenarioType.ITEM_AVAILABILITY, "name", "hold_name"),
    ],
)
def test_generic_name_keys_map_onto_the_scenario_name_field(
    scenario: ScenarioType,
    generic_key: str,
    name_field: str,
) -> None:
    state = _asking_name(scenario)
    effect = apply_extraction(
        state,
        scenario=scenario,
        fields={generic_key: "Alex"},
        say="",
        utterance="Alex",
    )
    assert effect.state.draft[name_field] == "Alex"
    assert "didn't catch" not in effect.speech.lower()


def test_canonical_name_wins_over_a_generic_key() -> None:
    effect = apply_extraction(
        _asking_name(ScenarioType.APPOINTMENT_BOOKING),
        scenario=ScenarioType.APPOINTMENT_BOOKING,
        fields={"name": "Sam", "patient_name": "Alex"},
        say="",
        utterance="Alex",
    )
    assert effect.state.draft["patient_name"] == "Alex"


@pytest.mark.parametrize(
    "utterance",
    [
        "Alex",
        "my name is Alex",
        "It's Alex Example",
        "this is Sam",
        "call me Jordan",
        "the fictional name is Alex",
        "fictional name is Riley",
    ],
)
def test_truncated_name_fallback_accepts_a_safe_transcript(utterance: str) -> None:
    effect = apply_extraction(
        _asking_name(ScenarioType.APPOINTMENT_BOOKING),
        scenario=ScenarioType.APPOINTMENT_BOOKING,
        fields={},
        say="",
        utterance=utterance,
        truncated=True,
    )
    expected = name_from_transcript(utterance, scenario=ScenarioType.APPOINTMENT_BOOKING)
    assert expected is not None
    assert effect.state.draft["patient_name"] == expected
    assert "consultation" in effect.speech.lower() or "kind of visit" in effect.speech.lower()
    assert effect.state.miss_count == 0


@pytest.mark.parametrize(
    "utterance",
    [
        "uh",
        "um",
        "my name is",
        "Alex Example Smith Extra",
        "I want a pizza",
        "card number 4111",
        "I have a fever",
        "patient 12345",
    ],
)
def test_name_fallback_never_invents_or_accepts_unsafe_text(utterance: str) -> None:
    effect = apply_extraction(
        _asking_name(ScenarioType.APPOINTMENT_BOOKING),
        scenario=ScenarioType.APPOINTMENT_BOOKING,
        fields={},
        say="",
        utterance=utterance,
        truncated=True,
    )
    assert "patient_name" not in effect.state.draft
    assert effect.state.draft.get("patient_name") in (None, "")


def test_name_fallback_does_not_run_when_extraction_returned_other_fields() -> None:
    effect = apply_extraction(
        _asking_name(ScenarioType.APPOINTMENT_BOOKING),
        scenario=ScenarioType.APPOINTMENT_BOOKING,
        fields={"consultation_type": "GENERAL_CHECKUP"},
        say="",
        utterance="Alex",
        truncated=False,
    )
    assert effect.state.draft.get("patient_name") in (None, "")
    assert effect.state.draft["consultation_type"] == "GENERAL_CHECKUP"


def test_loop_breaker_narrows_then_ends_without_authorizing() -> None:
    state = _asking_name(ScenarioType.APPOINTMENT_BOOKING)
    first = note_unintelligible(state)
    assert first.speech.startswith("I didn't catch that.")
    assert first.state.miss_count == 1
    assert first.hangup is False

    second = note_unintelligible(first.state)
    assert second.speech == "Say a fictional first and last name, like Alex Example."
    assert second.state.miss_count == 2

    third = note_unintelligible(second.state)
    assert third.speech == "Please say just a fictional first name, like Alex."
    assert third.state.miss_count == 3
    assert third.hangup is False

    fourth = note_unintelligible(third.state)
    assert fourth.speech == LOOP_END_SPEECH
    assert fourth.hangup is True
    assert fourth.state.phase == "collecting"
    assert fourth.state.payload_input is None
    assert "patient_name" not in fourth.state.draft


def test_loop_breaker_resets_when_the_asked_field_changes() -> None:
    named = apply_extraction(
        _asking_name(ScenarioType.APPOINTMENT_BOOKING),
        scenario=ScenarioType.APPOINTMENT_BOOKING,
        fields={"patient_name": "Alex"},
        say="",
        utterance="Alex",
    )
    missed = note_unintelligible(named.state)
    assert missed.asked == "consultation_type"
    assert missed.state.miss_count == 1
    assert missed.speech.startswith("I didn't catch that.")


@pytest.fixture
def voice():
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    settings = app.state.settings
    saved_kill = settings.emergency_outbound_kill_switch
    saved_worker = settings.outbound_worker_enabled
    settings.emergency_outbound_kill_switch = False
    settings.outbound_worker_enabled = False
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
        settings.emergency_outbound_kill_switch = saved_kill
        settings.outbound_worker_enabled = saved_worker
        Base.metadata.drop_all(app.state.engine)


def _reply(scenario: str | None, fields: dict) -> str:
    return "SAY: Noted.\n---\n" + json.dumps({"scenario": scenario, "fields": fields, "missing": []})


def test_live_scenario_only_turn_does_not_say_it_missed(voice) -> None:
    client, model = voice
    model.scripts.append(_reply("FOOD_ORDER", {}))
    call_sid = _sid(301)
    opened = _post(client, _form(call_sid))
    with client.websocket_connect("/twilio/conversation-relay") as ws:
        _setup(ws, call_sid, _token(opened.text))
        _prompt(ws, "I'd like to place a food order")
        heard = _speech(_collect(ws))
    assert "I got your food order request." in heard
    assert "which pizza" in heard.lower()
    assert "didn't catch" not in heard.lower()
    request = _request_for(call_sid)
    assert request.request_status == RequestStatus.INCOMPLETE
    assert _jobs(request.request_id) == []


def test_live_truncated_name_turn_uses_the_transcript(voice) -> None:
    client, _model = voice

    class _Turns:
        def __init__(self) -> None:
            self.replies = [
                (_reply("APPOINTMENT_BOOKING", {}), False),
                ("SAY: I didn't catch that.\n---\n{", True),
            ]
            self.last_truncated = False
            self.last_stop_reason = None

        async def stream_text(self, *, system: str, messages: list[dict[str, str]]):
            del system, messages
            text, truncated = self.replies.pop(0)
            self.last_truncated = truncated
            self.last_stop_reason = "max_tokens" if truncated else "end_turn"
            yield text

    app.state.intake_model = _Turns()
    call_sid = _sid(302)
    opened = _post(client, _form(call_sid))
    with client.websocket_connect("/twilio/conversation-relay") as ws:
        _setup(ws, call_sid, _token(opened.text))
        _prompt(ws, "I want to book an appointment")
        first = _speech(_collect(ws))
        assert "I got your appointment request." in first
        _prompt(ws, "The fictional name is Alex")
        second = _speech(_collect(ws))
    assert "alex" in second.lower()
    assert "didn't catch" not in second.lower()
    assert "kind of visit" in second.lower() or "checkup" in second.lower()


def test_live_name_loop_ends_the_call_incomplete(voice) -> None:
    client, model = voice
    model.scripts.append(_reply("APPOINTMENT_BOOKING", {}))
    for _ in range(4):
        model.scripts.append(_reply("APPOINTMENT_BOOKING", {}))
    call_sid = _sid(303)
    opened = _post(client, _form(call_sid))
    with client.websocket_connect("/twilio/conversation-relay") as ws:
        _setup(ws, call_sid, _token(opened.text))
        _prompt(ws, "I want to book an appointment")
        _collect(ws)
        heard = []
        ended = False
        for index in range(4):
            _prompt(ws, "uh")
            messages = _collect(ws, until="end" if index == 3 else "last")
            heard.append(_speech(messages))
            if any(message.get("type") == "end" for message in messages):
                ended = True
                break
            if index == 0:
                assert "didn't catch" in heard[-1].lower()
            if index == 1:
                assert heard[-1] == "Say a fictional first and last name, like Alex Example."
            if index == 2:
                assert heard[-1] == "Please say just a fictional first name, like Alex."
    assert ended
    assert LOOP_END_SPEECH in heard[-1]
    request = _request_for(call_sid)
    assert request.request_status == RequestStatus.INCOMPLETE
    assert request.failure_reason == "Could not capture a required field"
    assert _jobs(request.request_id) == []
