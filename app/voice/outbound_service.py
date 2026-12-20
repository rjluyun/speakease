"""Database and Twilio webhook side of the target leg.

The worker claims one ``TARGET_OUTBOUND`` job, checks the kill switch, the
allowlist, and the caps, then dials only that target's number. Status
callbacks and the ConversationRelay session record one outcome. A first
``no-answer`` schedules one delayed retry of the same job. A second callback
does not create another job or another dial. ``UNCERTAIN`` does not enqueue
a retry.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session, sessionmaker

from app import clock
from app.config import Settings
from app.db import write_lock
from app.enums import CallType, CallbackStatus, JobStatus, JobType, Outcome, RequestStatus, ScenarioType
from app.jobs import (
    claim_next_job,
    complete_job,
    customer_callback_idempotency_key,
    enqueue_job,
    fail_job,
    reschedule_job,
    transition_job,
)
from app.jsonutil import to_jsonable
from app.models import BackgroundJob, CallTransaction, ServiceRequest, Target
from app.phone import mask_phone, require_e164
from app.scenarios import registry
from app.scenarios.errors import ScenarioValidationError
from app.state import apply_request_transition
from app.voice.attempts import (
    AttemptLookup,
    attempt_from_pending,
    attempt_urls,
    is_pending_sid,
    lookup_sid,
    new_attempt_token,
    pending_sid,
    remember_attempt_sid,
)
from app.voice.dialer import CallDialer
from app.voice.security import (
    OUTBOUND_TOKEN_PURPOSE,
    first_header,
    issue_call_token,
    reconstruct_public_url,
    twilio_signature_is_valid,
)
from app.voice.service import WebhookResult, release_stale_inbound_calls
from app.voice.twiml import (
    OUTBOUND_STATUS_PATH,
    OUTBOUND_TWIML_PATH,
    hangup,
    outbound_conversation_relay_twiml,
    say_and_hangup,
)

logger = logging.getLogger("speakease.outbound")

_CALL_SID = re.compile(r"^CA[0-9a-fA-F]{32}$")
_TERMINAL_FAILURES = {
    "busy": "The target line was busy.",
    "failed": "The outbound call failed before the target accepted.",
    "no-answer": "The target did not answer.",
    "canceled": "The outbound call was canceled before the target accepted.",
}
_PROGRESS = {"queued", "initiated", "ringing", "answered", "in-progress"}
_ANSWERED_STATUSES = frozenset({"answered", "in-progress", "completed"})
_TARGET_MAX_ATTEMPTS = 2
_MARKER_ACCEPTANCE = "possible_acceptance"
_MARKER_VOICEMAIL = "voicemail"
_ALLOWLIST = "The target is not an allowlisted active test desk."
_DIAL_FAILED = "The outbound call could not be placed."
_INTERRUPTED = "The outbound attempt was interrupted before a call id was stored."
_KILL_SWITCH_RETRY = "Outbound dialing was stopped by the emergency kill switch."
_BEFORE_ACCEPTANCE = "The call ended before the target accepted."
_UNVERIFIED = "The call disconnected before acceptance could be verified."
_MACHINE = "An answering machine answered the test call."
_FAX = "A fax machine answered the test call."
_MISMATCH = "The dialed number did not match the allowlisted target."
_ANSWERED_BY = frozenset(
    {
        "human",
        "unknown",
        "machine_start",
        "machine_end_beep",
        "machine_end_silence",
        "machine_end_other",
        "fax",
    }
)
# The first target transcript. AMD on this route is not reliable enough to
# hang up, so these phrases are the only voicemail signal after connect.
_VOICEMAIL_PHRASE = re.compile(
    r"\b(?:leave (?:a |your )?message|after the (?:tone|beep)|not available)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class OutboundContext:
    request_id: uuid.UUID
    status: RequestStatus
    scenario: ScenarioType
    payload: dict
    budget: Decimal | None
    target_phone: str
    call_status: str
    error_message: str | None
    started_at: datetime | None


def process_next_outbound(settings: Settings, factory: sessionmaker[Session], dialer: CallDialer) -> str:
    """Claim and dial at most one due target job. Safe to run from one worker."""
    if settings.emergency_outbound_kill_switch:
        _finish_due_retry_blocked_by_kill_switch(factory)
        return "kill_switch"
    if not settings.twilio_phone_number:
        return "no_caller_id"
    with write_lock, factory() as db:
        release_stale_inbound_calls(db, settings)
        if _open_call_count(db) >= settings.max_concurrent_calls:
            return "concurrency"
        if _outbound_calls_today(db, clock.utcnow()) >= settings.daily_request_cap:
            return "daily_cap"
        job = claim_next_job(db, job_type=JobType.TARGET_OUTBOUND)
        if job is None:
            db.commit()
            return "idle"
        request = db.get(ServiceRequest, job.request_id)
        if request is None:
            fail_job(job)
            db.commit()
            return "stale"
        if request.request_status == RequestStatus.COMPLETED:
            if job.job_status == JobStatus.IN_PROGRESS:
                complete_job(job)
            db.commit()
            return "stale"
        retrying = request.request_status == RequestStatus.CALLING_TARGET and _no_answer_retry_ready(
            db, request, job
        )
        if request.request_status != RequestStatus.AUTHORIZED and not retrying:
            if request.request_status == RequestStatus.CALLING_TARGET and _blocking_outbound_call(
                db, request.request_id
            ):
                db.commit()
                return "already_dialed"
            fail_job(job)
            db.commit()
            return "stale"
        if retrying and job.attempt_count > _TARGET_MAX_ATTEMPTS:
            _finish_request(
                db,
                request,
                job,
                outcome=Outcome.UNSUCCESSFUL,
                reason=_TERMINAL_FAILURES["no-answer"],
            )
            db.commit()
            return "exhausted"
        target, reason = _allowed_target(db, request)
        if target is None:
            _finish_request(db, request, job, outcome=Outcome.UNSUCCESSFUL, reason=reason or _ALLOWLIST)
            db.commit()
            logger.info("outbound blocked before dial request_id=%s", request.request_id)
            return "blocked"
        if _blocking_outbound_call(db, request.request_id) or (
            not retrying and _latest_outbound_call(db, request.request_id) is not None
        ):
            db.commit()
            return "already_dialed"
        request_id = request.request_id
        job_id = job.job_id
        to_number = target.phone_number
        attempt = new_attempt_token()
        db.add(
            CallTransaction(
                request_id=request.request_id,
                twilio_call_sid=pending_sid(attempt),
                call_type=CallType.TARGET_OUTBOUND,
                call_status="dialing",
                started_at=clock.utcnow(),
            )
        )
        if request.request_status == RequestStatus.AUTHORIZED:
            apply_request_transition(request, RequestStatus.CALLING_TARGET)
        db.commit()

    twiml_url, status_url = attempt_urls(
        settings.public_base_url, OUTBOUND_TWIML_PATH, OUTBOUND_STATUS_PATH, attempt
    )
    try:
        call_sid = dialer.place_call(
            to=to_number,
            from_number=settings.twilio_phone_number,
            twiml_url=twiml_url,
            status_callback_url=status_url,
            timeout_seconds=settings.outbound_ring_timeout_seconds,
            time_limit_seconds=settings.max_call_duration_seconds,
        )
    except Exception:
        logger.exception("outbound dial failed request_id=%s", request_id)
        _abandon_failed_outbound(factory, request_id, job_id)
        return "dial_failed"

    with write_lock, factory() as db:
        stored = _store_real_sid(db, request_id, call_sid)
        db.commit()
    if stored:
        logger.info(
            "target outbound dialed request_id=%s call_sid=%s to=%s",
            request_id,
            call_sid,
            mask_phone(to_number),
        )
    return "dialed"


def _abandon_failed_outbound(factory: sessionmaker[Session], request_id: uuid.UUID, job_id: uuid.UUID) -> None:
    """Drop a placeholder left by a rejected dial and record the failure."""
    with write_lock, factory() as db:
        request = db.get(ServiceRequest, request_id)
        job = db.get(BackgroundJob, job_id)
        if request is None:
            db.commit()
            return
        pending = _open_outbound_call(db, request_id)
        if pending is not None and not is_pending_sid(pending.twilio_call_sid):
            db.commit()
            return
        if pending is not None:
            db.delete(pending)
            db.flush()
        if job is not None and request.request_status in {RequestStatus.AUTHORIZED, RequestStatus.CALLING_TARGET}:
            _finish_request(db, request, job, outcome=Outcome.UNSUCCESSFUL, reason=_DIAL_FAILED)
        db.commit()


def _store_real_sid(db: Session, request_id: uuid.UUID, call_sid: str) -> bool:
    pending = _open_outbound_call(db, request_id)
    if pending is None or pending.twilio_call_sid == call_sid:
        return pending is not None
    if not is_pending_sid(pending.twilio_call_sid):
        return False
    pending.twilio_call_sid = call_sid
    pending.call_status = "queued"
    pending.updated_at = clock.utcnow()
    return True


def _resolve_pending_outbound(
    settings: Settings | None,
    lookup: AttemptLookup | None,
    request: ServiceRequest,
    call: CallTransaction,
) -> str | None:
    session = object_session(request)
    target = None
    if session is not None and request.target_id is not None:
        target = session.get(Target, request.target_id)
    phone = target.phone_number if target is not None else ""
    from_number = settings.twilio_phone_number if settings is not None else None
    return lookup_sid(lookup, attempt_from_pending(call.twilio_call_sid), phone, from_number)


def recover_interrupted_outbound(
    factory: sessionmaker[Session],
    settings: Settings | None = None,
    lookup: AttemptLookup | None = None,
) -> int:
    """Close target jobs left in progress by a previous process. Does not dial.

    A job with no stored CallSid becomes ``UNCERTAIN`` so a restart cannot
    place a second call for the same request. A placeholder sid is rewritten
    when ``lookup`` finds the call Twilio already accepted. Otherwise it is
    closed the same way, and a later status webhook can still attach the sid.
    """
    closed = 0
    with write_lock, factory() as db:
        jobs = list(
            db.scalars(
                select(BackgroundJob)
                .where(BackgroundJob.job_type == JobType.TARGET_OUTBOUND)
                .where(BackgroundJob.job_status == JobStatus.IN_PROGRESS)
            ).all()
        )
        for job in jobs:
            request = db.get(ServiceRequest, job.request_id)
            if request is None:
                fail_job(job)
                closed += 1
                continue
            if request.request_status == RequestStatus.COMPLETED:
                complete_job(job)
                closed += 1
                continue
            call = _open_outbound_call(db, request.request_id)
            if request.request_status == RequestStatus.CALLING_TARGET and call is not None:
                if is_pending_sid(call.twilio_call_sid):
                    found = _resolve_pending_outbound(settings, lookup, request, call)
                    if found is not None:
                        call.twilio_call_sid = found
                        call.updated_at = clock.utcnow()
                        continue
                    _finish_request(db, request, job, outcome=Outcome.UNCERTAIN, reason=_INTERRUPTED, call=call)
                    closed += 1
                continue
            latest = _latest_outbound_call(db, request.request_id)
            if (
                request.request_status == RequestStatus.CALLING_TARGET
                and latest is not None
                and _ended_no_answer(latest)
                and job.job_status == JobStatus.IN_PROGRESS
            ):
                reschedule_job(job, scheduled_at=clock.utcnow())
                continue
            if request.request_status == RequestStatus.AUTHORIZED and latest is None:
                _finish_request(db, request, job, outcome=Outcome.UNCERTAIN, reason=_INTERRUPTED)
                closed += 1
        db.commit()
    if closed:
        logger.info("recovered interrupted outbound jobs count=%s", closed)
    return closed


def build_outbound_twiml(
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
    """Return ConversationRelay TwiML for an allowlisted call Twilio just answered."""
    secret = _secret(settings)
    if secret is None or not _signature_ok(
        settings,
        form,
        signature,
        signature_settings,
        path,
        query,
        forwarded_proto,
        forwarded_host,
        host,
    ):
        return WebhookResult(403, "forbidden", "text/plain")
    call_sid = form.get("CallSid", "")
    if _CALL_SID.fullmatch(call_sid) is None:
        return WebhookResult(404, "unknown call", "text/plain")
    remember_attempt_sid(factory, call_sid=call_sid, query=query, call_type=CallType.TARGET_OUTBOUND)
    _log_amd(form, call_sid)
    # machine_start / machine_end_* are treated like human or unknown. Twilio
    # AMD on the test route returned all three for calls that merely rang.
    # Fax is the only AnsweredBy value that still hangs up. No redial.
    if _is_fax(form.get("AnsweredBy")):
        finalize_outbound_call(
            factory,
            call_sid,
            outcome=Outcome.UNSUCCESSFUL,
            failure_reason=_FAX,
            call_status="completed",
            marker=_MARKER_VOICEMAIL,
        )
        return WebhookResult(200, hangup(), "text/xml")
    context = load_outbound_call(factory, call_sid)
    if context is None or context.status != RequestStatus.CALLING_TARGET:
        return WebhookResult(200, hangup(), "text/xml")
    mismatch = _destination_mismatch(settings, form, context.target_phone)
    if mismatch:
        finalize_outbound_call(
            factory,
            call_sid,
            outcome=Outcome.UNSUCCESSFUL,
            failure_reason=mismatch,
            call_status="completed",
        )
        return WebhookResult(200, say_and_hangup("This test call cannot continue."), "text/xml")
    token = issue_call_token(
        call_sid,
        secret,
        ttl_seconds=settings.ws_token_ttl_seconds,
        purpose=OUTBOUND_TOKEN_PURPOSE,
    )
    body = outbound_conversation_relay_twiml(public_base_url=settings.public_base_url, token=token)
    return WebhookResult(200, body, "text/xml")


def build_outbound_status(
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
    """Record a Twilio status callback. Repeating it does not change the outcome."""
    if not _signature_ok(
        settings,
        form,
        signature,
        signature_settings,
        path,
        query,
        forwarded_proto,
        forwarded_host,
        host,
    ):
        return WebhookResult(403, "forbidden", "text/plain")
    call_sid = form.get("CallSid", "")
    status = _normalize_status(form.get("CallStatus", ""))
    if _CALL_SID.fullmatch(call_sid) is None:
        return WebhookResult(404, "unknown call", "text/plain")
    remember_attempt_sid(factory, call_sid=call_sid, query=query, call_type=CallType.TARGET_OUTBOUND)
    with write_lock, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.call_type != CallType.TARGET_OUTBOUND:
            return WebhookResult(404, "unknown call", "text/plain")
        request = db.get(ServiceRequest, call.request_id)
        if request is None:
            return WebhookResult(404, "unknown call", "text/plain")
        duration = _duration(form.get("CallDuration"))
        if request.request_status == RequestStatus.COMPLETED:
            _touch_call(call, status, duration)
            _complete_open_job(db, request.request_id)
            _enqueue_customer_callback(db, request)
            db.commit()
            return WebhookResult(200, "ok", "text/plain")
        if request.request_status != RequestStatus.CALLING_TARGET:
            db.commit()
            return WebhookResult(200, "ok", "text/plain")
        if status in _PROGRESS or status == "":
            if status:
                call.call_status = status
                call.updated_at = clock.utcnow()
            db.commit()
            return WebhookResult(200, "ok", "text/plain")
        job = _target_job(db, request.request_id)
        if call.ended_at is not None:
            _touch_call(call, status, duration)
            db.commit()
            return WebhookResult(200, "ok", "text/plain")
        if status == "no-answer" and _can_schedule_no_answer_retry(job, call):
            delay = settings.outbound_no_answer_retry_seconds
            _end_call_without_outcome(call, status, duration)
            reschedule_job(
                job,
                scheduled_at=clock.utcnow() + timedelta(seconds=delay),
            )
            target = db.get(Target, request.target_id) if request.target_id else None
            phone = target.phone_number if target is not None else ""
            db.commit()
            logger.info(
                "target outbound no-answer retry scheduled request_id=%s call_sid=%s to=%s delay_seconds=%s",
                request.request_id,
                call_sid,
                mask_phone(phone),
                delay,
            )
            return WebhookResult(200, "ok", "text/plain")
        outcome, reason = _outcome_for_terminal(call, status)
        _finish_request(
            db,
            request,
            job,
            outcome=outcome,
            reason=reason,
            call=call,
            call_status=status or "completed",
            duration=duration,
        )
        db.commit()
    logger.info("outbound status call_sid=%s status=%s", call_sid, status or "unknown")
    return WebhookResult(200, "ok", "text/plain")


def load_outbound_call(factory: sessionmaker[Session], call_sid: str) -> OutboundContext | None:
    with write_lock, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.call_type != CallType.TARGET_OUTBOUND:
            return None
        request = db.get(ServiceRequest, call.request_id)
        if request is None or request.scenario_type is None or not isinstance(request.request_payload, dict):
            return None
        target = db.get(Target, request.target_id) if request.target_id else None
        if target is None:
            return None
        return OutboundContext(
            request_id=request.request_id,
            status=request.request_status,
            scenario=request.scenario_type,
            payload=dict(request.request_payload),
            budget=request.authorized_budget,
            target_phone=target.phone_number,
            call_status=call.call_status,
            error_message=call.error_message,
            started_at=call.started_at,
        )


def mark_relay_started(factory: sessionmaker[Session], call_sid: str) -> None:
    with write_lock, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.ended_at is not None:
            return
        call.call_status = "in-progress"
        call.updated_at = clock.utcnow()
        db.commit()


def note_possible_acceptance(factory: sessionmaker[Session], call_sid: str) -> None:
    """Remember that the target may have accepted, without recording an outcome."""
    with write_lock, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.ended_at is not None:
            return
        if call.error_message in {None, _MARKER_ACCEPTANCE}:
            call.error_message = _MARKER_ACCEPTANCE
            call.updated_at = clock.utcnow()
            db.commit()


def finalize_outbound_call(
    factory: sessionmaker[Session],
    call_sid: str,
    *,
    outcome: Outcome,
    failure_reason: str | None,
    call_status: str,
    outcome_details: dict | None = None,
    marker: str | None = None,
) -> bool:
    """Persist one terminal outcome. Returns False when the request was already done."""
    with write_lock, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.call_type != CallType.TARGET_OUTBOUND:
            return False
        request = db.get(ServiceRequest, call.request_id)
        if request is None:
            return False
        if marker and call.error_message is None:
            call.error_message = marker
        if request.request_status == RequestStatus.COMPLETED:
            _touch_call(call, call_status, None)
            _complete_open_job(db, request.request_id)
            _enqueue_customer_callback(db, request)
            db.commit()
            return False
        if request.request_status != RequestStatus.CALLING_TARGET:
            db.commit()
            return False
        reason = failure_reason
        if outcome == Outcome.UNCERTAIN and not reason:
            reason = _UNVERIFIED if call.error_message == _MARKER_ACCEPTANCE else _BEFORE_ACCEPTANCE
        if outcome == Outcome.UNSUCCESSFUL and not reason:
            reason = _BEFORE_ACCEPTANCE
        _finish_request(
            db,
            request,
            _target_job(db, request.request_id),
            outcome=outcome,
            reason=reason,
            details=outcome_details,
            call=call,
            call_status=call_status,
        )
        db.commit()
        logger.info(
            "outbound outcome request_id=%s outcome=%s",
            request.request_id,
            outcome.value,
        )
        return True


def elapsed_outbound_seconds(factory: sessionmaker[Session], call_sid: str) -> float:
    with write_lock, factory() as db:
        call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
        if call is None or call.started_at is None:
            return 0.0
        started = call.started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return max(0.0, (clock.utcnow() - started).total_seconds())


def _finish_request(
    db: Session,
    request: ServiceRequest,
    job: BackgroundJob | None,
    *,
    outcome: Outcome,
    reason: str | None,
    details: dict | None = None,
    call: CallTransaction | None = None,
    call_status: str = "completed",
    duration: int | None = None,
) -> None:
    now = clock.utcnow()
    if request.request_status == RequestStatus.AUTHORIZED:
        apply_request_transition(request, RequestStatus.CALLING_TARGET, now=now)
    if request.request_status != RequestStatus.CALLING_TARGET:
        return
    stored = _outcome_details(request, outcome, reason, details)
    failure = None if outcome == Outcome.CONFIRMED else (reason or _BEFORE_ACCEPTANCE)
    apply_request_transition(
        request,
        RequestStatus.COMPLETED,
        outcome=outcome,
        outcome_details=stored,
        failure_reason=failure,
        now=now,
    )
    if call is not None:
        call.outcome = outcome
        call.call_status = call_status
        call.ended_at = call.ended_at or now
        if duration is not None:
            call.duration_seconds = duration
        elif call.started_at is not None and call.duration_seconds is None:
            started = call.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            call.duration_seconds = max(0, int((now - started).total_seconds()))
        if failure:
            call.error_message = failure[:500]
        elif outcome == Outcome.CONFIRMED:
            call.error_message = None
        call.updated_at = now
    if job is not None and job.job_status == JobStatus.IN_PROGRESS:
        complete_job(job, now=now)
    _enqueue_customer_callback(db, request)


def _enqueue_customer_callback(db: Session, request: ServiceRequest) -> None:
    """Queue one customer callback in the same transaction as the outcome.

    The idempotency key is ``customer-callback:{request_id}``. A repeated
    status callback returns the existing job instead of inserting another.
    """
    if request.request_status != RequestStatus.COMPLETED or request.outcome is None:
        return
    if request.callback_status != CallbackStatus.PENDING:
        return
    enqueue_job(
        db,
        request_id=request.request_id,
        job_type=JobType.CUSTOMER_CALLBACK,
        idempotency_key=customer_callback_idempotency_key(request.request_id),
    )


def _outcome_details(
    request: ServiceRequest,
    outcome: Outcome,
    reason: str | None,
    details: dict | None,
) -> dict:
    if outcome == Outcome.CONFIRMED and isinstance(details, dict):
        candidate = details
    else:
        text = reason or _BEFORE_ACCEPTANCE
        candidate = {"reason": text}
    scenario = registry.get(request.scenario_type) if request.scenario_type else None
    if scenario is None or not isinstance(request.request_payload, dict):
        return candidate
    try:
        typed = scenario.validate_payload(request.request_payload, authorized_budget=request.authorized_budget)
        parsed = scenario.validate_outcome(
            candidate,
            outcome=outcome,
            payload=typed,
            authorized_budget=request.authorized_budget,
        )
    except ScenarioValidationError:
        if outcome == Outcome.CONFIRMED:
            raise
        parsed = scenario.validate_outcome(
            {"reason": "The offered terms do not match the approved request."},
            outcome=outcome,
            payload=scenario.validate_payload(request.request_payload, authorized_budget=request.authorized_budget),
            authorized_budget=request.authorized_budget,
        )
    stored = to_jsonable(parsed.model_dump(mode="json"))
    return stored if isinstance(stored, dict) else {"reason": reason}


def _outcome_for_terminal(call: CallTransaction, status: str) -> tuple[Outcome, str]:
    if status in _TERMINAL_FAILURES:
        return Outcome.UNSUCCESSFUL, _TERMINAL_FAILURES[status]
    if call.error_message == _MARKER_VOICEMAIL:
        return Outcome.UNSUCCESSFUL, _MACHINE
    if call.outcome == Outcome.CONFIRMED:
        return Outcome.CONFIRMED, ""
    if call.error_message == _MARKER_ACCEPTANCE or call.call_status == "in-progress":
        # The conversation started and ended without a verified acceptance.
        if call.error_message == _MARKER_ACCEPTANCE:
            return Outcome.UNCERTAIN, _UNVERIFIED
        return Outcome.UNSUCCESSFUL, _BEFORE_ACCEPTANCE
    return Outcome.UNSUCCESSFUL, _BEFORE_ACCEPTANCE


def _allowed_target(db: Session, request: ServiceRequest) -> tuple[Target | None, str | None]:
    if request.target_id is None or request.scenario_type is None:
        return None, _ALLOWLIST
    target = db.get(Target, request.target_id)
    if target is None:
        return None, _ALLOWLIST
    if target.target_type != request.scenario_type or not target.is_test_target or not target.is_active:
        return None, _ALLOWLIST
    try:
        require_e164(target.phone_number)
    except ValueError:
        return None, _ALLOWLIST
    return target, None


def _target_calls(db: Session, request_id: uuid.UUID) -> list[CallTransaction]:
    return list(
        db.scalars(
            select(CallTransaction)
            .where(CallTransaction.request_id == request_id)
            .where(CallTransaction.call_type == CallType.TARGET_OUTBOUND)
            .order_by(CallTransaction.created_at.asc(), CallTransaction.call_id.asc())
        ).all()
    )


def _latest_outbound_call(db: Session, request_id: uuid.UUID) -> CallTransaction | None:
    calls = _target_calls(db, request_id)
    return calls[-1] if calls else None


def _open_outbound_call(db: Session, request_id: uuid.UUID) -> CallTransaction | None:
    for call in reversed(_target_calls(db, request_id)):
        if call.ended_at is None:
            return call
    return None


def _ended_no_answer(call: CallTransaction) -> bool:
    return call.ended_at is not None and call.call_status == "no-answer" and call.outcome is None


def _call_was_answered(call: CallTransaction) -> bool:
    if call.outcome is not None:
        return True
    return call.call_status in _ANSWERED_STATUSES


def _blocking_outbound_call(db: Session, request_id: uuid.UUID) -> bool:
    """True when a target call is still open or was answered.

    Earlier rows that ended ``no-answer`` are ignored so the single retry can
    place a second dial. Busy, failed, canceled, and any other terminal row
    still block.
    """
    for call in _target_calls(db, request_id):
        if call.ended_at is None or _call_was_answered(call):
            return True
        if not _ended_no_answer(call):
            return True
    return False


def _no_answer_retry_ready(db: Session, request: ServiceRequest, job: BackgroundJob) -> bool:
    if request.request_status != RequestStatus.CALLING_TARGET:
        return False
    calls = _target_calls(db, request.request_id)
    if not calls or _blocking_outbound_call(db, request.request_id):
        return False
    return all(_ended_no_answer(call) for call in calls)


def _can_schedule_no_answer_retry(job: BackgroundJob | None, call: CallTransaction) -> bool:
    return (
        job is not None
        and job.job_status == JobStatus.IN_PROGRESS
        and job.attempt_count < _TARGET_MAX_ATTEMPTS
        and call.ended_at is None
    )


def _end_call_without_outcome(call: CallTransaction, status: str, duration: int | None) -> None:
    now = clock.utcnow()
    call.call_status = status
    call.ended_at = call.ended_at or now
    if duration is not None:
        call.duration_seconds = duration
    elif call.started_at is not None and call.duration_seconds is None:
        started = call.started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        call.duration_seconds = max(0, int((now - started).total_seconds()))
    call.updated_at = now


def _finish_due_retry_blocked_by_kill_switch(factory: sessionmaker[Session]) -> bool:
    """Close one due unanswered-target retry without dialing."""
    with write_lock, factory() as db:
        now = clock.utcnow()
        jobs = list(
            db.scalars(
                select(BackgroundJob)
                .where(BackgroundJob.job_type == JobType.TARGET_OUTBOUND)
                .where(BackgroundJob.job_status == JobStatus.PENDING)
                .where(BackgroundJob.scheduled_at <= now)
                .order_by(BackgroundJob.scheduled_at.asc(), BackgroundJob.job_id.asc())
            ).all()
        )
        for job in jobs:
            request = db.get(ServiceRequest, job.request_id)
            if request is None or not _no_answer_retry_ready(db, request, job):
                continue
            job.attempt_count += 1
            transition_job(job, JobStatus.IN_PROGRESS, now=now)
            _finish_request(
                db,
                request,
                job,
                outcome=Outcome.UNSUCCESSFUL,
                reason=_KILL_SWITCH_RETRY,
            )
            target = db.get(Target, request.target_id) if request.target_id else None
            phone = target.phone_number if target is not None else ""
            db.commit()
            logger.info(
                "target outbound retry blocked by kill switch request_id=%s to=%s",
                request.request_id,
                mask_phone(phone),
            )
            return True
        db.commit()
        return False


def _target_job(db: Session, request_id: uuid.UUID) -> BackgroundJob | None:
    return db.scalar(
        select(BackgroundJob)
        .where(BackgroundJob.request_id == request_id)
        .where(BackgroundJob.job_type == JobType.TARGET_OUTBOUND)
    )


def _complete_open_job(db: Session, request_id: uuid.UUID) -> None:
    job = _target_job(db, request_id)
    if job is not None and job.job_status == JobStatus.IN_PROGRESS:
        complete_job(job)


def _touch_call(call: CallTransaction, status: str, duration: int | None) -> None:
    now = clock.utcnow()
    if status in _TERMINAL_FAILURES or status == "completed":
        if call.ended_at is None:
            call.ended_at = now
        if status:
            call.call_status = status
    if duration is not None and call.duration_seconds is None:
        call.duration_seconds = duration
    call.updated_at = now


def _open_call_count(db: Session) -> int:
    count = db.scalar(
        select(func.count()).select_from(CallTransaction).where(CallTransaction.ended_at.is_(None))
    )
    return int(count or 0)


def _outbound_calls_today(db: Session, now: datetime) -> int:
    start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    count = db.scalar(
        select(func.count())
        .select_from(CallTransaction)
        .where(CallTransaction.call_type == CallType.TARGET_OUTBOUND)
        .where(CallTransaction.created_at >= start)
    )
    return int(count or 0)


def _destination_mismatch(settings: Settings, form: dict[str, str], target_phone: str) -> str | None:
    raw_to = form.get("To")
    if raw_to:
        try:
            dialed = require_e164(raw_to)
        except ValueError:
            return _MISMATCH
        if dialed != target_phone:
            return _MISMATCH
    raw_from = form.get("From")
    if settings.twilio_phone_number and raw_from:
        try:
            caller = require_e164(raw_from)
        except ValueError:
            return _MISMATCH
        if caller != settings.twilio_phone_number:
            return _MISMATCH
    return None


def _signature_ok(
    settings: Settings,
    form: dict[str, str],
    signature: str,
    signature_settings: str | None,
    path: str,
    query: str,
    forwarded_proto: str | None,
    forwarded_host: str | None,
    host: str | None,
) -> bool:
    secret = _secret(settings)
    if secret is None:
        return False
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
        return False
    account = form.get("AccountSid")
    if settings.twilio_account_sid and account and account != settings.twilio_account_sid:
        logger.warning("outbound webhook account sid mismatch")
        return False
    return True


def _secret(settings: Settings) -> str | None:
    if settings.twilio_auth_token is None:
        return None
    value = settings.twilio_auth_token.get_secret_value().strip()
    return value or None


def _normalize_status(value: str) -> str:
    status = value.strip().lower().replace("_", "-")
    if status == "cancelled":
        return "canceled"
    return status


def _is_fax(value: str | None) -> bool:
    return bool(value) and value.strip().lower() == "fax"


def is_voicemail_greeting(text: str) -> bool:
    """True when a target transcript is clearly a voicemail greeting."""
    if not text:
        return False
    return _VOICEMAIL_PHRASE.search(text) is not None


def _log_amd(form: dict[str, str], call_sid: str) -> None:
    """Log AMD fields. Phone numbers are masked. The raw value is not logged."""
    raw = (form.get("AnsweredBy") or "").strip().lower()
    if not raw:
        answered = "absent"
    elif raw in _ANSWERED_BY:
        answered = raw
    else:
        answered = "other"
    raw_duration = (form.get("MachineDetectionDuration") or "").strip()
    if raw_duration.isdigit() and len(raw_duration) <= 8:
        duration = raw_duration
    else:
        duration = "absent"
    logger.info(
        "target amd call_sid=%s answered_by=%s machine_detection_duration=%s to=%s from=%s",
        call_sid,
        answered,
        duration,
        mask_phone(form.get("To") or ""),
        mask_phone(form.get("From") or ""),
    )


def _duration(value: str | None) -> int | None:
    if value is None or not value.strip().isdigit():
        return None
    return int(value)
