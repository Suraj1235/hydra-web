"""The person's limits, typed where they can be, never compacted or dropped (§14.11.6).

Why checked again at the write: the plan check rejects a plan a limit rules
out, but the price or date the site shows at the review page is only known
then. A limit that cannot be compared (another currency) counts as broken.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any

from ..ports import IdSource, LedgerStore
from ..schema import Constraint, ConstraintLedger, jsonable
from .match import _money, field_name, same_value

__all__ = ["add_constraints", "extract_constraints", "violations"]

_NOT_BEFORE = re.compile(r"\b(?:not|no)\s+(?:before|earlier than)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.I)
_NOT_AFTER = re.compile(r"\b(?:not|no)\s+(?:after|later than)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.I)
_AVOID = re.compile(r"\b(?:no|without|avoid|don'?t\s+(?:add|want))\s+((?:[a-z]+\s?){1,3}?)(?=[,.;]|$| and )", re.I)


def _clause(goal: str, start: int, end: int) -> str:
    """The person's words around a value, verbatim."""

    left = max(goal.rfind(mark, 0, start) for mark in (",", ".", ";", " and ")) + 1
    return goal[left:end].strip(" ,.;") or goal[start:end]


def _clock(hour: str, minute: str | None, meridiem: str | None) -> str:
    value = int(hour) % 12 + (12 if meridiem and meridiem.lower() == "pm" else 0) if meridiem else int(hour)
    return f"{value:02d}:{minute or '00'}"


def extract_constraints(goal: str, *, today: date, ids: IdSource,
                        entities: Callable[[str], Sequence[Any]] | None = None) -> tuple[Constraint, ...]:
    """Budgets, quantities, deadlines and times in the goal, each with the person's words."""

    if entities is None:
        from ..decide.entities import find_entities  # the decision layer's goal parser

        entities = find_entities
    found: list[Constraint] = []

    def add(text: str, kind: Any, field: str | None, op: Any, value: Any) -> None:
        found.append(Constraint(id=ids.new_id("limit"), text=text[:2000], kind=kind, field=field, op=op,
                                value=jsonable(value)))

    for entity in entities(goal):
        currency = entity.extra.get("currency")
        money = {"amount": entity.value, "currency": currency} if currency else entity.value
        text = _clause(goal, entity.start, entity.end)
        if entity.name == "max_price":
            add(text, "budget", "total", "at_most", money)
        elif entity.name == "min_price":
            add(text, "budget", "total", "at_least", money)
        elif entity.name == "amount":
            add(text, "require", "amount", "equals", money)
        elif entity.name == "quantity" and isinstance(entity.value, int):
            add(text, "quantity", "quantity", "equals", entity.value)
    for pattern, op in ((_NOT_BEFORE, "after"), (_NOT_AFTER, "before")):
        for match in pattern.finditer(goal):
            add(match.group(0), "require", "time", op, _clock(match[1], match[2], match[3]))
    for match in _AVOID.finditer(goal):
        add(match.group(0), "avoid", None, None, match[1].strip())
    return tuple(found)


async def add_constraints(store: LedgerStore, task_id: str, more: Sequence[Constraint]) -> ConstraintLedger:
    """Append to the task's ledger; nothing already there is ever dropped or rewritten."""

    ledger = await store.constraints(task_id)
    known = {c.id for c in ledger.constraints}
    fresh = [c for c in more if c.id not in known]
    if fresh:
        ledger = ledger.add(*fresh)
        await store.put_constraints(task_id, ledger)
    return ledger


def _ordered(value: Any) -> str:
    text = str(value).strip()
    clock = re.match(r"^(\d{1,2}):(\d{2})", text)
    return f"{int(clock[1]):02d}:{clock[2]}" if clock else text


def violations(constraints: Sequence[Constraint], shown: Mapping[str, Any]) -> tuple[str, ...]:
    """Which limits the write breaks; a value the write does not show cannot break one."""

    values = {field_name(k): v for k, v in shown.items() if v is not None}
    broken: list[str] = []
    for limit in constraints:
        if limit.field is None or limit.op is None:
            continue
        actual = values.get(field_name(limit.field))
        if actual is None:
            continue
        ok = True
        if limit.op in ("at_most", "at_least"):
            bound, now = _money(limit.value), _money(actual)
            if bound is None or now is None or (bound[1] and now[1] and bound[1] != now[1]):
                ok = False
            else:
                ok = now[0] <= bound[0] + 0.004 if limit.op == "at_most" else now[0] >= bound[0] - 0.004
        elif limit.op == "equals":
            ok = same_value(limit.value, actual)
        elif limit.op == "one_of":
            ok = any(same_value(option, actual) for option in limit.value or ())
        elif limit.op == "not":
            ok = not same_value(limit.value, actual)
        elif limit.op == "after":
            ok = _ordered(actual) >= _ordered(limit.value)
        elif limit.op == "before":
            ok = _ordered(actual) <= _ordered(limit.value)
        if not ok:
            shown_value = actual.get("amount") if isinstance(actual, Mapping) else actual
            currency = actual.get("currency", "") if isinstance(actual, Mapping) else ""
            broken.append(f"{limit.field} {currency} {shown_value} breaks your limit {limit.text!r}".replace("  ", " "))
    return tuple(broken)
