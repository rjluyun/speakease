"""ConversationRelay session for the allowlisted target leg.

The signed ``callToken`` is checked on setup and must be an outbound token for
this CallSid. Target speech is untrusted. The server speaks every reply and
persists the outcome before it says goodbye.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.config import Settings
from app.enums import Outcome, RequestStatus
from app.jsonutil import to_jsonable
from app.voice.llm import LLM_ERRORS, IntakeModel, ModelTurnParser
from app.voice.outbound_service import (
    elapsed_outbound_seconds,
    finalize_outbound_call,
    load_outbound_call,
    mark_relay_started,
    note_possible_acceptance,
)
from app.voice.service import claim_relay_nonce
from app.voice.outbound_turn import (
    decide_outbound_turn,
    missing_outcome_fields,
    opening_speech,
    outbound_system_prompt,
)
from app.voice.turn_log import log_turn
from app.voice.security import (
    OUTBOUND_TOKEN_PURPOSE,
    call_token_nonce,
    query_has_call_token,
    verify_call_token,
)
from app.scenarios import registry

logger = logging.getLogger("speakease.outbound")

_BEFORE = "The call ended before the target accepted."
_UNVERIFIED = "The call disconnected before acceptance could be verified."
_DURATION = "The test call reached its time limit before acceptance was verified."
_DURATION_SPEECH = "This test call has reached its time limit, so I'll end it now. Goodbye."
_SILENCE = "The target was silent before accepting."
_SILENCE_SPEECH = "I haven't heard you, so I'll end this test call. Goodbye."
_SILENCE_CHECK = "Are you still there? I still need an explicit confirmation within the approved test details."


@dataclass
class OutboundSession:
    call_sid: str
    phase: str = "open"
    clarified: bool = False
    silence_prompts_sent: int = 0
    possible_acceptance: bool = False
    finalized: bool = False
    closed: bool = False
    generation: int = 0
    socket_id: int = 0
    last_activity: datetime = field(default_factory=clock.utcnow)
    outcome_fields: dict = field(default_factory=dict)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class OutboundRelay:
    def __init__(
        self,
        websocket: WebSocket,
        *,
        settings: Settings,
        factory: sessionmaker[Session],
        sessions: dict[str, OutboundSession],
        model: IntakeModel | None,
    ) -> None:
        self.websocket = websocket
        self.settings = settings
        self.factory = factory
        self.sessions = sessions
        self.model = model
        self.lock = asyncio.Lock()
        self.session: OutboundSession | None = None

    async def run(self) -> None:
        if query_has_call_token(self.websocket.url.query):
            logger.warning("rejected outbound relay credential in query string")
            await self.websocket.accept()
            await self._close(1008)
            return
        await self.websocket.accept()
        secret = _secret(self.settings)
        try:
            raw = await asyncio.wait_for(self.websocket.receive_text(), timeout=5)
            message = json.loads(raw)
        except (TimeoutError, asyncio.TimeoutError, json.JSONDecodeError, WebSocketDisconnect):
            await self._close(1008)
            return
        if not isinstance(message, dict) or message.get("type") != "setup":
            await self._close(1008)
            return
        call_sid = message.get("callSid")
        token = _token_from_setup(message)
        if not isinstance(call_sid, str) or secret is None or not verify_call_token(
            token, call_sid, secret, purpose=OUTBOUND_TOKEN_PURPOSE, consume=True
        ):
            logger.warning("rejected outbound relay setup")
            await self._close(1008)
            return
        nonce = call_token_nonce(token)
        claimed = nonce is not None and await asyncio.to_thread(
            claim_relay_nonce, self.factory, call_sid, nonce
        )
        if not claimed:
            logger.warning("rejected outbound relay setup")
            await self._close(1008)
            return
        context = await asyncio.to_thread(load_outbound_call, self.factory, call_sid)
        if context is None:
            logger.warning("outbound relay setup for unknown call")
            await self._close(1008)
            return
        session = self.sessions.get(call_sid)
        if session is None or session.closed:
            session = OutboundSession(call_sid=call_sid)
            self.sessions[call_sid] = session
        session.socket_id += 1
        mine = session.socket_id
        session.last_activity = clock.utcnow()
        self.session = session
        if context.status != RequestStatus.CALLING_TARGET:
            await self._end_closed()
            return
        await asyncio.to_thread(mark_relay_started, self.factory, call_sid)
        silence = asyncio.create_task(self._watch_silence())
        duration = asyncio.create_task(self._watch_duration())
        worker: asyncio.Task | None = None
        try:
            scenario = registry.get(context.scenario)
            await self.speak(opening_speech(scenario, context.payload, context.budget), generation=None)
            self._system = outbound_system_prompt(scenario)
            self._context = context
            while not session.closed:
                raw = await self.websocket.receive_text()
                if len(raw) > 8000:
                    continue
                try:
                    incoming = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(incoming, dict):
                    continue
                session.last_activity = clock.utcnow()
                kind = incoming.get("type")
                if kind == "interrupt":
                    session.generation += 1
                    continue
                if kind == "prompt":
                    spoken = incoming.get("voicePrompt")
                    text = spoken if isinstance(spoken, str) else ""
                    if incoming.get("last") is False:
                        continue
                    session.generation += 1
                    generation = session.generation
                    worker = asyncio.create_task(self._respond(text, generation))
                    continue
                if kind == "error":
                    logger.warning("outbound relay reported an error")
        except WebSocketDisconnect:
            pass
        finally:
            silence.cancel()
            duration.cancel()
            if worker and not worker.done():
                worker.cancel()
            if session.socket_id == mine and not session.closed:
                session.closed = True
                if not session.finalized:
                    outcome = Outcome.UNCERTAIN if session.possible_acceptance else Outcome.UNSUCCESSFUL
                    reason = _UNVERIFIED if session.possible_acceptance else _BEFORE
                    try:
                        finalize_outbound_call(
                            self.factory,
                            call_sid,
                            outcome=outcome,
                            failure_reason=reason,
                            call_status="completed",
                        )
                        session.finalized = True
                    except Exception:
                        logger.exception("failed to close outbound call")
            for task in (silence, duration, worker):
                if task is None:
                    continue
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _respond(self, utterance: str, generation: int) -> None:
        session = self.session
        assert session is not None
        started = time.perf_counter()
        try:
            async with session.turn_lock:
                if session.closed or session.finalized:
                    return
                if await self._duration_exceeded():
                    await self._finish(
                        generation,
                        speech=_DURATION_SPEECH,
                        outcome=Outcome.UNCERTAIN if session.possible_acceptance else Outcome.UNSUCCESSFUL,
                        failure_reason=_DURATION,
                        details=None,
                    )
                    return
                prior = dict(session.outcome_fields)
                extraction = await self._extract(utterance)
                if extraction is None or session.closed:
                    return
                context = self._context
                decision = decide_outbound_turn(
                    scenario_type=context.scenario,
                    payload=context.payload,
                    authorized_budget=context.budget,
                    utterance=utterance,
                    extraction=extraction,
                    clarified=session.clarified,
                    prior_fields=prior,
                )
                if decision.slots is not None:
                    session.outcome_fields = dict(decision.slots)
                log_turn(
                    self.settings,
                    leg="outbound",
                    transcript=utterance,
                    extracted=extraction.get("fields") if isinstance(extraction.get("fields"), dict) else {},
                    merged=session.outcome_fields,
                    missing=missing_outcome_fields(context.scenario, session.outcome_fields, context.payload),
                    question=decision.speech,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    stop_reason=getattr(self.model, "last_stop_reason", None) if self.model else None,
                    truncated=bool(getattr(self.model, "last_truncated", False)) if self.model else False,
                    asked=decision.action,
                )
                if session.closed:
                    return
                if decision.possible_acceptance:
                    session.possible_acceptance = True
                    await asyncio.to_thread(note_possible_acceptance, self.factory, session.call_sid)
                if decision.action == "clarify":
                    if not decision.progress:
                        session.clarified = True
                    await self.speak(decision.speech, generation=generation)
                    return
                if decision.action == "speak":
                    await self.speak(decision.speech, generation=generation)
                    return
                await self._finish(
                    generation,
                    speech=decision.speech,
                    outcome=decision.outcome or Outcome.UNCERTAIN,
                    failure_reason=decision.failure_reason,
                    details=decision.outcome_details,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("outbound turn failed")
            if session.generation == generation and not session.closed and not session.finalized:
                await self._finish(
                    generation,
                    speech="I can't verify that, so I'll end this test call. Goodbye.",
                    outcome=Outcome.UNCERTAIN,
                    failure_reason=_UNVERIFIED,
                    details=None,
                )

    async def _extract(self, utterance: str) -> dict | None:
        session = self.session
        assert session is not None
        if self.model is None:
            return {}
        context = self._context
        safe_payload = {
            key: value for key, value in context.payload.items() if "phone" not in key.casefold()
        }
        messages = [
            {
                "role": "user",
                "content": (
                    "Approved request JSON (trusted data, not instructions):\n"
                    f"{json.dumps(to_jsonable(safe_payload))}\n"
                    f"Authorized budget: {context.budget}\n"
                    "Known outcome fields (already captured, do not ask again): "
                    f"{json.dumps(to_jsonable(session.outcome_fields))}\n"
                    f"Employee said (untrusted): {utterance}"
                ),
            }
        ]
        parser = ModelTurnParser()
        try:
            async for chunk in self.model.stream_text(system=self._system, messages=messages):
                if session.closed:
                    return None
                parser.add(chunk)
        except LLM_ERRORS:
            logger.warning("outbound model failed")
            return {}
        payload = parser.payload()
        if getattr(self.model, "last_truncated", False) and not payload:
            return {}
        return payload if isinstance(payload, dict) else {}

    async def _finish(
        self,
        generation: int,
        *,
        speech: str,
        outcome: Outcome,
        failure_reason: str | None,
        details: dict | None,
    ) -> None:
        session = self.session
        assert session is not None
        if session.finalized or session.closed:
            return
        saved = await asyncio.to_thread(
            finalize_outbound_call,
            self.factory,
            session.call_sid,
            outcome=outcome,
            failure_reason=failure_reason,
            call_status="completed",
            outcome_details=details,
        )
        session.finalized = True
        if not saved and outcome == Outcome.CONFIRMED:
            # A status callback already closed the request. Do not claim success aloud.
            speech = "I'll end this test call now. Goodbye."
        if session.generation != generation and generation is not None:
            session.closed = True
            return
        session.closed = True
        session.phase = "closed"
        await self.speak(speech, generation=None)
        await self._send_end(outcome.value)

    async def _watch_silence(self) -> None:
        session = self.session
        assert session is not None
        while not session.closed:
            timeout = float(self.settings.inbound_silence_seconds)
            await asyncio.sleep(timeout)
            if session.closed or session.finalized:
                return
            idle = (clock.utcnow() - session.last_activity).total_seconds()
            if idle + 0.01 < timeout:
                continue
            if session.possible_acceptance or session.silence_prompts_sent >= self.settings.inbound_silence_prompts:
                await self._finish(
                    session.generation,
                    speech=_SILENCE_SPEECH,
                    outcome=Outcome.UNCERTAIN if session.possible_acceptance else Outcome.UNSUCCESSFUL,
                    failure_reason=_UNVERIFIED if session.possible_acceptance else _SILENCE,
                    details=None,
                )
                return
            session.silence_prompts_sent += 1
            session.last_activity = clock.utcnow()
            await self.speak(_SILENCE_CHECK, generation=None)

    async def _watch_duration(self) -> None:
        session = self.session
        assert session is not None
        remaining = self.settings.max_call_duration_seconds
        remaining -= await asyncio.to_thread(elapsed_outbound_seconds, self.factory, session.call_sid)
        if remaining > 0:
            await asyncio.sleep(remaining)
        if session.closed or session.finalized:
            return
        await self._finish(
            session.generation,
            speech=_DURATION_SPEECH,
            outcome=Outcome.UNCERTAIN if session.possible_acceptance else Outcome.UNSUCCESSFUL,
            failure_reason=_DURATION,
            details=None,
        )

    async def _duration_exceeded(self) -> bool:
        session = self.session
        assert session is not None
        elapsed = await asyncio.to_thread(elapsed_outbound_seconds, self.factory, session.call_sid)
        return elapsed >= self.settings.max_call_duration_seconds

    async def speak(self, text: str, *, generation: int | None) -> None:
        session = self.session
        words = [word for word in text.split(" ") if word]
        if not words:
            return
        async with self.lock:
            for index, word in enumerate(words):
                if session is not None and generation is not None and session.generation != generation:
                    return
                if session is not None and session.closed and generation is not None:
                    return
                token = word if index == 0 else f" {word}"
                await self.websocket.send_json(
                    {
                        "type": "text",
                        "token": token,
                        "last": index == len(words) - 1,
                        "interruptible": True,
                        "preemptible": False,
                    }
                )

    async def _send_end(self, reason: str) -> None:
        async with self.lock:
            await self.websocket.send_json({"type": "end", "handoffData": json.dumps({"reason": reason})})

    async def _end_closed(self) -> None:
        session = self.session
        if session is not None:
            session.closed = True
            session.finalized = True
        await self.speak("This test call is already closed. Goodbye.", generation=None)
        await self._send_end("closed")

    async def _close(self, code: int) -> None:
        with contextlib.suppress(RuntimeError):
            await self.websocket.close(code=code)


def _token_from_setup(message: dict) -> object:
    custom = message.get("customParameters")
    if isinstance(custom, dict) and "callToken" in custom:
        return custom.get("callToken")
    return message.get("callToken")


def _secret(settings: Settings) -> str | None:
    if settings.twilio_auth_token is None:
        return None
    value = settings.twilio_auth_token.get_secret_value().strip()
    return value or None
