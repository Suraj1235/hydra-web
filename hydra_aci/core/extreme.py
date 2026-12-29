"""A maximum, minimum, earliest or latest over listed rows, computed in code (§14.6.3).

Why: a model asked for "the day with the highest fare" reads a month of rows and
names the wrong one, and the run reports done. Comparing figures is arithmetic.
The model is left the conditions code cannot read; its row is then held against
the computed one, and a run whose row is not confirmed is not done.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from .decide.choose import NEGATION, narrowed, satisfying
from .decide.dates import find_dates
from .decide.text import fold
from .ports import Option
from .schema import TimedValue, jsonable
from .spine.aggregate import number

Row = Mapping[str, TimedValue]

_HIGH = (r"highest|most expensive|priciest|dearest|maximum|max|largest|biggest|greatest|longest|"
         r"most(?! recent| of\b)")
_LOW = r"lowest|cheapest|least expensive|minimum|min|smallest|shortest|fewest|least"
_LATE = r"latest|newest|most recent"
_EARLY = r"earliest|soonest|oldest"
_WORD = re.compile(rf"(?<![a-z])(?:(?P<late>{_LATE})|(?P<early>{_EARLY})|(?P<high>{_HIGH})|(?P<low>{_LOW}))(?![a-z])")
#: "at least 2", "at most one", "a maximum of 3", "max CHF 50", "30 min" are limits and units, not extremes.
_LIMIT = re.compile(r"(?<![a-z])(?:at (?:least|most)|(?:a )?(?:maximum|minimum) of|"
                    r"(?:max|maximum|min|minimum)(?=\s*(?:(?:chf|eur|usd|gbp|[$€£])\s*)?\d)|\d\s?min)(?![a-z])")
_MOST = re.compile(r"(?<![a-z])(?:maximum|minimum|max|min)(?![a-z])")
_ORDINAL = re.compile(r"(?<![a-z])(?:second|third|2nd|3rd|fourth|fifth)(?![a-z])")
_PRICE_WORD = re.compile(r"cheapest|expensive|priciest|dearest")
_SAME = {"fare": "price", "cost": "price"}
#: "the lowest fare per day" says what the figures are; the ranking asked of them is the other one.
_EACH_PERIOD = re.compile(rf"(?<![a-z])(?:{_HIGH}|{_LOW})(?: [a-z]+){{1,2}} per (?:day|week|month|night)(?![a-z])")


@dataclass(frozen=True)
class Extreme:
    highest: bool
    timed: bool  # earliest, latest: a date or a time, not a figure
    word: str  # the word that asked, for the report
    texts: tuple[str, ...]  # where it was asked first, then the other places that name the column
    from_goal: bool = False  # neither the step nor its question said it

    @property
    def label(self) -> str:
        return f"the {self.word}"


def asked_extreme(expect: str, question: str | None, goal: str | None) -> Extreme | None:
    """The one extreme asked: by the step's expected name, else its question, else the goal.

    A text that asks two directions ("the lowest fare is highest") says nothing here; the next one may.
    """

    texts = tuple(_plain(source) for source in (expect, question or "", goal or ""))
    for place, text in enumerate(texts):
        if _ORDINAL.search(text):
            return None
        for told in (_LIMIT.sub(" ", text), _EACH_PERIOD.sub(" ", _LIMIT.sub(" ", text))):
            found = [(m.lastgroup or "", m.group()) for m in _WORD.finditer(told)]
            if len({kind for kind, _ in found}) == 1:
                break
        if len({kind for kind, _ in found}) != 1:
            continue
        kind, word = found[0]
        return Extreme(kind in ("high", "late"), kind in ("late", "early"), word,
                       (text, *(t for t in texts if t and t != text)), place == 2)
    return None


def _plain(text: str) -> str:
    return fold(re.sub(r"\b[a-z][a-z0-9+.-]*://\S+", " ", text).replace("_", " "))


def _words(name: str) -> set[str]:
    """Words cut to five letters, so "arrival" names ``arrive`` and "departure" names ``depart``."""

    found = re.split(r"[^a-z]+", fold(name))
    return {_SAME.get(w, w)[:5] for w in (w[:-1] if len(w) > 3 and w.endswith("s") else w for w in found) if w}


_PRICED = _words("price fare cost amount total fee charge paid bill spend spent owe premium rent")
#: Column name words that tell no two columns apart.
_PLAIN = _words("id name title type kind status currency row count the of a on in")


_STAMP = re.compile(r"(\d{4})-(\d\d)(?:-(\d\d))?(?:[T ](\d\d):(\d\d))?.*|(\d{1,2}):(\d\d)")


def _moment(value: object) -> tuple[int, ...] | None:
    """A date, a month or a time of day as an ordered key."""

    if not isinstance(value, str):
        return None
    text = value.strip()
    if found := _STAMP.fullmatch(text):
        year, month, day, hour, minute, clock_h, clock_m = found.groups()
        if clock_h is not None:
            return (0, 0, 0, int(clock_h), int(clock_m))
        return (int(year), int(month), int(day or 0), int(hour or 0), int(minute or 0))
    dates = find_dates(text, date(2000, 1, 1))
    if len(dates) != 1 or str(dates[0].value.year) not in text:
        return None
    day_ = dates[0].value
    return (day_.year, day_.month, day_.day, 0, 0)


def _figure(value: object) -> tuple[float, ...] | None:
    found = number(jsonable(value))
    return None if found is None else (found,)


def _columns(rows: Sequence[Row], timed: bool) -> dict[str, list[tuple[float, ...]]]:
    """Every column each row holds a comparable value in."""

    read = _moment if timed else _figure
    out: dict[str, list[tuple[float, ...]]] = {}
    for name in rows[0]:
        if name == "id" or name.endswith("_id"):
            continue
        keys = [read(jsonable(row[name].value)) if name in row else None for row in rows]
        if all(k is not None for k in keys):
            out[name] = [k for k in keys if k is not None]
    return out


def _near(word: str, text: str) -> set[str]:
    """The words just after the asking word: "the highest rating", "lowest fare per day"."""

    found = re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])((?:\W+[a-z]+){{1,3}})", text)
    return _words(found[1]) - _PLAIN if found else set()


def _ranking(extreme: Extreme, rows: Sequence[Row]) -> list[list[tuple[float, ...]]]:
    """The column (or columns that must agree) the extreme is taken over; empty when none is clear."""

    columns = _columns(rows, extreme.timed)
    if extreme.word in ("longest", "shortest"):
        spans = [k for n, k in columns.items() if _words(n) & _words("time duration length minutes days nights hours")]
        return spans if len(spans) == 1 else []
    for text in extreme.texts:
        for wanted in (_near(extreme.word, text), _words(text) - _PLAIN):
            named = {n: len(_words(n) & wanted) for n in columns}
            best = max(named.values(), default=0)
            picked = [n for n, score in named.items() if score == best and best]
            if len(picked) == 1:
                return [columns[picked[0]]]
    if extreme.timed:
        dates = [n for n in columns if "date" in _words(n) or n in ("month", "day", "period")]
        starts = [n for n in columns if _words(n) & {"depart", "departure", "start"}]
        if len(columns) == 1:
            return list(columns.values())
        if len(dates) == 1:  # a day, then the time of day on it
            times = [n for n in columns if n != dates[0] and columns[n][0][:3] == (0, 0, 0)]
            if len(times) > 1:
                times = [n for n in times if n in starts]
            if times:
                return [[a + b for a, b in zip(columns[dates[0]], columns[times[0]])]]
            return [columns[dates[0]]]
        return [columns[starts[0]]] if len(starts) == 1 else []
    if _PRICE_WORD.search(extreme.word) or any(_words(text) & _PRICED for text in extreme.texts):
        return [k for n, k in columns.items() if _words(n) & _PRICED and "per" not in n.split("_")]
    return []


def applies(extreme: Extreme, expect: str, question: str | None, rows: Sequence[Row]) -> bool:
    """An extreme only the goal states is about these rows when the words after it name what is picked or
    one of its columns ("the latest invoice" says nothing about which message to open), or when the step
    has no question of its own and the rows have prices for "the cheapest"."""

    if not extreme.from_goal:
        return True
    near = _near(extreme.word, extreme.texts[0])
    held = _words(expect)
    for name in rows[0] if rows else ():
        held |= _words(name)
    priced = bool(rows and _PRICE_WORD.search(extreme.word) and any(_words(n) & _PRICED for n in rows[0]))
    return bool(near & held) or not question and priced


def _best(extreme: Extreme, rows: Sequence[Row], among: Sequence[int]) -> list[int]:
    """The rows among ``among`` holding the extreme; several on a tie, none when no column is clear."""

    if not among:
        return []
    chosen: set[tuple[int, ...]] = set()
    for keys in _ranking(extreme, [rows[i] for i in among]):
        wanted = (max if extreme.highest else min)(keys)
        chosen.add(tuple(i for i, key in zip(among, keys) if key == wanted))
    return list(chosen.pop()) if len(chosen) == 1 else []


@dataclass(frozen=True)
class Ranked:
    rows: tuple[int, ...]  # the rows holding the extreme (empty: no column says)
    sure: bool  # every condition the question states was applied by code
    label: str = ""  # "the cheapest", for the report


def rank(extreme: Extreme, goal: str, question: str, rows: Sequence[Row], among: Sequence[int] | None = None) -> Ranked:
    """The extreme among the rows the conditions leave."""

    kept = list(range(len(rows))) if among is None else list(among)
    options = [Option(id=str(i), label="", facts={n: jsonable(v.value) for n, v in rows[i].items()}) for i in kept]
    text = fold(question or goal)
    # "maximum" is the extreme here, not a bound; "maximum of 3" is one and stays for the rules to apply
    limits = [m.span() for m in _LIMIT.finditer(text)]
    rest = _MOST.sub(lambda m: m[0] if any(a < m.end() and m.start() < b for a, b in limits) else " ", text)
    met = satisfying(rest, options) if not NEGATION.search(text) else None
    sure = bool(met)
    pool = met or options
    pool = narrowed(goal, pool) or pool
    if question:
        pool = narrowed(question, pool) or pool
    # "cheapest with free cancellation": a yes/no column the text names is a condition on the row
    asked = _words(rest)
    for name in rows[kept[0]] if kept else ():
        flags = {o.id: o.facts.get(name) for o in pool}
        if all(isinstance(v, bool) for v in flags.values()) and _words(name) & asked - _PLAIN:
            pool = [o for o in pool if flags[o.id]] or pool
    return Ranked(tuple(_best(extreme, rows, [int(o.id) for o in pool])), sure, extreme.label)


def ranked_rows(expect: str, question: str | None, goal: str, rows: Sequence[Row],
                among: Sequence[int] | None = None) -> Ranked | None:
    """The extreme a pick asks for, computed over ``rows``; None when it asks for none."""

    extreme = asked_extreme(expect, question, goal)
    if extreme is None or not rows or not applies(extreme, expect, question, rows):
        return None
    return rank(extreme, goal, question or "", rows, among)
