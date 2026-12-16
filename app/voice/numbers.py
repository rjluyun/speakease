"""Spoken integers for intake and the target leg.

Digit strings stay on the existing parsers. These helpers cover number words
such as "two", "four", and "thirty" so a normalizer does not drop them.
"""

from __future__ import annotations

import re
from decimal import Decimal

_ONES = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_TENS = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_FILLER = frozenset({"dollars", "dollar", "bucks", "buck", "and"})
_ONES_WORD = {value: word for word, value in _ONES.items()}
_TENS_WORD = {value: word for word, value in _TENS.items()}


def parse_spoken_integer(text: str) -> int | None:
    """Parse a number word or a digit string. Unknown words return None."""
    words = [
        word
        for word in re.findall(r"[a-z0-9]+", text.casefold().replace("-", " "))
        if word not in _FILLER
    ]
    if not words:
        return None
    if len(words) == 1 and words[0].isdigit():
        return int(words[0])
    current = 0
    seen = False
    for word in words:
        if word.isdigit():
            return None
        if word in {"a", "an"}:
            if current != 0:
                return None
            current = 1
            seen = True
            continue
        if word in _ONES:
            current += _ONES[word]
            seen = True
            continue
        if word in _TENS:
            current += _TENS[word]
            seen = True
            continue
        if word == "hundred":
            current = (current or 1) * 100
            seen = True
            continue
        return None
    if not seen:
        return None
    return current


def number_phrase(number: int) -> str | None:
    """The English words for ``number``, from zero through ninety-nine."""
    if number in _ONES_WORD:
        return _ONES_WORD[number]
    if number in _TENS_WORD:
        return _TENS_WORD[number]
    if 21 <= number <= 99:
        tens, ones = divmod(number, 10)
        tens_word = _TENS_WORD.get(tens * 10)
        ones_word = _ONES_WORD.get(ones)
        if tens_word and ones_word:
            return f"{tens_word} {ones_word}"
    return None


def spoken_count(number: int) -> str:
    return number_phrase(number) or str(number)


def number_mentioned(number: int, text: str) -> bool:
    """True when ``text`` contains the digits or the English words for ``number``."""
    lowered = text.casefold().replace("-", " ")
    if re.search(rf"\b{number}\b", lowered):
        return True
    phrase = number_phrase(number)
    if phrase is None:
        return False
    return re.search(rf"\b{re.escape(phrase)}\b", lowered) is not None


def money_mentioned(amount: Decimal, text: str) -> bool:
    """True when ``text`` states ``amount`` in digits or whole-dollar words."""
    quantized = amount.quantize(Decimal("0.01"))
    plain = format(quantized, "f")
    lowered = text.casefold().replace(",", "").replace("-", " ")
    if plain in lowered:
        return True
    whole_text = plain.split(".", 1)[0]
    if re.search(rf"\b{whole_text}\b", lowered):
        return True
    if quantized == quantized.to_integral_value():
        return number_mentioned(int(quantized), lowered)
    return False
