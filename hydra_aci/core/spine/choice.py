"""Which row the goal's own words name: a stated time, an item's name, "with seats"; in code, before any model.

Also the id or option a row holds for a value a plan took from the wrong column.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..schema import TimedValue

Row = Mapping[str, TimedValue]

_TIME = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
_WITH_ROOM = re.compile(r"(?i)\b(?:with|has|have) (?:enough |free |open )?(?:seats|spots|places|space)\b")
_FREE = frozenset({"seatsleft", "seats_left", "seats", "spots", "spots_left", "places", "available"})
_SIZES = frozenset({"ml", "cl", "kg", "pack", "cm", "mm"})


def _words(text: str) -> set[str]:
    words = re.findall(r"[^\W\d_]+", text.casefold())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if len(w) > 1 and w not in _SIZES}


def _name(row: Row) -> str:
    return next((str(v.value) for k, v in row.items() if k in ("name", "title") and isinstance(v.value, str)), "")


def _named(text: str, rows: Sequence[Row], among: list[int]) -> list[int]:
    said = _words(text)
    scores = {}
    for index in among:
        words = _words(_name(rows[index]))
        one = next(iter(words), "")
        distinct = len(words) > 1 or len(one) >= 5 and re.search(rf"\b{one.capitalize()}", text) is not None
        if words and words <= said and distinct:
            scores[index] = len(words)
    best = max(scores.values(), default=0)
    return [i for i, score in scores.items() if score == best]


def stated_rows(text: str, rows: Sequence[Row], dates: Sequence[str] = ()) -> list[int] | None:
    """The rows ``text`` points at; None when it states nothing that tells them apart."""

    kept = list(range(len(rows)))
    if dates:  # the goal's own dates, as ISO: a week's listing holds one class per day
        kept = [i for i in kept if any(isinstance(v.value, str) and v.value.startswith(tuple(dates))
                                       for v in rows[i].values())] or kept
    times = {f"{int(h):02d}:{m}" for h, m in _TIME.findall(text)}
    if times:
        timed = [i for i in kept if any(f"{int(h):02d}:{m}" in times for v in rows[i].values()
                                        if isinstance(v.value, str) for h, m in _TIME.findall(v.value))]
        kept = timed or kept
    if _WITH_ROOM.search(text):
        kept = [i for i in kept if not any(k.lower() in _FREE and v.value in (0, False, "0")
                                           for k, v in rows[i].items())] or kept
    kept = _named(text, rows, kept) or kept
    return kept if 0 < len(kept) < len(rows) else None


_EXTREME = re.compile(r"(?i)\b(?:cheapest|lowest|highest|best|most|least|first|earliest|latest|newest|oldest|"
                      r"biggest|largest|smallest|shortest|longest|any)\b")


def one_day(inputs: Mapping[str, Any]) -> list[str]:
    """The one day the goal names, as ISO. A range's ends ("in February", "12 to 15 March") name no single row."""

    days = {v for k, v in inputs.items() if not k.startswith(("start", "end")) and isinstance(v, str)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)}
    ranged = any(k.startswith(("start", "end")) for k in inputs)
    return list(days) if len(days) == 1 and not ranged else []


def none_named(text: str, rows: Sequence[Row]) -> bool:
    """Several named rows, and the text says no word of any of them (and ranks none): not the thing asked for."""

    said = _words(text)
    names = [_words(_name(row)) for row in rows]
    return len(names) > 1 and all(names) and not _EXTREME.search(text) and not any(n & said for n in names)


def column_for(value: Any, param: str, options: Sequence[Any], rows: Sequence[Row]) -> Any:
    """``value`` as the parameter takes it: a row's own id or option for the name the plan passed.

    Unchanged unless exactly one row shows ``value`` and holds what the parameter takes.
    """

    is_id = param == "id" or param.endswith("_id")
    if not isinstance(value, str) or (value in options if options else not is_id):
        return value
    said = value.casefold()
    shown = [row for row in rows if _name(row).casefold() == said or is_id and _words(said) == _words(_name(row))
             and _words(said)]
    if len(shown) != 1:
        return value
    if options:
        held = {v.value for v in shown[0].values() if v.value in options}
        return next(iter(held)) if len(held) == 1 else value
    record = shown[0].get("id")
    return record.value if record is not None else value


_EVERY = re.compile(r"(?i)\b(?:all|every|each|both|everything)\b|\b(?:cancel|renew|return|delete|remove|pay|send|book|"
                    r"archive)\s+(?:my|the|these|those|any)\s+(?:\w+\s+)?\w{3,}[^s\W]s\b")
_CHEAPEST = re.compile(r"(?i)\b(?:cheapest|lowest[- ]priced?|lowest (?:total|fare|cost|rate))\b")
_PRICE = re.compile(r"(?i)(?:^|_)(?:price|fare|total|cost)(?:_|$)|^(?:price|fare|total|cost)")


def one_asked(goal: str) -> bool:
    """The goal asks for one thing done, so a loop that writes stops at the first row it reaches."""

    return _EVERY.search(goal) is None


def in_question(goal: str, rows: Sequence[Row], dates: Sequence[str] = ()) -> list[int]:
    """The rows a single write may be about, best first: the ones the goal states, cheapest first when asked."""

    cheapest = _CHEAPEST.search(goal) is not None
    stated = None
    if not _EXTREME.search(goal):
        stated = stated_rows(goal, rows, dates)
    elif dates:  # "the cheapest ... on 14 January": only the day narrows; names must not hide the cheapest
        stated = [i for i, row in enumerate(rows)
                  if any(isinstance(v.value, str) and v.value.startswith(tuple(dates)) for v in row.values())] or None
    kept = list(range(len(rows))) if stated is None else list(stated)
    if cheapest and kept:
        columns = [name for name, v in rows[kept[0]].items()
                   if _PRICE.search(name) and isinstance(v.value, (int, float))]
        if len(columns) == 1 and all(isinstance(rows[i].get(columns[0]) and rows[i][columns[0]].value, (int, float))
                                     for i in kept):
            kept.sort(key=lambda i: rows[i][columns[0]].value)
    return kept


_SERIES = re.compile(r"^(.*\D)\d{1,2}$")
_WHOLE = re.compile(r"(?i)\b(?:all|every|whole|full|entire)\b")


def whole_series(goal: str, fields: Sequence[str], held: Sequence[str]) -> list[str]:
    """Every column of one numbered series (``m_01`` .. ``m_12``) when the goal asks for all of it and the
    plan named only some; else ``fields`` as they are."""

    stems = {found.group(1) for name in fields if (found := _SERIES.match(name))}
    if len(stems) != 1 or len(fields) < 2 or not all(_SERIES.match(n) for n in fields) or not _WHOLE.search(goal):
        return list(fields)
    stem = next(iter(stems))
    every = sorted((n for n in held if (found := _SERIES.match(n)) and found.group(1) == stem),
                   key=lambda n: int(n[len(stem):]))
    return every if set(fields) <= set(every) else list(fields)


_NTH = re.compile(r"(?i)\b(?:item|line|entry|step|point)\s+(?:number\s+|#\s*)?(\d{1,3})\b")
_NUMBERED = re.compile(r"(?m)^[ \t]*(\d{1,3})[.)][ \t]+(\S.*?)[ \t\r]*$")


def numbered_entry(goal: str, text: str) -> str | None:
    """Line ``N`` of a numbered list in ``text`` when the goal asks for "item N"; None when it does not."""

    asked = _NTH.search(goal)
    if asked is None:
        return None
    found = [body for number, body in _NUMBERED.findall(text) if int(number) == int(asked.group(1))]
    return found[0] if len(found) == 1 else None


_COUNT = re.compile(r"(?i)\ball (?:twelve|12) months\b")
_QUANTITY = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(?:[A-Za-z]{1,4}|%)?\s*$")


def stated_count(goal: str) -> int | None:
    """How many entries the goal says there are to add ("all twelve months")."""

    return 12 if _COUNT.search(goal) else None


def quantities(rows: Sequence[Row]) -> list[dict[str, Any]] | None:
    """The one column of figures written with a unit ("287 GB"), as numbers; None unless exactly one is."""

    found = {}
    for name in rows[0] if rows else ():
        cells = [row[name] for row in rows if name in row]
        read = [m for c in cells if (m := _QUANTITY.match(str(c.value)))]
        if len(read) == len(rows):
            found[name] = [c.evolve(value=float(m.group(1))) for c, m in zip(cells, read, strict=True)]
    if len(found) != 1:
        return None
    name, values = next(iter(found.items()))
    return [{name: value} for value in values]
