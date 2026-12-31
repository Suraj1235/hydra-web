"""The preview the person answers: every value, where it came from, and what will change (EXE-86).

Why the bound values are listed separately: §14.7's intent holds "every value
bound into the write, as shown", and each is checked again before the send.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from collections.abc import Mapping, Sequence
from datetime import datetime

from ..ports import BoundArg
from ..schema import (Caller, CardLine, Capability, FreshnessClass, PauseCard, PauseReason, SideEffect,
                      SourcePolicy, TimedValue, jsonable)
from .inverse import Undo
from .match import field_name
from .quote import Quote

__all__ = ["bind_values", "build_card", "extras", "with_previous"]

_VERB = {SideEffect.FINANCIAL: "Pay", SideEffect.DESTRUCTIVE: "Delete or cancel", SideEffect.SEND: "Send",
         SideEffect.IDENTITY: "Sign or accept", SideEffect.REVERSIBLE: "Change"}
_TEXT_FIELDS = frozenset({"body", "subject", "text", "message"})


def bind_values(args: Mapping[str, BoundArg], quote: Quote, *, at: datetime, evidence: str) -> tuple[TimedValue, ...]:
    """Every argument and site-read value, each under a unique name."""

    bound = [TimedValue(name=f"arg.{name}", value=arg.handle or jsonable(arg.value), class_=FreshnessClass.WRITE_BOUND,
                        read_at=at, evidence=arg.evidence or evidence)
             for name, arg in sorted(args.items())]
    seen = {v.name for v in bound}
    for value in quote.values:
        if value.name and value.name not in seen:
            seen.add(value.name)
            bound.append(value)
    return tuple(bound)


def extras(quote: Quote, args: Mapping[str, BoundArg]) -> list[str]:
    """What the prepared state adds that nothing asked for (§16.6.3 "nothing added")."""

    if quote.basket is None:
        return []
    asked = {field_name(name) for name, arg in args.items() if arg.value not in (None, False, "", 0)}
    asked_text = " ".join(str(jsonable(a.value)).casefold() for a in args.values() if a.value is not None)

    def wanted(label: str) -> bool:
        words = [w for w in label.casefold().split() if len(w) > 3]
        return any(field_name(w) in asked or w in asked_text for w in words)

    found = []
    for line in quote.basket.lines:
        if line.kind in ("item", "fee"):
            continue
        if not wanted(line.name):
            price = f" ({line.amount:g})" if isinstance(line.amount, (int, float)) else f" ({line.amount})" if line.amount else ""
            found.append(f"the site added {line.name}{price}, which you did not ask for")
    found += [f"the box {c!r} is ticked, which you did not ask for" for c in sorted(quote.basket.consents)
              if not wanted(c)]
    if quote.basket.recurring and "subscri" not in asked_text:
        found.append("this starts a recurring charge or trial")
    return found


def build_card(capability: Capability, args: Mapping[str, BoundArg], *, intent: str, reason: PauseReason,
               asked_by: Caller, quote: Quote, undo: Undo, warnings: Sequence[str], bound: tuple[TimedValue, ...],
               account_id: str = "default") -> PauseCard:
    order = [p.name for p in capability.params]
    lines: list[CardLine] = []
    drafted = False
    for name in sorted(args, key=lambda n: (order.index(n) if n in order else len(order), n)):
        arg = args[name]
        shown = f"saved secret {arg.handle}" if arg.handle else jsonable(arg.value)
        lines.append(CardLine(label=name, value=shown, source=arg.source, from_caller=arg.source is SourcePolicy.CALLER))
        if arg.source is SourcePolicy.MODEL_CHOICE and field_name(name) in _TEXT_FIELDS:
            drafted = True
    if quote.basket is not None:
        for line in quote.basket.lines:
            lines.append(CardLine(label=f"{line.kind}: {line.name}",
                                  value={"quantity": line.quantity, "amount": line.amount}))
    for value in quote.values:
        lines.append(CardLine(label=value.name or "value", value=jsonable(value.value)))
    for request in quote.requests[:3]:  # where it goes: the person can tell a basket add from a purchase
        parts = urlsplit(request.url_pattern)
        lines.append(CardLine(label="to", value=f"{request.method} {parts.path or '/'}"[:300]))
    if account_id != "default":
        lines.append(CardLine(label="account", value=account_id))
    lines += [CardLine(label="check", value=warning) for warning in warnings]
    lines.append(CardLine(label="undo", value=undo.describe()))
    title = f"{_VERB.get(capability.side_effect, 'Change')} on {capability.site}: {capability.name}"
    return PauseCard(reason=reason, title=title[:2000], site=capability.site, action=capability.description[:2000],
                     side_effect=capability.side_effect, operation=capability.op_key, capability=capability.id,
                     intent_id=intent, lines=tuple(lines), bound=bound, asked_by=asked_by, drafted=drafted)


def with_previous(card: PauseCard, earlier: PauseCard) -> PauseCard:
    """The card shown again: each changed line carries the old value beside the new (§14.7)."""

    before = {line.label: line.value for line in earlier.lines}
    lines = tuple(line.evolve(previous=before[line.label]) if line.label in before and before[line.label] != line.value
                  else line for line in card.lines)
    return card.evolve(lines=lines)
