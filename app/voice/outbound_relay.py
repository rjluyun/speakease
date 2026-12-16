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
import re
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
    awaits_confirmation,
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
from app.voice.twiml import OUTBOUND_GREETING
from app.scenarios import registry

logger = logging.getLogger("speakease.outbound")

_BEFORE = "The call ended before the target accepted."
_UNVERIFIED = "The call disconnected before acceptance could be verified."
_DURATION = "The test call reached its time limit before acceptance was verified."
_DURATION_SPEECH = "This test call has reached its time limit, so I'll end it now. Goodbye."
_SILENCE = "The target was silent before accepting."
_SILENCE_SPEECH = "I haven't heard you, so I'll end this test call. Goodbye."
_SILENCE_CHECK = "Are you still there? I still need an explicit confirmation within the approved test details."

# A little slower than typical Chirp speech (~150 words per minute). The
# silence window stays closed at least this long after we send a line, and
# stays closed while Twilio reports agentSpeaking, so playback is not silence.
_PLAYBACK_WORDS_PER_SECOND = 2.4
_PLAYBACK_PAD_SECONDS = 0.3
_SILENCE_POLL_SECONDS = 0.05
_MESSAGE_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
# Info names we may log. The value is never logged: tokensPlayed carries text.
_INFO_NAMES = frozenset({"agentSpeaking", "clientSpeaking", "configUpdated", "tokensPlayed"})


def playback_seconds(text: str) -> float:
    """Conservative spoken duration for one TTS line. Empty text is zero."""
    words = [word for word in text.split() if word]
    if not words:
        return 0.0
    return len(words) / _PLAYBACK_WORDS_PER_SECOND + _PLAYBACK_PAD_SECONDS


def _safe_message_type(message: object) -> str:
    if not isinstance(message, dict):
        return "unknown"
    kind = message.get("type")
    if isinstance(kind, str) and _MESSAGE_TYPE.fullmatch(kind):
        return kind
    return "unknown"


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
    # Twilio agentSpeaking on. Silence does not accumulate while this is set.
    speaker_on: bool = False
    # monotonic time when queued TTS is expected to have finished playing.
    local_quiet_at: float = 0.0
    # When the current target-silence window began. None until playback ends.
    silence_anchor: datetime | None = None
    outcome_fields: dict = field(default_factory=dict)
    # True after the confirmation prompt was the last thing we asked.
    awaiting_confirmation: bool = False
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
        except (TimeoutError, asyncio.TimeoutError, WebSocketDisconnect):
            await self._close(1008)
            return
        except json.JSONDecodeError:
            logger.info("outbound relay message type=unparsed")
            await self._close(1008)
            return
        self._log_incoming(message)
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
        scenario = registry.get(context.scenario)
        opening = opening_speech(scenario, context.payload, context.budget)
        # The opening for a reservation or appointment is the confirmation
        # prompt. A plain yes on the next turn can accept the approved time.
        if awaits_confirmation(opening):
            session.awaiting_confirmation = True
        # Arm before the watcher starts. The greeting and the summary play
        # one after the other; silence begins only after both have had time
        # to finish. speak() does not arm again, or the hold would double.
        self._expect_playback(OUTBOUND_GREETING)
        self._expect_playback(opening)
        silence = asyncio.create_task(self._watch_silence())
        duration = asyncio.create_task(self._watch_duration())
        worker: asyncio.Task | None = None
        try:
            await self.speak(opening, generation=None, arm=False)
            self._system = outbound_system_prompt(scenario)
            self._context = context
            while not session.closed:
                raw = await self.websocket.receive_text()
                if len(raw) > 8000:
                    logger.info("outbound relay message type=oversize")
                    continue
                try:
                    incoming = json.loads(raw)
                except json.JSONDecodeError:
                    logger.info("outbound relay message type=unparsed")
                    continue
                if not isinstance(incoming, dict):
                    logger.info("outbound relay message type=unknown")
                    continue
                self._log_incoming(incoming)
                kind = _safe_message_type(incoming)
                if kind == "info":
                    self._on_info(incoming)
                    continue
                if kind == "error":
                    logger.warning("outbound relay reported an error")
                    self._note_target_activity(end_playback=False)
                    continue
                if kind == "interrupt":
                    self._note_target_activity(end_playback=True)
                    session.generation += 1
                    continue
                if kind == "dtmf":
                    self._note_target_activity(end_playback=True)
                    continue
                if kind == "prompt":
                    spoken = incoming.get("voicePrompt")
                    text = spoken if isinstance(spoken, str) else ""
                    partial = incoming.get("last") is False
                    self._note_target_activity(end_playback=not partial)
                    if partial:
                        continue
                    session.generation += 1
                    generation = session.generation
                    worker = asyncio.create_task(self._respond(text, generation))
                    continue
                self._note_target_activity(end_playback=False)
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
                    awaiting_confirmation=session.awaiting_confirmation,
                )
                if decision.slots is not None:
                    session.outcome_fields = dict(decision.slots)
                session.awaiting_confirmation = decision.awaiting_confirmation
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

    def _expect_playback(self, text: str) -> None:
        """Hold the silence window until this line has had time to play.

        Lines queue behind audio already armed, matching preemptible false.
        """
        session = self.session
        if session is None:
            return
        duration = playback_seconds(text)
        if duration <= 0:
            return
        now = time.monotonic()
        base = now if session.local_quiet_at <= now else session.local_quiet_at
        session.local_quiet_at = base + duration
        session.silence_anchor = None

    def _agent_is_speaking(self, session: OutboundSession) -> bool:
        if session.speaker_on:
            return True
        return time.monotonic() < session.local_quiet_at

    def _note_target_activity(self, *, end_playback: bool) -> None:
        """The target did something. That is not silence.

        A finished turn or a barge-in stops our playback hold so the next
        silence window starts from their action. A partial does not: the
        agent may still be talking, and the window starts when that ends.
        """
        session = self.session
        assert session is not None
        now = clock.utcnow()
        session.last_activity = now
        if end_playback:
            session.speaker_on = False
            session.local_quiet_at = time.monotonic()
            session.silence_anchor = now
            return
        session.silence_anchor = None

    def _on_info(self, incoming: dict) -> None:
        name = incoming.get("name")
        value = incoming.get("value")
        if name == "agentSpeaking" and value in {"on", "off"}:
            session = self.session
            assert session is not None
            session.speaker_on = value == "on"
            if session.speaker_on:
                session.silence_anchor = None
            return
        if name == "clientSpeaking" and value in {"on", "off"}:
            # Audible target audio is not silence. Leave agent playback alone
            # so a backchannel during the intro does not start the window.
            self._note_target_activity(end_playback=False)

    def _log_incoming(self, message: object) -> None:
        """Log the relay message type only. Never the body, token, or phones."""
        kind = _safe_message_type(message)
        name = message.get("name") if isinstance(message, dict) else None
        if kind == "info" and isinstance(name, str) and name in _INFO_NAMES:
            logger.info("outbound relay message type=%s name=%s", kind, name)
            return
        logger.info("outbound relay message type=%s", kind)

    async def _watch_silence(self) -> None:
        session = self.session
        assert session is not None
        while not session.closed:
            if session.closed or session.finalized:
                return
            if self._agent_is_speaking(session):
                session.silence_anchor = None
                remaining = session.local_quiet_at - time.monotonic()
                if session.speaker_on:
                    pause = _SILENCE_POLL_SECONDS
                else:
                    pause = max(0.01, min(_SILENCE_POLL_SECONDS, remaining))
                await asyncio.sleep(pause)
                continue
            if session.silence_anchor is None:
                session.silence_anchor = clock.utcnow()
            timeout = float(self.settings.inbound_silence_seconds)
            idle = (clock.utcnow() - session.silence_anchor).total_seconds()
            if idle + 0.01 < timeout:
                await asyncio.sleep(min(_SILENCE_POLL_SECONDS, max(0.01, timeout - idle)))
                continue
            if self._agent_is_speaking(session) or session.closed or session.finalized:
                continue
            if session.silence_anchor is None:
                continue
            idle = (clock.utcnow() - session.silence_anchor).total_seconds()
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
            session.silence_anchor = None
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

    async def speak(self, text: str, *, generation: int | None, arm: bool = True) -> None:
        session = self.session
        words = [word for word in text.split(" ") if word]
        if not words:
            return
        if arm:
            self._expect_playback(text)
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
