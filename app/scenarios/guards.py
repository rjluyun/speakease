"""Fail-closed checks shared by scenario validators.

Appointment text is scanned for symptoms, diagnoses, history, insurance, and
identity numbers. Every scenario scans free text for payment requests. Date
windows are timezone-aware and capped so a caller cannot approve an open-ended
slot.
"""

from __future__ import annotations

import enum
import re
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, ValidationError

from app.enums import Outcome, ScenarioType
from app.scenarios.errors import ScenarioValidationError

MAX_APPROVED_WINDOW = timedelta(days=14)

_SYMPTOMS = (
    "symptom",
    "symptoms",
    "pain",
    "ache",
    "aching",
    "fever",
    "cough",
    "nausea",
    "vomiting",
    "bleed",
    "bleeding",
    "headache",
    "migraine",
    "rash",
    "dizzy",
    "dizziness",
    "infection",
    "swelling",
    "sore",
    "fatigue",
    "diarrhea",
    "constipation",
    "shortness of breath",
    "chest pain",
    "injury",
    "injured",
)
_DIAGNOSES = (
    "diagnosis",
    "diagnosed",
    "cancer",
    "diabetes",
    "hypertension",
    "asthma",
    "covid",
    "hiv",
    "aids",
    "depression",
    "anxiety",
    "bipolar",
    "arthritis",
    "pneumonia",
    "disease",
    "disorder",
    "syndrome",
    "tumor",
    "malignant",
)
_HISTORY = (
    "medical history",
    "history of",
    "medication",
    "medications",
    "prescription",
    "dosage",
    "allergic",
    "allergy",
    "surgery",
    "hospitalized",
    "pregnant",
    "pregnancy",
)
_INSURANCE = (
    "insurance",
    "insurer",
    "medicaid",
    "medicare",
    "member id",
    "subscriber",
    "copay",
    "deductible",
    "group number",
    "policy number",
)
_IDENTIFIERS = (
    "ssn",
    "social security",
    "passport",
    "driver license",
    "driver's license",
    "date of birth",
    "birth date",
    "mrn",
    "medical record",
)
_PAYMENTS = (
    "credit card",
    "debit card",
    "card number",
    "cvv",
    "cvc",
    "routing number",
    "bank account",
    "payment",
    "prepay",
    "prepayment",
    "deposit",
    "charge my",
    "refund",
    "venmo",
    "paypal",
    "cash app",
    "fee",
    "fees",
)
_ACCOUNT_CHANGE = re.compile(
    r"\b(change|update|reset|cancel|close|upgrade)\b.{0,40}\b(account|password|email|address|plan)\b",
    re.IGNORECASE,
)
_EXTRAS = re.compile(r"\b(extra|add|adding|substitute|substitution|swap|upsize)\b", re.IGNORECASE)
_SUBSTITUTE = re.compile(r"\b(substitut\w*|replacement|instead of|or similar)\b", re.IGNORECASE)
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_LONG_DIGITS = re.compile(r"\b\d{8,}\b")
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_NAME = re.compile(r"^[A-Za-z][A-Za-z .'-]{1,79}$")
_REFERENCE = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9-]{4,20}$")


def parse_model(model: type[BaseModel], data: object, *, scenario_type: ScenarioType, code: str) -> BaseModel:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first.get("loc", ()))
        detail = first.get("msg", "invalid value")
        message = f"{location}: {detail}" if location else str(detail)
        raise ScenarioValidationError(message, code=code, scenario_type=scenario_type) from exc


def find_phi_violations(text: str | None) -> list[str]:
    """Return PHI category codes found in ``text``. Empty when the text is safe."""
    if not text or not text.strip():
        return []
    codes: list[str] = []
    if _contains_any(text, _SYMPTOMS):
        codes.append("PHI_SYMPTOM")
    if _contains_any(text, _DIAGNOSES):
        codes.append("PHI_DIAGNOSIS")
    if _contains_any(text, _HISTORY):
        codes.append("PHI_HISTORY")
    if _contains_any(text, _INSURANCE):
        codes.append("PHI_INSURANCE")
    if _contains_any(text, _IDENTIFIERS) or _SSN.search(text) or _LONG_DIGITS.search(text):
        codes.append("PHI_IDENTIFIER")
    return codes


def assert_no_phi(text: str | None, *, scenario_type: ScenarioType) -> None:
    codes = find_phi_violations(text)
    if codes:
        raise ScenarioValidationError(
            "Refusing sensitive medical or identity details",
            code=codes[0],
            scenario_type=scenario_type,
        )


def assert_no_phi_in_model(model: BaseModel, *, scenario_type: ScenarioType) -> None:
    for value in _string_values(model):
        assert_no_phi(value, scenario_type=scenario_type)


def find_payment_violations(text: str | None) -> bool:
    if not text or not text.strip():
        return False
    return _contains_any(text, _PAYMENTS) or _CARD.search(text) is not None


def assert_no_payment(text: str | None, *, scenario_type: ScenarioType) -> None:
    if find_payment_violations(text):
        raise ScenarioValidationError(
            "Payments, fees, deposits, and card details are not allowed",
            code="PAYMENT_REFUSED",
            scenario_type=scenario_type,
        )


def assert_no_payment_in_model(model: BaseModel, *, scenario_type: ScenarioType) -> None:
    for value in _string_values(model):
        assert_no_payment(value, scenario_type=scenario_type)


def assert_no_account_change(text: str | None, *, scenario_type: ScenarioType) -> None:
    if text and _ACCOUNT_CHANGE.search(text):
        raise ScenarioValidationError(
            "Account changes are outside the approved question",
            code="ACCOUNT_CHANGE_REFUSED",
            scenario_type=scenario_type,
        )


def assert_no_menu_extras(text: str | None, *, scenario_type: ScenarioType) -> None:
    if text and _EXTRAS.search(text):
        raise ScenarioValidationError(
            "Substitutions and extras are not allowed",
            code="EXTRAS_REFUSED",
            scenario_type=scenario_type,
        )


def assert_no_substitute(text: str | None, *, scenario_type: ScenarioType) -> None:
    if text and _SUBSTITUTE.search(text):
        raise ScenarioValidationError(
            "Substitutes are not allowed",
            code="SUBSTITUTE_REFUSED",
            scenario_type=scenario_type,
        )


def require_fictional_name(value: str, *, scenario_type: ScenarioType) -> str:
    cleaned = " ".join(value.split())
    if _NAME.fullmatch(cleaned) is None:
        raise ScenarioValidationError(
            "Name must be a fictional personal name using letters only",
            code="INVALID_NAME",
            scenario_type=scenario_type,
        )
    assert_no_phi(cleaned, scenario_type=scenario_type)
    return cleaned


def require_fictional_reference(value: str, *, scenario_type: ScenarioType) -> str:
    cleaned = value.strip()
    if _REFERENCE.fullmatch(cleaned) is None or re.search(r"\d{6,}", cleaned):
        raise ScenarioValidationError(
            "Reference must be a short fictional id containing a letter",
            code="INVALID_REFERENCE",
            scenario_type=scenario_type,
        )
    assert_no_phi(cleaned, scenario_type=scenario_type)
    assert_no_payment(cleaned, scenario_type=scenario_type)
    return cleaned


def validate_approved_window(
    start: datetime,
    end: datetime,
    *,
    scenario_type: ScenarioType,
    max_span: timedelta = MAX_APPROVED_WINDOW,
) -> None:
    _require_aware(start, scenario_type=scenario_type)
    _require_aware(end, scenario_type=scenario_type)
    if end <= start:
        raise ScenarioValidationError(
            "window_end must be after window_start",
            code="WINDOW_INVALID",
            scenario_type=scenario_type,
        )
    if end - start > max_span:
        raise ScenarioValidationError(
            "Approved window is too wide",
            code="WINDOW_TOO_WIDE",
            scenario_type=scenario_type,
        )


def assert_slot_in_window(
    slot: datetime,
    start: datetime,
    end: datetime,
    *,
    scenario_type: ScenarioType,
) -> None:
    _require_aware(slot, scenario_type=scenario_type)
    slot_utc = slot.astimezone(timezone.utc)
    if slot_utc < start.astimezone(timezone.utc) or slot_utc > end.astimezone(timezone.utc):
        raise ScenarioValidationError(
            "Slot is outside the approved window",
            code="OUTSIDE_WINDOW",
            scenario_type=scenario_type,
        )


def require_reason(outcome: Outcome, reason: str | None, *, scenario_type: ScenarioType) -> None:
    if outcome in {Outcome.UNSUCCESSFUL, Outcome.UNCERTAIN} and (reason is None or len(reason.strip()) < 3):
        raise ScenarioValidationError(
            "UNSUCCESSFUL and UNCERTAIN outcomes require a reason",
            code="REASON_REQUIRED",
            scenario_type=scenario_type,
        )


def reject_confirmation_fields(
    model: BaseModel,
    fields: tuple[str, ...],
    *,
    outcome: Outcome,
    scenario_type: ScenarioType,
) -> None:
    if outcome == Outcome.CONFIRMED:
        return
    for field in fields:
        if getattr(model, field) is not None:
            raise ScenarioValidationError(
                "Confirmation details are only stored when the outcome is CONFIRMED",
                code="CONFIRMATION_NOT_ALLOWED",
                scenario_type=scenario_type,
            )


def _require_aware(value: datetime, *, scenario_type: ScenarioType) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ScenarioValidationError(
            "Datetimes must be timezone-aware",
            code="TIMEZONE_REQUIRED",
            scenario_type=scenario_type,
        )


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    for term in terms:
        if re.search(rf"\b{re.escape(term)}\b", text, flags=re.IGNORECASE):
            return True
    return False


def _string_values(model: BaseModel) -> list[str]:
    values: list[str] = []
    for name in type(model).model_fields:
        value = getattr(model, name)
        if isinstance(value, enum.Enum):
            continue
        if isinstance(value, str):
            values.append(value)
    return values
