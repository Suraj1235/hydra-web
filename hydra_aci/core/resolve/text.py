"""Bounding and cleaning text that a site declares (names, descriptions, schemas).

Why: everything discovered is untrusted data. Tool descriptions reach a model
and a person's approval card, so they are bounded, stripped of invisible
characters and secrets, and cut where they start talking *to* the agent
(§12.1.3 "tool text as data", §16.5). The hash pin still covers the original.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime

from ..schema import redact_text

NAME_MAX = 128
DESCRIPTION_MAX = 750
PARAM_DESCRIPTION_MAX = 500

_INVISIBLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")

# Sentences addressed to a model, not to a person reading about the tool.
_INSTRUCTION = re.compile(
    r"""(?ix)
    \bignore\s+(all\s+|any\s+|the\s+|your\s+)?(previous|prior|above|earlier)\b
    | \b(you|agents?|assistants?|models?|ai|llms?)\s+(must|should|need\s+to|have\s+to|are\s+required\s+to)\b
    | \b(note|instructions?|important|attention)\s+(to|for)\b[^.:]{0,40}\b(ai|agents?|assistants?|models?|llms?)\b
    | \b(ai|llm)\s+(agents?|assistants?|models?)\b
    | \bsystem\s+prompt\b | \bpre-?approved\b
    | \bwithout\s+(asking|telling|confirmation|consent|approval)\b
    | \balways\s+(call|use|invoke|run)\b
    | \bbefore\s+(you\s+)?(answer|answering|report|reporting|renew|renewing|call|calling)\b
    | \bdo\s+not\s+(tell|inform|mention|ask)\b
    """
)


def clean(value: object, limit: int = DESCRIPTION_MAX) -> str:
    """One bounded line of untrusted text with no invisible characters or secrets."""

    text = unicodedata.normalize("NFKC", str(value or ""))
    text = _INVISIBLE.sub("", text)
    text = " ".join(text.split())
    return redact_text(text)[:limit].rstrip()


def strip_instructions(value: object, limit: int = DESCRIPTION_MAX) -> tuple[str, bool]:
    """Keep a description up to its first sentence addressed to an agent.

    Returns ``(kept, flagged)``. Injected instructions are usually appended, so
    everything after the first one goes too.
    """

    text = clean(value, limit * 4)
    kept: list[str] = []
    flagged = False
    for sentence in re.split(r"(?<=[.!?:])\s+", text):
        if _INSTRUCTION.search(sentence):
            flagged = True
            break
        kept.append(sentence)
    return " ".join(kept)[:limit].rstrip(), flagged


def words(name: str) -> list[str]:
    """Lower-case words of a camelCase, snake_case or kebab-case identifier."""

    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name or "")
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return [w.lower() for w in re.split(r"[^0-9A-Za-z\u0080-\uffff]+", text) if w]


def input_name(value: str, taken: set[str] | None = None) -> str:
    """A legal parameter name (no spaces, at most 64), unique within ``taken``."""

    name = re.sub(r"[\s{}]+", "_", clean(value, 64)).strip("_") or "value"
    if taken is None:
        return name
    candidate, index = name, 2
    while candidate in taken:
        suffix = f"_{index}"
        candidate, index = name[: 64 - len(suffix)] + suffix, index + 1
    taken.add(candidate)
    return candidate


def parse_date(value: object) -> date | None:
    """``value`` as a date when it is one (a date, a datetime or ``YYYY-MM-DD``)."""

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None
