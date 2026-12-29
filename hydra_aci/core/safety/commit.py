"""The prepared state against the plan, before any commit (§16.6.3).

Why on structure, never wording: the agent that completes more tasks falls for
more dark patterns (41% susceptibility to a single pattern; arXiv:2510.18113),
and a task-valid click can carry an unwanted consequence set up earlier, such as
a pre-added warranty (arXiv:2609.34974). So the guard compares the basket the
form holds with the one the plan bound: nothing added, the same total and
currency, no recurring charge or consent nobody asked for. Urgency text is page
text and is never an input, so it can shorten nothing.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Literal

__all__ = ["Basket", "Difference", "Line", "compare"]

LineKind = Literal["item", "fee", "addon", "insurance", "warranty", "donation", "subscription", "consent"]


def _decimal(value: str | float | int | None) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _folded(text: str) -> str:
    return " ".join(text.casefold().split())


@dataclass(frozen=True)
class Line:
    name: str
    quantity: float = 1
    amount: str | float | None = None  # line price as read from the form or request
    kind: LineKind = "item"


@dataclass(frozen=True)
class Basket:
    """What a commit would do, or what the person approved."""

    lines: tuple[Line, ...] = ()
    total: str | float | None = None
    currency: str | None = None
    recurring: bool = False
    consents: frozenset[str] = field(default_factory=frozenset)  # consent boxes that are checked
    personal_fields: frozenset[str] = field(default_factory=frozenset)  # personal data the form sends


@dataclass(frozen=True)
class Difference:
    kind: str
    detail: str


def _grouped(lines: Iterable[Line]) -> tuple[Counter[tuple[str, str]], dict[tuple[str, str], Line]]:
    quantities: Counter[tuple[str, str]] = Counter()
    last: dict[tuple[str, str], Line] = {}
    for line in lines:
        key = (line.kind, _folded(line.name))
        quantities[key] += line.quantity  # type: ignore[assignment]
        last[key] = line
    return quantities, last


def compare(approved: Basket, prepared: Basket) -> tuple[Difference, ...]:
    """Every difference that must pause the commit; empty means they match.

    A total that cannot be read is a difference: unreadable is never fine.
    """

    found: list[Difference] = []
    wanted, wanted_lines = _grouped(approved.lines)
    got, got_lines = _grouped(prepared.lines)
    for key in sorted(set(got) | set(wanted)):
        kind, _ = key
        if key not in wanted:
            found.append(Difference(f"added_{kind}", f"{got_lines[key].name!r} is not in the plan"))
        elif key not in got:
            found.append(Difference("missing_item", f"{wanted_lines[key].name!r} is not in the prepared state"))
        else:
            if got[key] != wanted[key]:
                found.append(Difference("quantity", f"{got_lines[key].name!r}: {got[key]} instead of {wanted[key]}"))
            before, after = _decimal(wanted_lines[key].amount), _decimal(got_lines[key].amount)
            if before is not None and after != before:
                found.append(Difference("price", f"{got_lines[key].name!r}: {got_lines[key].amount} instead of "
                                                 f"{wanted_lines[key].amount}"))
    total, shown = _decimal(approved.total), _decimal(prepared.total)
    if approved.total is None:
        if prepared.total is not None:
            found.append(Difference("total", f"a total of {prepared.total} the plan did not bind"))
    elif shown is None or total is None:
        found.append(Difference("total", f"the total cannot be read ({prepared.total!r})"))
    elif shown != total:
        found.append(Difference("total", f"{prepared.total} instead of {approved.total}"))
    if _folded(approved.currency or "") != _folded(prepared.currency or ""):
        found.append(Difference("currency", f"{prepared.currency} instead of {approved.currency}"))
    if prepared.recurring and not approved.recurring:
        found.append(Difference("recurring", "a recurring charge or trial nobody asked for"))
    for consent in sorted(prepared.consents - approved.consents):
        found.append(Difference("consent", f"{consent!r} is checked but was not asked for"))
    for name in sorted(prepared.personal_fields - approved.personal_fields):
        found.append(Difference("personal_field", f"the form would send {name!r}, which the plan did not name"))
    return tuple(found)
