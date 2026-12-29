"""Read the numbers, dates and times a sentence or a record states, in any common format.

Why (§17.2.1 digit anchors): "CHF 1,299.00", "1299 CHF" and "1.299,00 CHF" are
the same number, while "1,299" and "12.99" are not. A single separator before
exactly three digits groups thousands; the decimal reading of "1.299" is kept
only as an alternate a record's structured number may satisfy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

__all__ = ["Token", "tokens"]

Kind = Literal["number", "money", "percent", "date", "time"]


@dataclass(frozen=True)
class Token:
    text: str
    kind: Kind
    value: float | None = None
    alternate: float | None = None  # the decimal reading of an ambiguous "1.299"
    currency: str | None = None
    unit: str | None = None  # the word after the number, singular
    key: str | None = None  # "MM-DD" or "YYYY-MM-DD" for a date, "HH:MM" for a time


_MONTHS = {name: number for number, names in enumerate((
    "january jan januar", "february feb februar", "march mar märz", "april apr", "may mai", "june jun juni",
    "july jul juli", "august aug", "september sep sept", "october oct okt oktober", "november nov",
    "december dec dez dezember"), 1) for name in names.split()}
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ISO = re.compile(r"(?<![\d-])(\d{4})-(\d{2})-(\d{2})(?![\d-])")
_EURO_DATE = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})\.(\d{4})(?![\d])")
_DAY_MONTH = re.compile(rf"(?<![\d.])(\d{{1,2}})(?:st|nd|rd|th|\.)?\s+(?:of\s+)?({_MONTH})\b\.?(?:,?\s+(\d{{4}}))?", re.I)
_MONTH_DAY = re.compile(rf"\b({_MONTH})\b\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?![\d:.])(?:,?\s+(\d{{4}}))?", re.I)
_CLOCK = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?::\d{2})?\s*(a\.?m\.?|p\.?m\.?)?", re.I)
_HOUR = re.compile(r"(?<![\d:.])(\d{1,2})\s*(a\.?m\.?|p\.?m\.?)(?![\w])", re.I)
_CUR = r"CHF|EUR|USD|GBP|JPY|INR|Fr\.|francs?|euros?|dollars?|pounds?|€|\$|£|¥|₹"
_CURRENCY = {"chf": "CHF", "fr.": "CHF", "franc": "CHF", "francs": "CHF", "eur": "EUR", "euro": "EUR",
             "euros": "EUR", "€": "EUR", "usd": "USD", "$": "USD", "dollar": "USD", "dollars": "USD", "gbp": "GBP",
             "pound": "GBP", "pounds": "GBP", "£": "GBP", "jpy": "JPY", "¥": "JPY", "inr": "INR", "₹": "INR"}
_SCALES = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}
_NUMBER = re.compile(
    rf"(?:(?<![\w])(?P<pre>{_CUR})\s?)?(?<![\w.,'])(?P<sign>[-−])?(?P<n>\d{{1,3}}(?:[,.' \u00a0\u202f]\d{{3}})+(?!\d)(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?:\s?(?P<scale>thousand|million|billion|bn|k|m)(?![\w/]))?"
    rf"(?:\s?(?P<post>{_CUR}|%|percent)(?![\w]))?", re.I)
_UNIT = re.compile(r"\s*-?\s*([A-Za-zÀ-ÿ]+)")
_WORDS = {w: float(n) for n, w in enumerate(
    "two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen twenty".split(), 2)} | {"thirty": 30.0, "forty": 40.0, "fifty": 50.0, "sixty": 60.0,
                                               "seventy": 70.0, "eighty": 80.0, "ninety": 90.0, "hundred": 100.0}
_WORD = re.compile(rf"\b({'|'.join(_WORDS)})\b", re.I)


def _readings(raw: str) -> tuple[float, float | None]:
    raw = re.sub(r"[ '\u00a0\u202f]", "", raw)
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        return float(raw.replace("." if decimal == "," else ",", "").replace(decimal, ".")), None
    for separator in (",", "."):
        if separator in raw:
            groups = raw.split(separator)
            if len(groups) > 2:
                return float("".join(groups)), None
            if len(groups[1]) == 3 and groups[0] not in ("", "0"):
                return float("".join(groups)), float(f"{groups[0]}.{groups[1]}") if separator == "." else None
            return float(f"{groups[0]}.{groups[1]}"), None
    return float(raw), None


def _singular(word: str) -> str:
    word = word.lower()
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return {"h": "hour", "hr": "hour", "min": "minute", "km": "km", "kg": "kg"}.get(word, word)


def _clock(hour: int, minute: int, meridiem: str | None) -> str:
    if meridiem:
        hour = hour % 12 + (12 if meridiem.lower().startswith("p") else 0)
    return f"{hour:02d}:{minute:02d}"


def tokens(text: str) -> list[Token]:
    """Every date, time, amount and number in ``text``, in order of kind then place."""

    found: list[Token] = []
    masked = text

    def take(match: re.Match[str], token: Token) -> None:
        nonlocal masked
        found.append(token)
        masked = masked[: match.start()] + " " * (match.end() - match.start()) + masked[match.end():]

    for match in _ISO.finditer(text):
        take(match, Token(match[0], "date", key=f"{match[1]}-{match[2]}-{match[3]}"))
    for match in _EURO_DATE.finditer(masked):
        take(match, Token(match[0], "date", key=f"{match[3]}-{int(match[2]):02d}-{int(match[1]):02d}"))
    for pattern, day, month in ((_DAY_MONTH, 1, 2), (_MONTH_DAY, 2, 1)):
        for match in pattern.finditer(masked):
            key = f"{_MONTHS[match[month].lower()]:02d}-{int(match[day]):02d}"
            take(match, Token(match[0], "date", key=f"{match[3]}-{key}" if match[3] else key))
    for match in _CLOCK.finditer(masked):
        take(match, Token(match[0], "time", key=_clock(int(match[1]), int(match[2]), match[3])))
    for match in _HOUR.finditer(masked):
        take(match, Token(match[0], "time", key=_clock(int(match[1]), 0, match[2])))
    for match in _NUMBER.finditer(masked):
        value, alternate = _readings(match["n"])
        scale = match["scale"]
        if scale:
            value, alternate = value * _SCALES[scale.lower()], None
        if match["sign"]:
            value = -value
        symbol = (match["pre"] or match["post"] or "").lower()
        kind: Kind = "percent" if symbol in ("%", "percent") else "money" if symbol in _CURRENCY else "number"
        after = _UNIT.match(masked[match.end():])
        unit = _singular(after[1]) if after and kind == "number" else None
        found.append(Token(match[0].strip(), kind, value, alternate, _CURRENCY.get(symbol), unit))
    for match in _WORD.finditer(masked):
        after = _UNIT.match(masked[match.end():])
        found.append(Token(match[0], "number", _WORDS[match[1].lower()], unit=_singular(after[1]) if after else None))
    return found
