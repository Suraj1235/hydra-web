"""What kind of value an asked answer field holds, and whether a value is of that kind.

Why: a page read by code can put a zone where a date belongs, or a whole message
where a time belongs. A field's declared type says what may fill it; a value of
another kind is left out, so the run cannot call itself done with it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from ..decide.dates import find_dates

__all__ = ["as_date", "as_time", "field_kind_of", "short_enough", "times_in"]

_TIME = re.compile(r"(?<![\d:.,/-])([01]?\d|2[0-3])[:h.]([0-5]\d)(?![\d:]|[.,/-]\d)\s*([ap]\.?m\.?(?![a-z]))?"
                   r"|(?<![\d:.,/-])(1[0-2]|0?[1-9])\s*([ap]\.?m\.?(?![a-z]))", re.IGNORECASE)
_ISO = re.compile(r"\b\d{4}-\d\d-\d\d\b")
_DURATION = frozenset("travel duration processing delivery response waiting reading cooking".split())
#: Field names that ask for words, where a long value is an answer.
_PROSE = frozenset("message messages text note notes summary description reason body content answer terms details "
                   "instructions instruction quote comment comments review address explanation advice notice "
                   "policy conditions what why how".split())
MOMENT_CHARS = 48  # "Wednesday, 6 January 2027 at 08:00"
SHORT_CHARS = 160
_SENTENCES = re.compile(r"[.!?](?:\s+)(?=[A-Z0-9\"'(])")


def _words(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return [w for w in re.split(r"[^a-z0-9]+", spaced.lower()) if w]


def field_kind_of(name: str, spec: Mapping[str, Any]) -> str:
    """The schema's type, with "date" and "time" for a string that the schema or its name says is one."""

    kind = str(spec.get("type", "string"))
    if kind in ("date", "time"):
        return kind
    if kind != "string":
        return kind
    declared = str(spec.get("format") or "")
    described = str(spec.get("description") or "")
    words = _words(name)
    if declared == "date" or "YYYY-MM-DD" in described:
        return "date"
    if declared == "time" or re.search(r"\bHH:MM\b", described):
        return "time"
    if words and words[-1] == "date":
        return "date"
    if words and words[-1] == "time" and not _DURATION & set(words):
        return "time"
    return kind


def times_in(text: str) -> list[str]:
    """Every clock time in ``text`` as HH:MM."""

    out = []
    for found in _TIME.finditer(text):
        hour, minute, half = int(found[1] or found[4]), int(found[2] or 0), (found[3] or found[5] or "").lower()
        if half.startswith("p") and hour < 12:
            hour += 12
        elif half.startswith("a") and hour == 12:
            hour = 0
        out.append(f"{hour:02d}:{minute:02d}")
    return out


def as_time(value: Any) -> str | None:
    """HH:MM when the value is one time and little else."""

    text = str(value).strip()
    if len(text) > MOMENT_CHARS:
        return None
    found = times_in(_ISO.sub(" ", text))
    return found[0] if len(found) == 1 else None


def as_date(value: Any, today: date | None = None) -> str | None:
    """The date a short value states, as YYYY-MM-DD; the value itself when its year needs today."""

    text = str(value).strip()
    if len(text) > MOMENT_CHARS:
        return None
    iso = _ISO.findall(text)
    if len(iso) == 1:
        try:
            return date.fromisoformat(iso[0]).isoformat()
        except ValueError:
            return None
    mentions = find_dates(text, today or date(2000, 1, 1))
    if len(mentions) != 1 or mentions[0].end_value:
        return None
    if today is None and not re.search(r"\b\d{4}\b", text):
        return text
    return mentions[0].value.isoformat()


def short_enough(name: str, value: str) -> bool:
    """Whether ``value`` may fill the field: a paragraph never fills one that asks for a short value."""

    if _PROSE & set(_words(name)):
        return True
    text = value.strip()
    if len(text) <= 60:
        return "\n" not in text
    return len(text) <= SHORT_CHARS and "\n" not in text and not _SENTENCES.search(text)
