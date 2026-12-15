"""Database side of the inbound customer leg.

The webhook creates one request and one CUSTOMER_INBOUND call per CallSid.
Approval writes the validated payload, links an allowlisted test target, and
enqueues TARGET_OUTBOUND. Nothing in this module dials.

The concurrent cap counts rows whose ``ended_at`` is still null. A relay
socket that never connects used to leave that row open. The Connect action
(and the number status callback on the same path) closes it when Twilio ends
the session, and a stale-row sweep closes anything older than the duration
cap plus a margin when the cap is checked.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.config import Settings
from app.db import write_lock as _DB_LOCK
from app.enums import CallType, CallbackStatus, JobType, RequestStatus, ScenarioType
from app.jobs import enqueue_job
from app.jsonutil import to_jsonable
from app.models import CallTransaction, ServiceRequest
from app.phone import require_e164
from app.scenarios import registry
from app.scenarios.errors import ScenarioValidationError
from app.state import apply_request_transition
from app.targets import get_active_test_targets
from app.voice.intake import GOODBYE
from app.voice.security import (
    first_header,
    issue_call_token,
    reconstruct_public_url,
    twilio_signature_is_valid,
)
from app.voice.twiml import conversation_relay_twiml, hangup, say_and_hangup

logger = logging.getLogger("speakease.voice")

_CALL_SID = re.compile(r"^CA[0-9a-fA-F]{32}$")
# The socket ends the call at MAX_CALL_DURATION_SECONDS. Anything still open
# this much later never closed, so it must not hold the concurrent cap.
STALE_INBOUND_MARGIN_SECONDS = 60
_TERMINAL_CALL_STATUSES = frozenset({"completed", "failed", "busy", "no-answer", "canceled"})
_TERMINAL_SESSION_STATUSES = frozenset({"ended", "failed", "completed"})
_ABANDONED = "Caller disconnected before approval"
_RELAY_FAILED = "Conversation relay session failed"
_STALE_REASON = "Inbound call exceeded the maximum duration without closing"


@dataclass(frozen=True)
class WebhookResult:
    status_code: int
    body: str
    media_type: str


@dataclass(frozen=True)
class CallContext:
    request_id: uuid.UUID
    status: RequestStatus
    scenario: ScenarioType | None
    started_at: datetime | None


def build_webhook_result(
    *,
    settings: Settings,
    factory: sessionmaker[Session],
    form: dict[str, str],
    signature: str,
    signature_settings: str | None,
    path: str,
    query: str,
    forwarded_proto: str | None,
    forwarded_host: str | None,
    host: str | None,
) -> WebhookResult:
    secret, rejected = _authorize_webhook(
        settings=settings,
        form=form,
        signature=signature,
        signature_settings=signature_settings,
        path=path,
        query=query,
        forwarded_proto=forwarded_proto,
        forwarded_host=forwarded_host,
        host=host,
    )
    if rejected is not None or secret is None:
        return rejected or WebhookResult(403, "forbidden", "text/plain")

    call_sid = form.get("CallSid", "")
    if _CALL_SID.fullmatch(call_sid) is None:
        return _hangup("This call is missing an id.")
    direction = form.get("Direction")
    if direction and direction != "inbound":
        return _hangup("This line only accepts inbound test calls.")
    try:
        phone = require_e164(form.get("From", ""))
    except ValueError:
        return _hangup("I can't use this caller id for a test call.")

    with _DB_LOCK, factory() as db:
        existing = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if existing is not None:
            logger.info(
                "duplicate inbound webhook call_sid=%s request_id=%s",
                call_sid,
                existing.request_id,
            )
            return _connect(settings, secret, call_sid)
        release_stale_inbound_calls(db, settings)
        if _daily_count(db, clock.utcnow()) >= settings.daily_request_cap:
            logger.info("daily request cap reached from=%s", phone)
            return _hangup("SpeakEase has reached today's test-call limit. Please try again tomorrow.")
        if _open_inbound_count(db) >= settings.max_concurrent_calls:
            logger.info("concurrent call cap reached from=%s", phone)
            return _hangup("SpeakEase is already on another test call. Please try again in a few minutes.")
        request = ServiceRequest(
            customer_phone=phone,
            scenario_type=None,
            request_status=RequestStatus.IN_PROGRESS,
            callback_status=CallbackStatus.PENDING,
        )
        try:
            with db.begin_nested():
                db.add(request)
                db.flush()
                call = CallTransaction(
                    request_id=request.request_id,
                    twilio_call_sid=call_sid,
                    call_type=CallType.CUSTOMER_INBOUND,
                    call_status="in-progress",
                    started_at=clock.utcnow(),
                )
                db.add(call)
                db.flush()
        except IntegrityError:
            raced = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
            if raced is None:
                raise
            logger.info("duplicate inbound webhook call_sid=%s request_id=%s", call_sid, raced.request_id)
            return _connect(settings, secret, call_sid)
        db.commit()
        logger.info(
            "customer inbound call_sid=%s request_id=%s from=%s",
            call_sid,
            request.request_id,
            phone,
        )
    return _connect(settings, secret, call_sid)


def claim_relay_nonce(factory: sessionmaker[Session], call_sid: str, nonce: str) -> bool:
    """Record the setup nonce once. A repeat, including after restart, is rejected."""
    if not nonce:
        return False
    with _DB_LOCK, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.relay_nonce:
            db.rollback()
            return False
        call.relay_nonce = nonce
        call.updated_at = clock.utcnow()
        db.commit()
        return True


def load_call(factory: sessionmaker[Session], call_sid: str) -> CallContext | None:
    with _DB_LOCK, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.call_type != CallType.CUSTOMER_INBOUND:
            return None
        request = db.get(ServiceRequest, call.request_id)
        if request is None:
            return None
        return CallContext(
            request_id=request.request_id,
            status=request.request_status,
            scenario=request.scenario_type,
            started_at=call.started_at,
        )


def elapsed_seconds(factory: sessionmaker[Session], call_sid: str) -> float:
    with _DB_LOCK, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.started_at is None:
            return 0.0
        started = _as_utc(call.started_at)
        return max(0.0, (clock.utcnow() - started).total_seconds())


def remember_scenario(factory: sessionmaker[Session], request_id: uuid.UUID, scenario: ScenarioType) -> None:
    with _DB_LOCK, factory() as db:
        request = db.get(ServiceRequest, request_id)
        if request is None or request.request_status != RequestStatus.IN_PROGRESS:
            return
        if request.scenario_type != scenario:
            request.scenario_type = scenario
            request.updated_at = clock.utcnow()
            db.commit()


_PAUSED = "This test line is paused, so I can't approve a new request. Please try again later."


def authorize_inbound(
    factory: sessionmaker[Session],
    *,
    request_id: uuid.UUID,
    scenario: ScenarioType,
    payload_input: dict,
    budget: Decimal | None,
    blocked: bool = False,
) -> tuple[bool, str]:
    """Validate again, link the allowlisted target, and enqueue the outbound job.

    ``blocked`` is the emergency kill switch. It refuses a new authorization
    and does not enqueue a dial. A request that is already authorized is left
    as it is so a switch flipped after approval does not erase that decision.
    """
    with _DB_LOCK, factory() as db:
        request = db.get(ServiceRequest, request_id)
        if request is None:
            return False, "I lost track of this test call. Please call again."
        if request.request_status == RequestStatus.AUTHORIZED:
            _enqueue(db, request.request_id)
            db.commit()
            return True, GOODBYE
        if request.request_status != RequestStatus.IN_PROGRESS:
            return False, "This test call is already closed."
        if blocked:
            return False, _PAUSED
        try:
            validated = registry.get(scenario).validate_payload(payload_input, authorized_budget=budget)
        except ScenarioValidationError:
            return False, "Those details no longer pass the test rules. Please say them again."
        targets = get_active_test_targets(db, scenario)
        if not targets:
            return False, "I don't have an allowlisted test desk for that scenario yet, so I can't approve it."
        request.scenario_type = scenario
        request.request_payload = to_jsonable(validated.model_dump(mode="json"))
        request.authorized_budget = budget if scenario == ScenarioType.FOOD_ORDER else None
        request.target_id = targets[0].target_id
        request.updated_at = clock.utcnow()
        apply_request_transition(request, RequestStatus.AUTHORIZED)
        _enqueue(db, request.request_id)
        db.commit()
        logger.info(
            "request authorized request_id=%s scenario=%s",
            request.request_id,
            scenario.value,
        )
        return True, GOODBYE


def finish_call(
    factory: sessionmaker[Session],
    call_sid: str,
    reason: str | None,
    *,
    call_status: str = "completed",
) -> None:
    """Close the inbound call. ``reason`` marks an in-progress request incomplete."""
    with _DB_LOCK, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None:
            return
        _close_open_inbound(db, call, reason, call_status=call_status)
        db.commit()


def release_stale_inbound_calls(db: Session, settings: Settings) -> int:
    """Mark abandoned inbound rows terminal and commit them.

    The caller holds the database write lock. A row counts as stale when its
    start (or created time, when start was never stored) is older than
    ``MAX_CALL_DURATION_SECONDS`` plus ``STALE_INBOUND_MARGIN_SECONDS``.
    The commit is immediate so a later cap rejection cannot roll it back.
    """
    limit = settings.max_call_duration_seconds + STALE_INBOUND_MARGIN_SECONDS
    cutoff = clock.utcnow() - timedelta(seconds=limit)
    rows = list(
        db.scalars(
            select(CallTransaction)
            .where(CallTransaction.call_type == CallType.CUSTOMER_INBOUND)
            .where(CallTransaction.ended_at.is_(None))
        ).all()
    )
    released = 0
    for call in rows:
        anchor = call.started_at or call.created_at
        if _as_utc(anchor) >= cutoff:
            continue
        _close_open_inbound(db, call, _STALE_REASON, call_status="failed")
        released += 1
        logger.info("stale inbound call released call_sid=%s", call.twilio_call_sid)
    if released:
        db.commit()
    return released


def build_inbound_action(
    *,
    settings: Settings,
    factory: sessionmaker[Session],
    form: dict[str, str],
    signature: str,
    signature_settings: str | None,
    path: str,
    query: str,
    forwarded_proto: str | None,
    forwarded_host: str | None,
    host: str | None,
) -> WebhookResult:
    """Close the inbound row when the relay session or the call itself ends.

    Twilio posts ``SessionStatus`` when ``<Connect action>`` fires. That
    includes a socket that never connected, and ``CallStatus`` may still be
    ``in-progress``. The same path accepts the number's status callback:
    only a terminal ``CallStatus`` closes the row. Progress callbacks leave
    it open. A request that is already approved stays approved.
    """
    _secret_value, rejected = _authorize_webhook(
        settings=settings,
        form=form,
        signature=signature,
        signature_settings=signature_settings,
        path=path,
        query=query,
        forwarded_proto=forwarded_proto,
        forwarded_host=forwarded_host,
        host=host,
    )
    if rejected is not None:
        return rejected
    call_sid = form.get("CallSid", "")
    if _CALL_SID.fullmatch(call_sid) is None:
        return _action_body(form)
    if not _leg_finished(form):
        return _action_body(form)
    session_status = _normalize_status(form.get("SessionStatus", ""))
    call_status = _normalize_status(form.get("CallStatus", ""))
    with _DB_LOCK, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.call_type != CallType.CUSTOMER_INBOUND:
            logger.info("inbound action ignored unknown call_sid=%s", call_sid)
            return _action_body(form)
        request = db.get(ServiceRequest, call.request_id)
        request_status = request.request_status if request is not None else None
        reason, stored_status = _terminal_close(request_status, form)
        _close_open_inbound(db, call, reason, call_status=stored_status)
        db.commit()
    logger.info(
        "inbound action closed call_sid=%s session=%s status=%s",
        call_sid,
        session_status or "-",
        call_status or "-",
    )
    return _action_body(form)


def _enqueue(db: Session, request_id: uuid.UUID) -> None:
    enqueue_job(
        db,
        request_id=request_id,
        job_type=JobType.TARGET_OUTBOUND,
        idempotency_key=f"target-outbound:{request_id}",
    )


def _daily_count(db: Session, now: datetime) -> int:
    start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    count = db.scalar(
        select(func.count()).select_from(ServiceRequest).where(ServiceRequest.created_at >= start)
    )
    return int(count or 0)


def _open_inbound_count(db: Session) -> int:
    count = db.scalar(
        select(func.count())
        .select_from(CallTransaction)
        .where(CallTransaction.call_type == CallType.CUSTOMER_INBOUND)
        .where(CallTransaction.ended_at.is_(None))
    )
    return int(count or 0)


def _connect(settings: Settings, secret: str, call_sid: str) -> WebhookResult:
    token = issue_call_token(call_sid, secret, ttl_seconds=settings.ws_token_ttl_seconds)
    body = conversation_relay_twiml(public_base_url=settings.public_base_url, token=token)
    return WebhookResult(200, body, "text/xml")


def _hangup(message: str) -> WebhookResult:
    return WebhookResult(200, say_and_hangup(message), "text/xml")


def _secret(settings: Settings) -> str | None:
    if settings.twilio_auth_token is None:
        return None
    value = settings.twilio_auth_token.get_secret_value().strip()
    return value or None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _authorize_webhook(
    *,
    settings: Settings,
    form: dict[str, str],
    signature: str,
    signature_settings: str | None,
    path: str,
    query: str,
    forwarded_proto: str | None,
    forwarded_host: str | None,
    host: str | None,
) -> tuple[str | None, WebhookResult | None]:
    """Return the auth token, or a 403 result. The URL is ``PUBLIC_BASE_URL``."""
    secret = _secret(settings)
    if secret is None:
        logger.error("inbound webhook rejected because TWILIO_AUTH_TOKEN is not configured")
        return None, WebhookResult(403, "forbidden", "text/plain")
    url = reconstruct_public_url(
        public_base_url=settings.public_base_url,
        path=path,
        query=query,
        forwarded_proto=first_header(forwarded_proto),
        forwarded_host=first_header(forwarded_host),
        host=first_header(host),
    )
    if not twilio_signature_is_valid(
        url=url,
        params=form,
        signature=signature,
        auth_token=secret,
        signature_settings=signature_settings,
    ):
        logger.warning("invalid twilio signature")
        return None, WebhookResult(403, "forbidden", "text/plain")
    account = form.get("AccountSid")
    if settings.twilio_account_sid and account and account != settings.twilio_account_sid:
        logger.warning("inbound webhook account sid mismatch")
        return None, WebhookResult(403, "forbidden", "text/plain")
    return secret, None


def _close_open_inbound(db: Session, call: CallTransaction, reason: str | None, *, call_status: str) -> None:
    """Set ``ended_at``. ``reason`` moves an in-progress request to incomplete."""
    request = db.get(ServiceRequest, call.request_id)
    if request is not None and reason and request.request_status == RequestStatus.IN_PROGRESS:
        stored = reason[:2000]
        apply_request_transition(request, RequestStatus.INCOMPLETE, failure_reason=stored)
        logger.info(
            "customer inbound incomplete call_sid=%s request_id=%s reason=%s",
            call.twilio_call_sid,
            request.request_id,
            stored,
        )
    if call.ended_at is None:
        now = clock.utcnow()
        call.ended_at = now
        call.call_status = call_status[:32]
        if call.started_at is not None:
            delta = (now - _as_utc(call.started_at)).total_seconds()
            call.duration_seconds = max(0, int(delta))
        if reason:
            call.error_message = reason[:500]
        call.updated_at = now


def _leg_finished(form: dict[str, str]) -> bool:
    session_status = _normalize_status(form.get("SessionStatus", ""))
    call_status = _normalize_status(form.get("CallStatus", ""))
    return session_status in _TERMINAL_SESSION_STATUSES or call_status in _TERMINAL_CALL_STATUSES


def _terminal_close(request_status: RequestStatus | None, form: dict[str, str]) -> tuple[str | None, str]:
    """Reason for an in-progress request, and the call status to store.

    A failed relay records an error even after approval. A normal end does
    not, so an approved request is not labeled as abandoned.
    """
    session_status = _normalize_status(form.get("SessionStatus", ""))
    call_status = _normalize_status(form.get("CallStatus", ""))
    failed = session_status == "failed" or call_status in {"failed", "busy", "no-answer", "canceled"}
    if failed:
        return _relay_failed_reason(form), "failed"
    if request_status == RequestStatus.IN_PROGRESS:
        return _ABANDONED, "completed"
    return None, "completed"


def _relay_failed_reason(form: dict[str, str]) -> str:
    code = form.get("ErrorCode", "").strip()
    if code.isdigit() and len(code) <= 8:
        return f"{_RELAY_FAILED} ({code})"
    return _RELAY_FAILED


def _action_body(form: dict[str, str]) -> WebhookResult:
    """TwiML when this is the Connect action. Status callbacks ignore the body."""
    if form.get("SessionStatus", "").strip():
        return WebhookResult(200, hangup(), "text/xml")
    return WebhookResult(200, "ok", "text/plain")


def _normalize_status(value: str) -> str:
    status = value.strip().lower().replace("_", "-")
    if status == "cancelled":
        return "canceled"
    return status
