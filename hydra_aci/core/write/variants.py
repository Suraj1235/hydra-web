"""The right variant before commit (§17.3.4): item, size, colour, date, class, quantity.

Why separate from grounding: a correct price for the wrong size is still a
wrong write. Where the goal names a variant and the prepared write shows a
different one, nothing commits; where the write shows none, the card says it
could not be checked.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..ports import BoundArg
from ..schema import jsonable
from .match import field_name
from .quote import Quote

__all__ = ["VariantReport", "check_variants"]

_COLOURS = ("black", "white", "red", "blue", "green", "yellow", "grey", "gray", "brown", "pink", "purple", "orange",
            "silver", "gold", "beige", "navy")
_SIZE = re.compile(r"\bsize\s+(xxs|xs|s|m|l|xl|xxl|xxxl|\d{1,3}(?:\.5)?)\b|\b(extra[- ]large|extra[- ]small|small|medium|large)\b", re.I)
_STORAGE = re.compile(r"\b(\d{1,4})\s?(gb|tb)\b", re.I)
_CABIN = re.compile(r"\b(premium economy|economy|business class|business|first class)\b", re.I)
_SIZE_WORDS = {"small": "s", "medium": "m", "large": "l", "extra large": "xl", "extra small": "xs"}
_COUNT_ARGS = frozenset({"quantity", "tickets", "seats", "adults", "guests", "travellers", "travelers", "passengers",
                         "people", "copies", "units"})


@dataclass(frozen=True)
class VariantReport:
    mismatches: tuple[str, ...] = ()
    unchecked: tuple[str, ...] = ()


def _negated(text: str, start: int) -> bool:
    return re.search(r"\b(?:not|no|without)\s+(?:the\s+|a\s+)?$", text[:start], re.I) is not None


def _colours(text: str) -> set[str]:
    found = set()
    for match in re.finditer(rf"\b({'|'.join(_COLOURS)})\b", text, re.I):
        if not _negated(text, match.start()):
            found.add(match[1].lower().replace("gray", "grey"))
    return found


def _sizes(text: str) -> set[str]:
    found = set()
    for match in _SIZE.finditer(text):
        if not _negated(text, match.start()):
            value = (match[1] or match[2]).lower().replace("-", " ")
            found.add(_SIZE_WORDS.get(value, value))
    return found


def _storage(text: str) -> set[str]:
    return {f"{int(m[1])}{m[2].lower()}" for m in _STORAGE.finditer(text) if not _negated(text, m.start())}


def _cabins(text: str) -> set[str]:
    return {m[1].lower().replace(" class", "") for m in _CABIN.finditer(text) if not _negated(text, m.start())}


_TEXT_ATTRIBUTES: Mapping[str, Callable[[str], set[str]]] = {"colour": _colours, "size": _sizes, "storage": _storage,
                                                               "cabin class": _cabins}
_NAMED = {"colour": ("colour", "color"), "size": ("size",), "storage": ("storage", "capacity"),
          "cabin class": ("class", "cabin", "cabinclass", "fareclass")}


def _write_text(args: Mapping[str, BoundArg], quote: Quote) -> str:
    parts = [str(jsonable(a.value)) for a in args.values() if a.value is not None and a.handle is None]
    parts += [f"{k} {v}" for k, v in quote.attributes.items()]
    if quote.basket is not None:
        parts += [line.name for line in quote.basket.lines if line.kind == "item"]
    return " | ".join(parts)


def _named_values(args: Mapping[str, BoundArg], quote: Quote, names: Sequence[str]) -> set[str]:
    values = [a.value for n, a in args.items() if field_name(n) in names and a.value is not None]
    values += [v for k, v in quote.attributes.items() if field_name(k) in names]
    return {str(jsonable(v)).strip().lower() for v in values}


def check_variants(goal: str, args: Mapping[str, BoundArg], quote: Quote, *, today: date,
                   entities: Callable[[str], Sequence[Any]] | None = None) -> VariantReport:
    mismatches: list[str] = []
    unchecked: list[str] = []
    text = _write_text(args, quote)
    for attribute, reader in _TEXT_ATTRIBUTES.items():
        wanted = reader(goal)
        if not wanted:
            continue
        named = _named_values(args, quote, _NAMED[attribute])
        shown = reader(text) | {v for value in named for v in (reader(f"{attribute} {value}") or {value})}
        if not shown:
            unchecked.append(f"could not check {attribute} {'/'.join(sorted(wanted))} against the site")
        elif not wanted & shown:
            mismatches.append(f"the goal says {attribute} {'/'.join(sorted(wanted))}; "
                              f"the prepared write has {'/'.join(sorted(shown))}")
    _quantity(goal, args, quote, mismatches, unchecked, entities)
    _dates(goal, args, quote, mismatches, unchecked, today)
    _time(goal, quote, mismatches)
    return VariantReport(tuple(mismatches), tuple(unchecked))


_WORDS = {w: n for n, w in enumerate("two three four five six seven eight nine ten eleven twelve".split(), 2)}
# A count right after the buying verb ("buy 2 mugs", "order two of them"), or written as such.
_COUNTED = re.compile(r"\b(?:buy|order|get|purchase|add|book|reserve)\s+(?:me\s+|us\s+)?"
                      r"(\d{1,3}|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b(?!\s*(?::|\.\d|"
                      r"(?:st|nd|rd|th|nights?|days?|weeks?|months?|hours?|minutes?|am|pm|gb|tb|kg|cm|mm|inch)\b))|"
                      r"\b(\d{1,3})\s*(?:x|×)\s|\b(\d{1,3}|two|three|four|five|six)\s+(?:tickets?|seats?|copies|units)\b",
                      re.I)


def _quantity(goal: str, args: Mapping[str, BoundArg], quote: Quote, mismatches: list[str], unchecked: list[str],
              entities: Callable[[str], Sequence[Any]] | None) -> None:
    if entities is None:
        from ..decide.entities import find_entities  # the decision layer's goal parser

        entities = find_entities
    wanted = {e.value for e in entities(goal) if e.name == "quantity" and isinstance(e.value, int)}
    for match in _COUNTED.finditer(goal):
        word = next(g for g in match.groups() if g).lower()
        wanted.add(int(word) if word.isdigit() else _WORDS[word])
    if len(wanted) != 1:
        return
    count = next(iter(wanted))
    shown = [a.value for n, a in args.items() if field_name(n) in _COUNT_ARGS and isinstance(a.value, int)]
    if quote.basket is not None:
        items = [line.quantity for line in quote.basket.lines if line.kind == "item"]
        if items:
            shown.append(int(sum(items)))
    if not shown:
        if count != 1:
            unchecked.append(f"could not check the quantity {count} against the site")
    elif count not in shown:
        mismatches.append(f"the goal says {count}; the prepared write has {', '.join(map(str, shown))}")


def _dates(goal: str, args: Mapping[str, BoundArg], quote: Quote, mismatches: list[str], unchecked: list[str],
           today: date) -> None:
    from ..decide.dates import find_dates

    mentions = [m for m in find_dates(goal, today) if m.role not in ("deadline", "since") and not m.ambiguous]
    if not mentions:
        return
    wanted = {m.value for m in mentions} | {m.end_value for m in mentions if m.end_value}
    values = [str(a.value) for a in args.values() if a.value is not None and a.handle is None]
    values += [v for k, v in quote.attributes.items() if "date" in k.lower()]
    shown = set()
    for value in values:
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", value)
        if match:
            shown.add(date.fromisoformat(match[1]))
    ranged = any(m.end_value for m in mentions)
    weeks = [m for m in mentions if m.kind == "week"]
    if weeks and len(weeks) == len(mentions):  # "that week": every date the write shows falls in a named week
        ranged = all(any(m.value <= d <= (m.end_value or m.value) for m in weeks) for d in shown)
    if shown and not ranged and not shown <= wanted:
        mismatches.append(f"the goal says {', '.join(sorted(d.isoformat() for d in wanted))}; the prepared write "
                          f"has {', '.join(sorted(d.isoformat() for d in shown))}")


def _time(goal: str, quote: Quote, mismatches: list[str]) -> None:
    """The goal names one clock time and the record chosen is at another (a 20:00 table, an 18:00 slot)."""

    from ..decide.times import find_times

    shown = re.match(r"\d{1,2}:\d{2}", quote.attributes.get("time", ""))
    mentions = find_times(goal)
    if shown is None or any(m.role or m.ambiguous for m in mentions):
        return  # a bound ("after 18:00") is not the time itself
    wanted = {m.value for m in mentions}
    if len(wanted) == 1 and f"{shown[0]:0>5}" not in wanted:
        mismatches.append(f"the goal says {next(iter(wanted))}; the prepared write is for {shown[0]}")
