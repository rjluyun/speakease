"""Deterministic intake decisions.

The model proposes a scenario and fields. This module merges them into a draft,
validates the draft with the scenario registry, and chooses the words the
caller hears. It never selects a phone number or marks a request authorized.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.enums import ScenarioType
from app.jsonutil import to_jsonable
from app.phone import mask_text
from app.scenarios import registry
from app.scenarios.errors import BudgetExceededError, ScenarioValidationError
from app.scenarios.guards import find_payment_violations, find_phi_violations
from app.scenarios.menu import MENU, MENU_BY_ID

_APPROVALS = frozenset(
    {
        "yes",
        "yes please",
        "yes i approve",
        "yes i approve this",
        "yes i approve that",
        "yes i approve this request",
        "yeah",
        "yep",
        "yup",
        "i approve",
        "i approve this",
        "i approve that",
        "i approve this request",
        "approved",
        "go ahead",
        "please go ahead",
        "confirm",
        "confirmed",
        "i confirm",
        "that is correct",
        "that's correct",
        "that is right",
        "that's right",
        "correct",
        "do it",
        "please do",
        "sounds good",
        "that works",
        "ok",
        "okay",
    }
)
_APPROVAL_BLOCK = re.compile(
    r"\b(but|except|change|actually|wait|not|don't|dont|no|instead|different)\b",
    re.IGNORECASE,
)
_UNSAFE_SAY = re.compile(
    r"\b(placed the order|you're booked|you are booked|i charged|dialing|i will call|approved and)\b",
    re.IGNORECASE,
)
_MENU_ALIASES = {pizza.item_id: pizza.item_id for pizza in MENU}
_MENU_ALIASES.update({pizza.name.casefold(): pizza.item_id for pizza in MENU})
_CONSULTATION = {
    "general checkup": "GENERAL_CHECKUP",
    "general_checkup": "GENERAL_CHECKUP",
    "checkup": "GENERAL_CHECKUP",
    "dental": "DENTAL",
    "vision": "VISION",
    "eye exam": "VISION",
    "physiotherapy": "PHYSIOTHERAPY",
    "physio": "PHYSIOTHERAPY",
    "physical therapy": "PHYSIOTHERAPY",
}
_SEATING = {"indoor": "INDOOR", "outdoor": "OUTDOOR", "bar": "BAR", "any": "ANY"}
_REQUIRED = {
    ScenarioType.FOOD_ORDER: ("menu_item_id", "size", "quantity", "customer_name", "authorized_budget"),
    ScenarioType.SUPPORT_INQUIRY: ("customer_name", "question", "reference_id"),
    ScenarioType.APPOINTMENT_BOOKING: ("patient_name", "consultation_type", "window_start", "window_end"),
    ScenarioType.RESTAURANT_RESERVATION: ("guest_name", "party_size", "window_start", "window_end"),
    ScenarioType.ITEM_AVAILABILITY: ("item_name", "quantity"),
}
_LABELS = {
    "menu_item_id": "which pizza",
    "size": "a size",
    "quantity": "how many",
    "customer_name": "a fictional name",
    "authorized_budget": "your budget",
    "question": "the question",
    "reference_id": "a fictional reference id",
    "patient_name": "a fictional name",
    "consultation_type": "the kind of visit",
    "window_start": "a start time with a timezone",
    "window_end": "an end time with a timezone",
    "guest_name": "a fictional name",
    "party_size": "the party size",
    "item_name": "the item",
    "hold_name": "a fictional name for the hold",
}

PHI_SPEECH = (
    "I can't take symptoms, diagnoses, medical history, insurance, or ID numbers. "
    "I can only book a general visit type inside a time window."
)
PAYMENT_SPEECH = "I can't take payment, card, fee, or deposit details. This is a simulated test call."
ASK_SCENARIO = (
    "I can help with a simulated food order, support question, appointment, "
    "restaurant reservation, or item availability check. Which one is this?"
)
GOODBYE = (
    "Thanks. I recorded your approval and I'll contact the allowlisted test desk next. "
    "This call is a simulation, so nothing is booked or charged. Goodbye."
)
DURATION_SPEECH = "This test call has reached its time limit, so I will not place the request. Goodbye."
SILENCE_SPEECH = "I have not heard you, so I will not place the test request. Goodbye."
SILENCE_CHECK = "Are you still there? I have not placed the test request."
REPEAT_SPEECH = "I didn't catch that. Please say it one more time, without payment or medical details."


@dataclass
class IntakeState:
    phase: str
    scenario: ScenarioType | None
    draft: dict[str, Any]
    budget: Decimal | None
    payload_input: dict[str, Any] | None


@dataclass
class TurnEffect:
    state: IntakeState
    speech: str
    use_model_say: bool


def is_explicit_approval(text: str) -> bool:
    """True only for a short, unambiguous yes after the summary was spoken."""
    cleaned = text.replace(",", " ").casefold()
    cleaned = " ".join(cleaned.split()).strip(" .!?")
    if not cleaned or _APPROVAL_BLOCK.search(cleaned):
        return False
    return cleaned in _APPROVALS


def say_is_safe(text: str) -> bool:
    if not text or not text.strip():
        return False
    if find_phi_violations(text) or find_payment_violations(text):
        return False
    if _UNSAFE_SAY.search(text):
        return False
    masked = mask_text(text)
    return masked == text


def clean_utterance(text: str) -> str:
    cleaned = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
    return " ".join(cleaned.split())[:500]


def coerce_scenario(value: object) -> ScenarioType | None:
    if not isinstance(value, str):
        return None
    try:
        return ScenarioType(value.strip().upper())
    except ValueError:
        return None


# Model output cannot choose a number, a status, or skip the server's approval.
_DROPPED_FIELDS = frozenset(
    {
        "phone",
        "phone_number",
        "customer_phone",
        "target_phone",
        "to",
        "from",
        "from_number",
        "dial",
        "outcome",
        "request_status",
        "callback_status",
        "call_sid",
        "twilio_call_sid",
        "target_id",
        "authorized",
        "skip_approval",
        "skip_confirmation",
    }
)


def scalar_fields(payload: dict) -> tuple[ScenarioType | None, dict[str, Any]]:
    scenario = coerce_scenario(payload.get("scenario"))
    raw = payload.get("fields")
    fields: dict[str, Any] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(key, str) or key.strip().casefold() in _DROPPED_FIELDS:
                continue
            if value is None or isinstance(value, (str, int, float, bool)):
                fields[key] = value
    return scenario, fields


def apply_extraction(state: IntakeState, *, scenario: ScenarioType | None, fields: dict[str, Any], say: str) -> TurnEffect:
    """Merge one extraction into ``state`` and choose the next spoken line."""
    active = scenario or state.scenario
    draft = {} if scenario is not None and scenario != state.scenario else dict(state.draft)
    budget = None if active != ScenarioType.FOOD_ORDER else state.budget
    if active is None:
        return TurnEffect(state=_collecting(None, {}, None), speech=ASK_SCENARIO, use_model_say=False)

    normalized, parsed_budget = _normalize(active, fields)
    if parsed_budget is not None:
        budget = parsed_budget
    draft.update(normalized)
    refusal = _refusal_code(active, draft, fields)
    if refusal:
        safe_draft = _without_sensitive(active, draft)
        return TurnEffect(
            state=_collecting(active, safe_draft, budget),
            speech=speech_for_code(refusal),
            use_model_say=False,
        )

    missing = _missing(active, draft, budget)
    if missing:
        speech = say if say_is_safe(say) else _ask(missing)
        return TurnEffect(
            state=_collecting(active, draft, budget),
            speech=speech,
            use_model_say=say_is_safe(say),
        )

    payload_input = _payload_input(active, draft)
    try:
        validated = registry.get(active).validate_payload(payload_input, authorized_budget=budget)
    except BudgetExceededError as exc:
        return TurnEffect(
            state=_collecting(active, draft, budget),
            speech=speech_for_budget(exc),
            use_model_say=False,
        )
    except ScenarioValidationError as exc:
        return TurnEffect(
            state=_collecting(active, _drop_failed(active, draft, exc.code), budget),
            speech=speech_for_code(exc.code),
            use_model_say=False,
        )

    dumped = to_jsonable(validated.model_dump(mode="json"))
    confirmed = IntakeState(
        phase="confirming",
        scenario=active,
        draft=draft,
        budget=budget,
        payload_input=payload_input,
    )
    return TurnEffect(state=confirmed, speech=summarize(active, dumped, budget), use_model_say=False)


def speech_for_code(code: str) -> str:
    if code.startswith("PHI"):
        return PHI_SPEECH
    if code == "PAYMENT_REFUSED":
        return PAYMENT_SPEECH
    if code == "UNKNOWN_MENU_ITEM":
        return (
            "That pizza isn't on the fictional menu. "
            "I can take Margherita, Pepperoni, or Veggie Supreme, in small, medium, or large."
        )
    if code in {"EXTRAS_REFUSED", "SUBSTITUTE_REFUSED"}:
        return "I can't add extras, substitutions, or swaps. Let's stick to the item as listed."
    if code == "ACCOUNT_CHANGE_REFUSED":
        return "I can't change an account, password, or plan. I can only ask one approved question."
    if code in {"WINDOW_INVALID", "WINDOW_TOO_WIDE", "OUTSIDE_WINDOW", "TIMEZONE_REQUIRED"}:
        return (
            "I need a timezone-aware start and end, at most fourteen days apart, "
            "and any preferred time has to fall inside that window."
        )
    if code == "INVALID_NAME":
        return "I need a fictional personal name, using letters only."
    if code == "INVALID_REFERENCE":
        return "I need a short fictional reference id that includes a letter, not a real account number."
    if code == "HOLD_NAME_REQUIRED":
        return "A same-day hold needs a fictional name."
    if code == "BUDGET_EXCEEDED":
        return "That estimated total is over the budget. Choose a smaller size, fewer items, or a higher budget."
    return "I couldn't accept those details. Please say the missing part again, without payment or medical information."


def speech_for_budget(exc: BudgetExceededError) -> str:
    total = Decimal(str(exc.total)).quantize(Decimal("0.01"))
    budget = Decimal(str(exc.budget)).quantize(Decimal("0.01"))
    return (
        f"The estimated total is {total}, which is over the {budget} dollar budget. "
        "Choose a smaller size, fewer pizzas, or a higher budget."
    )


def summarize(scenario: ScenarioType, payload: dict[str, Any], budget: Decimal | None) -> str:
    """Read the summary from the validated payload, not from model speech."""
    if scenario == ScenarioType.FOOD_ORDER:
        pizza = MENU_BY_ID.get(str(payload.get("menu_item_id")))
        name = pizza.name if pizza else str(payload.get("menu_item_id"))
        return (
            f"Here is the simulated food order: {payload.get('quantity')} {str(payload.get('size')).lower()} "
            f"{name} for {payload.get('customer_name')}, estimated total {payload.get('estimated_total')} dollars, "
            f"within a {budget} dollar budget. No extras or payment. "
            "Say yes if you approve, or tell me what to change."
        )
    if scenario == ScenarioType.SUPPORT_INQUIRY:
        question = str(payload.get("question") or "")
        if len(question) > 180:
            question = question[:177] + "..."
        return (
            f"Here is the simulated support question from {payload.get('customer_name')}, "
            f"reference {payload.get('reference_id')}: {question} "
            "No account changes or fees. Say yes if you approve, or tell me what to change."
        )
    if scenario == ScenarioType.APPOINTMENT_BOOKING:
        kind = str(payload.get("consultation_type") or "").replace("_", " ").lower()
        return (
            f"Here is the simulated appointment for {payload.get('patient_name')}: a {kind} between "
            f"{payload.get('window_start')} and {payload.get('window_end')}. "
            "I will not collect medical details. Say yes if you approve, or tell me what to change."
        )
    if scenario == ScenarioType.RESTAURANT_RESERVATION:
        return (
            f"Here is the simulated reservation for {payload.get('guest_name')}, "
            f"party of {payload.get('party_size')}, between {payload.get('window_start')} and "
            f"{payload.get('window_end')}. No deposit. "
            "Say yes if you approve, or tell me what to change."
        )
    hold = "with a same-day hold" if payload.get("request_hold") else "without a hold"
    price = payload.get("max_price")
    price_text = f", max price {price}" if price else ""
    variant = payload.get("variant")
    variant_text = f", variant {variant}" if variant else ""
    return (
        f"Here is the simulated stock check for {payload.get('quantity')} {payload.get('item_name')}"
        f"{variant_text}{price_text}, {hold}. No prepayment or substitutes. "
        "Say yes if you approve, or tell me what to change."
    )


def prompt_draft(state: IntakeState) -> dict[str, Any]:
    draft = {key: _json_ready(value) for key, value in state.draft.items()}
    if state.budget is not None:
        draft["authorized_budget"] = format(state.budget, "f")
    return draft


def _collecting(scenario: ScenarioType | None, draft: dict[str, Any], budget: Decimal | None) -> IntakeState:
    return IntakeState(phase="collecting", scenario=scenario, draft=draft, budget=budget, payload_input=None)


def _missing(scenario: ScenarioType, draft: dict[str, Any], budget: Decimal | None) -> list[str]:
    missing = [name for name in _REQUIRED[scenario] if name != "authorized_budget" and draft.get(name) in (None, "")]
    if scenario == ScenarioType.FOOD_ORDER and budget is None:
        missing.append("authorized_budget")
    if scenario == ScenarioType.ITEM_AVAILABILITY and draft.get("request_hold") is True and not draft.get("hold_name"):
        missing.append("hold_name")
    return missing


def _ask(missing: list[str]) -> str:
    labels = [_LABELS.get(name, name.replace("_", " ")) for name in missing[:4]]
    return "I still need " + ", ".join(labels) + "."


def _refusal_code(scenario: ScenarioType, draft: dict[str, Any], fields: dict[str, Any]) -> str | None:
    texts = [value for value in list(draft.values()) + list(fields.values()) if isinstance(value, str)]
    if scenario == ScenarioType.APPOINTMENT_BOOKING:
        for text in texts:
            codes = find_phi_violations(text)
            if codes:
                return codes[0]
    for text in texts:
        if find_payment_violations(text):
            return "PAYMENT_REFUSED"
    return None


def _without_sensitive(scenario: ScenarioType, draft: dict[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for key, value in draft.items():
        if isinstance(value, str) and find_payment_violations(value):
            continue
        if scenario == ScenarioType.APPOINTMENT_BOOKING and isinstance(value, str) and find_phi_violations(value):
            continue
        kept[key] = value
    return kept


def _drop_failed(scenario: ScenarioType, draft: dict[str, Any], code: str) -> dict[str, Any]:
    kept = _without_sensitive(scenario, draft)
    if code == "UNKNOWN_MENU_ITEM":
        kept.pop("menu_item_id", None)
    if code == "INVALID_NAME":
        for key in ("customer_name", "patient_name", "guest_name", "hold_name"):
            kept.pop(key, None)
    if code == "INVALID_REFERENCE":
        kept.pop("reference_id", None)
    return kept


def _payload_input(scenario: ScenarioType, draft: dict[str, Any]) -> dict[str, Any]:
    allowed = set(registry.get(scenario).payload_model.model_fields)
    payload = {key: value for key, value in draft.items() if key in allowed and value is not None}
    if scenario == ScenarioType.ITEM_AVAILABILITY and payload.get("request_hold") is not True:
        payload.pop("hold_name", None)
        payload["request_hold"] = False
    return payload


def _normalize(scenario: ScenarioType, fields: dict[str, Any]) -> tuple[dict[str, Any], Decimal | None]:
    budget = _money(fields.get("authorized_budget")) if "authorized_budget" in fields else None
    payload: dict[str, Any] = {}
    if scenario == ScenarioType.FOOD_ORDER:
        _put(payload, "menu_item_id", _menu_id(fields.get("menu_item_id")))
        _put(payload, "size", _size(fields.get("size")))
        _put(payload, "quantity", _quantity(fields.get("quantity"), 5))
        _put(payload, "customer_name", _text(fields.get("customer_name"), 80))
        _put(payload, "notes", _text(fields.get("notes"), 200))
    elif scenario == ScenarioType.SUPPORT_INQUIRY:
        _put(payload, "customer_name", _text(fields.get("customer_name"), 80))
        _put(payload, "question", _text(fields.get("question"), 500))
        _put(payload, "reference_id", _text(fields.get("reference_id"), 20))
    elif scenario == ScenarioType.APPOINTMENT_BOOKING:
        _put(payload, "patient_name", _text(fields.get("patient_name"), 80))
        _put(payload, "consultation_type", _consultation(fields.get("consultation_type")))
        _put(payload, "window_start", _aware_datetime(fields.get("window_start")))
        _put(payload, "window_end", _aware_datetime(fields.get("window_end")))
        _put(payload, "preferred_time", _aware_datetime(fields.get("preferred_time")))
        _put(payload, "notes", _text(fields.get("notes"), 240))
    elif scenario == ScenarioType.RESTAURANT_RESERVATION:
        _put(payload, "guest_name", _text(fields.get("guest_name"), 80))
        _put(payload, "party_size", _quantity(fields.get("party_size"), 12))
        _put(payload, "window_start", _aware_datetime(fields.get("window_start")))
        _put(payload, "window_end", _aware_datetime(fields.get("window_end")))
        _put(payload, "seating_preference", _seating(fields.get("seating_preference")))
        _put(payload, "dietary_note", _text(fields.get("dietary_note"), 200))
    else:
        _put(payload, "item_name", _text(fields.get("item_name"), 120))
        _put(payload, "variant", _text(fields.get("variant"), 80))
        _put(payload, "quantity", _quantity(fields.get("quantity"), 10))
        price = _money(fields.get("max_price")) if "max_price" in fields else None
        if price is not None:
            payload["max_price"] = price
        held = _bool(fields.get("request_hold")) if "request_hold" in fields else None
        if held is not None:
            payload["request_hold"] = held
        _put(payload, "hold_name", _text(fields.get("hold_name"), 80))
    return payload, budget


def _put(payload: dict[str, Any], key: str, value: Any) -> None:
    if value is not None and value != "":
        payload[key] = value


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    return cleaned[:limit]


def _menu_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    key = " ".join(value.casefold().split())
    key = key.removesuffix(" pizza").strip()
    if key in _MENU_ALIASES:
        return _MENU_ALIASES[key]
    cleaned = key.strip()
    return cleaned or None


def _size(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip().upper()
    mapped = {"S": "SMALL", "M": "MEDIUM", "L": "LARGE"}.get(key, key)
    if mapped in {"SMALL", "MEDIUM", "LARGE"}:
        return mapped
    return None


def _quantity(value: object, upper: int) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    number: int | None = None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    if number is None or number < 1 or number > upper:
        return None
    return number


def _money(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, str):
            cleaned = value.strip().replace("$", "").replace(",", "")
            if not cleaned:
                return None
            amount = Decimal(cleaned)
        else:
            amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if amount <= 0 or amount > Decimal("10000"):
        return None
    return amount.quantize(Decimal("0.01"))


def _bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        key = value.strip().casefold()
        if key in {"true", "yes", "y", "hold"}:
            return True
        if key in {"false", "no", "n"}:
            return False
    return None


def _consultation(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    key = " ".join(value.casefold().replace("_", " ").split())
    if key.upper() in {"GENERAL_CHECKUP", "DENTAL", "VISION", "PHYSIOTHERAPY"}:
        return key.upper()
    return _CONSULTATION.get(key)


def _seating(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip().casefold()
    if key.upper() in {"INDOOR", "OUTDOOR", "BAR", "ANY"}:
        return key.upper()
    return _SEATING.get(key)


def _aware_datetime(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    from datetime import datetime

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.isoformat()


def _json_ready(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    return value
