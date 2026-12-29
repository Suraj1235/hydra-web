"""A pause card as text, the same on every surface, and which pauses a yes or no answers.

Why its own module: the terminal prints a card and takes its answer on the
approval page, so the two surfaces would otherwise import each other. Card values
come from sites, so control characters are shown as text: a site cannot redraw
the card the person is reading.
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any

from ..schema import PauseReason, PauseRecord, jsonable

__all__ = ["APPROVALS", "card_text"]

#: Pauses a yes or no answers. Sign-in and one-time codes are never typed here.
APPROVALS = frozenset({PauseReason.FINANCIAL, PauseReason.DESTRUCTIVE, PauseReason.SEND, PauseReason.IDENTITY,
                       PauseReason.UNVALIDATED_ACT, PauseReason.ADMISSION})


def _shown(value: Any) -> str:
    """``value`` as one line of printable text."""

    value = jsonable(value)
    if isinstance(value, dict) and "amount" in value:
        value = f"{value.get('currency', '')} {value['amount']}".strip()
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return "".join(c.encode("unicode_escape").decode("ascii") if unicodedata.category(c)[0] in "CZ" and c != " " else c
                   for c in text)


def card_text(record: PauseRecord) -> str:
    """Every value the person is asked about, with where it came from."""

    card = record.card
    lines = [f"Asked by {_shown(card.asked_by.caller)}, not by you"] if card.asked_by.outside else []
    lines.append(_shown(card.title))
    lines += [f"  {_shown(text)}" for text in (card.action, card.question) if text]
    for line in card.lines:
        source = "from the caller" if line.from_caller else f"from {line.source.value}" if line.source else ""
        was = f" (was {_shown(line.previous)})" if line.previous is not None else ""
        lines.append(f"  {_shown(line.label)}: {_shown(line.value)}{was}" + (f"  [{source}]" if source else ""))
    if card.side_effect is not None:
        lines.append(f"  kind: {card.side_effect.value}")
    lines.append(f"  open until {record.expires_at.astimezone():%H:%M}")
    return "\n".join(lines)
