"""Signature URL reconstruction and per-call WebSocket tokens."""

from __future__ import annotations

import json
from datetime import timedelta

from twilio.request_validator import RequestValidator

from app import clock
from app.voice.llm import ModelTurnParser
from app.voice.security import (
    INBOUND_TOKEN_PURPOSE,
    OUTBOUND_TOKEN_PURPOSE,
    issue_call_token,
    reconstruct_public_url,
    verify_call_token,
)
from app.voice.twiml import INBOUND_ACTION_PATH, conversation_relay_twiml

SECRET = "test-auth-token"
SID = "CA" + "ab" * 16


def test_public_base_url_replaces_the_internal_http_origin() -> None:
    url = reconstruct_public_url(
        public_base_url="https://speakease.example.com",
        path="/twilio/voice/inbound",
        query="",
        forwarded_proto="http",
        forwarded_host="speakease-internal",
        host="testserver",
    )
    assert url == "https://speakease.example.com/twilio/voice/inbound"


def test_forwarded_proto_upgrades_https_for_the_same_host() -> None:
    upgraded = reconstruct_public_url(
        public_base_url="http://speakease.example.com",
        path="/twilio/voice/inbound",
        query="attempt=1",
        forwarded_proto="https",
        forwarded_host=None,
        host="speakease.example.com",
    )
    assert upgraded == "https://speakease.example.com/twilio/voice/inbound?attempt=1"
    ignored = reconstruct_public_url(
        public_base_url="https://speakease.example.com",
        path="/twilio/voice/inbound",
        query="",
        forwarded_proto="https",
        forwarded_host="attacker.example",
        host="attacker.example",
    )
    assert ignored == "https://speakease.example.com/twilio/voice/inbound"


def test_missing_base_url_uses_forwarded_proto_and_host() -> None:
    url = reconstruct_public_url(
        public_base_url="",
        path="/twilio/voice/inbound",
        query="",
        forwarded_proto="https",
        forwarded_host="speakease.example.com",
        host="internal",
    )
    assert url == "https://speakease.example.com/twilio/voice/inbound"


def test_token_is_bound_to_call_sid_and_expires() -> None:
    token = issue_call_token(SID, SECRET, ttl_seconds=120)
    assert verify_call_token(token, SID, SECRET) is True
    assert verify_call_token(token, "CA" + "cd" * 16, SECRET) is False
    assert verify_call_token(token, SID, "other-secret") is False
    assert verify_call_token("not-a-token", SID, SECRET) is False
    expired = issue_call_token(SID, SECRET, ttl_seconds=30, now=clock.utcnow() - timedelta(seconds=120))
    assert verify_call_token(expired, SID, SECRET) is False


def test_consumed_token_cannot_be_replayed_and_wrong_leg_is_rejected() -> None:
    token = issue_call_token(SID, SECRET, ttl_seconds=120, purpose=INBOUND_TOKEN_PURPOSE)
    outbound = issue_call_token(SID, SECRET, ttl_seconds=120, purpose=OUTBOUND_TOKEN_PURPOSE)
    assert verify_call_token(outbound, SID, SECRET, purpose=INBOUND_TOKEN_PURPOSE, consume=True) is False
    assert verify_call_token(token, SID, SECRET, purpose=OUTBOUND_TOKEN_PURPOSE, consume=True) is False
    assert verify_call_token(token, SID, SECRET, consume=True) is True
    assert verify_call_token(token, SID, SECRET, consume=True) is False
    assert verify_call_token(token, SID, SECRET) is False
    assert verify_call_token(outbound, SID, SECRET, purpose=OUTBOUND_TOKEN_PURPOSE, consume=True) is True


def test_twiml_puts_the_token_in_a_parameter_not_the_url() -> None:
    token = issue_call_token(SID, SECRET, ttl_seconds=120)
    xml = conversation_relay_twiml(public_base_url="https://speakease.example.com", token=token)
    url = xml.split('url="', 1)[1].split('"', 1)[0]
    assert url == "wss://speakease.example.com/twilio/conversation-relay"
    assert token not in url
    assert "?" not in url
    action = "https://speakease.example.com" + INBOUND_ACTION_PATH
    assert f'action="{action}"' in xml
    assert 'method="POST"' in xml
    assert f'name="callToken" value="{token}"' in xml
    assert "AI research prototype" in xml
    assert "simulated test call" in xml


def test_model_parser_keeps_json_out_of_the_spoken_line() -> None:
    parser = ModelTurnParser()
    raw = 'SAY: A large pepperoni.\n---\n{"scenario":"FOOD_ORDER","fields":{"size":"LARGE"}}'
    heard = None
    for index in range(0, len(raw), 5):
        ready = parser.add(raw[index : index + 5])
        if ready:
            heard = ready
    assert heard == "A large pepperoni."
    assert parser.payload()["scenario"] == "FOOD_ORDER"
    assert parser.payload()["fields"]["size"] == "LARGE"
    assert "FOOD_ORDER" not in parser.say_text()
    assert json.loads(json.dumps(parser.payload()))["fields"]["size"] == "LARGE"


def test_request_validator_signs_the_public_url() -> None:
    params = {"CallSid": SID, "From": "+15555550123"}
    url = "https://speakease.example.com/twilio/voice/inbound"
    validator = RequestValidator(SECRET)
    signature = validator.compute_signature(url, params)
    assert validator.validate(url, params, signature) is True
    assert validator.validate("http://testserver/twilio/voice/inbound", params, signature) is False
