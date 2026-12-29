"""Totals over rows, computed in code (§14.6.3), never by a model.

Why its own record: the sum appears in no response, so the answer cites a record
that states how it was computed and which reads it rests on (``derived_from``).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from ..schema import TimedValue

_AMOUNT = re.compile(r"^\s*(?:[A-Z]{3}\s*)?(-?\d+(?:\.\d+)?)(?:\s*[A-Za-z%]{1,4})?\s*$")
_MONEY = frozenset({"amount", "price", "total", "cost", "fee", "paid", "charge"})
_NOT_SUMMED = frozenset({"id", "year", "month", "day", "number", "rank", "rating"})
TOTALS = frozenset({"total", "sum"})


def number(value: Any) -> float | None:
    """A summable amount: a number, a money value, or "12.4 GB"; else None."""

    if isinstance(value, Mapping):
        value = value.get("amount")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    found = _AMOUNT.match(str(value).replace(",", ""))
    return float(found.group(1)) if found else None


def _words(name: str) -> set[str]:
    return set(re.split(r"[^a-z]+", name.lower())) - {""}


def column(rows: Sequence[Mapping[str, TimedValue]], hint: Collection[str]) -> str | None:
    """The column to add up: the one the goal names, else the money one, else the only numeric one."""

    names = [n for n in rows[0] if _words(n) - _NOT_SUMMED
             and all(n in row and number(row[n].value) is not None for row in rows)] if rows else []
    for pool in ([n for n in names if _words(n) & set(hint)], [n for n in names if _words(n) & _MONEY], names):
        if len(pool) == 1:
            return pool[0]
    return None


def total(rows: Sequence[Mapping[str, TimedValue]], name: str) -> tuple[float | int, tuple[str, ...]]:
    """The sum of ``name`` and the records it rests on, rounded as the inputs are written."""

    values = [number(row[name].value) or 0.0 for row in rows]
    places = max((len(str(v).split(".")[-1].rstrip("0")) if "." in str(v) else 0 for v in values), default=0)
    summed = round(sum(values), min(places, 6))
    records = tuple(dict.fromkeys(row[name].evidence for row in rows))
    return (int(summed) if summed == int(summed) else summed), records
