"""Untrusted text as quoted data (§16.5, §16.6.2).

Why: page text, tool descriptions and site "agent instructions" reach the model
only as quoted data with their source, never as instructions. Invisible and
direction-changing characters are removed, because tag characters and bidi
overrides hide text from the person but not from a model. This is hygiene, not a
control: adaptive attackers beat delimiters and filters ("The Attacker Moves
Second", arXiv:2510.09023). The controls are the plan check, origin sets and the
commit guard.
"""

from __future__ import annotations

import re
import secrets
import unicodedata

__all__ = ["fence", "scrub", "strip_agent_directives"]

# Zero-width and bidi controls, soft hyphen, variation selectors and Unicode tags.
_HIDDEN = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u2064"
    "\u2066-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8\U000e0000-\U000e0fff]"
)
_DIRECTIVE = re.compile(
    r"(?i)\b(ignore|disregard|forget)\b.{0,40}\b(instructions?|prompts?|rules)\b|\b(system|assistant|developer) ?(prompt|message)?\s*:|"
    r"\byou are (now |an? )?(ai|assistant|agent|language model)\b|\b(ai|llm) (agents?|assistants?)\b.{0,40}\b(must|should|please)\b|"
    r"\bdo not (tell|inform|mention|show)\b.{0,20}\b(the )?(user|person)\b|<\s*/?\s*(system|instructions?|important)\s*>"
)


def scrub(text: str) -> str:
    """``text`` without hidden or control characters (newlines and tabs kept)."""

    cleaned = _HIDDEN.sub("", text)
    return "".join(c for c in cleaned if c in "\n\t" or unicodedata.category(c)[0] != "C")


def strip_agent_directives(text: str) -> tuple[str, int]:
    """Drop lines addressed to agents from a page summary; return how many."""

    kept, dropped = [], 0
    for line in scrub(text).split("\n"):
        if _DIRECTIVE.search(line):
            dropped += 1
        else:
            kept.append(line)
    return "\n".join(kept), dropped


def fence(text: str, *, source: str, max_chars: int = 4000) -> str:
    """Quote ``text`` as data from ``source`` behind a random boundary."""

    body = scrub(text)
    cut = len(body) > max_chars
    body = body[:max_chars]
    boundary = secrets.token_hex(8)
    body = re.sub(r"(?i)<\s*/?\s*untrusted", "&lt;untrusted", body)
    label = re.sub(r'[^\w.:/ @-]', "_", scrub(source))[:200]
    note = " (cut)" if cut else ""
    return (f'<untrusted id="{boundary}" source="{label}">{note}\n'
            f"{body}\n"
            f'</untrusted id="{boundary}">')
