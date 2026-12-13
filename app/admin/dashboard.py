"""Read-only queries and view models for the admin dashboard.

Rows are copied into plain strings before they reach a template. Phone
numbers are masked here. Call SIDs, transcripts, and credential-like fields
are left out.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

import app.scenarios  # noqa: F401  (registers summarize_callback)
from app.enums import CallType, Outcome, RequestStatus, ScenarioType
from app.models import CallTransaction, ServiceRequest
from app.scenarios.errors import UnknownScenarioError
from app.scenarios.menu import MENU_BY_ID
from app.scenarios.registry import registry
from app.admin.redact import mask_number, present_text, sensitive_key

LIST_LIMIT = 100
_PENDING = frozenset(
    {
        RequestStatus.IN_PROGRESS,
        RequestStatus.AUTHORIZED,
        RequestStatus.CALLING_TARGET,
    }
)
_LEG_ORDER = (
    CallType.CUSTOMER_INBOUND,
    CallType.TARGET_OUTBOUND,
    CallType.CUSTOMER_CALLBACK,
)
_LEG_LABELS = {
    CallType.CUSTOMER_INBOUND: "Inbound customer",
    CallType.TARGET_OUTBOUND: "Outbound target",
    CallType.CUSTOMER_CALLBACK: "Customer callback",
}
logger = logging.getLogger("speakease.admin")
_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


@dataclass(frozen=True)
class FilterInput:
    from_date: str
    to_date: str
    request_id: str
    scenario_type: str
    status: str
    outcome: str


@dataclass(frozen=True)
class ParsedFilters:
    from_dt: datetime | None
    to_dt: datetime | None
    request_id: uuid.UUID | None
    scenario_type: ScenarioType | None
    status: RequestStatus | None
    outcome: Outcome | None
    reject: bool
    errors: tuple[str, ...]


@dataclass(frozen=True)
class CallLeg:
    call_type: str
    label: str
    status: str
    started_at: str
    ended_at: str
    duration: str
    masked_number: str


@dataclass(frozen=True)
class RequestRow:
    request_id: str
    created_at: str
    scenario: str
    scenario_label: str
    masked_customer: str
    target_name: str
    summary: str
    request_status: str
    inbound_status: str
    outbound_status: str
    callback_status: str
    outcome: str
    duration_seconds: str
    duration_label: str
    verified_summary: str
    failure_reason: str
    outcome_rows: tuple[tuple[str, str], ...]
    legs: tuple[CallLeg, ...]


@dataclass(frozen=True)
class ScenarioCount:
    scenario_type: str
    label: str
    total: int
    confirmed: int
    unsuccessful: int
    uncertain: int
    pending: int


@dataclass(frozen=True)
class DashboardPage:
    total: int
    confirmed: int
    unsuccessful: int
    uncertain: int
    pending: int
    incomplete: int
    scenarios: tuple[ScenarioCount, ...]
    requests: tuple[RequestRow, ...]
    matched: int
    truncated: bool
    filters: FilterInput
    errors: tuple[str, ...]
    scenario_options: tuple[tuple[str, str], ...]
    status_options: tuple[str, ...]
    outcome_options: tuple[str, ...]


def load_dashboard(db: Session, raw: FilterInput, secrets: tuple[str, ...]) -> DashboardPage:
    """Load matching requests. The session is only used to read."""
    parsed = parse_filters(raw)
    stmt = select(ServiceRequest).options(
        selectinload(ServiceRequest.calls),
        selectinload(ServiceRequest.target),
    )
    rows = list(db.scalars(stmt).all())
    matched = [row for row in rows if _matches(row, parsed)]
    matched.sort(key=lambda row: (_as_utc(row.created_at), str(row.request_id)), reverse=True)
    visible = matched[:LIST_LIMIT]
    return DashboardPage(
        total=len(matched),
        confirmed=sum(1 for row in matched if row.outcome == Outcome.CONFIRMED),
        unsuccessful=sum(1 for row in matched if row.outcome == Outcome.UNSUCCESSFUL),
        uncertain=sum(1 for row in matched if row.outcome == Outcome.UNCERTAIN),
        pending=sum(1 for row in matched if row.request_status in _PENDING),
        incomplete=sum(1 for row in matched if row.request_status == RequestStatus.INCOMPLETE),
        scenarios=_breakdown(matched),
        requests=tuple(_request_row(row, secrets) for row in visible),
        matched=len(matched),
        truncated=len(matched) > LIST_LIMIT,
        filters=raw,
        errors=parsed.errors,
        scenario_options=tuple((item.value, _label(item.value)) for item in ScenarioType),
        status_options=tuple(item.value for item in RequestStatus),
        outcome_options=tuple(item.value for item in Outcome),
    )


def parse_filters(raw: FilterInput) -> ParsedFilters:
    errors: list[str] = []
    from_day = _date_or_error(raw.from_date, "From date must be YYYY-MM-DD.", errors)
    to_day = _date_or_error(raw.to_date, "To date must be YYYY-MM-DD.", errors)
    if from_day is not None and to_day is not None and from_day > to_day:
        errors.append("From date must be on or before to date.")
        from_day = None
        to_day = None
    request_id = _uuid_or_error(raw.request_id, errors)
    scenario = _enum_or_error(raw.scenario_type, ScenarioType, "Scenario filter is not one of the five scenarios.", errors)
    status = _enum_or_error(raw.status, RequestStatus, "Status filter is not a request status.", errors)
    outcome = _enum_or_error(
        raw.outcome,
        Outcome,
        "Outcome filter is not CONFIRMED, UNSUCCESSFUL, or UNCERTAIN.",
        errors,
    )
    from_dt = datetime.combine(from_day, time.min, tzinfo=timezone.utc) if from_day else None
    to_dt = (
        datetime.combine(to_day + timedelta(days=1), time.min, tzinfo=timezone.utc) if to_day else None
    )
    return ParsedFilters(
        from_dt=from_dt,
        to_dt=to_dt,
        request_id=request_id,
        scenario_type=scenario,
        status=status,
        outcome=outcome,
        reject=bool(errors),
        errors=tuple(errors),
    )


def _matches(row: ServiceRequest, parsed: ParsedFilters) -> bool:
    if parsed.reject:
        return False
    created = _as_utc(row.created_at)
    if parsed.from_dt is not None and created < parsed.from_dt:
        return False
    if parsed.to_dt is not None and created >= parsed.to_dt:
        return False
    if parsed.request_id is not None and row.request_id != parsed.request_id:
        return False
    if parsed.scenario_type is not None and row.scenario_type != parsed.scenario_type:
        return False
    if parsed.status is not None and row.request_status != parsed.status:
        return False
    if parsed.outcome is not None and row.outcome != parsed.outcome:
        return False
    return True


def _breakdown(rows: list[ServiceRequest]) -> tuple[ScenarioCount, ...]:
    buckets = {item: _empty_bucket() for item in ScenarioType}
    unspecified = _empty_bucket()
    for row in rows:
        bucket = unspecified if row.scenario_type is None else buckets[row.scenario_type]
        bucket["total"] += 1
        if row.outcome == Outcome.CONFIRMED:
            bucket["confirmed"] += 1
        elif row.outcome == Outcome.UNSUCCESSFUL:
            bucket["unsuccessful"] += 1
        elif row.outcome == Outcome.UNCERTAIN:
            bucket["uncertain"] += 1
        if row.request_status in _PENDING:
            bucket["pending"] += 1
    listed = [
        ScenarioCount(item.value, _label(item.value), **buckets[item])
        for item in ScenarioType
    ]
    if unspecified["total"]:
        listed.append(ScenarioCount("UNSPECIFIED", "Not identified", **unspecified))
    return tuple(listed)


def _request_row(row: ServiceRequest, secrets: tuple[str, ...]) -> RequestRow:
    calls = list(row.calls)
    inbound = _latest(calls, CallType.CUSTOMER_INBOUND)
    outbound = _latest(calls, CallType.TARGET_OUTBOUND)
    seconds = _duration_total(calls)
    return RequestRow(
        request_id=str(row.request_id),
        created_at=_format_ts(row.created_at),
        scenario=row.scenario_type.value if row.scenario_type is not None else "",
        scenario_label=_label(row.scenario_type.value) if row.scenario_type is not None else "Not identified",
        masked_customer=mask_number(row.customer_phone),
        target_name=_target_name(row, secrets),
        summary=_request_summary(row, secrets),
        request_status=row.request_status.value,
        inbound_status=inbound.call_status if inbound is not None else "",
        outbound_status=outbound.call_status if outbound is not None else "",
        callback_status=row.callback_status.value,
        outcome=row.outcome.value if row.outcome is not None else "",
        duration_seconds="" if seconds is None else str(seconds),
        duration_label=_format_duration(seconds),
        verified_summary=_verified_summary(row, secrets),
        failure_reason=_failure_reason(row, secrets),
        outcome_rows=_outcome_rows(row.outcome_details, secrets),
        legs=_legs(row, calls),
    )


def _legs(row: ServiceRequest, calls: list[CallTransaction]) -> tuple[CallLeg, ...]:
    legs: list[CallLeg] = []
    for call_type in _LEG_ORDER:
        matches = [call for call in calls if call.call_type == call_type]
        matches.sort(key=lambda call: (_as_utc(call.created_at), str(call.call_id)))
        number = _leg_number(call_type, row)
        if not matches:
            legs.append(
                CallLeg(
                    call_type=call_type.value,
                    label=_LEG_LABELS[call_type],
                    status="No call recorded",
                    started_at="—",
                    ended_at="—",
                    duration="—",
                    masked_number=number,
                )
            )
            continue
        for call in matches:
            legs.append(
                CallLeg(
                    call_type=call_type.value,
                    label=_LEG_LABELS[call_type],
                    status=present_text(call.call_status, (), limit=40) or "—",
                    started_at=_format_ts(call.started_at),
                    ended_at=_format_ts(call.ended_at),
                    duration=_format_duration(call.duration_seconds),
                    masked_number=number,
                )
            )
    return tuple(legs)


def _leg_number(call_type: CallType, row: ServiceRequest) -> str:
    if call_type == CallType.TARGET_OUTBOUND:
        target = row.target
        if target is None:
            return "—"
        return mask_number(target.phone_number)
    return mask_number(row.customer_phone)


def _request_summary(row: ServiceRequest, secrets: tuple[str, ...]) -> str:
    payload = row.request_payload if isinstance(row.request_payload, dict) else None
    if row.scenario_type is None or payload is None:
        return "No approved details yet"
    builders = {
        ScenarioType.FOOD_ORDER: _food_summary,
        ScenarioType.SUPPORT_INQUIRY: _support_summary,
        ScenarioType.APPOINTMENT_BOOKING: _appointment_summary,
        ScenarioType.RESTAURANT_RESERVATION: _reservation_summary,
        ScenarioType.ITEM_AVAILABILITY: _availability_summary,
    }
    text = builders[row.scenario_type](payload)
    return present_text(text, secrets, limit=180) or "No approved details yet"


def _food_summary(payload: dict) -> str:
    item_id = str(payload.get("menu_item_id") or "")
    pizza = MENU_BY_ID.get(item_id)
    item = pizza.name if pizza is not None else (item_id or "pizza")
    size = str(payload.get("size") or "").lower()
    quantity = payload.get("quantity", "")
    name = payload.get("customer_name") or ""
    parts = [str(quantity).strip(), size.strip(), item.strip()]
    text = " ".join(part for part in parts if part)
    if name:
        text = f"{text} for {name}".strip()
    return text or "Food order"


def _support_summary(payload: dict) -> str:
    question = str(payload.get("question") or "").strip()
    return question or "Support inquiry"


def _appointment_summary(payload: dict) -> str:
    kind = str(payload.get("consultation_type") or "consultation").replace("_", " ").lower()
    name = str(payload.get("patient_name") or "").strip()
    text = f"{kind} for {name}".strip() if name else kind
    return text or "Appointment booking"


def _reservation_summary(payload: dict) -> str:
    party = payload.get("party_size", "")
    name = str(payload.get("guest_name") or "").strip()
    text = f"Party of {party}".strip()
    if name:
        text = f"{text} for {name}"
    return text or "Restaurant reservation"


def _availability_summary(payload: dict) -> str:
    quantity = payload.get("quantity", "")
    item = str(payload.get("item_name") or "item").strip()
    text = f"{quantity} {item}".strip()
    return text or "Item availability"


def _verified_summary(row: ServiceRequest, secrets: tuple[str, ...]) -> str:
    if row.scenario_type is None or row.outcome is None:
        return ""
    details = row.outcome_details if isinstance(row.outcome_details, dict) else None
    try:
        text = registry.get(row.scenario_type).summarize_callback(row.outcome, details)
    except (UnknownScenarioError, TypeError, ValueError):
        logger.error("admin callback summary skipped")
        return ""
    if not isinstance(text, str) or text == "":
        return ""
    return present_text(text, secrets, limit=500)


def _failure_reason(row: ServiceRequest, secrets: tuple[str, ...]) -> str:
    if not isinstance(row.failure_reason, str) or row.failure_reason.strip() == "":
        return ""
    return present_text(row.failure_reason, secrets, limit=240)


def _outcome_rows(details: object, secrets: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    if not isinstance(details, dict):
        return ()
    rows: list[tuple[str, str]] = []
    for key, value in details.items():
        if sensitive_key(key):
            continue
        rendered = _detail_value(value, secrets)
        if rendered is None:
            continue
        label = str(key).replace("_", " ")
        rows.append((present_text(label, (), limit=40), rendered))
    return tuple(rows)


def _detail_value(value: object, secrets: tuple[str, ...]) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        text = present_text(value, secrets, limit=240)
        return text or None
    return None


def _target_name(row: ServiceRequest, secrets: tuple[str, ...]) -> str:
    target = row.target
    if target is None or not isinstance(target.target_name, str) or target.target_name.strip() == "":
        return "—"
    return present_text(target.target_name, secrets, limit=80) or "—"


def _latest(calls: list[CallTransaction], call_type: CallType) -> CallTransaction | None:
    matches = [call for call in calls if call.call_type == call_type]
    if not matches:
        return None
    return max(matches, key=lambda call: (_as_utc(call.created_at), str(call.call_id)))


def _duration_total(calls: list[CallTransaction]) -> int | None:
    values = [call.duration_seconds for call in calls if call.duration_seconds is not None]
    if not values:
        return None
    return sum(values)


def _format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    minutes, remain = divmod(int(seconds), 60)
    if minutes:
        return f"{minutes}m {remain}s"
    return f"{remain}s"


def _format_ts(value: datetime | None) -> str:
    if value is None:
        return "—"
    return _as_utc(value).strftime("%Y-%m-%d %H:%M UTC")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _label(value: str) -> str:
    return value.replace("_", " ").title()


def _empty_bucket() -> dict[str, int]:
    return {"total": 0, "confirmed": 0, "unsuccessful": 0, "uncertain": 0, "pending": 0}


def _clip_query(value: str, limit: int = 64) -> str:
    return value.strip()[:limit]


def filter_input_from_strings(
    *,
    from_date: str = "",
    to_date: str = "",
    request_id: str = "",
    scenario_type: str = "",
    status: str = "",
    outcome: str = "",
) -> FilterInput:
    return FilterInput(
        from_date=_clip_query(from_date, 32),
        to_date=_clip_query(to_date, 32),
        request_id=_clip_query(request_id, 64),
        scenario_type=_clip_query(scenario_type, 64),
        status=_clip_query(status, 32),
        outcome=_clip_query(outcome, 32),
    )


def _date_or_error(value: str, message: str, errors: list[str]) -> date | None:
    if value == "":
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        errors.append(message)
        return None


def _uuid_or_error(value: str, errors: list[str]) -> uuid.UUID | None:
    if value == "":
        return None
    if _UUID.fullmatch(value) is None:
        errors.append("Request ID must be a UUID.")
        return None
    return uuid.UUID(value)


def _enum_or_error(value: str, enum_cls: type, message: str, errors: list[str]):
    if value == "":
        return None
    try:
        return enum_cls(value)
    except ValueError:
        errors.append(message)
        return None
