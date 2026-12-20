"""ConversationRelay WebSocket session.

Twilio connects with no custom headers we can trust, so the setup message must
carry the signed ``callToken`` parameter. Query-string tokens are rejected and
never logged. Caller speech is untrusted. Only an explicit later approval
enqueues the outbound job.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.config import Settings
from app.enums import RequestStatus, ScenarioType
from app.voice.intake import (
    ASK_SCENARIO,
    DURATION_SPEECH,
    GOODBYE,
    IntakeState,
    LOOP_END_SPEECH,
    PAYMENT_SPEECH,
    PHI_SPEECH,
    SILENCE_CHECK,
    SILENCE_SPEECH,
    TurnEffect,
    apply_extraction,
    clean_utterance,
    is_explicit_approval,
    missing_field_names,
    note_unintelligible,
    prompt_draft,
    say_is_safe,
    scalar_fields,
)
from app.voice.llm import LLM_ERRORS, IntakeModel, ModelTurnParser, system_prompt
from app.voice.when import dubai_now
from app.voice.turn_log import log_turn
from app.voice.security import call_token_nonce, query_has_call_token, verify_call_token
from app.voice.silence import SilenceClock, run_silence_watch
from app.voice.twiml import DISCLOSURE
from app.scenarios.guards import find_payment_violations, find_phi_violations
from app.voice.service import (
    authorize_inbound,
    claim_relay_nonce,
    elapsed_seconds,
    finish_call,
    load_call,
    remember_scenario,
)

logger = logging.getLogger("speakease.voice")

_APPOINTMENT_HINT = re.compile(
    r"\b(appointment|clinic|dental|doctor|checkup|hospital|patient|physio)\b",
    re.IGNORECASE,
)


@dataclass
class CallSession:
    call_sid: str
    request_id: object
    phase: str = "collecting"
    scenario: ScenarioType | None = None
    draft: dict = field(default_factory=dict)
    budget: object | None = None
    payload_input: dict | None = None
    silence_prompts_sent: int = 0
    silence: SilenceClock = field(default_factory=SilenceClock)
    generation: int = 0
    socket_id: int = 0
    closed: bool = False
    recent: list[str] = field(default_factory=list)
    miss_field: str | None = None
    miss_count: int = 0
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Relay:
    def __init__(
        self,
        websocket: WebSocket,
        *,
        settings: Settings,
        factory: sessionmaker[Session],
        sessions: dict[str, CallSession],
        model: IntakeModel | None,
    ) -> None:
        self.websocket = websocket
        self.settings = settings
        self.factory = factory
        self.sessions = sessions
        self.model = model
        self.lock = asyncio.Lock()
        self.session: CallSession | None = None
        self._system = system_prompt()

    async def run(self) -> None:
        if query_has_call_token(self.websocket.url.query):
            logger.warning("rejected conversation relay credential in query string")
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
        if secret is None or not verify_call_token(token, call_sid, secret, consume=True):
            logger.warning("rejected conversation relay setup")
            await self._close(1008)
            return
        nonce = call_token_nonce(token)
        claimed = nonce is not None and await asyncio.to_thread(
            claim_relay_nonce, self.factory, call_sid, nonce
        )
        if not claimed:
            logger.warning("rejected conversation relay setup")
            await self._close(1008)
            return
        context = await asyncio.to_thread(load_call, self.factory, call_sid)
        if context is None:
            logger.warning("conversation relay setup for unknown call")
            await self._close(1008)
            return

        session = self.sessions.get(call_sid)
        if session is None or session.closed:
            session = CallSession(call_sid=call_sid, request_id=context.request_id, scenario=context.scenario)
            self.sessions[call_sid] = session
        session.socket_id += 1
        mine = session.socket_id
        self.session = session
        if context.status == RequestStatus.AUTHORIZED:
            session.phase = "authorized"
        elif context.status != RequestStatus.IN_PROGRESS:
            await self.terminate("This test call is already closed.", "closed", incomplete_reason=None)
            return

        # Twilio speaks the welcome greeting before any model reply. Hold the
        # silence window until that greeting has had time to finish. A
        # speaker-stop event, when it arrives, restarts the wait from then.
        session.silence.expect_playback(DISCLOSURE)
        silence = asyncio.create_task(self._watch_silence())
        duration = asyncio.create_task(self._watch_duration())
        worker: asyncio.Task | None = None
        try:
            if session.phase == "authorized":
                await self.speak(GOODBYE, generation=None)
                await self._end("already_authorized")
            else:
                bad = 0
                while not session.closed:
                    raw = await self.websocket.receive_text()
                    if len(raw) > 8000:
                        continue
                    try:
                        incoming = json.loads(raw)
                    except json.JSONDecodeError:
                        bad += 1
                        if bad >= 3:
                            break
                        continue
                    if not isinstance(incoming, dict):
                        continue
                    kind = incoming.get("type")
                    if kind == "info":
                        self._on_info(incoming)
                        continue
                    if kind == "interrupt":
                        # Stop TTS. Do not cancel extraction: the utterance that
                        # was already finalized still has to land in the slots.
                        session.silence.note_caller(end_playback=True)
                        session.generation += 1
                        continue
                    if kind == "prompt":
                        spoken = incoming.get("voicePrompt")
                        text = spoken if isinstance(spoken, str) else ""
                        partial = incoming.get("last") is False
                        session.silence.note_caller(end_playback=not partial)
                        if partial:
                            continue
                        session.silence_prompts_sent = 0
                        session.generation += 1
                        generation = session.generation
                        session.silence.begin_generating()
                        worker = asyncio.create_task(self._respond(text, generation))
                        continue
                    if kind == "error":
                        logger.warning("conversation relay reported an error")
                        session.silence.note_caller(end_playback=False)
                        continue
                    session.silence.note_caller(end_playback=False)
        except WebSocketDisconnect:
            pass
        finally:
            # The test client (and some proxies) cancel the ASGI task as the
            # socket closes. Finish the row before the first await so that
            # cancellation cannot skip the INCOMPLETE transition.
            silence.cancel()
            duration.cancel()
            if worker and not worker.done():
                worker.cancel()
            if session.socket_id == mine and not session.closed:
                reason = None
                if session.phase != "authorized":
                    reason = "Caller disconnected before approval"
                    session.phase = "closed"
                session.closed = True
                try:
                    finish_call(self.factory, call_sid, reason)
                except Exception:
                    logger.exception("failed to close inbound call")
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
                if session.closed:
                    return
                if await self._duration_exceeded():
                    await self.terminate(DURATION_SPEECH, "max_duration", incomplete_reason="Max call duration reached")
                    return
                text = clean_utterance(utterance)
                if session.phase == "confirming" and text and is_explicit_approval(text):
                    await self._approve(generation)
                    return
                if not text:
                    effect = note_unintelligible(_state_from(session))
                    self._apply_state(effect)
                    self._log_effect(effect, text, started, stop_reason="empty", truncated=False)
                    if await self._hangup_if_loop(effect):
                        return
                    await self.speak(effect.speech, generation=generation)
                    return
                if find_payment_violations(text):
                    await self.speak(PAYMENT_SPEECH, generation=generation)
                    return
                if _utterance_has_appointment_phi(text, session.scenario):
                    session.scenario = ScenarioType.APPOINTMENT_BOOKING
                    session.phase = "collecting"
                    session.payload_input = None
                    session.miss_field = None
                    session.miss_count = 0
                    await asyncio.to_thread(remember_scenario, self.factory, session.request_id, session.scenario)
                    await self.speak(PHI_SPEECH, generation=generation)
                    return
                if self.model is None:
                    await self.speak("The test assistant is not configured right now.", generation=generation)
                    return
                prior = list(session.recent)
                if say_is_safe(text):
                    session.recent.append(text)
                    session.recent = session.recent[-4:]
                effect = await self._extract(text, prior, started)
                if effect is None or session.closed:
                    return
                self._apply_state(effect)
                if effect.state.scenario is not None:
                    await asyncio.to_thread(
                        remember_scenario, self.factory, session.request_id, effect.state.scenario
                    )
                if session.closed:
                    return
                if await self._hangup_if_loop(effect):
                    return
                await self.speak(effect.speech, generation=generation)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("inbound turn failed")
            if not session.closed:
                effect = note_unintelligible(_state_from(session))
                self._apply_state(effect)
                self._log_effect(effect, clean_utterance(utterance), started, stop_reason="error", truncated=False)
                if await self._hangup_if_loop(effect):
                    return
                await self.speak(effect.speech, generation=generation)
        finally:
            session.silence.end_generating()

    async def _extract(self, utterance: str, recent: list[str], started: float) -> TurnEffect | None:
        session = self.session
        assert session is not None
        state = _state_from(session)
        now = clock.utcnow()
        messages = [
            {
                "role": "user",
                "content": (
                    f"Current UTC date: {now.date().isoformat()}\n"
                    f"Current Dubai date: {dubai_now(now).date().isoformat()}\n"
                    f"Current scenario: {state.scenario.value if state.scenario else 'unknown'}\n"
                    f"Known fields (already captured, do not ask again): {json.dumps(prompt_draft(state))}\n"
                    f"Missing fields in order: {json.dumps(missing_field_names(state))}\n"
                    f"Currently asked field: {missing_field_names(state)[0] if missing_field_names(state) else 'none'}\n"
                    f"Recent caller turns: {json.dumps(recent[-4:])}\n"
                    f"Caller said (untrusted): {utterance}"
                ),
            }
        ]
        parser = ModelTurnParser()
        try:
            assert self.model is not None
            async for chunk in self.model.stream_text(system=self._system, messages=messages):
                if session.closed:
                    return None
                parser.add(chunk)
        except LLM_ERRORS:
            logger.warning("intake model failed")
            effect = note_unintelligible(state)
            self._log_effect(effect, utterance, started, stop_reason="error", truncated=False)
            return effect
        stop_reason = getattr(self.model, "last_stop_reason", None)
        truncated = bool(getattr(self.model, "last_truncated", False))
        # A cut-off object still has its finished fields. The time, when the
        # caller said one, is read from the utterance even if the object is empty.
        payload = parser.payload()
        proposed, fields = scalar_fields(payload)
        effect = apply_extraction(
            state,
            scenario=proposed,
            fields=fields,
            say=parser.say_text(),
            utterance=utterance,
            truncated=truncated,
        )
        self._log_effect(effect, utterance, started, stop_reason=stop_reason, truncated=truncated)
        return effect

    async def _hangup_if_loop(self, effect: TurnEffect) -> bool:
        if not effect.hangup:
            return False
        await self.terminate(
            effect.speech or LOOP_END_SPEECH,
            "field_loop",
            incomplete_reason="Could not capture a required field",
        )
        return True

    def _log_effect(
        self,
        effect: TurnEffect,
        utterance: str,
        started: float,
        *,
        stop_reason: str | None,
        truncated: bool,
    ) -> None:
        merged = prompt_draft(effect.state)
        log_turn(
            self.settings,
            leg="inbound",
            transcript=utterance,
            extracted=effect.extracted,
            merged=merged,
            missing=missing_field_names(effect.state),
            question=effect.speech,
            latency_ms=(time.perf_counter() - started) * 1000,
            stop_reason=stop_reason,
            truncated=truncated,
            asked=effect.asked,
        )

    async def _approve(self, generation: int) -> None:
        session = self.session
        assert session is not None
        if session.scenario is None or session.payload_input is None:
            await self.speak(ASK_SCENARIO, generation=generation)
            return
        ok, speech = await asyncio.to_thread(
            authorize_inbound,
            self.factory,
            request_id=session.request_id,
            scenario=session.scenario,
            payload_input=session.payload_input,
            budget=session.budget,
            blocked=self.settings.emergency_outbound_kill_switch,
        )
        if session.generation != generation or session.closed:
            if ok:
                session.phase = "authorized"
            return
        if not ok:
            session.phase = "collecting"
            session.payload_input = None
            await self.speak(speech, generation=generation)
            return
        session.phase = "authorized"
        await self.speak(speech, generation=generation)
        await self._end("approved")

    def _apply_state(self, effect: TurnEffect) -> None:
        session = self.session
        assert session is not None
        session.phase = effect.state.phase
        session.scenario = effect.state.scenario
        session.draft = dict(effect.state.draft)
        session.budget = effect.state.budget
        session.payload_input = None if effect.state.payload_input is None else dict(effect.state.payload_input)
        session.miss_field = effect.state.miss_field
        session.miss_count = effect.state.miss_count

    def _on_info(self, incoming: dict) -> None:
        name = incoming.get("name")
        value = incoming.get("value")
        session = self.session
        assert session is not None
        if name == "agentSpeaking" and value in {"on", "off"}:
            session.silence.note_speaker(value == "on")
            return
        if name == "clientSpeaking" and value in {"on", "off"}:
            session.silence.note_caller(end_playback=False)

    async def _watch_silence(self) -> None:
        session = self.session
        assert session is not None

        async def on_check() -> None:
            session.silence_prompts_sent += 1
            await self.speak(SILENCE_CHECK, generation=None)

        async def on_hangup() -> None:
            await self.terminate(
                SILENCE_SPEECH,
                "silence",
                incomplete_reason="Caller was silent before approval",
            )

        await run_silence_watch(
            session.silence,
            is_done=lambda: session.closed or session.phase in {"authorized", "closed"},
            grace_seconds=lambda: float(self.settings.silence_grace_seconds),
            window_seconds=lambda: float(self.settings.inbound_silence_seconds),
            hang_up=lambda: session.silence_prompts_sent >= self.settings.inbound_silence_prompts,
            on_check=on_check,
            on_hangup=on_hangup,
        )

    async def _watch_duration(self) -> None:
        remaining = self.settings.max_call_duration_seconds
        session = self.session
        assert session is not None
        remaining -= await asyncio.to_thread(elapsed_seconds, self.factory, session.call_sid)
        if remaining > 0:
            await asyncio.sleep(remaining)
        if session.closed or session.phase == "authorized":
            return
        await self.terminate(DURATION_SPEECH, "max_duration", incomplete_reason="Max call duration reached")

    async def _duration_exceeded(self) -> bool:
        session = self.session
        assert session is not None
        elapsed = await asyncio.to_thread(elapsed_seconds, self.factory, session.call_sid)
        return elapsed >= self.settings.max_call_duration_seconds

    async def terminate(self, speech: str, code: str, *, incomplete_reason: str | None) -> None:
        session = self.session
        if session is None or session.closed:
            return
        session.closed = True
        session.generation += 1
        if session.phase != "authorized":
            session.phase = "closed"
        await self.speak(speech, generation=None)
        if incomplete_reason:
            await asyncio.to_thread(finish_call, self.factory, session.call_sid, incomplete_reason)
        await self._end(code)

    async def speak(self, text: str, *, generation: int | None) -> None:
        session = self.session
        words = [word for word in text.split(" ") if word]
        if not words:
            return
        if session is not None:
            session.silence.expect_playback(text)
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

    async def _end(self, reason: str) -> None:
        async with self.lock:
            await self.websocket.send_json(
                {"type": "end", "handoffData": json.dumps({"reason": reason})}
            )

    async def _close(self, code: int) -> None:
        with contextlib.suppress(RuntimeError):
            await self.websocket.close(code=code)


def _state_from(session: CallSession) -> IntakeState:
    return IntakeState(
        phase=session.phase,
        scenario=session.scenario,
        draft=dict(session.draft),
        budget=session.budget,  # type: ignore[arg-type]
        payload_input=None if session.payload_input is None else dict(session.payload_input),
        miss_field=session.miss_field,
        miss_count=session.miss_count,
    )


def _token_from_setup(message: dict) -> object:
    custom = message.get("customParameters")
    if isinstance(custom, dict) and "callToken" in custom:
        return custom.get("callToken")
    # One ConversationRelay example shows parameters flattened beside callSid.
    # The WebSocket messages page nests them under customParameters. Accept both.
    return message.get("callToken")


def _utterance_has_appointment_phi(text: str, scenario: ScenarioType | None) -> bool:
    if not find_phi_violations(text):
        return False
    if scenario == ScenarioType.APPOINTMENT_BOOKING:
        return True
    return _APPOINTMENT_HINT.search(text) is not None


def _secret(settings: Settings) -> str | None:
    if settings.twilio_auth_token is None:
        return None
    value = settings.twilio_auth_token.get_secret_value().strip()
    return value or None
