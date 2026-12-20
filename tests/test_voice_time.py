"""Dubai time intake: truncation, natural phrases, and one time question."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import clock
from app.db import Base
from app.enums import RequestStatus, ScenarioType
from app.main import app
from app.seed import seed_test_targets
from app.voice.intake import IntakeState, TurnEffect, apply_extraction, note_unintelligible
from app.voice.llm import MINIMUM_MAX_TOKENS, AnthropicIntake, ModelTurnParser, system_prompt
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

WHEN = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
# Saturday 19 December 22:00 UTC is already Sunday 20 December in Dubai.
LATE = datetime(2026, 12, 19, 22, tzinfo=timezone.utc)
ASK = "What day and time? For example, Friday at 7 PM, or tomorrow 3 to 4."


def _state(scenario: ScenarioType, **draft: object) -> IntakeState:
    base: dict[str, object]
    if scenario == ScenarioType.RESTAURANT_RESERVATION:
        base = {"guest_name": "Alex Example", "party_size": 4}
    else:
        base = {"patient_name": "Alex Example", "consultation_type": "GENERAL_CHECKUP"}
    base.update(draft)
    return IntakeState(
        phase="collecting",
        scenario=scenario,
        draft=base,
        budget=None,
        payload_input=None,
    )


def _hear(scenario: ScenarioType, utterance: str, fields: dict | None = None, *, now: datetime = WHEN) -> TurnEffect:
    return apply_extraction(
        _state(scenario),
        scenario=scenario,
        fields={} if fields is None else fields,
        say="",
        utterance=utterance,
        now=now,
    )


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
    app.state.inbound_sessions.clear()
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.state.intake_model = None
        app.state.inbound_sessions.clear()
        settings.emergency_outbound_kill_switch = saved_kill
        settings.outbound_worker_enabled = saved_worker
        Base.metadata.drop_all(app.state.engine)


def test_truncated_json_keeps_complete_fields_and_drops_the_unfinished_one() -> None:
    parser = ModelTurnParser()
    parser.add(
        "SAY: Friday at seven.\n"
        "---\n"
        '{"scenario":"RESTAURANT_RESERVATION","fields":{"guest_name":"Alex Example",'
        '"party_size":4,"window_start":"2026-01-01T19:00'
    )
    payload = parser.payload()
    assert payload["scenario"] == "RESTAURANT_RESERVATION"
    assert payload["fields"] == {"guest_name": "Alex Example", "party_size": 4}
    assert "window_start" not in payload["fields"]

    outbound = ModelTurnParser()
    outbound.add(
        'SAY: Noted.\n---\n{"intent":"unclear","explicit_confirmation":false,'
        '"fields":{"confirmed_total":"30.00","eta_minutes":'
    )
    assert outbound.payload() == {
        "intent": "unclear",
        "explicit_confirmation": False,
        "fields": {"confirmed_total": "30.00"},
    }

    whole = ModelTurnParser()
    whole.add('SAY: A large pepperoni.\n---\n{"scenario":"FOOD_ORDER","fields":{"size":"LARGE"}}')
    assert whole.payload()["fields"]["size"] == "LARGE"


def test_low_max_tokens_cannot_shrink_the_api_call(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Client:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

    monkeypatch.setattr("app.voice.llm.AsyncAnthropic", _Client)
    low = AnthropicIntake(api_key="sk-ant-test", model="claude-haiku-4-5", max_tokens=64, timeout_seconds=8)
    default = AnthropicIntake(api_key="sk-ant-test", model="claude-haiku-4-5", max_tokens=320, timeout_seconds=8)
    high = AnthropicIntake(api_key="sk-ant-test", model="claude-haiku-4-5", max_tokens=800, timeout_seconds=8)
    assert low._max_tokens == MINIMUM_MAX_TOKENS == 320
    assert default._max_tokens == 320
    assert high._max_tokens == 800


def test_prompt_does_not_drop_a_non_utc_time() -> None:
    prompt = system_prompt()
    assert "Do not leave the time null" in prompt
    assert "Dubai" in prompt
    assert "leave that field null" not in prompt
    assert "patient_name" in prompt
    assert "Never emit name, patient, guest, or customer as a field key" in prompt
    assert "at most twelve words" in prompt


@pytest.mark.parametrize(
    "scenario",
    [ScenarioType.RESTAURANT_RESERVATION, ScenarioType.APPOINTMENT_BOOKING],
)
def test_time_is_asked_once_without_a_timezone(scenario: ScenarioType) -> None:
    effect = _hear(scenario, "hmm")
    assert effect.asked == "window_start"
    assert ASK in effect.speech
    assert "timezone" not in effect.speech.lower()
    assert "end time" not in effect.speech.lower()
    choice = note_unintelligible(effect.state)
    assert choice.speech == "Say a day and a time, like Friday at 7 PM, or tomorrow 3 to 4."
    assert "timezone" not in choice.speech.lower()


@pytest.mark.parametrize(
    ("scenario", "phrase"),
    [
        (ScenarioType.RESTAURANT_RESERVATION, "7 to 9 PM Dubai time"),
        (ScenarioType.APPOINTMENT_BOOKING, "7 to 8 PM Dubai time"),
    ],
)
def test_a_cut_off_reply_still_keeps_the_callers_time(scenario: ScenarioType, phrase: str) -> None:
    """The live failure: max_tokens, an unusable object, and the same question again."""
    effect = _hear(
        scenario,
        "Friday at 7 PM",
        {"window_start": "2026-01-01T19:00:00+00:00"},
    )
    assert effect.state.phase == "confirming"
    assert effect.asked == "summary"
    assert effect.state.draft["window_start"] == "2026-12-18T19:00:00+04:00"
    assert "2026-01-01" not in effect.state.draft["window_start"]
    assert f"Friday 18 December, {phrase}" in effect.speech
    assert "Say yes to approve, or tell me what to change." in effect.speech
    assert "timezone" not in effect.speech.lower()
    assert "UTC" not in effect.speech

    empty = _hear(scenario, "Friday at 7 PM", {})
    assert empty.state.phase == "confirming"
    assert empty.state.draft["window_start"] == "2026-12-18T19:00:00+04:00"


@pytest.mark.parametrize(
    "scenario",
    [ScenarioType.RESTAURANT_RESERVATION, ScenarioType.APPOINTMENT_BOOKING],
)
@pytest.mark.parametrize(
    ("utterance", "start"),
    [
        ("Friday at 7 PM", "2026-12-18T19:00:00+04:00"),
        ("Saturday at seven PM", "2026-12-19T19:00:00+04:00"),
        ("tomorrow at 3", "2026-12-17T15:00:00+04:00"),
        ("today at 3 PM", "2026-12-16T15:00:00+04:00"),
        ("7 PM", "2026-12-16T19:00:00+04:00"),
        ("Friday evening", "2026-12-18T19:00:00+04:00"),
        ("December 18 at 7 PM", "2026-12-18T19:00:00+04:00"),
        ("Friday at 7 PM Dubai time", "2026-12-18T19:00:00+04:00"),
        ("Friday at 7 PM GST", "2026-12-18T19:00:00+04:00"),
        ("Friday at 7 PM UAE time", "2026-12-18T19:00:00+04:00"),
        ("Saturday 7 PM Dubai", "2026-12-19T19:00:00+04:00"),
    ],
)
def test_natural_phrases_default_to_dubai(
    scenario: ScenarioType,
    utterance: str,
    start: str,
) -> None:
    effect = _hear(scenario, utterance)
    assert effect.state.phase == "confirming"
    assert effect.state.draft["window_start"] == start
    assert effect.state.draft["window_end"].endswith("+04:00")
    assert "Dubai time" in effect.speech
    hours = 2 if scenario == ScenarioType.RESTAURANT_RESERVATION else 1
    assert _hours(effect.state.draft["window_start"], effect.state.draft["window_end"]) == hours


@pytest.mark.parametrize(
    "scenario",
    [ScenarioType.RESTAURANT_RESERVATION, ScenarioType.APPOINTMENT_BOOKING],
)
@pytest.mark.parametrize(
    ("utterance", "start", "end", "phrase"),
    [
        (
            "tomorrow 3 to 4",
            "2026-12-17T15:00:00+04:00",
            "2026-12-17T16:00:00+04:00",
            "Thursday 17 December, 3 to 4 PM Dubai time",
        ),
        (
            "7 to 9 PM",
            "2026-12-16T19:00:00+04:00",
            "2026-12-16T21:00:00+04:00",
            "Wednesday 16 December, 7 to 9 PM Dubai time",
        ),
    ],
)
def test_ranges_use_the_spoken_end(
    scenario: ScenarioType,
    utterance: str,
    start: str,
    end: str,
    phrase: str,
) -> None:
    effect = _hear(scenario, utterance)
    assert effect.state.draft["window_start"] == start
    assert effect.state.draft["window_end"] == end
    assert phrase in effect.speech
    assert effect.asked == "summary"


@pytest.mark.parametrize(
    "scenario",
    [ScenarioType.RESTAURANT_RESERVATION, ScenarioType.APPOINTMENT_BOOKING],
)
def test_weekday_is_resolved_from_the_dubai_date_not_the_model(scenario: ScenarioType) -> None:
    effect = _hear(
        scenario,
        "Saturday at 7 PM",
        {"window_start": "2026-12-19T19:00:00+00:00", "window_end": "2026-12-19T21:00:00+00:00"},
        now=LATE,
    )
    assert effect.state.draft["window_start"] == "2026-12-26T19:00:00+04:00"
    assert "Saturday 26 December" in effect.speech
    assert "2026-12-19" not in effect.state.draft["window_start"]


@pytest.mark.parametrize(
    "scenario",
    [ScenarioType.RESTAURANT_RESERVATION, ScenarioType.APPOINTMENT_BOOKING],
)
def test_a_named_non_dubai_zone_is_not_guessed(scenario: ScenarioType) -> None:
    effect = _hear(
        scenario,
        "Friday at 7 PM EST",
        {"window_start": "2026-12-18T19:00:00-05:00"},
    )
    assert effect.state.phase == "collecting"
    assert "window_start" not in effect.state.draft
    assert effect.asked == "window_start"
    assert "timezone" not in effect.speech.lower()


@pytest.mark.parametrize(
    "scenario",
    [ScenarioType.RESTAURANT_RESERVATION, ScenarioType.APPOINTMENT_BOOKING],
)
def test_explicit_utc_stays_utc_and_is_read_back_in_dubai(scenario: ScenarioType) -> None:
    effect = _hear(scenario, "Friday at 7 PM UTC")
    assert effect.state.draft["window_start"] == "2026-12-18T19:00:00+00:00"
    assert "11 PM" in effect.speech
    assert "Dubai time" in effect.speech


def test_model_party_size_is_kept_when_the_utterance_has_no_time() -> None:
    effect = apply_extraction(
        IntakeState(
            phase="collecting",
            scenario=ScenarioType.RESTAURANT_RESERVATION,
            draft={},
            budget=None,
            payload_input=None,
        ),
        scenario=ScenarioType.RESTAURANT_RESERVATION,
        fields={
            "guest_name": "Grace Hopper",
            "party_size": 4,
            "window_start": "2026-06-15T14:00:00+00:00",
            "window_end": "2026-06-15T18:00:00+00:00",
            "seating_preference": "OUTDOOR",
        },
        say="",
        utterance="Please place this simulated test request.",
        now=WHEN,
    )
    assert effect.state.phase == "confirming"
    assert effect.state.draft["party_size"] == 4
    assert "party of 4" in effect.speech


def test_a_time_range_does_not_replace_the_party_size() -> None:
    effect = apply_extraction(
        _state(ScenarioType.RESTAURANT_RESERVATION, party_size=2),
        scenario=ScenarioType.RESTAURANT_RESERVATION,
        fields={"party_size": 4},
        say="",
        utterance="tomorrow 3 to 4",
        now=WHEN,
    )
    assert effect.state.draft["party_size"] == 2
    assert effect.state.draft["window_start"] == "2026-12-17T15:00:00+04:00"
    stated = apply_extraction(
        _state(ScenarioType.RESTAURANT_RESERVATION, party_size=2),
        scenario=ScenarioType.RESTAURANT_RESERVATION,
        fields={"party_size": 4, "guest_name": "Alex Example"},
        say="",
        utterance="party of 4 tomorrow 3 to 4",
        now=WHEN,
    )
    assert stated.state.draft["party_size"] == 4
    assert stated.state.draft["window_end"] == "2026-12-17T16:00:00+04:00"


class _Turns:
    def __init__(self, replies: list[tuple[str, bool]]) -> None:
        self.replies = list(replies)
        self.last_truncated = False
        self.last_stop_reason: str | None = None

    async def stream_text(self, *, system: str, messages: list[dict[str, str]]):
        del system, messages
        text, truncated = self.replies.pop(0)
        self.last_truncated = truncated
        self.last_stop_reason = "max_tokens" if truncated else "end_turn"
        yield text


@pytest.mark.parametrize(
    ("scenario", "first_fields", "first_words", "phrase"),
    [
        (
            "RESTAURANT_RESERVATION",
            {"guest_name": "Alex Example", "party_size": 4},
            "Alex Example, party of four.",
            "7 to 9 PM Dubai time",
        ),
        (
            "APPOINTMENT_BOOKING",
            {"patient_name": "Alex Example", "consultation_type": "GENERAL_CHECKUP"},
            "Alex Example, a general checkup.",
            "7 to 8 PM Dubai time",
        ),
    ],
)
def test_truncated_live_turn_reaches_approval_without_asking_twice(
    voice: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    first_fields: dict,
    first_words: str,
    phrase: str,
) -> None:
    monkeypatch.setattr(clock, "utcnow", lambda: WHEN)
    cut = (
        'SAY: Friday.\n---\n{"scenario":"' + scenario + '","fields":{"window_start":"2026-01-01T19:00'
    )
    app.state.intake_model = _Turns(
        [
            ("SAY: Noted.\n---\n" + json.dumps({"scenario": scenario, "fields": first_fields, "missing": []}), False),
            (cut, True),
        ]
    )
    call_sid = _sid(210 if scenario.startswith("R") else 211)
    opened = _post(voice, _form(call_sid))
    with voice.websocket_connect("/twilio/conversation-relay") as ws:
        _setup(ws, call_sid, _token(opened.text))
        _prompt(ws, first_words)
        asked = _speech(_collect(ws))
        assert "What day and time?" in asked
        assert "timezone" not in asked.lower()
        _prompt(ws, "Friday at 7 PM")
        summary = _speech(_collect(ws))
        assert "didn't catch" not in summary.lower()
        assert f"Friday 18 December, {phrase}" in summary
        assert "Say yes to approve" in summary
        pending = _request_for(call_sid)
        assert pending.request_status != RequestStatus.AUTHORIZED
        assert _jobs(pending.request_id) == []
        _prompt(ws, "Yes.")
        _collect(ws, until="end")
    approved = _request_for(call_sid)
    assert approved.request_status == RequestStatus.AUTHORIZED
    assert approved.request_payload["window_start"] == "2026-12-18T19:00:00+04:00"
    if scenario == "RESTAURANT_RESERVATION":
        assert approved.request_payload["window_end"] == "2026-12-18T21:00:00+04:00"
    else:
        assert approved.request_payload["window_end"] == "2026-12-18T20:00:00+04:00"
    assert len(_jobs(approved.request_id)) == 1


def _hours(start: str, end: str) -> int:
    opened = datetime.fromisoformat(start)
    closed = datetime.fromisoformat(end)
    return int((closed - opened).total_seconds() // 3600)
