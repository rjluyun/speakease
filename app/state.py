"""Deterministic request and callback transitions.

Callers must use these functions. Writing ``request_status`` directly skips
the rules and is reserved for constructing fixtures.
"""

from __future__ import annotations

from datetime import datetime

from app.clock import utcnow
from app.enums import CallbackStatus, Outcome, RequestStatus
from app.jsonutil import to_jsonable
from app.models import ServiceRequest

# Specification of the legal request lifecycle. Terminal states have no exits.
REQUEST_TRANSITIONS: dict[RequestStatus, frozenset[RequestStatus]] = {
    RequestStatus.IN_PROGRESS: frozenset({RequestStatus.INCOMPLETE, RequestStatus.AUTHORIZED}),
    RequestStatus.AUTHORIZED: frozenset({RequestStatus.CALLING_TARGET}),
    RequestStatus.CALLING_TARGET: frozenset({RequestStatus.COMPLETED}),
    RequestStatus.INCOMPLETE: frozenset(),
    RequestStatus.COMPLETED: frozenset(),
}

CALLBACK_TRANSITIONS: dict[CallbackStatus, frozenset[CallbackStatus]] = {
    CallbackStatus.PENDING: frozenset({CallbackStatus.IN_PROGRESS, CallbackStatus.SKIPPED}),
    CallbackStatus.IN_PROGRESS: frozenset({CallbackStatus.SENT, CallbackStatus.FAILED}),
    CallbackStatus.FAILED: frozenset({CallbackStatus.IN_PROGRESS, CallbackStatus.SKIPPED}),
    CallbackStatus.SENT: frozenset(),
    CallbackStatus.SKIPPED: frozenset(),
}

_FAILURE_REASON_LIMIT = 2000


class InvalidStateTransition(Exception):
    """The requested status change is not in the state machine."""

    def __init__(self, current: RequestStatus, target: RequestStatus) -> None:
        self.current = current
        self.target = target
        super().__init__(f"Invalid request transition {current.value} -> {target.value}")


class InvalidCallbackTransition(Exception):
    """The requested callback status change is not allowed."""

    def __init__(self, current: CallbackStatus, target: CallbackStatus) -> None:
        self.current = current
        self.target = target
        super().__init__(f"Invalid callback transition {current.value} -> {target.value}")


class OutcomeRequiredError(Exception):
    """COMPLETED cannot be stored without CONFIRMED, UNSUCCESSFUL, or UNCERTAIN."""


class OutcomeNotAllowedError(Exception):
    """Outcome columns stay empty until the request is COMPLETED."""


def apply_callback_transition(
    request: ServiceRequest,
    target: CallbackStatus,
    *,
    now: datetime | None = None,
) -> None:
    current = request.callback_status
    if target not in CALLBACK_TRANSITIONS[current]:
        raise InvalidCallbackTransition(current, target)
    request.callback_status = target
    request.updated_at = now or utcnow()


def apply_request_transition(
    request: ServiceRequest,
    target: RequestStatus,
    *,
    outcome: Outcome | None = None,
    outcome_details: dict | None = None,
    failure_reason: str | None = None,
    now: datetime | None = None,
) -> None:
    """Move ``request`` to ``target`` or raise if the edge does not exist.

    ``outcome`` is required for COMPLETED and rejected for every other status.
    INCOMPLETE skips the callback when it is still PENDING, because the
    customer never approved an outbound call.
    """
    moment = now or utcnow()
    current = request.request_status
    if target not in REQUEST_TRANSITIONS[current]:
        raise InvalidStateTransition(current, target)
    if target == RequestStatus.COMPLETED:
        if outcome is None:
            raise OutcomeRequiredError("COMPLETED requires an outcome")
    elif outcome is not None or outcome_details is not None:
        raise OutcomeNotAllowedError("outcome can only be set when completing a request")
    if failure_reason is not None and target not in {RequestStatus.INCOMPLETE, RequestStatus.COMPLETED}:
        raise ValueError("failure_reason is only recorded for INCOMPLETE or COMPLETED")
    if failure_reason is not None and len(failure_reason) > _FAILURE_REASON_LIMIT:
        raise ValueError("failure_reason exceeds 2000 characters")

    request.request_status = target
    request.updated_at = moment
    if failure_reason is not None:
        request.failure_reason = failure_reason
    if target == RequestStatus.COMPLETED:
        request.outcome = outcome
        request.outcome_details = to_jsonable(outcome_details)
        request.completed_at = moment
        return
    if target == RequestStatus.INCOMPLETE and request.callback_status == CallbackStatus.PENDING:
        apply_callback_transition(request, CallbackStatus.SKIPPED, now=moment)
