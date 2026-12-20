"""Deterministic intake decisions.

The model proposes a scenario and fields. This module merges them into a draft,
validates the draft with the scenario registry, and chooses the words the
caller hears. It never selects a phone number or marks a request authorized.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app import clock
from app.enums import ScenarioType
from app.jsonutil import to_jsonable
from app.phone import mask_text
from app.scenarios import registry
from app.scenarios.errors import BudgetExceededError, ScenarioValidationError
from app.scenarios.guards import find_payment_violations, find_phi_violations, require_fictional_name
from app.scenarios.menu import MENU, MENU_BY_ID
from app.voice.numbers import money_mentioned, number_mentioned, parse_spoken_integer, spoken_count
from app.voice.when import DUBAI, parse_caller_window, party_size_spoken, spoken_dubai_window, zone_choice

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
    "window_start": "a day and time",
    "window_end": "a day and time",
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
LOOP_END_SPEECH = "I'm having trouble capturing that, so I won't place the test request. Goodbye."
_LOOP_END_AFTER = 4
_SCENARIO_ACK = {
    ScenarioType.FOOD_ORDER: "I got your food order request.",
    ScenarioType.SUPPORT_INQUIRY: "I got your support request.",
    ScenarioType.APPOINTMENT_BOOKING: "I got your appointment request.",
    ScenarioType.RESTAURANT_RESERVATION: "I got your restaurant reservation request.",
    ScenarioType.ITEM_AVAILABILITY: "I got your item check request.",
}
_NAME_FIELD = {
    ScenarioType.FOOD_ORDER: "customer_name",
    ScenarioType.SUPPORT_INQUIRY: "customer_name",
    ScenarioType.APPOINTMENT_BOOKING: "patient_name",
    ScenarioType.RESTAURANT_RESERVATION: "guest_name",
    ScenarioType.ITEM_AVAILABILITY: "hold_name",
}
_GENERIC_NAME_KEYS = ("name", "patient", "guest", "customer")
_NAME_LEAD_INS = (
    "the fictional name is",
    "fictional name is",
    "my name is",
    "this is",
    "call me",
    "it's",
    "it is",
)
_NAME_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "yes",
        "no",
        "please",
        "pizza",
        "order",
        "food",
        "appointment",
        "reservation",
        "support",
        "check",
        "want",
        "need",
        "book",
        "item",
        "availability",
        "checkup",
        "dental",
        "vision",
        "uh",
        "um",
        "hmm",
        "hm",
        "ah",
        "oh",
        "okay",
        "ok",
        "yeah",
        "yep",
        "hello",
        "hi",
        "thanks",
    }
)

# The server asks for one missing field. The first string is the specific
# reprompt (with an example). The second is the choice format after two misses.
_EXAMPLE = {
    "scenario": "Which is this: a food order, a support question, an appointment, a reservation, or an item check?",
    "menu_item_id": "Which pizza? For example, pepperoni.",
    "size": "What size? For example, large.",
    "quantity": "How many? For example, one.",
    "customer_name": "What fictional name should I use? For example, Alex.",
    "authorized_budget": "What's your budget in dollars? For example, thirty dollars.",
    "question": "What should I ask? For example, where is my order?",
    "reference_id": "What fictional reference id? For example, REF-1042.",
    "patient_name": "What fictional name should I use? For example, Alex.",
    "consultation_type": "What kind of visit? For example, a general checkup.",
    "window_start": "What day and time? For example, Friday at 7 PM, or tomorrow 3 to 4.",
    "window_end": "What day and time? For example, Friday at 7 PM, or tomorrow 3 to 4.",
    "guest_name": "What fictional name should I use? For example, Alex.",
    "party_size": "How many people? For example, four.",
    "item_name": "Which item? For example, sparkling water.",
    "hold_name": "What fictional name should I put on the hold? For example, Alex.",
    "confirm": "Say yes if you approve, or tell me what to change.",
}
_CHOICE = {
    "scenario": "Say food order, support question, appointment, reservation, or availability.",
    "menu_item_id": "Say margherita, pepperoni, or veggie supreme.",
    "size": "Say small, medium, or large.",
    "quantity": "Say a number from one to five.",
    "customer_name": "Say a fictional first and last name, like Alex Example.",
    "authorized_budget": "Say a budget, like thirty dollars.",
    "question": "Say the question I should ask the test desk.",
    "reference_id": "Say a short fictional reference, like REF-1042.",
    "patient_name": "Say a fictional first and last name, like Alex Example.",
    "consultation_type": "Say checkup, dental, vision, or physiotherapy.",
    "window_start": "Say a day and a time, like Friday at 7 PM, or tomorrow 3 to 4.",
    "window_end": "Say a day and a time, like Friday at 7 PM, or tomorrow 3 to 4.",
    "guest_name": "Say a fictional first and last name, like Alex Example.",
    "party_size": "Say how many people, from one to twelve.",
    "item_name": "Say the item name, like sparkling water.",
    "hold_name": "Say a fictional name for the hold, like Alex Example.",
    "confirm": "Say yes to approve, or say the field to change.",
}
_NARROW = {
    "scenario": "Say food order, support, appointment, reservation, or item check.",
    "menu_item_id": "Say the pizza name only.",
    "size": "Say small, medium, or large only.",
    "quantity": "Say just the number.",
    "customer_name": "Please say just a fictional first name, like Alex.",
    "authorized_budget": "Say just the dollar amount.",
    "question": "Say the question in a few words.",
    "reference_id": "Say just the fictional reference id.",
    "patient_name": "Please say just a fictional first name, like Alex.",
    "consultation_type": "Say checkup, dental, vision, or physiotherapy only.",
    "window_start": "Say just the day and time.",
    "window_end": "Say just the day and time.",
    "guest_name": "Please say just a fictional first name, like Alex.",
    "party_size": "Say just the number of people.",
    "item_name": "Say just the item name.",
    "hold_name": "Please say just a fictional first name, like Alex.",
    "confirm": "Say yes or no.",
}
_SCENARIO_HINTS = {
    ScenarioType.FOOD_ORDER: ("pizza", "food", "pepperoni", "margherita", "veggie"),
    ScenarioType.SUPPORT_INQUIRY: ("support", "ticket", "reference"),
    ScenarioType.APPOINTMENT_BOOKING: ("appointment", "checkup", "dental", "vision", "physio", "doctor", "clinic"),
    ScenarioType.RESTAURANT_RESERVATION: ("reservation", "restaurant", "table for", "party of"),
    ScenarioType.ITEM_AVAILABILITY: ("availability", "in stock", "stock check", "on hold"),
}
_TIME_HINT = re.compile(
    r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|today|tomorrow|tonight|"
    r"morning|afternoon|evening|utc|gmt|dubai|gst|uae)\b"
    r"|\b\d{1,2}(?::\d{2})?\s*(a\.?m\.?|p\.?m\.?)\b"
    r"|\b\d{4}-\d{2}-\d{2}\b",
    re.IGNORECASE,
)
# A start with no end is still a complete answer. The caller is not asked again.
_DEFAULT_WINDOW_HOURS = {
    ScenarioType.RESTAURANT_RESERVATION: 2,
    ScenarioType.APPOINTMENT_BOOKING: 1,
}
_ISO_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T\s]|$)")


@dataclass
class IntakeState:
    phase: str
    scenario: ScenarioType | None
    draft: dict[str, Any]
    budget: Decimal | None
    payload_input: dict[str, Any] | None
    miss_field: str | None = None
    miss_count: int = 0


@dataclass
class TurnEffect:
    state: IntakeState
    speech: str
    use_model_say: bool
    extracted: dict[str, Any] | None = None
    asked: str = ""
    hangup: bool = False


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


def apply_extraction(
    state: IntakeState,
    *,
    scenario: ScenarioType | None,
    fields: dict[str, Any],
    say: str,
    utterance: str = "",
    now: datetime | None = None,
    truncated: bool = False,
) -> TurnEffect:
    """Merge one extraction into ``state`` and choose the next spoken line.

    ``say`` is the model's proposed sentence. The server does not speak it.
    A non-empty validated value is kept when a later turn extracts null.
    A different non-empty value overwrites only when the caller said it
    (or when ``utterance`` is empty, which is the direct unit-test path).
    Reservation and appointment times come from the caller's words. The
    model's calendar date is not used when those words include a day or a clock.
    """
    del say
    moment = now if now is not None else clock.utcnow()
    active, switching = _active_scenario(state, scenario, utterance)
    if active is None:
        return note_unintelligible(state)

    draft = {} if switching else dict(state.draft)
    budget = None if active != ScenarioType.FOOD_ORDER else (None if switching else state.budget)
    asked_before = missing_field_names(state)
    extraction_empty = not any(value not in (None, "") for value in fields.values())
    fields = _with_caller_window(active, fields, utterance, moment)
    fields = _with_generic_name(active, fields, draft)
    normalized, parsed_budget = _normalize(active, fields, now=moment)
    changed: dict[str, Any] = {}
    for key, value in normalized.items():
        if not _can_overwrite(key, value, draft.get(key), utterance):
            continue
        if draft.get(key) != value:
            draft[key] = value
            changed[key] = value
    if _ensure_default_end(active, draft):
        changed["window_end"] = draft["window_end"]
    budget_changed = False
    if active == ScenarioType.FOOD_ORDER and parsed_budget is not None:
        allow_budget = (
            budget is None
            or not utterance.strip()
            or budget == parsed_budget
            or money_mentioned(parsed_budget, utterance)
        )
        if allow_budget and budget != parsed_budget:
            budget = parsed_budget
            budget_changed = True
    recovered = _recover_name(
        active,
        draft,
        utterance,
        asked_before=asked_before,
        extraction_empty=extraction_empty,
        truncated=truncated,
    )
    if recovered is not None:
        name_field, name_value = recovered
        if draft.get(name_field) != name_value:
            draft[name_field] = name_value
            changed[name_field] = name_value
    refusal = _refusal_code(active, draft, fields)
    if refusal:
        safe_draft = _without_sensitive(active, draft)
        return TurnEffect(
            state=_collecting(active, safe_draft, budget),
            speech=speech_for_code(refusal),
            use_model_say=False,
            extracted=changed,
            asked="refusal",
        )

    missing = _missing(active, draft, budget)
    if missing:
        newly_identified = (state.scenario is None or switching) and not changed and not budget_changed
        if newly_identified:
            ack = _SCENARIO_ACK.get(active, "I got your request.")
            return TurnEffect(
                state=_collecting(active, draft, budget),
                speech=f"{ack} {_ask(missing)}",
                use_model_say=False,
                extracted=changed,
                asked=missing[0],
            )
        if not changed and not budget_changed:
            held = _collecting(
                active,
                draft,
                budget,
                miss_field=state.miss_field,
                miss_count=state.miss_count,
            )
            return note_unintelligible(held)
        speech = _progress_speech(active, changed, draft, budget if budget_changed else None, missing)
        return TurnEffect(
            state=_collecting(active, draft, budget),
            speech=speech,
            use_model_say=False,
            extracted=changed,
            asked=missing[0],
        )

    payload_input = _payload_input(active, draft)
    try:
        validated = registry.get(active).validate_payload(payload_input, authorized_budget=budget)
    except BudgetExceededError as exc:
        return TurnEffect(
            state=_collecting(active, draft, budget),
            speech=speech_for_budget(exc),
            use_model_say=False,
            extracted=changed,
            asked="budget",
        )
    except ScenarioValidationError as exc:
        return TurnEffect(
            state=_collecting(active, _drop_failed(active, draft, exc.code), budget),
            speech=speech_for_code(exc.code),
            use_model_say=False,
            extracted=changed,
            asked="invalid",
        )

    dumped = to_jsonable(validated.model_dump(mode="json"))
    confirmed = IntakeState(
        phase="confirming",
        scenario=active,
        draft=draft,
        budget=budget,
        payload_input=payload_input,
    )
    return TurnEffect(
        state=confirmed,
        speech=summarize(active, dumped, budget),
        use_model_say=False,
        extracted=changed or dict(draft),
        asked="summary",
    )


def note_unintelligible(state: IntakeState) -> TurnEffect:
    """Reprompt the current field, then offer a choice after a second miss."""
    if state.phase == "confirming":
        count = state.miss_count + 1 if state.miss_field == "confirm" else 1
        kept = IntakeState(
            phase="confirming",
            scenario=state.scenario,
            draft=dict(state.draft),
            budget=state.budget,
            payload_input=None if state.payload_input is None else dict(state.payload_input),
            miss_field="confirm",
            miss_count=count,
        )
        if count >= _LOOP_END_AFTER:
            return TurnEffect(
                state=kept,
                speech=LOOP_END_SPEECH,
                use_model_say=False,
                extracted={},
                asked="confirm",
                hangup=True,
            )
        return TurnEffect(
            state=kept,
            speech=_failure_prompt("confirm", count),
            use_model_say=False,
            extracted={},
            asked="confirm",
        )
    if state.scenario is None:
        field = "scenario"
        draft: dict[str, Any] = {}
        budget = None
    else:
        missing = _missing(state.scenario, state.draft, state.budget)
        field = missing[0] if missing else "scenario"
        draft = dict(state.draft)
        budget = state.budget
    count = state.miss_count + 1 if state.miss_field == field else 1
    kept = _collecting(state.scenario, draft, budget, miss_field=field, miss_count=count)
    if count >= _LOOP_END_AFTER:
        return TurnEffect(
            state=kept,
            speech=LOOP_END_SPEECH,
            use_model_say=False,
            extracted={},
            asked=field,
            hangup=True,
        )
    return TurnEffect(
        state=kept,
        speech=_failure_prompt(field, count),
        use_model_say=False,
        extracted={},
        asked=field,
    )


def missing_field_names(state: IntakeState) -> list[str]:
    """Required fields still empty, in ask order. ``scenario`` when none is chosen."""
    if state.phase == "confirming":
        return []
    if state.scenario is None:
        return ["scenario"]
    return _missing(state.scenario, state.draft, state.budget)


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
            "I need the end to be after the start, at most fourteen days apart, "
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
            f"Here is the simulated appointment for {payload.get('patient_name')}: a {kind}, "
            f"{_window_phrase(payload)}. "
            "I will not collect medical details. Say yes to approve, or tell me what to change."
        )
    if scenario == ScenarioType.RESTAURANT_RESERVATION:
        return (
            f"Here is the simulated reservation for {payload.get('guest_name')}, "
            f"party of {payload.get('party_size')}, {_window_phrase(payload)}. No deposit. "
            "Say yes to approve, or tell me what to change."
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


def _collecting(
    scenario: ScenarioType | None,
    draft: dict[str, Any],
    budget: Decimal | None,
    *,
    miss_field: str | None = None,
    miss_count: int = 0,
) -> IntakeState:
    return IntakeState(
        phase="collecting",
        scenario=scenario,
        draft=draft,
        budget=budget,
        payload_input=None,
        miss_field=miss_field,
        miss_count=miss_count,
    )


def _missing(scenario: ScenarioType, draft: dict[str, Any], budget: Decimal | None) -> list[str]:
    missing = [name for name in _REQUIRED[scenario] if name != "authorized_budget" and draft.get(name) in (None, "")]
    if scenario == ScenarioType.FOOD_ORDER and budget is None:
        missing.append("authorized_budget")
    if scenario == ScenarioType.ITEM_AVAILABILITY and draft.get("request_hold") is True and not draft.get("hold_name"):
        missing.append("hold_name")
    return missing


def _ask(missing: list[str]) -> str:
    """Ask for the first missing field only."""
    if not missing:
        return ASK_SCENARIO
    return _EXAMPLE.get(missing[0], "I still need " + _LABELS.get(missing[0], missing[0].replace("_", " ")) + ".")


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


def _normalize(
    scenario: ScenarioType,
    fields: dict[str, Any],
    *,
    now: datetime | None = None,
) -> tuple[dict[str, Any], Decimal | None]:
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
        _put(payload, "window_start", _aware_datetime(fields.get("window_start"), now=now))
        _put(payload, "window_end", _aware_datetime(fields.get("window_end"), now=now))
        _put(payload, "preferred_time", _aware_datetime(fields.get("preferred_time"), now=now))
        _put(payload, "notes", _text(fields.get("notes"), 240))
    elif scenario == ScenarioType.RESTAURANT_RESERVATION:
        _put(payload, "guest_name", _text(fields.get("guest_name"), 80))
        _put(payload, "party_size", _quantity(fields.get("party_size"), 12))
        _put(payload, "window_start", _aware_datetime(fields.get("window_start"), now=now))
        _put(payload, "window_end", _aware_datetime(fields.get("window_end"), now=now))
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
    folded = value.casefold()
    for word, mapped in (("small", "SMALL"), ("medium", "MEDIUM"), ("large", "LARGE")):
        if re.search(rf"\b{word}\b", folded):
            return mapped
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
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            number = int(stripped)
        else:
            number = parse_spoken_integer(stripped)
            if number is None:
                match = re.search(r"\b\d+\b", stripped)
                if match:
                    number = int(match.group(0))
    if number is None or number < 1 or number > upper:
        return None
    return number


def _money(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, str):
            cleaned = value.strip().replace("$", "").replace(",", "")
            cleaned = re.sub(r"(?i)\b(dollars?|bucks?)\b", "", cleaned).strip()
            if not cleaned:
                return None
            try:
                amount = Decimal(cleaned)
            except InvalidOperation:
                spoken = parse_spoken_integer(cleaned)
                if spoken is None:
                    return None
                amount = Decimal(spoken)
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


def _aware_datetime(value: object, *, now: datetime | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        parsed = None
    if parsed is not None and parsed.tzinfo is not None and parsed.utcoffset() is not None:
        return parsed.isoformat()
    moment = now if now is not None else clock.utcnow()
    if parsed is not None and parsed.tzinfo is None and _ISO_PREFIX.match(text):
        # A clock with no offset is Dubai local time, not a missing answer.
        return parsed.replace(tzinfo=DUBAI).isoformat()
    spoken = parse_caller_window(text, now=moment, default_hours=1)
    if spoken is None:
        return None
    return spoken[0].isoformat()


def _with_caller_window(
    scenario: ScenarioType,
    fields: dict[str, Any],
    utterance: str,
    moment: datetime,
) -> dict[str, Any]:
    """Prefer the caller's words over a model-invented calendar date.

    A named zone other than Dubai or UTC drops the model's time so an Eastern
    offset cannot sneak in through the JSON. A start with no end uses the
    scenario's default length.
    """
    copied = dict(fields)
    if scenario not in _DEFAULT_WINDOW_HOURS:
        return copied
    if utterance.strip() and zone_choice(utterance) == "reject":
        copied.pop("window_start", None)
        copied.pop("window_end", None)
        copied.pop("preferred_time", None)
        return copied
    hours = _DEFAULT_WINDOW_HOURS[scenario]
    window = parse_caller_window(utterance, now=moment, default_hours=hours) if utterance.strip() else None
    if window is None:
        raw = copied.get("window_start")
        if isinstance(raw, str) and not _ISO_PREFIX.match(raw.strip()):
            window = parse_caller_window(raw, now=moment, default_hours=hours)
    if window is None:
        return copied
    start, end = window
    copied["window_start"] = start.isoformat()
    copied["window_end"] = end.isoformat()
    copied.pop("preferred_time", None)
    return copied


def _ensure_default_end(scenario: ScenarioType, draft: dict[str, Any]) -> bool:
    hours = _DEFAULT_WINDOW_HOURS.get(scenario)
    if hours is None or draft.get("window_end") not in (None, ""):
        return False
    start = _parse_aware(draft.get("window_start"))
    if start is None:
        return False
    draft["window_end"] = (start + timedelta(hours=hours)).isoformat()
    return True


def _window_phrase(payload: dict[str, Any]) -> str:
    start = _parse_aware(payload.get("window_start"))
    end = _parse_aware(payload.get("window_end"))
    if start is None or end is None:
        return f"between {payload.get('window_start')} and {payload.get('window_end')}"
    return spoken_dubai_window(start, end)


def _parse_aware(value: object) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _json_ready(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


def _active_scenario(
    state: IntakeState,
    scenario: ScenarioType | None,
    utterance: str,
) -> tuple[ScenarioType | None, bool]:
    """Return the scenario to keep and whether the draft should reset.

    A model that repeats a different scenario name does not wipe slots unless
    the caller actually named that scenario. An empty utterance (direct tests)
    still allows the switch.
    """
    if scenario is None or state.scenario is None or scenario == state.scenario:
        return scenario or state.scenario, False
    if not utterance.strip() or _scenario_mentioned(scenario, utterance):
        return scenario, True
    return state.scenario, False


def _scenario_mentioned(scenario: ScenarioType, utterance: str) -> bool:
    text = utterance.casefold()
    return any(hint in text for hint in _SCENARIO_HINTS.get(scenario, ()))


def _can_overwrite(key: str, new: Any, old: Any, utterance: str) -> bool:
    if new is None or new == "":
        return False
    # "3 to 4" is a time range. Those digits must not become the party size.
    # A turn with no time still accepts the model's party size, as before.
    if (
        key == "party_size"
        and isinstance(new, int)
        and utterance.strip()
        and parse_caller_window(utterance, now=clock.utcnow(), default_hours=1) is not None
        and not party_size_spoken(new, utterance)
    ):
        return False
    if old in (None, ""):
        return True
    if new == old:
        return True
    if not utterance.strip():
        return True
    return _mentioned(key, new, utterance)


def _mentioned(key: str, value: Any, utterance: str) -> bool:
    text = utterance.casefold()
    if key == "party_size" and isinstance(value, int):
        return party_size_spoken(value, utterance)
    if key == "quantity" and isinstance(value, int):
        return number_mentioned(value, text)
    if key in {"authorized_budget", "max_price"}:
        return money_mentioned(Decimal(str(value)), text)
    if key == "size" and isinstance(value, str):
        return value.casefold() in text
    if key == "menu_item_id" and isinstance(value, str):
        if value.casefold() in text:
            return True
        pizza = MENU_BY_ID.get(value)
        return bool(pizza and pizza.name.casefold() in text)
    if key == "consultation_type" and isinstance(value, str):
        folded = value.replace("_", " ").casefold()
        if folded in text or value.casefold() in text:
            return True
        return any(alias in text and code == value for alias, code in _CONSULTATION.items())
    if key == "seating_preference" and isinstance(value, str):
        return value.casefold() in text
    if key == "request_hold" and isinstance(value, bool):
        if value:
            return re.search(r"\b(yes|hold)\b", text) is not None
        return re.search(r"\b(no|without|don't|do not)\b", text) is not None
    if key in {"window_start", "window_end", "preferred_time"}:
        if _TIME_HINT.search(utterance) is not None:
            return True
        return parse_caller_window(utterance, now=clock.utcnow(), default_hours=1) is not None
    if isinstance(value, str):
        tokens = [token for token in re.findall(r"[a-z0-9]+", value.casefold()) if len(token) >= 2]
        return any(token in text for token in tokens)
    return False


def _failure_prompt(field: str, count: int) -> str:
    if count >= 3:
        return _NARROW.get(field, _NARROW["scenario"])
    if count >= 2:
        return _CHOICE.get(field, _CHOICE["scenario"])
    example = _EXAMPLE.get(field, _EXAMPLE["scenario"])
    return f"I didn't catch that. {example}"


def _with_generic_name(
    scenario: ScenarioType,
    fields: dict[str, Any],
    draft: dict[str, Any],
) -> dict[str, Any]:
    """Copy a generic name key onto the scenario's name field when that field is unset."""
    name_field = _NAME_FIELD.get(scenario)
    if name_field is None:
        return fields
    copied = dict(fields)
    if draft.get(name_field) not in (None, "") or copied.get(name_field) not in (None, ""):
        return copied
    for key in _GENERIC_NAME_KEYS:
        value = copied.get(key)
        if isinstance(value, str) and value.strip():
            copied[name_field] = value
            break
    return copied


def _recover_name(
    scenario: ScenarioType,
    draft: dict[str, Any],
    utterance: str,
    *,
    asked_before: list[str],
    extraction_empty: bool,
    truncated: bool,
) -> tuple[str, str] | None:
    """Fill a missing name from the transcript when extraction was truncated or empty.

    The remainder is kept only when it is 1–3 words and passes the same name,
    payment, and PHI checks as a model-extracted value. Nothing is invented.
    """
    name_field = _NAME_FIELD.get(scenario)
    if name_field is None or not asked_before or asked_before[0] != name_field:
        return None
    if draft.get(name_field) not in (None, ""):
        return None
    if not truncated and not extraction_empty:
        return None
    recovered = name_from_transcript(utterance, scenario=scenario)
    if recovered is None:
        return None
    return name_field, recovered


def name_from_transcript(utterance: str, *, scenario: ScenarioType) -> str | None:
    """Return a caller-stated fictional name, or None when the words are not a safe name."""
    text = " ".join(utterance.split()).strip(" .,!?;:")
    if not text:
        return None
    folded = text.casefold()
    for lead in _NAME_LEAD_INS:
        if folded == lead:
            return None
        prefix = lead + " "
        if folded.startswith(prefix):
            text = text[len(lead) :].strip(" .,!?;:")
            break
    words = text.split()
    if not 1 <= len(words) <= 3:
        return None
    if any(word.casefold().strip(".,!?;:") in _NAME_STOPWORDS for word in words):
        return None
    if find_payment_violations(text) or find_phi_violations(text):
        return None
    try:
        return require_fictional_name(text, scenario_type=scenario)
    except ScenarioValidationError:
        return None


def _progress_speech(
    scenario: ScenarioType,
    changed: dict[str, Any],
    draft: dict[str, Any],
    budget: Decimal | None,
    missing: list[str],
) -> str:
    ack = _acknowledge(scenario, changed, draft, budget)
    question = _ask(missing)
    if ack:
        return f"{ack} {question}"
    return question


def _acknowledge(
    scenario: ScenarioType,
    changed: dict[str, Any],
    draft: dict[str, Any],
    budget: Decimal | None,
) -> str:
    if scenario == ScenarioType.FOOD_ORDER:
        return _ack_food(changed, draft, budget)
    bits: list[str] = []
    spoke_window = False
    for key, value in changed.items():
        if key in {"notes", "dietary_note"}:
            continue
        if key in {"window_start", "window_end", "preferred_time"}:
            if not spoke_window:
                phrase = _window_phrase(draft)
                if phrase:
                    bits.append(phrase)
                spoke_window = True
            continue
        bits.append(str(value).replace("_", " "))
    if not bits:
        return "Got it." if changed or budget is not None else ""
    return "Got it — " + ", ".join(bits[:3]) + "."


def _ack_food(changed: dict[str, Any], draft: dict[str, Any], budget: Decimal | None) -> str:
    bits: list[str] = []
    if any(key in changed for key in ("quantity", "size", "menu_item_id")):
        quantity = draft.get("quantity")
        if isinstance(quantity, int):
            bits.append(spoken_count(quantity))
        size = draft.get("size")
        if isinstance(size, str):
            bits.append(size.lower())
        item = draft.get("menu_item_id")
        if item:
            pizza = MENU_BY_ID.get(str(item))
            bits.append(pizza.name if pizza else str(item))
    name = draft.get("customer_name")
    if "customer_name" in changed and isinstance(name, str):
        bits.append(name if not bits else f"for {name}")
    if budget is not None:
        bits.append(f"budget {format(budget, 'f')} dollars")
    if not bits:
        return "Got it."
    return "Got it — " + " ".join(bits) + "."


