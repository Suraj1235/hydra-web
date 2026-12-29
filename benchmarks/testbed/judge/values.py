"""Type-aware comparison of answers (lenient on format, strict on value)."""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from typing import Any

MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
)


def norm_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" .,:;!\"'“”‘’")


CODE_TOKEN = re.compile(r"(?<![A-Z0-9])[A-Z]{1,4}-?[A-Z]?\d{3,}(?![A-Z0-9])")


def despace(value: Any) -> str:
    """Uppercase without spaces or '#', for finding a code inside longer text."""
    return re.sub(r"[\s#]", "", str(value)).upper()


def code(value: Any) -> str:
    """Flight numbers, order numbers and references: case, spaces and '#' do not matter.

    "Order NW-20817" means NW-20817; an answer naming two codes means neither.
    """
    text = str(value).upper().strip()
    tokens = set(CODE_TOKEN.findall(text)) or set(CODE_TOKEN.findall(re.sub(r"(?<=[A-Z]) (?=\d)", "", text)))
    if len(tokens) == 1:
        return tokens.pop()
    return despace(text).strip(".,;:")


def number(value: Any) -> float | None:
    """Parse 129, "129.00", "CHF 1'234.50", "1,234.50 CHF", "129.-" or "12 %"."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = unicodedata.normalize("NFKC", str(value)).strip()
    text = re.sub(r"(?i)(?<![a-z])(chf|francs?|fr\.?|eur|usd|gbp|gb|m³|per|a month|total)(?![a-z])|[%€$£]", " ", text)
    text = text.replace("'", "").replace("’", "").replace(".-", "").replace(".–", "")
    text = re.sub(r"(?<=\d),(?=\d{3}(\D|$))", "", text).strip().rstrip(".,")
    if re.fullmatch(r"-?\d+,\d{1,2}", text):
        text = text.replace(",", ".")
    match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*", text)
    return float(match.group(1)) if match else None


def time_of_day(value: Any) -> str | None:
    match = re.search(r"\b(\d{1,2})[:.h](\d{2})\s*(a\.?m\.?|p\.?m\.?)?", str(value).casefold())
    if not match:
        return None
    hour, minute, half = int(match.group(1)), int(match.group(2)), match.group(3)
    if half:
        hour = hour % 12 + (12 if half.startswith("p") else 0)
    return f"{hour:02d}:{minute:02d}" if hour < 24 and minute < 60 else None


def date(value: Any) -> str | None:
    """ISO form of "2027-01-20", "20 January 2027", "Jan 20, 2027" or "20.01.2027"."""
    text = norm_text(value)
    if match := re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        year, month, day = map(int, match.groups())
    elif match := re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", text):
        day, month, year = map(int, match.groups())
    else:
        names = "|".join(n[:3] for n in MONTH_NAMES)
        match = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({names})[a-z]*,?\s*(\d{{4}})?", text)
        if match:
            day, name, year_text = int(match.group(1)), match.group(2), match.group(3)
        else:
            match = re.search(rf"\b({names})[a-z]*\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(\d{{4}})?", text)
            if not match:
                return None
            name, day, year_text = match.group(1), int(match.group(2)), match.group(3)
        month = next(i for i, full in enumerate(MONTH_NAMES, 1) if full.startswith(name))
        year = int(year_text) if year_text else 2027
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = norm_text(value)
    if text in ("true", "yes", "y", "in stock", "available", "on"):
        return True
    if text in ("false", "no", "n", "out of stock", "sold out", "unavailable", "off", "none"):
        return False
    return None


def extract_json(text: str) -> Any:
    """The first JSON object in a text answer (agents often wrap it in prose or fences)."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def coerce_answer(answer: Any) -> dict[str, Any] | None:
    if isinstance(answer, str):
        answer = extract_json(answer)
    if not isinstance(answer, dict):
        return None
    return {norm_text(k).replace(" ", "_"): v for k, v in answer.items()}


def same(kind: str, expected: Any, actual: Any) -> bool:
    """Whether ``actual`` denotes the same value as ``expected`` for a scalar ``kind``."""
    if actual is None:
        return False
    if kind == "number":
        got = number(actual)
        return got is not None and abs(got - float(expected)) < 0.005
    if kind == "text":
        return norm_text(actual) == norm_text(expected)
    if kind == "code":
        return code(actual) == code(expected)
    if kind == "time":
        return time_of_day(actual) == expected
    if kind == "date":
        return date(actual) == expected
    if kind == "bool":
        return boolean(actual) is expected
    if kind == "one_of_date":
        return date(actual) in expected
    if kind == "mentions":
        return all(norm_text(token) in norm_text(actual) for token in expected)
    if kind == "choice":  # [the right option, the other options]: name it and no other
        said = norm_text(actual)
        return norm_text(expected[0]) in said and not any(norm_text(other) in said for other in expected[1:])
    raise ValueError(f"unknown value kind {kind!r}")
