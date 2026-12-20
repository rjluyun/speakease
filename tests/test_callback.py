"""Customer callback leg and the mocked inbound → outbound → callback flow."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from twilio.request_validator import RequestValidator

from app import clock
from app.db import Base
from app.enums import CallType, CallbackStatus, JobStatus, JobType, Outcome, RequestStatus, ScenarioType
from app.jobs import customer_callback_idempotency_key, enqueue_job
from app.jsonutil import to_jsonable
from app.main import app
from app.models import BackgroundJob, CallTransaction, ServiceRequest, Target
from app.phone import is_reachable_customer_number
from app.scenarios import registry
from app.seed import seed_test_targets
from app.voice.callback_service import backoff_seconds, process_next_callback, recover_interrupted_callbacks
from app.voice.dialer import TwilioDialer
from app.voice.outbound_service import process_next_outbound
from app.voice.twiml import CALLBACK_STATUS_PATH, CALLBACK_TWIML_PATH, OUTBOUND_RELAY_PATH, callback_message_twiml
from app.worker import OutboundWorker
from tests.voice_fakes import ScriptedModel

AUTH = "test-auth-token"
TARGET = "+15555550100"
CUSTOMER = "+15555550123"
TWILIO_FROM = "+15555550199"
WINDOW = {
    "window_start": "2026-06-15T14:00:00+00:00",
    "window_end": "2026-06-15T18:00:00+00:00",
}


class FakeDialer:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.error: Exception | None = None

    def place_call(self, **kwargs: object) -> str:
        if self.error is not None:
            raise self.error
        self.calls.append(dict(kwargs))
        return "CA" + f"{len(self.calls):032x}"


def _sid(number: int) -> str:
    return "CA" + f"{number:032x}"


def _sign(params: dict[str, str], url: str) -> str:
    return RequestValidator(AUTH).compute_signature(url, params)


def _reply(fields: dict, *, intent: str = "confirm", explicit: bool = True) -> str:
    payload = {"intent": intent, "explicit_confirmation": explicit, "fields": fields}
    return "SAY: Noted.\n---\n" + json.dumps(payload)


def _model_reply(scenario: str, fields: dict) -> str:
    payload = {"scenario": scenario, "fields": fields, "missing": []}
    return "SAY: Noted.\n---\n" + json.dumps(payload)


def _speech(messages: list[dict]) -> str:
    return "".join(message.get("token", "") for message in messages if message.get("type") == "text")


def _collect(ws, *, until: str = "last", limit: int = 80) -> list[dict]:
    messages: list[dict] = []
    for _ in range(limit):
        message = ws.receive_json()
        messages.append(message)
        if message.get("type") == "end":
            break
        if until == "last" and message.get("type") == "text" and message.get("last") is True:
            break
    return messages


def _setup(ws, call_sid: str, token: str, *, inbound: bool) -> None:
    ws.send_json(
        {
            "type": "setup",
            "sessionId": "VX" + "ab" * 16,
            "callSid": call_sid,
            "from": CUSTOMER if inbound else TWILIO_FROM,
            "to": TWILIO_FROM if inbound else TARGET,
            "direction": "inbound" if inbound else "outbound-api",
            "customParameters": {"callToken": token},
        }
    )


def _prompt(ws, text: str) -> None:
    ws.send_json({"type": "prompt", "voicePrompt": text, "lang": "en-US", "last": True})


def _token(body: str) -> str:
    marker = 'name="callToken" value="'
    start = body.index(marker) + len(marker)
    return body[start : body.index('"', start)]


CONFIRMED = [
    (
        ScenarioType.FOOD_ORDER,
        {
            "menu_item_id": "pepperoni",
            "size": "LARGE",
            "quantity": 1,
            "customer_name": "Ada Lovelace",
            "authorized_budget": "30.00",
        },
        Decimal("30.00"),
        "Yes, that is confirmed. The total is 18 dollars and the ETA is 25 minutes.",
        {"confirmed_total": "18.00", "eta_minutes": 25},
        ("18.00 dollars", "25 minutes"),
    ),
    (
        ScenarioType.SUPPORT_INQUIRY,
        {
            "customer_name": "Ada Lovelace",
            "question": "When does the fictional shipment leave?",
            "reference_id": "REF12A",
        },
        None,
        "Yes, that is confirmed. The answer is the shipment leaves on Tuesday. Ticket AB12cd.",
        {"answer": "the shipment leaves on Tuesday", "ticket_number": "AB12cd"},
        ("shipment leaves on Tuesday", "AB12cd"),
    ),
    (
        ScenarioType.APPOINTMENT_BOOKING,
        {
            "patient_name": "Ada Lovelace",
            "consultation_type": "GENERAL_CHECKUP",
            "window_start": WINDOW["window_start"],
            "window_end": WINDOW["window_end"],
        },
        None,
        "Yes, that is confirmed for 7 PM.",
        {"confirmed_start": "2026-06-15T15:00:00+00:00", "consultation_type": "GENERAL_CHECKUP"},
        ("appointment was confirmed", "7 PM Dubai time"),
    ),
    (
        ScenarioType.RESTAURANT_RESERVATION,
        {
            "guest_name": "Ada Lovelace",
            "party_size": 4,
            "window_start": WINDOW["window_start"],
            "window_end": WINDOW["window_end"],
        },
        None,
        "Yes, that is confirmed for 4 people at 7 PM.",
        {"confirmed_start": "2026-06-15T15:00:00+00:00", "party_size": 4},
        ("party of 4", "7 PM Dubai time"),
    ),
    (
        ScenarioType.ITEM_AVAILABILITY,
        {
            "item_name": "Sparkling water",
            "variant": "lime 12oz",
            "quantity": 2,
            "max_price": "4.00",
            "request_hold": True,
            "hold_name": "Ada Lovelace",
        },
        None,
        "Yes, confirmed in stock at 3 dollars and the hold is placed.",
        {"in_stock": True, "unit_price": "3.00", "hold_placed": True},
        ("in stock", "3.00 dollars", "hold was confirmed"),
    ),
]


@pytest.fixture
def flow():
    settings = app.state.settings
    saved = {
        "kill": settings.emergency_outbound_kill_switch,
        "from": settings.twilio_phone_number,
        "worker": settings.outbound_worker_enabled,
        "concurrent": settings.max_concurrent_calls,
        "daily": settings.daily_request_cap,
        "attempts": settings.callback_max_attempts,
        "backoff": settings.callback_backoff_seconds,
        "amd": settings.callback_machine_detection,
        "pause": settings.callback_pause_seconds,
        "poll": settings.outbound_poll_seconds,
    }
    settings.emergency_outbound_kill_switch = False
    settings.twilio_phone_number = TWILIO_FROM
    settings.outbound_worker_enabled = False
    settings.max_concurrent_calls = 4
    settings.daily_request_cap = 25
    settings.callback_max_attempts = 2
    settings.callback_backoff_seconds = 30
    settings.callback_machine_detection = "DetectMessageEnd"
    settings.callback_pause_seconds = 1
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as db:
        seed_test_targets(db, settings)
        db.commit()
    dialer = FakeDialer()
    intake = ScriptedModel()
    outbound = ScriptedModel()
    app.state.outbound_dialer = dialer
    app.state.intake_model = intake
    app.state.outbound_model = outbound
    app.state.inbound_sessions.clear()
    app.state.outbound_sessions.clear()
    with TestClient(app) as client:
        yield client, dialer, intake, outbound
    app.state.outbound_dialer = None
    app.state.intake_model = None
    app.state.outbound_model = None
    app.state.inbound_sessions.clear()
    app.state.outbound_sessions.clear()
    for key, value in saved.items():
        setattr(
            settings,
            {
                "kill": "emergency_outbound_kill_switch",
                "from": "twilio_phone_number",
                "worker": "outbound_worker_enabled",
                "concurrent": "max_concurrent_calls",
                "daily": "daily_request_cap",
                "attempts": "callback_max_attempts",
                "backoff": "callback_backoff_seconds",
                "amd": "callback_machine_detection",
                "pause": "callback_pause_seconds",
                "poll": "outbound_poll_seconds",
            }[key],
            value,
        )
    Base.metadata.drop_all(app.state.engine)


def _load(request_id) -> ServiceRequest:
    with app.state.session_factory() as db:
        request = db.get(ServiceRequest, request_id)
        assert request is not None
        db.expunge(request)
        return request


def _jobs(request_id) -> list[BackgroundJob]:
    with app.state.session_factory() as db:
        rows = list(db.scalars(select(BackgroundJob).where(BackgroundJob.request_id == request_id)).all())
        for row in rows:
            db.expunge(row)
        return rows


def _calls(request_id) -> list[CallTransaction]:
    with app.state.session_factory() as db:
        rows = list(db.scalars(select(CallTransaction).where(CallTransaction.request_id == request_id)).all())
        for row in rows:
            db.expunge(row)
        return rows


def _post_inbound(client: TestClient, call_sid: str) -> str:
    params = {
        "CallSid": call_sid,
        "From": CUSTOMER,
        "To": TWILIO_FROM,
        "CallStatus": "ringing",
        "Direction": "inbound",
    }
    url = "https://speakease.example.com/twilio/voice/inbound"
    response = client.post(
        "/twilio/voice/inbound",
        data=params,
        headers={"X-Twilio-Signature": _sign(params, url), "X-Forwarded-Proto": "https"},
    )
    assert response.status_code == 200
    return _token(response.text)


def _approve(client: TestClient, intake: ScriptedModel, scenario: ScenarioType, fields: dict, number: int) -> object:
    intake.scripts.append(_model_reply(scenario.value, fields))
    call_sid = _sid(200 + number)
    token = _post_inbound(client, call_sid)
    with client.websocket_connect("/twilio/conversation-relay") as ws:
        _setup(ws, call_sid, token, inbound=True)
        _prompt(ws, "Please place this simulated test request.")
        _collect(ws)
        _prompt(ws, "Yes, I approve.")
        _collect(ws, until="end")
    with app.state.session_factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        assert call is not None
        return call.request_id


def _post_outbound_twiml(client: TestClient, call_sid: str):
    params = {
        "CallSid": call_sid,
        "From": TWILIO_FROM,
        "To": TARGET,
        "CallStatus": "in-progress",
        "AnsweredBy": "human",
    }
    url = "https://speakease.example.com/twilio/voice/outbound"
    return client.post(
        "/twilio/voice/outbound",
        data=params,
        headers={"X-Twilio-Signature": _sign(params, url), "X-Forwarded-Proto": "https"},
    )


def _post_outbound_status(client: TestClient, call_sid: str, status: str):
    params = {"CallSid": call_sid, "CallStatus": status, "CallDuration": "0"}
    url = "https://speakease.example.com/twilio/voice/outbound/status"
    return client.post(
        "/twilio/voice/outbound/status",
        data=params,
        headers={"X-Twilio-Signature": _sign(params, url), "X-Forwarded-Proto": "https"},
    )


def _confirm_target(client: TestClient, outbound: ScriptedModel, dialer: FakeDialer, utterance: str, fields: dict) -> None:
    assert process_next_outbound(app.state.settings, app.state.session_factory, dialer) == "dialed"
    call_sid = "CA" + f"{len(dialer.calls):032x}"
    opened = _post_outbound_twiml(client, call_sid)
    assert opened.status_code == 200
    outbound.scripts.append(_reply(fields))
    with client.websocket_connect(OUTBOUND_RELAY_PATH) as ws:
        _setup(ws, call_sid, _token(opened.text), inbound=False)
        _collect(ws)
        _prompt(ws, utterance)
        _collect(ws, until="end")


def _callback_form(call_sid: str, **extra: str) -> dict[str, str]:
    form = {
        "CallSid": call_sid,
        "From": TWILIO_FROM,
        "To": CUSTOMER,
        "CallStatus": "in-progress",
        "Direction": "outbound-api",
        "AnsweredBy": "human",
    }
    form.update(extra)
    return form


def _post_callback(client: TestClient, params: dict[str, str], *, signature: str | None = None):
    url = f"https://speakease.example.com{CALLBACK_TWIML_PATH}"
    headers = {
        "X-Twilio-Signature": signature if signature is not None else _sign(params, url),
        "X-Forwarded-Proto": "https",
    }
    return client.post(CALLBACK_TWIML_PATH, data=params, headers=headers)


def _post_callback_status(client: TestClient, params: dict[str, str]):
    url = f"https://speakease.example.com{CALLBACK_STATUS_PATH}"
    return client.post(
        CALLBACK_STATUS_PATH,
        data=params,
        headers={"X-Twilio-Signature": _sign(params, url), "X-Forwarded-Proto": "https"},
    )


def _play(client: TestClient, dialer: FakeDialer, *, answered_by: str = "human") -> str:
    before = len(dialer.calls)
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "dialed"
    placed = dialer.calls[-1]
    assert len(dialer.calls) == before + 1
    assert placed["to"] == CUSTOMER
    assert placed["from_number"] == TWILIO_FROM
    assert placed["to"] != TARGET
    assert placed["machine_detection"] == "DetectMessageEnd"
    assert placed.get("record") is not True
    assert placed["time_limit_seconds"] == app.state.settings.max_call_duration_seconds
    assert placed["timeout_seconds"] == app.state.settings.callback_ring_timeout_seconds
    assert placed["timeout_seconds"] == 40
    twiml = urlsplit(str(placed["twiml_url"]))
    status = urlsplit(str(placed["status_callback_url"]))
    assert twiml.path == CALLBACK_TWIML_PATH
    assert status.path == CALLBACK_STATUS_PATH
    assert parse_qs(twiml.query)["attempt"] == parse_qs(status.query)["attempt"]
    assert len(parse_qs(twiml.query)["attempt"][0]) == 32
    call_sid = "CA" + f"{len(dialer.calls):032x}"
    body = _post_callback(client, _callback_form(call_sid, AnsweredBy=answered_by))
    assert body.status_code == 200
    return body.text


def _store_completed(
    scenario: ScenarioType,
    outcome: Outcome,
    details: dict,
    *,
    phone: str = CUSTOMER,
    budget: Decimal | None = None,
    payload: dict | None = None,
) -> object:
    scenario_def = registry.get(scenario)
    if payload is None:
        payload = dict(CONFIRMED[[item[0] for item in CONFIRMED].index(scenario)][1])
        budget = CONFIRMED[[item[0] for item in CONFIRMED].index(scenario)][2]
    payload = {key: value for key, value in dict(payload).items() if key != "authorized_budget"}
    alternative = details.get("alternative") if isinstance(details, dict) else None
    clean_details = {key: value for key, value in details.items() if key != "alternative"}
    validated = scenario_def.validate_payload(payload, authorized_budget=budget)
    parsed = scenario_def.validate_outcome(
        clean_details, outcome=outcome, payload=validated, authorized_budget=budget
    )
    stored_payload = to_jsonable(validated.model_dump(mode="json"))
    stored_details = to_jsonable(parsed.model_dump(mode="json"))
    if alternative and isinstance(stored_details, dict):
        stored_details["alternative"] = alternative
    with app.state.session_factory() as db:
        target = db.scalar(select(Target).where(Target.target_type == scenario, Target.is_active.is_(True)))
        assert target is not None
        request = ServiceRequest(
            customer_phone=phone,
            target_id=target.target_id,
            scenario_type=scenario,
            request_payload=stored_payload if isinstance(stored_payload, dict) else None,
            authorized_budget=budget,
            request_status=RequestStatus.COMPLETED,
            outcome=outcome,
            outcome_details=stored_details if isinstance(stored_details, dict) else None,
            failure_reason=None if outcome == Outcome.CONFIRMED else str(details.get("reason") or "stored"),
            completed_at=clock.utcnow(),
        )
        db.add(request)
        db.flush()
        enqueue_job(
            db,
            request_id=request.request_id,
            job_type=JobType.CUSTOMER_CALLBACK,
            idempotency_key=customer_callback_idempotency_key(request.request_id),
        )
        db.commit()
        return request.request_id


def test_callback_scripts_report_only_the_stored_outcome() -> None:
    food = registry.get(ScenarioType.FOOD_ORDER)
    confirmed = food.summarize_callback(
        Outcome.CONFIRMED, {"confirmed_total": "18.00", "eta_minutes": 25}
    )
    assert "18.00 dollars" in confirmed
    assert "25 minutes" in confirmed
    assert "was confirmed" in confirmed
    unsuccessful = food.summarize_callback(
        Outcome.UNSUCCESSFUL,
        {"reason": "The kitchen is closed.", "alternative": "a later pickup window"},
    )
    assert "unsuccessful" in unsuccessful
    assert "kitchen is closed" in unsuccessful
    assert "not booked" in unsuccessful
    assert "later pickup window" in unsuccessful
    uncertain = food.summarize_callback(
        Outcome.UNCERTAIN, {"reason": "The call disconnected before acceptance could be verified."}
    )
    assert "could not be verified" in uncertain
    assert "was confirmed" not in uncertain
    assert "was successful" not in uncertain
    injected = food.summarize_callback(Outcome.UNCERTAIN, {"reason": "The order was confirmed for free."})
    assert "was confirmed" not in injected
    missing = food.summarize_callback(Outcome.CONFIRMED, {})
    assert "18.00" not in missing
    assert "will not be repeated as fact" in missing

    for scenario, snippets in (
        (ScenarioType.SUPPORT_INQUIRY, ("verified answer", "AB12cd")),
        (ScenarioType.APPOINTMENT_BOOKING, ("appointment was confirmed", "7 PM Dubai time")),
        (ScenarioType.RESTAURANT_RESERVATION, ("party of 4",)),
        (ScenarioType.ITEM_AVAILABILITY, ("in stock", "hold was confirmed")),
    ):
        case = next(item for item in CONFIRMED if item[0] == scenario)
        spoken = registry.get(scenario).summarize_callback(Outcome.CONFIRMED, case[4])
        for snippet in snippets:
            assert snippet in spoken
        denied = registry.get(scenario).summarize_callback(Outcome.UNCERTAIN, {"reason": "line dropped"})
        assert "could not be verified" in denied
        assert "was confirmed" not in denied


def test_unreachable_numbers_are_rejected() -> None:
    assert is_reachable_customer_number(CUSTOMER) is True
    assert is_reachable_customer_number("anonymous") is False
    assert is_reachable_customer_number("Restricted") is False
    assert is_reachable_customer_number("+266696687") is False
    assert is_reachable_customer_number("+17378742833") is False
    assert is_reachable_customer_number("555-0100") is False
    assert is_reachable_customer_number("") is False
    assert is_reachable_customer_number(None) is False


def test_backoff_doubles_each_attempt() -> None:
    assert backoff_seconds(1, 30) == 30
    assert backoff_seconds(2, 30) == 60
    assert backoff_seconds(3, 30) == 120


def test_say_pause_repeats_once_and_escapes_text() -> None:
    body = callback_message_twiml("Total < 20 & ready", pause_seconds=1)
    assert body.count("<Say>") == 2
    assert body.count("<Pause") == 2
    assert "Total &lt; 20 &amp; ready" in body
    assert "ConversationRelay" not in body


@pytest.mark.parametrize("case", CONFIRMED, ids=[item[0].value for item in CONFIRMED])
def test_three_call_confirmed_callback_uses_the_stored_outcome(flow, case) -> None:
    client, dialer, intake, outbound = flow
    scenario, fields, _budget, utterance, outcome_fields, snippets = case
    number = [item[0] for item in CONFIRMED].index(scenario)
    request_id = _approve(client, intake, scenario, fields, number)
    _confirm_target(client, outbound, dialer, utterance, outcome_fields)
    request = _load(request_id)
    assert request.request_status == RequestStatus.COMPLETED
    assert request.outcome == Outcome.CONFIRMED
    assert request.callback_status == CallbackStatus.PENDING
    callback_jobs = [job for job in _jobs(request_id) if job.job_type == JobType.CUSTOMER_CALLBACK]
    assert len(callback_jobs) == 1
    assert callback_jobs[0].idempotency_key == f"customer-callback:{request_id}"
    heard = _play(client, dialer)
    for snippet in snippets:
        assert snippet in heard
    assert heard.count("<Say>") == 2
    assert "<Pause" in heard
    assert "ConversationRelay" not in heard
    intake_calls_before_callback = intake.calls
    status = _post_callback_status(
        client,
        {"CallSid": "CA" + f"{len(dialer.calls):032x}", "CallStatus": "completed", "CallDuration": "15"},
    )
    assert status.status_code == 200
    again = _post_callback_status(
        client,
        {"CallSid": "CA" + f"{len(dialer.calls):032x}", "CallStatus": "completed", "CallDuration": "99"},
    )
    assert again.status_code == 200
    finished = _load(request_id)
    assert finished.request_status == RequestStatus.COMPLETED
    assert finished.outcome == Outcome.CONFIRMED
    assert finished.callback_status == CallbackStatus.SENT
    for key, value in outcome_fields.items():
        stored = finished.outcome_details[key]
        if isinstance(value, str) and "T" in value:
            assert stored
        else:
            assert stored == value
    calls = _calls(request_id)
    kinds = {call.call_type for call in calls}
    assert kinds == {CallType.CUSTOMER_INBOUND, CallType.TARGET_OUTBOUND, CallType.CUSTOMER_CALLBACK}
    callback = next(call for call in calls if call.call_type == CallType.CUSTOMER_CALLBACK)
    assert callback.call_status == "completed"
    assert callback.duration_seconds == 15
    assert callback.outcome == Outcome.CONFIRMED
    jobs = _jobs(request_id)
    assert len([job for job in jobs if job.job_type == JobType.CUSTOMER_CALLBACK]) == 1
    assert [job for job in jobs if job.job_type == JobType.CUSTOMER_CALLBACK][0].job_status == JobStatus.COMPLETED
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "idle"
    assert intake.calls == intake_calls_before_callback


def test_three_call_unsuccessful_and_uncertain_do_not_claim_success(flow) -> None:
    client, dialer, intake, outbound = flow
    food = CONFIRMED[0]
    request_id = _approve(client, intake, food[0], food[1], 1)
    assert process_next_outbound(app.state.settings, app.state.session_factory, dialer) == "dialed"
    target_sid = "CA" + f"{len(dialer.calls):032x}"
    failed = _post_outbound_status(client, target_sid, "no-answer")
    assert failed.status_code == 200
    waiting = _load(request_id)
    assert waiting.request_status == RequestStatus.CALLING_TARGET
    assert waiting.outcome is None
    with app.state.session_factory() as db:
        job = db.scalar(
            select(BackgroundJob)
            .where(BackgroundJob.request_id == request_id)
            .where(BackgroundJob.job_type == JobType.TARGET_OUTBOUND)
        )
        assert job is not None
        job.scheduled_at = clock.utcnow() - timedelta(seconds=1)
        db.commit()
    assert process_next_outbound(app.state.settings, app.state.session_factory, dialer) == "dialed"
    retry_sid = "CA" + f"{len(dialer.calls):032x}"
    second = _post_outbound_status(client, retry_sid, "no-answer")
    assert second.status_code == 200
    request = _load(request_id)
    assert request.outcome == Outcome.UNSUCCESSFUL
    heard = _play(client, dialer)
    assert "unsuccessful" in heard
    assert "did not answer" in heard.lower() or "not answer" in heard.lower() or "reason" in heard.lower()
    assert "was confirmed" not in heard
    _post_callback_status(
        client, {"CallSid": "CA" + f"{len(dialer.calls):032x}", "CallStatus": "completed", "CallDuration": "8"}
    )
    finished = _load(request_id)
    assert finished.outcome == Outcome.UNSUCCESSFUL
    assert finished.callback_status == CallbackStatus.SENT
    assert finished.request_status == RequestStatus.COMPLETED

    support = CONFIRMED[1]
    uncertain_id = _approve(client, intake, support[0], support[1], 2)
    assert process_next_outbound(app.state.settings, app.state.session_factory, dialer) == "dialed"
    call_sid = "CA" + f"{len(dialer.calls):032x}"
    opened = _post_outbound_twiml(client, call_sid)
    outbound.scripts.append(_reply({}, explicit=True))
    with client.websocket_connect(OUTBOUND_RELAY_PATH) as ws:
        _setup(ws, call_sid, _token(opened.text), inbound=False)
        _collect(ws)
        _prompt(ws, "Yes, that is confirmed.")
        _collect(ws)
    deadline = time.time() + 2
    uncertain = _load(uncertain_id)
    while uncertain.outcome is None and time.time() < deadline:
        time.sleep(0.02)
        uncertain = _load(uncertain_id)
    assert uncertain.outcome == Outcome.UNCERTAIN
    script = _play(client, dialer)
    assert "could not be verified" in script
    assert "was confirmed" not in script
    assert "was successful" not in script
    _post_callback_status(
        client, {"CallSid": "CA" + f"{len(dialer.calls):032x}", "CallStatus": "completed", "CallDuration": "9"}
    )
    done = _load(uncertain_id)
    assert done.outcome == Outcome.UNCERTAIN
    assert done.callback_status == CallbackStatus.SENT
    assert len([job for job in _jobs(uncertain_id) if job.job_type == JobType.TARGET_OUTBOUND]) == 1


@pytest.mark.parametrize("answered_by", ["machine_end_beep", "machine_end_silence", "machine_end_other", "unknown"])
def test_voicemail_and_unknown_answers_play_the_script(flow, answered_by: str) -> None:
    client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.APPOINTMENT_BOOKING, Outcome.CONFIRMED, CONFIRMED[2][4])
    heard = _play(client, dialer, answered_by=answered_by)
    assert "appointment was confirmed" in heard
    assert heard.count("<Say>") == 2
    assert "<Hangup" not in heard
    _post_callback_status(
        client, {"CallSid": "CA" + f"{1:032x}", "CallStatus": "completed", "CallDuration": "20"}
    )
    assert _load(request_id).callback_status == CallbackStatus.SENT


def test_fax_does_not_play_the_outcome_and_can_retry(flow) -> None:
    client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.FOOD_ORDER, Outcome.CONFIRMED, CONFIRMED[0][4])
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "dialed"
    call_sid = "CA" + f"{1:032x}"
    response = _post_callback(client, _callback_form(call_sid, AnsweredBy="fax"))
    assert response.status_code == 200
    assert "<Hangup" in response.text
    assert "18.00" not in response.text
    status = _post_callback_status(client, {"CallSid": call_sid, "CallStatus": "completed", "CallDuration": "2"})
    assert status.status_code == 200
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.FAILED
    assert request.outcome == Outcome.CONFIRMED
    job = next(row for row in _jobs(request_id) if row.job_type == JobType.CUSTOMER_CALLBACK)
    assert job.job_status == JobStatus.PENDING
    assert job.attempt_count == 1


def test_unanswered_callback_retries_then_fails(flow, monkeypatch: pytest.MonkeyPatch) -> None:
    client, dialer, _intake, _outbound = flow
    request_id = _store_completed(
        ScenarioType.RESTAURANT_RESERVATION,
        Outcome.UNSUCCESSFUL,
        {"reason": "No tables are free in that window.", "alternative": "a later seating"},
    )
    moment = {"now": clock.utcnow()}
    monkeypatch.setattr(clock, "utcnow", lambda: moment["now"])
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "dialed"
    call_sid = "CA" + f"{1:032x}"
    first = _post_callback_status(client, {"CallSid": call_sid, "CallStatus": "no-answer", "CallDuration": "0"})
    assert first.status_code == 200
    duplicate = _post_callback_status(client, {"CallSid": call_sid, "CallStatus": "no-answer", "CallDuration": "5"})
    assert duplicate.status_code == 200
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.FAILED
    assert request.outcome == Outcome.UNSUCCESSFUL
    job = next(row for row in _jobs(request_id) if row.job_type == JobType.CUSTOMER_CALLBACK)
    assert job.job_status == JobStatus.PENDING
    assert job.attempt_count == 1
    scheduled = job.scheduled_at
    if scheduled.tzinfo is None:
        scheduled = scheduled.replace(tzinfo=timezone.utc)
    assert scheduled >= moment["now"] + timedelta(seconds=30)
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "idle"
    assert len(dialer.calls) == 1
    moment["now"] = scheduled
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "dialed"
    assert dialer.calls[-1]["to"] == CUSTOMER
    second_sid = "CA" + f"{len(dialer.calls):032x}"
    # Busy arrives without TwiML, so the script was never marked spoken.
    _post_callback_status(client, {"CallSid": second_sid, "CallStatus": "busy"})
    _post_callback_status(client, {"CallSid": second_sid, "CallStatus": "busy"})
    finished = _load(request_id)
    assert finished.callback_status == CallbackStatus.FAILED
    assert finished.request_status == RequestStatus.COMPLETED
    final = next(row for row in _jobs(request_id) if row.job_type == JobType.CUSTOMER_CALLBACK)
    assert final.job_status == JobStatus.FAILED
    assert final.attempt_count == 2
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "idle"
    assert len(dialer.calls) == 2


def test_rejected_dial_retries_without_storing_a_call_sid(flow, monkeypatch: pytest.MonkeyPatch) -> None:
    _client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.FOOD_ORDER, Outcome.UNSUCCESSFUL, {"reason": "The desk was busy."})
    dialer.error = RuntimeError("twilio rejected the call")
    moment = {"now": clock.utcnow()}
    monkeypatch.setattr(clock, "utcnow", lambda: moment["now"])
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "dial_failed"
    assert _calls(request_id) == []
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.FAILED
    assert request.outcome == Outcome.UNSUCCESSFUL
    job = next(row for row in _jobs(request_id) if row.job_type == JobType.CUSTOMER_CALLBACK)
    assert job.job_status == JobStatus.PENDING
    assert job.attempt_count == 1
    dialer.error = None
    moment["now"] = job.scheduled_at if job.scheduled_at.tzinfo else job.scheduled_at.replace(tzinfo=timezone.utc)
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "dialed"
    assert dialer.calls[-1]["to"] == CUSTOMER


@pytest.mark.parametrize("phone", ["anonymous", "+266696687", "not-a-number"])
def test_invalid_or_withheld_caller_is_skipped(flow, phone: str) -> None:
    client, dialer, _intake, _outbound = flow
    del client
    request_id = _store_completed(ScenarioType.SUPPORT_INQUIRY, Outcome.CONFIRMED, CONFIRMED[1][4], phone=phone)
    bag: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            bag.append(record.getMessage())

    handler = _Capture()
    logger = logging.getLogger("speakease.callback")
    logger.addHandler(handler)
    try:
        assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "skipped"
    finally:
        logger.removeHandler(handler)
    assert dialer.calls == []
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.SKIPPED
    assert request.outcome == Outcome.CONFIRMED
    assert request.request_status == RequestStatus.COMPLETED
    job = next(row for row in _jobs(request_id) if row.job_type == JobType.CUSTOMER_CALLBACK)
    assert job.job_status == JobStatus.COMPLETED
    text = "\n".join(bag)
    assert phone not in text
    assert _calls(request_id) == []


def test_kill_switch_concurrency_and_daily_cap_do_not_dial(flow) -> None:
    _client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.ITEM_AVAILABILITY, Outcome.UNSUCCESSFUL, {"reason": "Out of stock."})
    app.state.settings.emergency_outbound_kill_switch = True
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "kill_switch"
    assert dialer.calls == []
    assert _jobs(request_id)[0].job_status == JobStatus.PENDING
    app.state.settings.emergency_outbound_kill_switch = False

    with app.state.session_factory() as db:
        holder = ServiceRequest(
            customer_phone=CUSTOMER,
            scenario_type=ScenarioType.FOOD_ORDER,
            request_status=RequestStatus.IN_PROGRESS,
        )
        db.add(holder)
        db.flush()
        db.add(
            CallTransaction(
                request_id=holder.request_id,
                twilio_call_sid=_sid(50),
                call_type=CallType.CUSTOMER_INBOUND,
                call_status="in-progress",
            )
        )
        db.commit()
    app.state.settings.max_concurrent_calls = 1
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "concurrency"
    assert _jobs(request_id)[0].job_status == JobStatus.PENDING
    with app.state.session_factory() as db:
        open_call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == _sid(50)))
        assert open_call is not None
        open_call.ended_at = open_call.created_at
        db.commit()
    app.state.settings.max_concurrent_calls = 4
    app.state.settings.daily_request_cap = 1
    with app.state.session_factory() as db:
        prior = _load(request_id)
        db.add(
            CallTransaction(
                request_id=prior.request_id,
                twilio_call_sid=_sid(51),
                call_type=CallType.CUSTOMER_CALLBACK,
                call_status="completed",
                ended_at=clock.utcnow(),
            )
        )
        db.commit()
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "daily_cap"
    assert dialer.calls == []
    assert _load(request_id).callback_status == CallbackStatus.PENDING


def test_wrong_destination_and_bad_signature_do_not_speak(flow) -> None:
    client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.FOOD_ORDER, Outcome.CONFIRMED, CONFIRMED[0][4])
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "dialed"
    call_sid = "CA" + f"{1:032x}"
    form = _callback_form(call_sid)
    rejected = _post_callback(client, form, signature=_sign(form, "http://testserver" + CALLBACK_TWIML_PATH))
    assert rejected.status_code == 403
    mismatched = _post_callback(client, _callback_form(call_sid, To=TARGET))
    assert mismatched.status_code == 200
    assert "<Hangup" in mismatched.text
    assert "18.00" not in mismatched.text
    assert _load(request_id).callback_status == CallbackStatus.IN_PROGRESS


def test_restart_without_a_call_sid_does_not_dial_again(flow) -> None:
    _client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.FOOD_ORDER, Outcome.UNCERTAIN, {"reason": "acceptance unknown"})
    with app.state.session_factory() as db:
        job = db.scalar(select(BackgroundJob).where(BackgroundJob.request_id == request_id))
        request = db.get(ServiceRequest, request_id)
        assert job is not None and request is not None
        job.job_status = JobStatus.IN_PROGRESS
        job.attempt_count = 1
        request.callback_status = CallbackStatus.IN_PROGRESS
        db.commit()
    assert recover_interrupted_callbacks(app.state.session_factory, app.state.settings) == 1
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.FAILED
    assert request.outcome == Outcome.UNCERTAIN
    assert dialer.calls == []
    job = next(row for row in _jobs(request_id) if row.job_type == JobType.CUSTOMER_CALLBACK)
    assert job.job_status == JobStatus.FAILED
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "idle"


def test_restart_with_an_open_call_sid_waits_for_status(flow) -> None:
    client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.SUPPORT_INQUIRY, Outcome.CONFIRMED, CONFIRMED[1][4])
    call_sid = _sid(7)
    with app.state.session_factory() as db:
        job = db.scalar(select(BackgroundJob).where(BackgroundJob.request_id == request_id))
        request = db.get(ServiceRequest, request_id)
        assert job is not None and request is not None
        job.job_status = JobStatus.IN_PROGRESS
        job.attempt_count = 1
        request.callback_status = CallbackStatus.IN_PROGRESS
        db.add(
            CallTransaction(
                request_id=request_id,
                twilio_call_sid=call_sid,
                call_type=CallType.CUSTOMER_CALLBACK,
                call_status="in-progress",
                error_message="spoken",
            )
        )
        db.commit()
    assert recover_interrupted_callbacks(app.state.session_factory, app.state.settings) == 0
    assert dialer.calls == []
    assert _load(request_id).callback_status == CallbackStatus.IN_PROGRESS
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "idle"
    done = _post_callback_status(client, {"CallSid": call_sid, "CallStatus": "completed", "CallDuration": "11"})
    assert done.status_code == 200
    finished = _load(request_id)
    assert finished.callback_status == CallbackStatus.SENT
    assert finished.outcome == Outcome.CONFIRMED
    assert len(dialer.calls) == 0


def test_lifespan_startup_recovery_fails_closed(flow) -> None:
    del flow
    settings = app.state.settings
    request_id = _store_completed(ScenarioType.FOOD_ORDER, Outcome.UNSUCCESSFUL, {"reason": "Desk was busy."})
    with app.state.session_factory() as db:
        job = db.scalar(select(BackgroundJob).where(BackgroundJob.request_id == request_id))
        request = db.get(ServiceRequest, request_id)
        assert job is not None and request is not None
        job.job_status = JobStatus.IN_PROGRESS
        job.attempt_count = 1
        request.callback_status = CallbackStatus.IN_PROGRESS
        db.commit()
    settings.outbound_worker_enabled = False
    dialer = FakeDialer()
    app.state.outbound_dialer = dialer
    with TestClient(app):
        pass
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.FAILED
    assert request.outcome == Outcome.UNSUCCESSFUL
    assert dialer.calls == []


def test_worker_dials_only_the_customer(flow) -> None:
    _client, dialer, _intake, _outbound = flow
    _store_completed(ScenarioType.ITEM_AVAILABILITY, Outcome.CONFIRMED, CONFIRMED[4][4])
    settings = app.state.settings
    settings.outbound_poll_seconds = 0.05

    async def _run() -> None:
        worker = OutboundWorker(
            settings=settings,
            factory=app.state.session_factory,
            dialer_provider=lambda: app.state.outbound_dialer,
        )
        task = asyncio.create_task(worker.run())
        for _ in range(40):
            if dialer.calls:
                break
            await asyncio.sleep(0.05)
        await worker.stop()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(_run())
    assert len(dialer.calls) == 1
    assert dialer.calls[0]["to"] == CUSTOMER
    assert dialer.calls[0]["machine_detection"] == "DetectMessageEnd"


def test_twilio_dialer_passes_machine_detection_and_does_not_record(monkeypatch: pytest.MonkeyPatch) -> None:
    created: dict[str, object] = {}
    settings = app.state.settings
    previous_sid = settings.twilio_account_sid
    settings.twilio_account_sid = "ACaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    class _Call:
        sid = "CA" + "ab" * 16

    class _Calls:
        def create(self, **kwargs: object) -> _Call:
            created.update(kwargs)
            return _Call()

    class _Client:
        def __init__(self, *_args: object) -> None:
            self.calls = _Calls()

    monkeypatch.setattr("app.voice.dialer.Client", _Client)
    try:
        dialer = TwilioDialer(settings)
        sid = dialer.place_call(
            to=CUSTOMER,
            from_number=TWILIO_FROM,
            twiml_url="https://speakease.example.com/twilio/voice/callback",
            status_callback_url="https://speakease.example.com/twilio/voice/callback/status",
            timeout_seconds=20,
            time_limit_seconds=60,
            machine_detection="DetectMessageEnd",
        )
        assert sid.startswith("CA")
        assert created["to"] == CUSTOMER
        assert created["machine_detection"] == "DetectMessageEnd"
        assert created["async_amd"] is False
        assert created["record"] is False
        assert created["time_limit"] == 60
        assert "url" in created
    finally:
        settings.twilio_account_sid = previous_sid


class _Crash(BaseException):
    """Process death after the attempt row is committed and Twilio may have accepted."""


class _CrashDialer:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def place_call(self, **kwargs: object) -> str:
        self.calls.append(dict(kwargs))
        raise _Crash()


def test_callback_crash_reconciles_no_answer_without_a_second_dial(flow) -> None:
    client, _dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.FOOD_ORDER, Outcome.UNSUCCESSFUL, {"reason": "The desk was busy."})
    crashed = _CrashDialer()
    with pytest.raises(_Crash):
        process_next_callback(app.state.settings, app.state.session_factory, crashed)
    assert len(crashed.calls) == 1
    assert _load(request_id).callback_status == CallbackStatus.IN_PROGRESS
    pending = _calls(request_id)
    assert len(pending) == 1
    assert str(pending[0].twilio_call_sid).startswith("PD")

    call_sid = "CA" + "ab" * 16
    form = {"CallSid": call_sid, "CallStatus": "no-answer", "From": TWILIO_FROM, "To": CUSTOMER}
    status_url = str(crashed.calls[0]["status_callback_url"])
    query = urlsplit(status_url).query
    rejected = client.post(
        f"{CALLBACK_STATUS_PATH}?{query}",
        data=form,
        headers={
            "X-Twilio-Signature": _sign(form, f"https://speakease.example.com{CALLBACK_STATUS_PATH}"),
            "X-Forwarded-Proto": "https",
        },
    )
    assert rejected.status_code == 403
    assert str(_calls(request_id)[0].twilio_call_sid).startswith("PD")
    accepted = client.post(
        f"{CALLBACK_STATUS_PATH}?{query}",
        data=form,
        headers={"X-Twilio-Signature": _sign(form, status_url), "X-Forwarded-Proto": "https"},
    )
    assert accepted.status_code == 200
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.FAILED
    assert request.outcome == Outcome.UNSUCCESSFUL
    assert _calls(request_id)[0].twilio_call_sid == call_sid
    assert process_next_callback(app.state.settings, app.state.session_factory, crashed) == "idle"
    assert len(crashed.calls) == 1


def test_callback_restart_with_a_pending_attempt_does_not_redial(flow) -> None:
    _client, dialer, _intake, _outbound = flow
    request_id = _store_completed(ScenarioType.SUPPORT_INQUIRY, Outcome.UNCERTAIN, {"reason": "acceptance unknown"})
    crashed = _CrashDialer()
    with pytest.raises(_Crash):
        process_next_callback(app.state.settings, app.state.session_factory, crashed)
    assert recover_interrupted_callbacks(app.state.session_factory, app.state.settings) == 1
    request = _load(request_id)
    assert request.callback_status == CallbackStatus.FAILED
    assert request.outcome == Outcome.UNCERTAIN
    assert process_next_callback(app.state.settings, app.state.session_factory, dialer) == "idle"
    assert dialer.calls == []
    assert len(crashed.calls) == 1


def test_lookup_attempt_matches_the_unique_param(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    token = "ab" * 16

    class _Call:
        def __init__(self, sid: str, url: str) -> None:
            self.sid = sid
            self.url = url
            self.status_callback = ""

    class _Calls:
        def list(self, **kwargs: object) -> list[_Call]:
            seen.update(kwargs)
            return [
                _Call("CA" + "11" * 16, "https://speakease.example.com/twilio/voice/callback"),
                _Call("CA" + "22" * 16, f"https://speakease.example.com/twilio/voice/callback?attempt={token}"),
            ]

    class _Client:
        def __init__(self, *_args: object) -> None:
            self.calls = _Calls()

    settings = app.state.settings
    previous = settings.twilio_account_sid
    settings.twilio_account_sid = "ACaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    monkeypatch.setattr("app.voice.dialer.Client", _Client)
    try:
        found = TwilioDialer(settings).lookup_attempt(attempt=token, to=CUSTOMER, from_number=TWILIO_FROM)
    finally:
        settings.twilio_account_sid = previous
    assert found == "CA" + "22" * 16
    assert seen["to"] == CUSTOMER
    assert seen["from_"] == TWILIO_FROM
    assert seen["limit"] == 20
