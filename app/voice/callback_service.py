"""Deterministic customer callback. No language model.

The worker claims one ``CUSTOMER_CALLBACK`` job and dials only
``request.customer_phone``. Twilio speaks a script built from the stored
outcome. ``callback_status`` moves on its own state machine and does not
change ``request_status`` or ``outcome``.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.config import Settings
from app.db import write_lock
from app.enums import CallType, CallbackStatus, JobStatus, JobType, Outcome, RequestStatus
from app.jobs import (
    claim_next_job,
    cancel_job,
    complete_job,
    customer_callback_idempotency_key,
    enqueue_job,
    fail_job,
    reschedule_job,
)
from app.models import BackgroundJob, CallTransaction, ServiceRequest
from app.phone import is_reachable_customer_number, mask_phone, require_e164
from app.scenarios import registry
from app.scenarios.errors import UnknownScenarioError
from app.state import InvalidCallbackTransition, apply_callback_transition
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
from app.voice.security import first_header, reconstruct_public_url, twilio_signature_is_valid
from app.voice.service import WebhookResult, release_stale_inbound_calls
from app.voice.twiml import CALLBACK_STATUS_PATH, CALLBACK_TWIML_PATH, callback_message_twiml, hangup

logger = logging.getLogger("speakease.callback")

_CALL_SID = re.compile(r"^CA[0-9a-fA-F]{32}$")
_TERMINAL_FAILURES = {"busy", "failed", "no-answer", "canceled"}
_PROGRESS = {"queued", "initiated", "ringing", "answered", "in-progress"}
_SPOKEN = "spoken"
_FAX = "fax"
_MISMATCH = "mismatch"
_DELIVERED = frozenset({_SPOKEN})


def backoff_seconds(attempt_count: int, base_seconds: int) -> int:
    """Exponential delay after a failed attempt. Attempt 1 waits ``base_seconds``."""
    power = min(max(attempt_count - 1, 0), 8)
    return base_seconds * (2**power)


def process_next_callback(settings: Settings, factory: sessionmaker[Session], dialer: CallDialer) -> str:
    """Claim and dial at most one due callback. Safe to run from the worker loop."""
    if settings.emergency_outbound_kill_switch:
        return "kill_switch"
    if not settings.twilio_phone_number:
        return "no_caller_id"
    with write_lock, factory() as db:
        moment = clock.utcnow()
        release_stale_inbound_calls(db, settings)
        if _open_call_count(db) >= settings.max_concurrent_calls:
            return "concurrency"
        if _callback_calls_today(db, moment) >= settings.daily_request_cap:
            return "daily_cap"
        job = claim_next_job(db, now=moment, job_type=JobType.CUSTOMER_CALLBACK)
        if job is None:
            db.commit()
            return "idle"
        request = db.get(ServiceRequest, job.request_id)
        if request is None or request.request_status != RequestStatus.COMPLETED or request.outcome is None:
            fail_job(job)
            db.commit()
            return "stale"
        if request.callback_status in {CallbackStatus.SENT, CallbackStatus.SKIPPED}:
            if job.job_status == JobStatus.IN_PROGRESS:
                complete_job(job)
            db.commit()
            return "already_finished"
        if _open_callback_call(db, request.request_id) is not None:
            db.commit()
            return "already_dialed"
        if job.attempt_count > settings.callback_max_attempts:
            _mark_failed(request)
            fail_job(job)
            db.commit()
            return "exhausted"
        if not is_reachable_customer_number(request.customer_phone):
            _skip_unreachable(request, job)
            db.commit()
            logger.info(
                "customer callback skipped request_id=%s phone=%s",
                request.request_id,
                mask_phone(request.customer_phone),
            )
            return "skipped"
        try:
            if request.callback_status != CallbackStatus.IN_PROGRESS:
                apply_callback_transition(request, CallbackStatus.IN_PROGRESS)
        except InvalidCallbackTransition:
            fail_job(job)
            db.commit()
            return "stale"
        request_id = request.request_id
        job_id = job.job_id
        to_number = request.customer_phone
        attempt = new_attempt_token()
        db.add(
            CallTransaction(
                request_id=request.request_id,
                twilio_call_sid=pending_sid(attempt),
                call_type=CallType.CUSTOMER_CALLBACK,
                call_status="dialing",
                started_at=clock.utcnow(),
            )
        )
        db.commit()

    twiml_url, status_url = attempt_urls(
        settings.public_base_url, CALLBACK_TWIML_PATH, CALLBACK_STATUS_PATH, attempt
    )
    try:
        call_sid = dialer.place_call(
            to=to_number,
            from_number=settings.twilio_phone_number,
            twiml_url=twiml_url,
            status_callback_url=status_url,
            timeout_seconds=settings.outbound_ring_timeout_seconds,
            time_limit_seconds=settings.max_call_duration_seconds,
            machine_detection=settings.callback_machine_detection,
        )
    except Exception:
        logger.exception("customer callback dial failed request_id=%s", request_id)
        _abandon_failed_callback(factory, settings, request_id, job_id)
        return "dial_failed"

    with write_lock, factory() as db:
        stored = _store_real_callback_sid(db, request_id, call_sid)
        db.commit()
    if stored:
        logger.info(
            "customer callback dialed request_id=%s call_sid=%s to=%s",
            request_id,
            call_sid,
            mask_phone(to_number),
        )
    return "dialed"


def _abandon_failed_callback(
    factory: sessionmaker[Session],
    settings: Settings,
    request_id: uuid.UUID,
    job_id: uuid.UUID,
) -> None:
    """Drop a placeholder left by a rejected callback dial, then schedule a retry."""
    with write_lock, factory() as db:
        request = db.get(ServiceRequest, request_id)
        job = db.get(BackgroundJob, job_id)
        if request is None or job is None:
            db.commit()
            return
        pending = _open_callback_call(db, request_id)
        if pending is not None and not is_pending_sid(pending.twilio_call_sid):
            db.commit()
            return
        if pending is not None:
            db.delete(pending)
            db.flush()
        if _open_callback_call(db, request_id) is None:
            _fail_or_retry(db, request, job, settings, clock.utcnow())
        db.commit()


def _store_real_callback_sid(db: Session, request_id: uuid.UUID, call_sid: str) -> bool:
    pending = _latest_callback_call(db, request_id)
    if pending is None:
        return False
    if pending.twilio_call_sid == call_sid:
        return True
    if not is_pending_sid(pending.twilio_call_sid):
        return False
    pending.twilio_call_sid = call_sid
    pending.call_status = "queued"
    pending.updated_at = clock.utcnow()
    return True


def recover_interrupted_callbacks(
    factory: sessionmaker[Session],
    settings: Settings,
    lookup: AttemptLookup | None = None,
) -> int:
    """Close callback jobs left in progress by a restart. Does not dial.

    A job with no stored CallSid is failed closed. Twilio may already have
    accepted that call, so a new dial could ring the customer twice.
    """
    closed = 0
    with write_lock, factory() as db:
        jobs = list(
            db.scalars(
                select(BackgroundJob)
                .where(BackgroundJob.job_type == JobType.CUSTOMER_CALLBACK)
                .where(BackgroundJob.job_status == JobStatus.IN_PROGRESS)
            ).all()
        )
        for job in jobs:
            request = db.get(ServiceRequest, job.request_id)
            if request is None:
                fail_job(job)
                closed += 1
                continue
            if request.callback_status == CallbackStatus.SENT:
                complete_job(job)
                closed += 1
                continue
            if request.callback_status == CallbackStatus.SKIPPED:
                complete_job(job)
                closed += 1
                continue
            if request.callback_status == CallbackStatus.FAILED:
                fail_job(job)
                closed += 1
                continue
            call = _latest_callback_call(db, request.request_id)
            if call is not None and is_pending_sid(call.twilio_call_sid) and call.ended_at is None:
                found = lookup_sid(
                    lookup,
                    attempt_from_pending(call.twilio_call_sid),
                    request.customer_phone,
                    settings.twilio_phone_number,
                )
                if found is not None:
                    call.twilio_call_sid = found
                    call.updated_at = clock.utcnow()
                    continue
                call.ended_at = clock.utcnow()
                call.call_status = "failed"
                call.error_message = "interrupted"
                call.updated_at = clock.utcnow()
                _fail_closed(request, job)
                closed += 1
                continue
            if call is not None and call.ended_at is None:
                continue
            if call is not None and call.ended_at is not None:
                _reconcile_terminal(
                    db,
                    request,
                    call,
                    call.call_status,
                    call.duration_seconds,
                    settings,
                )
                closed += 1
                continue
            _fail_closed(request, job)
            closed += 1
        db.commit()
    if closed:
        logger.info("recovered interrupted callback jobs count=%s", closed)
    return closed


def enqueue_missing_callback_jobs(factory: sessionmaker[Session]) -> int:
    """Create the one callback job for a finished request that does not have it yet."""
    created = 0
    with write_lock, factory() as db:
        rows = list(
            db.scalars(
                select(ServiceRequest)
                .where(ServiceRequest.request_status == RequestStatus.COMPLETED)
                .where(ServiceRequest.callback_status == CallbackStatus.PENDING)
                .where(ServiceRequest.outcome.is_not(None))
            ).all()
        )
        for request in rows:
            key = customer_callback_idempotency_key(request.request_id)
            existing = db.scalar(select(BackgroundJob).where(BackgroundJob.idempotency_key == key))
            enqueue_job(
                db,
                request_id=request.request_id,
                job_type=JobType.CUSTOMER_CALLBACK,
                idempotency_key=key,
            )
            if existing is None:
                created += 1
        db.commit()
    if created:
        logger.info("enqueued missing customer callback jobs count=%s", created)
    return created


def build_callback_twiml(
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
    """Return Say/Pause TwiML for the stored outcome. Speech is not a model."""
    if not _signature_ok(
        settings, form, signature, signature_settings, path, query, forwarded_proto, forwarded_host, host
    ):
        return WebhookResult(403, "forbidden", "text/plain")
    call_sid = form.get("CallSid", "")
    if _CALL_SID.fullmatch(call_sid) is None:
        return WebhookResult(404, "unknown call", "text/plain")
    remember_attempt_sid(factory, call_sid=call_sid, query=query, call_type=CallType.CUSTOMER_CALLBACK)
    with write_lock, factory() as db:
        call = _callback_call_by_sid(db, call_sid)
        if call is None:
            return WebhookResult(404, "unknown call", "text/plain")
        request = db.get(ServiceRequest, call.request_id)
        if request is None or request.outcome is None:
            return WebhookResult(200, hangup(), "text/xml")
        if _destination_mismatch(settings, form, request.customer_phone):
            if call.error_message != _SPOKEN:
                call.error_message = _MISMATCH
                call.updated_at = clock.utcnow()
            db.commit()
            logger.info("customer callback destination mismatch call_sid=%s", call_sid)
            return WebhookResult(200, hangup(), "text/xml")
        if _is_fax(form.get("AnsweredBy")) and call.error_message != _SPOKEN:
            call.error_message = _FAX
            call.updated_at = clock.utcnow()
            db.commit()
            return WebhookResult(200, hangup(), "text/xml")
        script = _script(request)
        call.error_message = _SPOKEN
        call.updated_at = clock.utcnow()
        if call.ended_at is not None and request.callback_status != CallbackStatus.SENT:
            # Status arrived before Twilio fetched TwiML. Delivery is now known,
            # so a retry that was scheduled from that status is cancelled.
            _mark_sent(db, request, call, _callback_job(db, request.request_id), clock.utcnow())
        db.commit()
    body = callback_message_twiml(script, pause_seconds=settings.callback_pause_seconds)
    return WebhookResult(200, body, "text/xml")


def build_callback_status(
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
    """Record a callback status. A repeat does not schedule another attempt."""
    if not _signature_ok(
        settings, form, signature, signature_settings, path, query, forwarded_proto, forwarded_host, host
    ):
        return WebhookResult(403, "forbidden", "text/plain")
    call_sid = form.get("CallSid", "")
    status = _normalize_status(form.get("CallStatus", ""))
    if _CALL_SID.fullmatch(call_sid) is None:
        return WebhookResult(404, "unknown call", "text/plain")
    remember_attempt_sid(factory, call_sid=call_sid, query=query, call_type=CallType.CUSTOMER_CALLBACK)
    with write_lock, factory() as db:
        call = _callback_call_by_sid(db, call_sid)
        if call is None:
            return WebhookResult(404, "unknown call", "text/plain")
        request = db.get(ServiceRequest, call.request_id)
        if request is None:
            return WebhookResult(404, "unknown call", "text/plain")
        duration = _duration(form.get("CallDuration"))
        if status in _PROGRESS or status == "":
            if status:
                call.call_status = status
                call.updated_at = clock.utcnow()
            if duration is not None and call.duration_seconds is None:
                call.duration_seconds = duration
            db.commit()
            return WebhookResult(200, "ok", "text/plain")
        _reconcile_terminal(db, request, call, status, duration, settings)
        db.commit()
    logger.info("customer callback status call_sid=%s status=%s", call_sid, status or "unknown")
    return WebhookResult(200, "ok", "text/plain")


def _reconcile_terminal(
    db: Session,
    request: ServiceRequest,
    call: CallTransaction,
    status: str,
    duration: int | None,
    settings: Settings,
) -> None:
    now = clock.utcnow()
    normalized = _normalize_status(status)
    if call.ended_at is not None and request.callback_status in {
        CallbackStatus.SENT,
        CallbackStatus.FAILED,
        CallbackStatus.SKIPPED,
    }:
        if duration is not None and call.duration_seconds is None:
            call.duration_seconds = duration
        call.updated_at = now
        return
    if call.ended_at is None:
        call.ended_at = now
    if normalized:
        call.call_status = normalized
    if duration is not None and call.duration_seconds is None:
        call.duration_seconds = duration
    elif call.started_at is not None and call.duration_seconds is None:
        started = call.started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        call.duration_seconds = max(0, int((now - started).total_seconds()))
    call.updated_at = now
    job = _callback_job(db, request.request_id)
    if call.error_message in _DELIVERED:
        _mark_sent(db, request, call, job, now)
        return
    if request.callback_status in {CallbackStatus.SENT, CallbackStatus.SKIPPED}:
        _complete_open_job(job, now)
        return
    _fail_or_retry(db, request, job, settings, now)


def _mark_sent(
    db: Session,
    request: ServiceRequest,
    call: CallTransaction,
    job: BackgroundJob | None,
    now: datetime,
) -> None:
    del db
    if request.callback_status in {CallbackStatus.PENDING, CallbackStatus.FAILED}:
        apply_callback_transition(request, CallbackStatus.IN_PROGRESS, now=now)
    if request.callback_status == CallbackStatus.IN_PROGRESS:
        apply_callback_transition(request, CallbackStatus.SENT, now=now)
    call.outcome = request.outcome
    if call.error_message == _SPOKEN:
        call.error_message = None
    if job is None:
        return
    if job.job_status == JobStatus.IN_PROGRESS:
        complete_job(job, now=now)
    elif job.job_status == JobStatus.PENDING:
        # A failure status scheduled a retry before this proof of delivery arrived.
        cancel_job(job, now=now)


def _fail_or_retry(
    db: Session,
    request: ServiceRequest,
    job: BackgroundJob | None,
    settings: Settings,
    now: datetime,
) -> None:
    del db
    if request.callback_status == CallbackStatus.PENDING:
        apply_callback_transition(request, CallbackStatus.IN_PROGRESS, now=now)
    if request.callback_status == CallbackStatus.IN_PROGRESS:
        apply_callback_transition(request, CallbackStatus.FAILED, now=now)
    if job is None or request.callback_status != CallbackStatus.FAILED:
        return
    if job.job_status != JobStatus.IN_PROGRESS:
        return
    if job.attempt_count < settings.callback_max_attempts:
        delay = backoff_seconds(job.attempt_count, settings.callback_backoff_seconds)
        reschedule_job(job, scheduled_at=now + timedelta(seconds=delay), now=now)
        logger.info(
            "customer callback retry scheduled request_id=%s attempt=%s delay_seconds=%s",
            request.request_id,
            job.attempt_count,
            delay,
        )
        return
    fail_job(job, now=now)
    logger.info(
        "customer callback failed request_id=%s attempts=%s",
        request.request_id,
        job.attempt_count,
    )


def _fail_closed(request: ServiceRequest, job: BackgroundJob) -> None:
    now = clock.utcnow()
    if request.callback_status == CallbackStatus.PENDING:
        apply_callback_transition(request, CallbackStatus.IN_PROGRESS, now=now)
    if request.callback_status == CallbackStatus.IN_PROGRESS:
        apply_callback_transition(request, CallbackStatus.FAILED, now=now)
    if job.job_status == JobStatus.IN_PROGRESS:
        fail_job(job, now=now)
    logger.info("callback recovery refused redial request_id=%s", request.request_id)


def _skip_unreachable(request: ServiceRequest, job: BackgroundJob) -> None:
    now = clock.utcnow()
    if request.callback_status == CallbackStatus.FAILED:
        apply_callback_transition(request, CallbackStatus.SKIPPED, now=now)
    elif request.callback_status == CallbackStatus.PENDING:
        apply_callback_transition(request, CallbackStatus.SKIPPED, now=now)
    elif request.callback_status == CallbackStatus.IN_PROGRESS:
        apply_callback_transition(request, CallbackStatus.FAILED, now=now)
        apply_callback_transition(request, CallbackStatus.SKIPPED, now=now)
    if job.job_status == JobStatus.IN_PROGRESS:
        complete_job(job, now=now)


def _mark_failed(request: ServiceRequest) -> None:
    now = clock.utcnow()
    if request.callback_status == CallbackStatus.PENDING:
        apply_callback_transition(request, CallbackStatus.IN_PROGRESS, now=now)
    if request.callback_status == CallbackStatus.IN_PROGRESS:
        apply_callback_transition(request, CallbackStatus.FAILED, now=now)


def _script(request: ServiceRequest) -> str:
    if request.outcome is None:
        return (
            "This is SpeakEase, an AI research prototype. "
            "The outcome could not be verified. Nothing should be treated as accepted."
        )
    if request.scenario_type is None:
        return _fallback_script(request.outcome, request.outcome_details)
    try:
        scenario = registry.get(request.scenario_type)
    except UnknownScenarioError:
        return _fallback_script(request.outcome, request.outcome_details)
    details = request.outcome_details if isinstance(request.outcome_details, dict) else None
    spoken = scenario.summarize_callback(request.outcome, details)
    if request.outcome == Outcome.UNCERTAIN and _claims_acceptance(spoken):
        return _fallback_script(request.outcome, details)
    return spoken


def _fallback_script(outcome: Outcome, details: dict | None) -> str:
    from app.scenarios.callback_copy import render_callback

    return render_callback(
        "This is SpeakEase, an AI research prototype, calling back about your simulated test.",
        outcome,
        None,
        details,
    )


def _claims_acceptance(text: str) -> bool:
    lowered = text.casefold()
    return "was confirmed" in lowered or "was successful" in lowered


def _complete_open_job(job: BackgroundJob | None, now: datetime) -> None:
    if job is not None and job.job_status == JobStatus.IN_PROGRESS:
        complete_job(job, now=now)


def _callback_job(db: Session, request_id: uuid.UUID) -> BackgroundJob | None:
    return db.scalar(
        select(BackgroundJob)
        .where(BackgroundJob.request_id == request_id)
        .where(BackgroundJob.job_type == JobType.CUSTOMER_CALLBACK)
    )


def _callback_call_by_sid(db: Session, call_sid: str) -> CallTransaction | None:
    call = db.scalar(select(CallTransaction).where(CallTransaction.twilio_call_sid == call_sid))
    if call is None or call.call_type != CallType.CUSTOMER_CALLBACK:
        return None
    return call


def _open_callback_call(db: Session, request_id: uuid.UUID) -> CallTransaction | None:
    return db.scalar(
        select(CallTransaction)
        .where(CallTransaction.request_id == request_id)
        .where(CallTransaction.call_type == CallType.CUSTOMER_CALLBACK)
        .where(CallTransaction.ended_at.is_(None))
        .order_by(CallTransaction.created_at.desc())
    )


def _latest_callback_call(db: Session, request_id: uuid.UUID) -> CallTransaction | None:
    return db.scalar(
        select(CallTransaction)
        .where(CallTransaction.request_id == request_id)
        .where(CallTransaction.call_type == CallType.CUSTOMER_CALLBACK)
        .order_by(CallTransaction.created_at.desc())
    )


def _open_call_count(db: Session) -> int:
    count = db.scalar(select(func.count()).select_from(CallTransaction).where(CallTransaction.ended_at.is_(None)))
    return int(count or 0)


def _callback_calls_today(db: Session, now: datetime) -> int:
    start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    count = db.scalar(
        select(func.count())
        .select_from(CallTransaction)
        .where(CallTransaction.call_type == CallType.CUSTOMER_CALLBACK)
        .where(CallTransaction.created_at >= start)
    )
    return int(count or 0)


def _destination_mismatch(settings: Settings, form: dict[str, str], customer_phone: str) -> bool:
    raw_to = form.get("To")
    if raw_to:
        try:
            dialed = require_e164(raw_to)
        except ValueError:
            return True
        if dialed != customer_phone:
            return True
    raw_from = form.get("From")
    if settings.twilio_phone_number and raw_from:
        try:
            caller = require_e164(raw_from)
        except ValueError:
            return True
        if caller != settings.twilio_phone_number:
            return True
    return False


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
        logger.warning("callback webhook account sid mismatch")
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


def _duration(value: str | None) -> int | None:
    if value is None or not value.strip().isdigit():
        return None
    return int(value)
