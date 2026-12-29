"""What the goal asks a note or message to hold, checked on the text before it is sent.

Why: the text is composed from a plan written before any figure was read. It can
list the parts where one total was asked, or leave an item out, and the site's
read-back still confirms the write. A total is added here in code; an item the
text cannot be shown to hold leaves the run partial.

Only what code can check is read from the goal: a total, identifiers, a field of
each record, given lines, a date, a number. Other wording is not judged.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from .decide.dates import find_dates
from .decide.text import fold
from .ports import BoundArg
from .schema import ArgValue, Capability, LiteralValue, SideEffect, TimedValue, jsonable
from .spine.aggregate import column, number
from .spine.textread import IDENTIFIER
from .spine.values import Result, fill_template, show

Row = Mapping[str, TimedValue]

#: What a command that writes a note or a document, and one that sends a message, talk about.
NOTE_WORDS = frozenset("note doc document page memo body content text title".split())
_MESSAGE_WORDS = frozenset("message mail email reply send".split())
BODY_PARAMS = ("body", "content", "text", "message", "note", "memo", "description")
_NOUN = r"(?:note|memo|document|doc|message|e-?mail|reply)"
_WITH = re.compile(rf"\b(?P<noun>{_NOUN})\b[^.;!?]*?\b(?:with|that (?:lists|states|says|includes|gives|shows|"
                   rf"contains)|listing|stating|containing|including)\b:?\s+(?P<content>[^;!?]+)")
_INTO = re.compile(rf"\b(?:write|put|save|add|copy|record)\b\s+(?P<content>(?:(?!\b{_NOUN}\b)[^.;!?])+?)\s+"
                   rf"(?:into|in|to|on)\s+(?:a |an |the |my )?(?:new )?(?P<noun>{_NOUN})\b")
_QUOTED = re.compile(r"(?<![a-z])'[^']*'(?![a-z])|\"[^\"]*\"|“[^”]*”")
_LINES = re.compile(r"\b(?:these|the following) (?:lines|items|things|points)\s*:\s*(.+)$")
_COUNTS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_REFERENCE = re.compile(r"\b(?:reference|confirmation|code)s?\b|\b(?:ticket|order|booking|tracking|case|"
                        r"reservation) (?:number|id|no)s?\b")
_EVERY = re.compile(r"\b(?:each|every|all)\b")
_TOTAL = re.compile(r"\b(?:total|sum)s?\b(?! number)")
_SMALL = frozenset("the a an new its their my of each every all as s and with lists list both".split())
_RECORD_REF = re.compile(r"(?i)reference|confirmation|(?:^|_)(?:code|number|ref)$|_id$|^id$")
_NUMBERS = re.compile(r"\d[\d',]*(?:\.\d+)?")
_CURRENCY = re.compile(r"^\s*([A-Z]{3})\b")
_MONEY = frozenset("total price amount cost fee charge paid".split())


@dataclass
class Asked:
    """What one kind of written text must hold."""

    total: bool = False  # one total, added in code
    references: int = 0  # how many identifiers
    every_reference: bool = False
    fields: list[frozenset[str]] = field(default_factory=list)  # a column of every record, by its words
    lines: list[str] = field(default_factory=list)
    date: bool = False
    number: bool = False

    def __bool__(self) -> bool:
        return bool(self.total or self.references or self.every_reference or self.fields or self.lines
                    or self.date or self.number)


def _plural(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _words(text: str) -> frozenset[str]:
    return frozenset(_plural(w) for w in re.findall(r"[a-z]+", text) if w not in _SMALL)


def _items(content: str, asked: Asked) -> None:
    content = re.split(r"\.(?:\s|$)", re.sub(r"\bas (?=[a-z-]*yy)[a-z-]+", "", content))[0]
    if lines := _LINES.search(content):
        asked.lines += [p.strip(" .") for p in re.split(r",\s*|\s+and\s+", lines[1]) if p.strip(" .")]
        return
    listing = False  # "each order number with its total": what follows is asked of each record too
    for item in re.split(r",\s*|\s+and\s+|\s+plus\s+|:\s*|\s+with\s+(?=its\b|their\b)", content):
        every = _EVERY.search(item)
        count = next((n for w, n in _COUNTS.items() if re.search(rf"\b{w}\b", item)), 0)
        if _REFERENCE.search(item) and (not every or count or re.search(r"\ball\b", item)):
            if every and not count:
                asked.every_reference = True
            else:
                asked.references += count or 1
        elif every and not _TOTAL.search(item):
            listing = True
            owned = re.split(r"'s\b|s'(?!\w)", item[every.end():], maxsplit=1)
            if wanted := _words(owned[-1]):
                asked.fields.append(wanted)
        elif _TOTAL.search(item):
            if every or listing and re.search(r"\b(?:its|their)\b", item):
                asked.fields.append(frozenset({"total"}))
            elif not re.search(r"\b(?:totals|sums|per|both|separate)\b", item):
                asked.total = True
        elif listing and re.search(r"\b(?:its|their)\b", item):
            asked.fields.append(_words(item))
        elif re.search(r"\bnumber of\b", item):
            asked.number = True
        elif re.fullmatch(r"(?:both )?(?:the )?(?:\w+ )?date\b.*", item.strip()):
            asked.date = True


def asked_contents(goal: str) -> dict[str, Asked]:
    """What the goal asks each kind of text ("note", "message") to hold; only kinds asked anything."""

    text = _QUOTED.sub(" ", re.sub(r"\(?\b[a-z][a-z0-9+.-]*://[^\s)]+\)?", " ", fold(goal)))
    out: dict[str, Asked] = {}
    for sentence in re.split(r"(?<=[.!?])\s+|;", text):
        found = _WITH.search(sentence) or _INTO.search(sentence)
        if found:
            kind = "note" if found["noun"] in ("note", "memo", "document", "doc") else "message"
            _items(found["content"], out.setdefault(kind, Asked()))
    return {kind: asked for kind, asked in out.items() if asked}


def written_kind(capability: Capability) -> str | None:
    """Whether a command writes a note or sends a message."""

    words = _words(fold(" ".join((capability.name, capability.op_key.entity)).replace("_", " ")))
    if words & NOTE_WORDS:
        return "note"
    if words & _MESSAGE_WORDS or (capability.side_effect is SideEffect.SEND
                                  and any(p.name in BODY_PARAMS for p in capability.params)):
        return "message"
    return None


# --- totals ------------------------------------------------------------------


@dataclass(frozen=True)
class Figure:
    value: float
    currency: str | None = None

    def __str__(self) -> str:
        value = round(self.value, 6)
        if self.currency:
            return f"{self.currency} {value:.2f}"
        return str(int(value)) if value == int(value) else str(value)


def figure(value: object, row: Row | None = None) -> Figure | None:
    """An amount and its currency, from a number, a money value or "CHF 160.00"."""

    value = jsonable(value)
    amount = number(value)
    if amount is None:
        return None
    currency = None
    if isinstance(value, Mapping):
        currency = value.get("currency")
    elif isinstance(value, str) and (found := _CURRENCY.match(value)):
        currency = found[1]
    elif row is not None and "currency" in row:
        currency = row["currency"].value
    return Figure(amount, str(currency) if currency else None)


def add(figures: Sequence[Figure]) -> Figure | None:
    """Their sum; None for none, or for two currencies."""

    currencies = {f.currency for f in figures if f.currency}
    if not figures or len(currencies) > 1:
        return None
    return Figure(round(sum(f.value for f in figures), 6), next(iter(currencies), None))


def money_name(name: str) -> bool:
    return bool(set(re.split(r"[^a-z]+", name.lower().split(".")[-1])) & _MONEY)


def figures_in(text: str) -> set[float]:
    return {round(float(n.replace("'", "").replace(",", "").rstrip(".")), 2) for n in _NUMBERS.findall(text)}


def states(text: str, value: float) -> bool:
    return round(value, 2) in figures_in(text)


Figures = Sequence[tuple[str, Figure]]  # (the result it came from, the amount)


def _record_amounts(rows: Sequence[Row]) -> list[Figure]:
    """One amount per record that states one: its total, else its only money field."""

    out = []
    for row in rows:
        named = [n for n in row if money_name(n) and figure(row[n].value, row) is not None]
        picked = [n for n in named if "total" in n.lower()] or named
        if len(picked) == 1 and (amount := figure(row[str(picked[0])].value, row)) is not None:
            out.append(amount)
    return out


def one_total(computed: Sequence[Figure], quoted: Figures, written: Sequence[Row],
              lists: Sequence[Sequence[Row]]) -> tuple[Figure | None, list[Figure]]:
    """The one total the text is to state and the figures it adds: the totals code already computed,
    else the amounts the text quotes from several results, else those this run's writes returned, else
    the money column of the one list read. One lone figure counts only when the text quotes it and no list
    of amounts was read; None when it cannot be told."""

    if computed:
        for index, one in enumerate(computed):
            rest = [*computed[:index], *computed[index + 1:]]
            if len(rest) > 1 and (summed := add(rest)) is not None and abs(summed.value - one.value) < 0.005:
                return one, rest
        return add(computed), list(computed)
    by_result = list(dict(quoted).values())
    for parts in (by_result, _record_amounts(written)):
        if len(parts) > 1:
            return add(parts), parts
    money = [(rows, name) for rows in lists
             if len(rows) > 1 and (name := column(rows, {"total"})) is not None and money_name(name)]
    if len(money) == 1:
        rows, name = money[0]
        parts = [f for f in (figure(r[name].value, r) for r in rows) if f is not None]
        return add(parts), parts
    if not money and len(by_result) == 1:  # one thing was asked about, and the text quotes its total
        return by_result[0], by_result
    return None, []


def with_total(body: str, total: Figure, parts: Sequence[Figure], quoted: Sequence[str]) -> str:
    """``body`` stating ``total``: in place of its terms where they stand together, else added after it."""

    terms = [*quoted, *(str(p) for p in parts)]
    if len(parts) > 1 and terms:
        term = "|".join(re.escape(t) for t in sorted(set(terms), key=len, reverse=True))
        joined = rf"(?<![\w.])(?:{term})(?:\s*(?:\+|&|,|;|and)?\s*(?:{term})){{{len(parts) - 1}}}(?![\w]|\.\d)"
        replaced, count = re.subn(joined, str(total), body, count=1)
        if count:
            return replaced
    if states(body, total.value):
        return body
    return f"{body.rstrip().rstrip('.')}. Combined total: {total}"


# --- checks ------------------------------------------------------------------


def _despaced(text: str) -> str:
    return re.sub(r"[\s#]", "", text).casefold()


def _held(body: str, value: object) -> bool:
    value = jsonable(value)
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)) or isinstance(value, Mapping):
        amount = number(value)
        return amount is not None and states(body, amount)
    text = str(value)
    if re.match(r"\d{4}-\d\d-\d\d[T ]", text):
        text = text[:10]
    if found := figure(text):
        if found.currency:
            return states(body, found.value)
    return _despaced(text) in _despaced(body)


def _column(records: Sequence[Row], wanted: frozenset[str]) -> list[object] | None:
    """The values of the column the words name, one per record that has it; None when no column does."""

    names = {name for row in records for name in row}
    scores = {name: len(_words(name.lower().replace("_", " ")) & wanted) for name in names}
    best = max(scores.values(), default=0)
    picked = sorted((n for n, s in scores.items() if s == best and best), key=len)
    if not picked and wanted & {"number", "reference", "code", "id"}:
        picked = [n for n in ("reference", "number", "id", "code") if n in names]
    if not picked:
        picked = [n for n in ("name", "title", "version", "reference") if n in names]
    if not picked:
        return None
    return [row[picked[0]].value for row in records if picked[0] in row]


def _references(records: Sequence[Row]) -> list[list[str]]:
    """Each record's own identifiers."""

    out = []
    for row in records:
        found = [str(v.value) for name, v in row.items()
                 if _RECORD_REF.search(name) and isinstance(v.value, (str, int)) and len(str(v.value)) >= 2]
        if found:
            out.append(found)
    return out


def missing(asked: Asked, body: str, total: Figure | None, written: Sequence[Row],
            lists: Sequence[Sequence[Row]]) -> list[str]:
    """What cannot be confirmed in ``body``. ``written`` are the records this run's writes returned,
    ``lists`` the rows it read."""

    out: list[str] = []
    if asked.total and (total is None or not states(body, total.value)):
        out.append("one total of the figures, added up")
    records = _references(written)
    present = {_despaced(ref) for refs in records for ref in refs[:]
               if re.search(rf"(?<![A-Za-z0-9]){re.escape(ref)}(?![A-Za-z0-9])", body)}
    if asked.every_reference:
        every = records or [r for rows in lists for r in _references(rows)]
        if not every or not all(any(_despaced(ref) in _despaced(body) for ref in refs) for refs in every):
            out.append("every reference")
    if asked.references:
        read = {_despaced(str(v.value)) for rows in (written, *lists) for row in rows for v in row.values()}
        found = present | {t for t in (_despaced(x) for x in IDENTIFIER.findall(body))
                           if any(t in value for value in read)}
        if len(found) < asked.references:
            out.append(f"{asked.references} reference(s)")
    for wanted in asked.fields:
        sources = [list(written), *(list(rows) for rows in lists)]
        columns = [c for c in (_column(rows, wanted) for rows in sources if rows) if c]
        # what this run wrote is the newest; rows read before the write hold the old figures
        chosen = columns[0] if columns and written and _column(written, wanted) else \
            max(columns, key=len, default=None)
        if chosen is None or not all(_held(body, value) for value in chosen):
            out.append(f"each {' '.join(sorted(wanted))}")
    out += [f"the line {line!r}" for line in asked.lines if line not in fold(body)]
    if asked.date and not find_dates(body, date(2000, 1, 1)):
        out.append("the date")
    if asked.number and not re.search(r"\d", body):
        out.append("the number")
    return out


def checked(goal: str, capability: Capability, template: Mapping[str, ArgValue], args: dict[str, BoundArg],
            scope: Mapping[str, Result], inputs: Mapping[str, Any],
            written: Sequence[Row]) -> tuple[dict[str, BoundArg], str, list[str]] | None:
    """A note or message held against what the goal asks of it, before it is prepared: the arguments to
    send (an asked total added here), what kind of text it is and what cannot be confirmed in it; None
    when the goal asks nothing of it."""

    kind = written_kind(capability)
    asked = asked_contents(goal).get(kind or "")
    if kind is None or not asked:
        return None
    names = [n for n in args if n in BODY_PARAMS] or [n for n, a in args.items() if isinstance(a.value, str)]
    lists = [r.rows for r in scope.values() if r.rows]
    total = None
    if asked.total and names and isinstance(body := args[names[0]].value, str):
        source = template.get(names[0])
        text = source.value if isinstance(source, LiteralValue) else None
        quoted, shown = _quoted(text, scope, inputs)
        computed = {(v.value, v.derived_from): f for r in scope.values() for n, v in r.values.items()
                    if n.startswith("total_") and v.derived_from and (f := figure(v.value)) is not None}
        total, parts = one_total(list(computed.values()), quoted, written, lists)
        if total is not None:
            args = {**args, names[0]: replace(args[names[0]], value=with_total(body, total, parts, shown))}
    sent = "\n".join(show(args[n].value, full=True) for n in names)
    return args, kind, missing(asked, sent, total, written, lists)


def _quoted(template: Any, scope: Mapping[str, Result],
            inputs: Mapping[str, Any]) -> tuple[list[tuple[str, Figure]], list[str]]:
    """The amounts a text takes from results, one per result (its total when it quotes several), and each
    as the text writes it."""

    found: dict[str, list[tuple[str, Figure]]] = {}
    shown: list[str] = []
    for ref in re.findall(r"\{([A-Za-z_][\w.\[\]]*)\}", template if isinstance(template, str) else ""):
        filled = fill_template("{" + ref + "}", scope, inputs, "", full=True)
        if len(filled.values) != 1:
            continue
        name = filled.origins.get(filled.values[0].name or "", "")
        amount = figure(filled.values[0].value)
        if amount is not None and (money_name(name) or amount.currency):
            found.setdefault(re.split(r"[.\[]", ref)[0], []).append((name, amount))
            shown.append(filled.text)
    quoted = []
    for var, amounts in found.items():
        picked = [a for n, a in amounts if "total" in n] or [a for _, a in amounts]
        if len(picked) == 1:
            quoted.append((var, picked[0]))
    return quoted, shown
