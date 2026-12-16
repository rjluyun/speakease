"""Caller times for a reservation or an appointment.

The model is not the calendar. A weekday, "today", or "tomorrow" is resolved
from the current date in Asia/Dubai, and a clock with no timezone is Dubai
local time (UTC+4, no daylight saving). The stored values stay timezone-aware
so the scenario validators still reject a naive datetime.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.voice.numbers import number_phrase, parse_spoken_integer

DUBAI = ZoneInfo("Asia/Dubai")

_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DAYPART_START = {"morning": (9, 0), "afternoon": (14, 0), "evening": (19, 0)}
_MINUTE_WORDS = {"fifteen": 15, "thirty": 30, "forty five": 45, "forty-five": 45}

# Named zones this server will not guess. Dubai, GST, and UAE time are Gulf
# Standard Time, which is the Dubai offset, so they are not in this list.
_OTHER_ZONE = re.compile(
    r"\b(?:est|edt|pst|pdt|cst|cdt|mst|mdt|eastern|pacific|central|mountain|"
    r"ist|bst|cet|eet|jst|aest|akst|hst)\b",
    re.IGNORECASE,
)
_DUBAI_ZONE = re.compile(
    r"\b(?:dubai(?:\s+time)?|gst|gulf(?:\s+standard)?(?:\s+time)?|uae(?:\s+time)?|u\.a\.e\.?(?:\s+time)?)\b",
    re.IGNORECASE,
)
_UTC_ZONE = re.compile(r"\b(?:utc|gmt)\b", re.IGNORECASE)
# 13:00 through 23:59, and 00:00 through 00:59. 1:00 through 12:59 stay on the
# 12-hour clock so "7:30" is still evening unless the speaker says AM.
_CLOCK_24 = re.compile(r"(?<!\d)(?P<hour>2[0-3]|1[3-9]|00):(?P<minute>[0-5]\d)(?!\d)")
_HOUR = (
    r"1[0-2]|0?[1-9]|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
)
_CLOCK = re.compile(
    rf"(?<!\w)(?P<hour>{_HOUR})(?!\d)"
    rf"(?::(?P<minute>\d{{2}})(?!\d)|\s+(?P<minute_word>fifteen|thirty|forty[\s-]?five))?"
    rf"(?:\s*(?P<meridiem>a\.?m\.?|p\.?m\.?))?(?!\w)",
    re.IGNORECASE,
)
_RANGE_SEP = re.compile(r"\s*(?:to|until|through|and|-)\s*", re.IGNORECASE)
_ISO_DAY = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_FIRST = re.compile(rf"\b({_MONTH_NAMES})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:\s*,?\s*(\d{{4}}))?\b", re.IGNORECASE)
_DAY_FIRST = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_NAMES})(?:\s*,?\s*(\d{{4}}))?\b",
    re.IGNORECASE,
)
_PARTY_DIGIT = re.compile(
    r"\b(?:party\s+of|table\s+for|for)\s+(\d{1,2})\b|\b(\d{1,2})\s+(?:people|persons|guests)\b",
    re.IGNORECASE,
)


def dubai_now(moment: datetime) -> datetime:
    """``moment`` on the Asia/Dubai clock. Naive values are treated as UTC."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(DUBAI)


def zone_choice(text: str) -> str:
    """``dubai``, ``utc``, or ``reject``.

    No named zone means Dubai. Dubai, GST, and UAE time are Dubai. UTC and GMT
    stay UTC. Any other named zone is rejected so the offset is not guessed.
    """
    if _OTHER_ZONE.search(text):
        return "reject"
    dubai = _DUBAI_ZONE.search(text) is not None
    utc = _UTC_ZONE.search(text) is not None
    if utc and dubai:
        return "reject"
    if utc:
        return "utc"
    return "dubai"


def parse_caller_window(
    text: str,
    *,
    now: datetime,
    default_hours: int,
) -> tuple[datetime, datetime] | None:
    """Read one start, or a range, from ``text``.

    A single clock uses ``default_hours`` for the end. A range such as
    "3 to 4" or "7 to 9 PM" uses the spoken end. ``None`` means the words were
    not a time, or they named a timezone this server will not convert.
    """
    if not text or not text.strip():
        return None
    if zone_choice(text) == "reject":
        return None
    clocks = _clocks(text)
    part = _daypart(text)
    if not clocks and part is None:
        return None
    today = dubai_now(now).date()
    day = _anchor_date(text, today)
    if day is None:
        day = today
    zone = timezone.utc if zone_choice(text) == "utc" else DUBAI
    if len(clocks) >= 2 and _RANGE_SEP.fullmatch(text[clocks[0][1] : clocks[1][0]]):
        start_clock = _resolve_clock(clocks[0][2], clocks[1][2], part, first=True)
        end_clock = _resolve_clock(clocks[0][2], clocks[1][2], part, first=False)
        if start_clock is None or end_clock is None:
            return None
        start = _at(day, start_clock[0], start_clock[1], zone)
        end = _at(day, end_clock[0], end_clock[1], zone)
        if end <= start:
            end += timedelta(days=1)
        return start, end
    if clocks:
        chosen = clocks[-1][2]
        # A range that failed the separator check still has a meridiem on one
        # side. Prefer the clock that carried AM/PM, else the last one.
        for _start, _end, clock in clocks:
            if clock[2]:
                chosen = clock
        resolved = _resolve_single(chosen, part)
        if resolved is None:
            return None
        start = _at(day, resolved[0], resolved[1], zone)
    else:
        hour, minute = _DAYPART_START[part or "evening"]
        start = _at(day, hour, minute, zone)
    end = start + timedelta(hours=default_hours)
    return start, end


def spoken_dubai_moment(moment: datetime) -> str:
    """One clock in Dubai time, for example ``7 PM Dubai time on Monday 15 June``."""
    local = dubai_now(moment)
    return f"{_clock_words(local, meridiem=True)} Dubai time on {_day_words(local)}"


def spoken_request_time(preferred: object, window_start: object) -> str:
    """Speak ``preferred`` when it is a real time, otherwise ``window_start``."""
    moment = _coerce_aware(preferred)
    if moment is None:
        moment = _coerce_aware(window_start)
    if moment is None:
        return "the approved time"
    return spoken_dubai_moment(moment)


def spoken_clocks(text: str) -> tuple[str, tuple[tuple[int, int], ...]]:
    """Zone and 24-hour clocks in that zone.

    ``zone`` is ``dubai``, ``utc``, or ``reject``, using the same rules as
    :func:`zone_choice`. Clocks are empty when the words are not a time. A
    rejected zone can still list clocks so the caller knows a time was named.
    """
    part = _daypart(text)
    clocks: list[tuple[int, int]] = []
    for _start, _end, clock in _clocks(text):
        resolved = _resolve_single(clock, part)
        if resolved is not None:
            clocks.append(resolved)
    return zone_choice(text), tuple(clocks)


def place_clock_in_window(
    hour: int,
    minute: int,
    start: datetime,
    end: datetime,
    zone: timezone | ZoneInfo,
) -> datetime | None:
    """Return this local clock on a day the window covers, or None when it falls outside."""
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    day = start.astimezone(zone).date()
    last = end.astimezone(zone).date()
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    while day <= last:
        candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
        candidate_utc = candidate.astimezone(timezone.utc)
        if start_utc <= candidate_utc <= end_utc:
            return candidate
        day += timedelta(days=1)
    return None


def spoken_dubai_window(start: datetime, end: datetime) -> str:
    """Read a window back in Dubai time, for example ``Friday 18 December, 7 to 9 PM Dubai time``."""
    left = dubai_now(start)
    right = dubai_now(end)
    same_half = (left.hour < 12) == (right.hour < 12)
    if left.date() == right.date() and same_half:
        clock = f"{_clock_words(left, meridiem=False)} to {_clock_words(right, meridiem=True)}"
        return f"{_day_words(left)}, {clock} Dubai time"
    if left.date() == right.date():
        clock = f"{_clock_words(left, meridiem=True)} to {_clock_words(right, meridiem=True)}"
        return f"{_day_words(left)}, {clock} Dubai time"
    return (
        f"{_day_words(left)}, {_clock_words(left, meridiem=True)} to "
        f"{_day_words(right)}, {_clock_words(right, meridiem=True)} Dubai time"
    )


def party_size_spoken(number: int, text: str) -> bool:
    """True when ``number`` is a party size and not only a clock in a time range.

    "3 to 4" and "7 to 9 PM" contain digits. Those digits are the time, not a
    new party size, unless the caller also said "party of", "for", or "people".
    """
    if _explicit_party(number, text):
        return True
    if parse_caller_window(text, now=datetime.now(timezone.utc), default_hours=1) is not None:
        return False
    if re.search(rf"\b{number}\b", text) is not None:
        return True
    phrase = number_phrase(number)
    return bool(phrase and re.search(rf"\b{re.escape(phrase)}\b", text.casefold()) is not None)


def _explicit_party(number: int, text: str) -> bool:
    match = _PARTY_DIGIT.search(text)
    if match is not None:
        raw = match.group(1) or match.group(2)
        if raw is not None and int(raw) == number:
            return True
    phrase = number_phrase(number)
    if phrase is None:
        return False
    return (
        re.search(
            rf"\b(?:party\s+of|table\s+for|for)\s+{re.escape(phrase)}\b"
            rf"|\b{re.escape(phrase)}\s+(?:people|persons|guests)\b",
            text.casefold(),
        )
        is not None
    )


def _clocks(text: str) -> list[tuple[int, int, tuple[int, int, str | None]]]:
    found: list[tuple[int, int, tuple[int, int, str | None]]] = []
    occupied: list[tuple[int, int]] = []
    for match in _CLOCK_24.finditer(text):
        hour12, minute, meridiem = _as_12(int(match.group("hour")), int(match.group("minute")))
        found.append((match.start(), match.end(), (hour12, minute, meridiem)))
        occupied.append((match.start(), match.end()))
    for match in _CLOCK.finditer(text):
        if any(match.start() < end and match.end() > start for start, end in occupied):
            continue
        hour = _hour_value(match.group("hour"))
        if hour is None:
            continue
        minute = _minute_value(match.group("minute"), match.group("minute_word"))
        if minute is None:
            continue
        meridiem = _meridiem(match.group("meridiem"))
        if not _time_context(
            text,
            match.start(),
            match.end(),
            meridiem is not None or match.group("minute") is not None or match.group("minute_word") is not None,
        ):
            continue
        found.append((match.start(), match.end(), (hour, minute, meridiem)))
    found.sort(key=lambda item: item[0])
    return found


def _as_12(hour24: int, minute: int) -> tuple[int, int, str]:
    """Map a 24-hour clock onto the 12-hour triple the range resolver already uses."""
    meridiem = "am" if hour24 < 12 else "pm"
    return hour24 % 12 or 12, minute, meridiem


def _coerce_aware(value: object) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        return None
    return moment


def _time_context(text: str, start: int, end: int, explicit: bool) -> bool:
    if explicit:
        return True
    before = text[max(0, start - 16) : start]
    after = text[end : end + 16]
    if re.search(r"\b(?:for|of|party|people|person|persons|guests|table|size)\s+$", before, re.IGNORECASE):
        return False
    if re.search(r"\b(?:at|around|about|from|between)\s+$", before, re.IGNORECASE):
        return True
    if re.search(r"(?:to|until|through|-)\s*$", before, re.IGNORECASE):
        return True
    if re.match(r"\s*(?:to|until|through|-|and|o'?clock)\b", after, re.IGNORECASE):
        return True
    window = text[max(0, start - 24) : end + 24]
    return (
        re.search(
            r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
            r"today|tomorrow|tonight|morning|afternoon|evening)\b",
            window,
            re.IGNORECASE,
        )
        is not None
    )


def _hour_value(token: str) -> int | None:
    if token.isdigit():
        value = int(token)
    else:
        value = parse_spoken_integer(token)
    if value is None or value < 1 or value > 12:
        return None
    return value


def _minute_value(digits: str | None, word: str | None) -> int | None:
    if digits is not None:
        minute = int(digits)
        if minute > 59:
            return None
        return minute
    if word is None:
        return 0
    folded = " ".join(word.casefold().split())
    return _MINUTE_WORDS.get(folded)


def _meridiem(token: str | None) -> str | None:
    if not token:
        return None
    folded = token.casefold().replace(".", "")
    if folded == "am":
        return "am"
    if folded == "pm":
        return "pm"
    return None


def _resolve_single(clock: tuple[int, int, str | None], daypart: str | None) -> tuple[int, int] | None:
    hour, minute, meridiem = clock
    return _to_24(hour, meridiem, daypart), minute


def _resolve_clock(
    start: tuple[int, int, str | None],
    end: tuple[int, int, str | None],
    daypart: str | None,
    *,
    first: bool,
) -> tuple[int, int] | None:
    start_mer, end_mer = _align_meridiems(start[0], start[2], end[0], end[2], daypart)
    clock = start if first else end
    meridiem = start_mer if first else end_mer
    hour = _to_24(clock[0], meridiem, daypart if meridiem is None else None)
    if hour is None:
        return None
    return hour, clock[1]


def _align_meridiems(
    start_hour: int,
    start_mer: str | None,
    end_hour: int,
    end_mer: str | None,
    daypart: str | None,
) -> tuple[str | None, str | None]:
    """Share one AM/PM across a range, and flip the blank side when it would run backwards.

    "7 to 9 PM" is evening. "11 AM to 1" is 11 AM to 1 PM, not 1 AM.
    """
    if start_mer and end_mer:
        return start_mer, end_mer
    if start_mer and not end_mer:
        if _to_24(end_hour, start_mer, None) <= _to_24(start_hour, start_mer, None):
            return start_mer, "am" if start_mer == "pm" else "pm"
        return start_mer, start_mer
    if end_mer and not start_mer:
        if _to_24(end_hour, end_mer, None) <= _to_24(start_hour, end_mer, None):
            return ("am" if end_mer == "pm" else "pm"), end_mer
        return end_mer, end_mer
    implied = _implied_meridiem(daypart)
    return implied, implied


def _implied_meridiem(daypart: str | None) -> str | None:
    if daypart == "morning":
        return "am"
    if daypart in {"afternoon", "evening"}:
        return "pm"
    return None


def _to_24(hour: int, meridiem: str | None, daypart: str | None) -> int:
    if meridiem == "am":
        return 0 if hour == 12 else hour
    if meridiem == "pm":
        return hour if hour == 12 else hour + 12
    if daypart == "morning":
        return 0 if hour == 12 else hour
    if daypart in {"afternoon", "evening"} or daypart is None:
        # No zone and no morning word: 1 through 11 are afternoon or evening.
        # 12 with no meridiem is noon.
        if hour == 12:
            return 12
        return hour + 12
    return hour


def _daypart(text: str) -> str | None:
    if re.search(r"\b(?:tonight|this\s+evening)\b", text, re.IGNORECASE):
        return "evening"
    match = re.search(r"\b(morning|afternoon|evening)\b", text, re.IGNORECASE)
    if match is None:
        return None
    word = match.group(1).casefold()
    if word in {"morning", "evening"} and re.search(rf"\bgood\s+{word}\b", text, re.IGNORECASE):
        if _anchor_date(text, date(2000, 1, 1)) is None and not re.search(
            r"\b(?:today|tomorrow|tonight)\b", text, re.IGNORECASE
        ):
            return None
    return word


def _anchor_date(text: str, today: date) -> date | None:
    iso = _ISO_DAY.search(text)
    if iso is not None:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    named = _named_day(text, today)
    if named is not None:
        return named
    lowered = text.casefold()
    for name, index in _WEEKDAYS.items():
        if re.search(rf"\b{name}\b", lowered):
            return today + timedelta(days=(index - today.weekday()) % 7)
    if re.search(r"\btomorrow\b", lowered):
        return today + timedelta(days=1)
    if re.search(r"\b(?:today|tonight)\b", lowered) or re.search(r"\bthis\s+(?:evening|morning|afternoon)\b", lowered):
        return today
    return None


def _named_day(text: str, today: date) -> date | None:
    first = _MONTH_FIRST.search(text)
    if first is not None:
        return _calendar_day(int(_MONTHS[first.group(1).casefold()]), int(first.group(2)), first.group(3), today)
    second = _DAY_FIRST.search(text)
    if second is not None:
        return _calendar_day(int(_MONTHS[second.group(2).casefold()]), int(second.group(1)), second.group(3), today)
    return None


def _calendar_day(month: int, day: int, year_text: str | None, today: date) -> date | None:
    if year_text is not None:
        try:
            return date(int(year_text), month, day)
        except ValueError:
            return None
    try:
        candidate = date(today.year, month, day)
    except ValueError:
        return None
    if candidate < today:
        try:
            return date(today.year + 1, month, day)
        except ValueError:
            return None
    return candidate


def _at(day: date, hour: int, minute: int, zone: timezone | ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)


def _day_words(moment: datetime) -> str:
    return f"{moment.strftime('%A')} {moment.day} {moment.strftime('%B')}"


def _clock_words(moment: datetime, *, meridiem: bool) -> str:
    hour = moment.hour % 12 or 12
    body = f"{hour}:{moment.minute:02d}" if moment.minute else str(hour)
    if not meridiem:
        return body
    return f"{body} {'AM' if moment.hour < 12 else 'PM'}"
