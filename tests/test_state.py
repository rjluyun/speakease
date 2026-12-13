"""Request and callback transitions accept only the legal edges."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.enums import CallbackStatus, Outcome, RequestStatus, ScenarioType
from app.models import ServiceRequest
from app.state import (
    InvalidCallbackTransition,
    InvalidStateTransition,
    OutcomeNotAllowedError,
    OutcomeRequiredError,
    apply_callback_transition,
    apply_request_transition,
)

VALID_REQUEST_EDGES = {
    (RequestStatus.IN_PROGRESS, RequestStatus.INCOMPLETE),
    (RequestStatus.IN_PROGRESS, RequestStatus.AUTHORIZED),
    (RequestStatus.AUTHORIZED, RequestStatus.CALLING_TARGET),
    (RequestStatus.CALLING_TARGET, RequestStatus.COMPLETED),
}

VALID_CALLBACK_EDGES = {
    (CallbackStatus.PENDING, CallbackStatus.IN_PROGRESS),
    (CallbackStatus.PENDING, CallbackStatus.SKIPPED),
    (CallbackStatus.IN_PROGRESS, CallbackStatus.SENT),
    (CallbackStatus.IN_PROGRESS, CallbackStatus.FAILED),
    (CallbackStatus.FAILED, CallbackStatus.IN_PROGRESS),
    (CallbackStatus.FAILED, CallbackStatus.SKIPPED),
}


def _request(status: RequestStatus, callback: CallbackStatus = CallbackStatus.PENDING) -> ServiceRequest:
    return ServiceRequest(
        customer_phone="+15555550123",
        scenario_type=ScenarioType.SUPPORT_INQUIRY,
        request_status=status,
        callback_status=callback,
    )


@pytest.mark.parametrize("current", list(RequestStatus))
@pytest.mark.parametrize("target", list(RequestStatus))
def test_request_transition_matrix(current: RequestStatus, target: RequestStatus) -> None:
    request = _request(current)
    if (current, target) in VALID_REQUEST_EDGES:
        kwargs = {}
        if target == RequestStatus.COMPLETED:
            kwargs = {"outcome": Outcome.UNSUCCESSFUL, "failure_reason": "rejected"}
        apply_request_transition(request, target, **kwargs)
        assert request.request_status == target
        return
    with pytest.raises(InvalidStateTransition):
        apply_request_transition(request, target, outcome=Outcome.UNCERTAIN)
    assert request.request_status == current
    assert request.outcome is None


def test_happy_path_reaches_completed_with_outcome() -> None:
    moment = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    request = _request(RequestStatus.IN_PROGRESS)
    apply_request_transition(request, RequestStatus.AUTHORIZED, now=moment)
    apply_request_transition(request, RequestStatus.CALLING_TARGET, now=moment)
    apply_request_transition(
        request,
        RequestStatus.COMPLETED,
        outcome=Outcome.CONFIRMED,
        outcome_details={"confirmed_total": Decimal("13.00"), "eta_minutes": 30},
        now=moment,
    )
    assert request.request_status == RequestStatus.COMPLETED
    assert request.outcome == Outcome.CONFIRMED
    assert request.outcome_details == {"confirmed_total": "13.00", "eta_minutes": 30}
    assert request.completed_at == moment
    assert request.callback_status == CallbackStatus.PENDING


def test_completed_requires_outcome_and_does_not_mutate_on_failure() -> None:
    request = _request(RequestStatus.CALLING_TARGET)
    with pytest.raises(OutcomeRequiredError):
        apply_request_transition(request, RequestStatus.COMPLETED)
    assert request.request_status == RequestStatus.CALLING_TARGET
    assert request.outcome is None
    assert request.completed_at is None


def test_outcome_is_rejected_before_completion() -> None:
    request = _request(RequestStatus.IN_PROGRESS)
    with pytest.raises(OutcomeNotAllowedError):
        apply_request_transition(
            request,
            RequestStatus.AUTHORIZED,
            outcome=Outcome.CONFIRMED,
            outcome_details={"eta_minutes": 20},
        )
    assert request.request_status == RequestStatus.IN_PROGRESS
    assert request.outcome is None


def test_failure_reason_only_on_terminal_request_states() -> None:
    request = _request(RequestStatus.IN_PROGRESS)
    with pytest.raises(ValueError):
        apply_request_transition(request, RequestStatus.AUTHORIZED, failure_reason="too early")
    assert request.request_status == RequestStatus.IN_PROGRESS
    assert request.failure_reason is None


def test_incomplete_skips_a_pending_callback() -> None:
    request = _request(RequestStatus.IN_PROGRESS)
    apply_request_transition(request, RequestStatus.INCOMPLETE, failure_reason="customer hung up")
    assert request.request_status == RequestStatus.INCOMPLETE
    assert request.callback_status == CallbackStatus.SKIPPED
    assert request.completed_at is None
    assert request.outcome is None
    assert request.failure_reason == "customer hung up"


def test_incomplete_does_not_overwrite_a_finished_callback() -> None:
    request = _request(RequestStatus.IN_PROGRESS, CallbackStatus.SENT)
    apply_request_transition(request, RequestStatus.INCOMPLETE, failure_reason="late disconnect")
    assert request.callback_status == CallbackStatus.SENT


def test_failure_reason_length_is_bounded() -> None:
    request = _request(RequestStatus.IN_PROGRESS)
    with pytest.raises(ValueError):
        apply_request_transition(request, RequestStatus.INCOMPLETE, failure_reason="x" * 2001)
    assert request.request_status == RequestStatus.IN_PROGRESS


@pytest.mark.parametrize("current", list(CallbackStatus))
@pytest.mark.parametrize("target", list(CallbackStatus))
def test_callback_transition_matrix(current: CallbackStatus, target: CallbackStatus) -> None:
    request = _request(RequestStatus.IN_PROGRESS, current)
    if (current, target) in VALID_CALLBACK_EDGES:
        apply_callback_transition(request, target)
        assert request.callback_status == target
        return
    with pytest.raises(InvalidCallbackTransition):
        apply_callback_transition(request, target)
    assert request.callback_status == current
