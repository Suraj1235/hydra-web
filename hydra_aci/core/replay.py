"""A read repeated with no model call: the same clicks, and each value taken from the same place.

Why: what the step-by-step agent finds is not a saved program, so a repeated task paid
for every step again. Figures (numbers, dates, times) change between visits and words
rarely do, so a path is kept as the elements clicked and each value's place on its page.
It holds only while every page on the way reads the same in all but its figures, with
its dates and times in the same order: a new row, a reworded line, a second element
that could be meant, or a date now before another ends the replay, and the model is
asked as before. Only reads are kept: nothing is sent while replaying, and a goal that
compares or adds up amounts is never replayed, since other amounts can change which
row is meant while every word stays.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from .decide.dates import find_dates
from .decide.text import fold
from .extreme import asked_extreme
from .spine.values import digest
from .truth.kinds import times_in

#: What may differ from one visit to the next: numbers (with their thousands separators), and the month and
#: weekday names a written date carries.
_FIGURE = re.compile(r"(\d{1,3}(?:[,'’]\d{3})+|\d+|\b(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|january|february|"
                     r"march|april|may|june|july|august|september|october|november|december)\b)", re.IGNORECASE)
_WRITTEN_DATE = re.compile(r"\d{4}|[^\W\d_]{3}")
_CLOCK = re.compile(r"(?<![\d.:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
_NUMBER = re.compile(r"\d{1,3}(?:[,'’]\d{3})+(?:\.\d+)?(?!\d)|\d+(?:\.\d+)?")
_TIME_SPAN = re.compile(r"\d{1,2}(?:[:h.]\d\d)?(?:\s*[ap]\.?m\.?)?", re.IGNORECASE)
#: Amounts compared or added up, or a condition on one. "The next" and "the latest" are not here: the order of
#: the dates and times is part of a page's shape.
_COMPARES = re.compile(
    r"(?<![a-z])(?:how many|total|sum|altogether|combined|in all|average|count|number of|compare|difference|"
    r"each|every|all|list|per|spen[dt]|spending|most|least|fewest|more|less|best|worst|between|than|if|unless)"
    r"(?![a-z])")

#: A value's place: the page on the path, the line on the page, and where in the line it starts and ends.
Place = dict[str, Any]


def compares(goal: str) -> bool:
    """Whether the answer may turn on how figures stand to each other, not only on where one is written."""

    text = fold(re.sub(r"\b[a-z][a-z0-9+.-]*://\S+", " ", goal))
    extreme = asked_extreme("", None, goal)
    return _COMPARES.search(text) is not None or (extreme is not None and not extreme.timed)


def _lines(text: str) -> list[str]:
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def _bare(line: str) -> str:
    return _FIGURE.sub("0", " ".join(line.split()))


def _ranks(values: Sequence[Any], extra: Sequence[Any] = ()) -> list[int]:
    order = sorted({*values, *extra})
    return [order.index(v) for v in (*values, *extra)]


def shape(text: str, today: date) -> str:
    """The page with its figures blanked: the same words in the same places, and its dates (beside today) and
    times still in the same order."""

    lines = _lines(text)
    # only what is plainly a date or a clock time: "7.50" is a price
    dates = [d.value for line in lines for d in find_dates(line[:400], today) if _WRITTEN_DATE.search(d.text)]
    moments = [(int(h), int(m)) for line in lines for h, m in _CLOCK.findall(line)]
    return digest([[_bare(line) for line in lines], _ranks(dates, (today,)), _ranks(moments)])


def element_key(role: str, name: str, row: str, target: str) -> list[str]:
    return [role, _bare(name), _bare(row), _bare(target)]


def _spans(line: str, kind: str, value: Any, today: date) -> list[tuple[int, int]]:
    if kind in ("number", "integer"):
        return [m.span() for m in _NUMBER.finditer(line) if float(re.sub(r"[,'’]", "", m.group())) == float(value)]
    if kind == "date":
        return [(d.start, d.end) for d in find_dates(line[:400], today)
                if d.end_value is None and d.value.isoformat() == value]
    if kind == "time":
        return [m.span() for m in _TIME_SPAN.finditer(line) if times_in(m.group()) == [value]]
    text = str(value)
    if len(text) < 3:
        return []
    return [m.span() for m in re.finditer(rf"(?<!\w){re.escape(text)}(?!\w)", line)]


def _boundary(line: str, at: int) -> list[int] | None:
    """``at`` as (the run of non-digits it lies in, offset): digits may change length, words may not."""

    start = 0
    for number, run in enumerate(_FIGURE.split(line)):
        if number % 2 == 0 and start <= at <= start + len(run):
            return [number, at - start]
        start += len(run)
    return None


def _offset(line: str, boundary: Sequence[int]) -> int | None:
    runs = _FIGURE.split(line)
    number, offset = boundary
    if number >= len(runs) or offset > len(runs[number]):
        return None
    return sum(len(r) for r in runs[:number]) + offset


def _heading(lines: Sequence[str], index: int) -> str:
    return next((_bare(x) for x in reversed(lines[:index + 1]) if x.startswith("#")), "")


def _alone(lines: Sequence[str], index: int) -> bool:
    """Whether words alone tell this line from every other: the line itself, or, for a line that holds only
    one value (a "label / value" page), its heading and the label above it."""

    bare = [_bare(x) for x in lines]
    if bare.count(bare[index]) == 1:
        return True
    if "|" in bare[index] or len([w for w in bare[index].split() if re.search(r"[^\W\d_]{2}", w)]) > 1:
        return False  # a row of like rows: which one was meant was told by its figures
    labels = [(_heading(lines, i), bare[i - 1] if i else "", bare[i]) for i in range(len(lines))]
    return bool(index and re.search(r"[^\W\d_]{2}", bare[index - 1])) and labels.count(labels[index]) == 1


def place(pages: Sequence[str], kind: str, value: Any, today: date,
          section: tuple[int, str] | None = None) -> Place | None:
    """The one place the value is written on the last page that states it; None when two could be meant.

    ``section`` (a page and a heading on it) settles that: the other fields of the answer were found there.
    """

    words = kind == "string" and _FIGURE.search(str(value)) is None  # a page of the same shape says it again
    for number in range(len(pages) - 1, -1, -1):
        lines = _lines(pages[number])
        found = [(i, span) for i, line in enumerate(lines) for span in _spans(line, kind, value, today)
                 if section is None or (number, _heading(lines, i)) == section]
        if not found:
            continue
        if len(found) != 1 and not words:
            return None
        index, (start, end) = found[0]
        line = lines[index]
        if not words and not _alone(lines, index):
            return None
        begin, finish = _boundary(line, start), _boundary(line, end)
        if begin is None or finish is None:
            return None
        return {"page": number, "line": index, "start": begin, "end": finish, "kind": kind}
    return None


def places(pages: Sequence[str], fields: Sequence[tuple[str, str]], answer: Mapping[str, Any],
           today: date) -> dict[str, Place] | None:
    """Each field's place, or None when one of them has no single place."""

    found = {name: place(pages, kind, answer[name], today) for name, kind in fields if name in answer}
    sections = {(at["page"], _heading(_lines(pages[at["page"]]), at["line"])) for at in found.values() if at}
    if len(sections) == 1:  # one record: a figure written twice is read from the record the rest came from
        section = sections.pop()
        for name, kind in fields:
            if name in answer and found[name] is None:
                found[name] = place(pages, kind, answer[name], today, section)
    if len(found) != len(fields) or not all(found.values()):
        return None
    return {name: at for name, at in found.items() if at}


def taken(pages: Sequence[str], at: Mapping[str, Any], today: date) -> Any:
    """What the place holds now, as a value of its kind; None when it holds none."""

    lines = _lines(pages[at["page"]])
    if at["line"] >= len(lines):
        return None
    line = lines[at["line"]]
    start, end = _offset(line, at["start"]), _offset(line, at["end"])
    if start is None or end is None or not (text := line[start:end].strip()):
        return None
    if at["kind"] in ("number", "integer"):
        return re.sub(r"[,'’]", "", text) if _NUMBER.fullmatch(text) else None
    if at["kind"] == "date":
        found = find_dates(text, today)
        return found[0].value.isoformat() if len(found) == 1 else None
    if at["kind"] == "time":
        moments = times_in(text)
        return moments[0] if len(moments) == 1 else None
    return text


__all__ = ["Place", "compares", "element_key", "place", "places", "shape", "taken"]
