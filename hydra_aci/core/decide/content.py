"""Texts the goal quotes or lists: titles, subjects, messages, lines and items to buy.

Why: a note's title, a message's words and a shopping list are the person's own
text; the model must copy them exactly, so the harness hands them over verbatim.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .dates import MONTHS, WEEKDAYS
from .entity import Entity, Source
from .numbers import number_pattern, parse_number
from .text import fold

_QUOTED = re.compile(r'"(?P<a>[^"\n]{1,300})"|“(?P<b>[^”\n]{1,300})”|(?<![\w])\'(?P<c>[^\n]{1,300}?)\'(?![\w])|'
                     r"‘(?P<d>[^’\n]{1,300})’(?![\w])|«\s*(?P<e>[^»\n]{1,300}?)\s*»|„(?P<f>[^“\n]{1,300})“|"
                     r"「(?P<g>[^」\n]{1,300})」|『(?P<h>[^』\n]{1,300})』")
_LABELS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("title", re.compile(r"(?:titled|entitled|called|named|title(?: of)?:?)\s*$", re.IGNORECASE)),
    ("subject", re.compile(r"(?:subject(?: line)?(?: of)?:?|with the subject|betreff|asunto|objet)\s*$", re.IGNORECASE)),
    ("message", re.compile(r"(?:saying|that says|with the message|message:|reply:?|text:)\s*$", re.IGNORECASE)),
)
_LINES = re.compile(r"(?:with (?:these|the following) (?:lines|items|entries|tasks)|lines|list the items|containing)"
                    r"\s*:\s*(?P<list>[^.\n]+?)(?=\.\s|\.$|$)", re.IGNORECASE)
_PURCHASE = re.compile(r"(?<![a-z])(?:buy|order|add|put|get|purchase|compra(?:r)?|commande|bestell\w*|kauf\w*)(?![a-z])")
_NAME_WORD = r"[A-ZÀ-Þ][\w'’-]*"


def find_quotes(src: Source) -> Iterator[Entity]:
    for m in _QUOTED.finditer(src.goal):
        group = next(k for k, v in m.groupdict().items() if v is not None)
        value = m[group]
        before = src.goal[max(0, m.start() - 30):m.start()]
        name = next((label for label, pattern in _LABELS if pattern.search(before)), "text")
        yield Entity(name, value, m.start(group), m.end(group), value)
    for m in _LINES.finditer(src.goal):
        items = [part.strip(" '\"") for part in re.split(r",\s*|;\s*|\s+and\s+(?=[^,]*$)", m["list"])]
        items = [i for i in items if i]
        if len(items) > 1:
            yield Entity("lines", items, m.start("list"), m.end("list"), m["list"])


def find_items(src: Source) -> Iterator[Entity]:
    """"two Trail Water Bottles and one Pocket Camp Stove": products with quantities."""

    if not _PURCHASE.search(src.folded):
        return
    number = number_pattern(src.langs, digits=r"\d{1,3}(?!\d)")
    pattern = re.compile(rf"(?<![\w.])(?P<n>(?i:{number}|a|an))\s+(?P<name>{_NAME_WORD}(?:\s+{_NAME_WORD}){{1,5}})(?![\w])")
    items: list[dict[str, object]] = []
    spans: list[tuple[int, int]] = []
    for m in pattern.finditer(src.goal):
        words = [fold(w) for w in m["name"].split()]
        if any(w in MONTHS or w in WEEKDAYS for w in words):
            continue
        count = 1 if m["n"].lower() in ("a", "an") else parse_number(m["n"], src.langs)
        if count is None:
            continue
        items.append({"name": m["name"], "quantity": count})
        spans.append(m.span())
    if not items:
        return
    start, end = spans[0][0], spans[-1][1]
    yield Entity("items", items, start, end, src.goal[start:end])
