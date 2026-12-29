"""Reading one typed value out of a text result (§13.5.8): quarantined, then grounded.

Why here: a command often returns a document (a Markdown page, a feed summary),
while the plan asks for one value in it. The plan never sees that text; a call
with no capabilities reads the passage that matches the question, and the value
is kept only when the text itself states it.
"""

from __future__ import annotations

import re
from typing import Any

SPAN_CHARS = 4_000  # the extractor's own bound

_SCALARS = {"number": "number", "money": "number", "price": "number", "integer": "integer", "int": "integer",
            "count": "integer", "date": "date", "time": "string", "string": "string", "str": "string",
            "text": "string", "value": "string", "boolean": "boolean", "bool": "boolean"}
_NUMBER = re.compile(r"\s*[-+]?\d+(?:\.\d+)?\s*")
_WORD = re.compile(r"[\w-]{3,}")


def scalar_type(expect: str) -> str | None:
    """The JSON type an ``observe`` asks for, or None when it asks for a row or a record."""

    return _SCALARS.get(expect.strip().lower())


def needs_reading(value: Any, wanted: str) -> bool:
    """True when ``value`` is text that states the answer rather than being it."""

    if not isinstance(value, str) or not value.strip():
        return False
    if wanted in ("number", "integer"):
        return _NUMBER.fullmatch(value) is None
    if wanted == "date":
        return re.fullmatch(r"\s*\d{4}-\d\d-\d\d\s*", value) is None
    if wanted == "boolean":
        return value.strip().lower() not in {"true", "false", "yes", "no"}
    return "\n" in value.strip() or len(value) > 120


def schema_of(wanted: str) -> dict[str, Any]:
    if wanted == "date":
        return {"type": "string", "format": "date"}
    return {"type": wanted}


#: A code someone looks up ("QB-4012", "SKU12-A"): letters and digits together.
_CODE = re.compile(r"(?<![\w-])(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?![\w-])")
_HEADING = re.compile(r"^#{1,6}\s")
_ITEM = re.compile(r"\bitem (?:number |no\.? )?(\d{1,2})\b|\b(\d{1,2})(?:st|nd|rd|th) item\b", re.IGNORECASE)
_STOP = frozenset("""the a an of in on at to for is are was were be and or what which when does do did how many much
your my their its from with according documentation page give me tell find out using were added version""".split())


#: A percentage the question asks for, and how a text writes one.
_PERCENT_ASKED = re.compile(r"\bpercent(?:age)?\b|\bper cent\b|%", re.IGNORECASE)
_PERCENT = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)*)\s?(?:%|percent\b|per cent\b)", re.IGNORECASE)
#: Units a question can ask for, as a text writes them after the number.
_UNITS = (r"centimet(?:re|er)s?|cm", r"millimet(?:re|er)s?|mm", r"kilomet(?:re|er)s?|km", r"met(?:re|er)s?",
          r"kilograms?|kg", r"lit(?:re|er)s?", r"minutes?|mins?", r"hours?", r"days?", r"weeks?", r"months?",
          r"years?", r"gigabytes?|GB", r"megabytes?|MB")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")
_DAY_OF = re.compile(rf"\b(?:day|date)\s+(?:of|in)\s+({'|'.join(_MONTHS)})\b", re.IGNORECASE)
#: "ticket number", "booking reference", "reference of my ...": an identifier, not a count.
ID_ASKED = re.compile(r"\b(?:ticket|order|booking|reservation|reference|confirmation|case|tracking|invoice|payment|"
                       r"request|claim)\b(?:\W+\w+){0,3}?\W+(?:number|no\b|code|id\b|reference\b)|"
                       r"\breference of (?:my|the|this|our)\b", re.IGNORECASE)
IDENTIFIER = re.compile(r"(?<![\w-])(?=[A-Z0-9-]*[A-Z])(?=(?:[A-Z-]*\d){3})[A-Z0-9]+(?:-[A-Z0-9]+)*(?![\w-])")
_ACT_ASKED = re.compile(r"\b(?:need(?:s|ed)? to (?:do|act|take)|have to (?:do|act)|do anything|anything (?:for me )?"
                        r"to do|action (?:is )?(?:needed|required)|required to (?:do|act))\b", re.IGNORECASE)
_NO_ACTION = re.compile(r"\bno (?:further )?action (?:is )?(?:needed|required|necessary)\b|\b(?:do not|don't|does "
                        r"not|doesn't) need to (?:do|take) (?:anything|any action)\b|\bnothing (?:further |else )?"
                        r"(?:for you )?(?:to do|is required|is needed|you need to do)\b", re.IGNORECASE)
_ACTION = re.compile(r"(?<!no )(?<!further )\baction (?:is )?(?:needed|required)\b|\byou (?:need|must|have) to "
                     r"(?:pay|confirm|reply|respond|update|sign|verify|send|call)\b", re.IGNORECASE)
_ARRIVED = r"(?:added|introduced|shipped|launched)"
_VERSION_HEADING = re.compile(r"(?m)^#{1,6}[ \t]*(?:(?:version|release)[ \t]+)?v?(\d+(?:\.\d+)+)\b.*$", re.IGNORECASE)
_DROPPED_LINE = re.compile(r"(?i)^\s*(?:[-*]\s*)?(?:removed|deprecated|fixed)\b")


def _number(text: str) -> float:
    """"1,234.5", "1'234" or "4,5" as a number."""

    text = re.sub(r"[,'\u2019](?=\d{3}(?:\D|$))", "", text).replace(",", ".")
    return float(text)


def _only(found: list[str]) -> int | float | None:
    """The one number stated, else None: two different ones are never guessed between."""

    values = {_number(f) for f in found}
    if len(values) != 1:
        return None
    value = values.pop()
    return int(value) if value.is_integer() else value


def _quantity(text: str, question: str) -> int | float | None:
    """A percentage, a day of a month or a number in a unit the question names, stated once."""

    if day := _DAY_OF.search(question):
        month = day[1].casefold()
        found = re.findall(rf"(?<![\d.:])(\d{{1,2}})(?:st|nd|rd|th)?(?: of)? {month}\b", text, re.IGNORECASE)
        found += re.findall(rf"\b{month} (\d{{1,2}})(?:st|nd|rd|th)?\b(?![\d.:])", text, re.IGNORECASE)
        found += re.findall(rf"\b\d{{4}}-{_MONTHS.index(month) + 1:02d}-(\d\d)\b", text)
        return _only(found)
    if _PERCENT_ASKED.search(question):
        return _only(_PERCENT.findall(text))
    for unit in _UNITS:
        asked = rf"(?:\bhow (?:many|much)\s+|\bnumber of\s+|\bin\s+)(?:{unit})\b|(?<!per )\b(?:{unit})\s+of\b"
        if re.search(asked, question, re.IGNORECASE):
            return _only(re.findall(rf"(?<![\d.,])(\d+(?:[.,]\d+)*)[ \t\u00a0-]?(?:{unit})\b", text, re.IGNORECASE))
    return None


def _yes_no(text: str, question: str) -> bool | None:
    """Whether the text asks the reader to act, when it says so in the usual words."""

    if not _ACT_ASKED.search(question):
        return None
    if _NO_ACTION.search(text):
        return False
    return True if _ACTION.search(text) else None


def _version_adding(text: str, question: str) -> str | None:
    """"Which version added webhooks?" over a changelog headed by versions: the one section that says so."""

    if not re.search(r"\b(?:version|release)\b", question, re.IGNORECASE):
        return None
    after = re.search(rf"\b{_ARRIVED}\b\s+(?:support for\s+)?(.+)$", question, re.IGNORECASE)
    before = re.search(rf"\b(?:was|were|is|are|did)\s+(.+?)\s+(?:get\s+|first\s+)?{_ARRIVED}\b", question,
                       re.IGNORECASE)
    for match in (after, before):
        words = {w for w in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", match[1].casefold() if match else "")
                 if len(w) > 2 and w not in _STOP | {"version", "release", "first", "support", "feature"}}
        if not words:
            continue
        headings = list(_VERSION_HEADING.finditer(text))
        found = []
        for index, heading in enumerate(headings):
            end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
            body = "\n".join(line for line in text[heading.end():end].split("\n") if not _DROPPED_LINE.match(line))
            if all(re.search(rf"\b{re.escape(w.removesuffix('s'))}s?\b", body, re.IGNORECASE) for w in words):
                found.append(heading[1])
        return found[0] if len(found) == 1 else None
    return None


def lookup(text: str, question: str, wanted: str) -> Any | None:
    """Read the answer out in code when the text states it in an exact form; else None.

    A row label the question names ("Pro") in a two-column table gives its cell;
    a code the question names that one line defines gives the rest of that line.
    A percentage, a day of a named month or a number in a named unit that the
    text states once; an identifier ("ticket number") it states once; "no action
    is needed"; and the changelog section that names a feature are read the same
    way. Two candidates are never guessed between: the extractor reads instead.
    """

    words = {w.casefold() for w in re.findall(r"[\w-]+", question)}
    if wanted == "string" and (asked := _ITEM.search(question)):  # "item 2" of a numbered list
        number = asked[1] or asked[2]
        items = [m[1].strip() for line in text.split("\n") if (m := re.match(rf"\s*{number}[.)]\s+(\S.*)", line))]
        if len(items) == 1:
            return items[0]
    if wanted == "string":
        for code in _CODE.findall(question):
            lines = [line for line in text.split("\n") if re.search(rf"(?<![\w-]){re.escape(code)}(?![\w-])", line)]
            if len(lines) == 1:
                rest = re.split(rf"{re.escape(code)}", lines[0], maxsplit=1)[1]
                meaning = rest.strip(" `*_|:.-\u2013\u2014")
                if meaning:
                    return meaning
    if wanted == "string" and (version := _version_adding(text, question)) is not None:
        return version
    if wanted == "string" and ID_ASKED.search(question):
        identifiers = set(IDENTIFIER.findall(text))
        if len(identifiers) == 1:
            return identifiers.pop()
    if wanted == "boolean":
        return _yes_no(text, question)
    if wanted in ("number", "integer") and (quantity := _quantity(text, question)) is not None:
        return None if wanted == "integer" and isinstance(quantity, float) else quantity
    rows = [r for r in _table_rows(text) if len(r) == 2 and r[0].casefold() in words]
    if len(rows) == 1 and wanted in ("string", "number", "integer"):
        value = rows[0][1]
        if wanted == "string":
            return value
        found = re.fullmatch(r"(?:[A-Z]{3}\s*)?(-?\d[\d,']*(?:\.\d+)?)", value)
        if found:
            number = float(re.sub(r"[,']", "", found.group(1)))
            return int(number) if wanted == "integer" or number.is_integer() else number
    return None


def _table_rows(text: str) -> list[list[str]]:
    """Body rows of Markdown tables: never the header above a ``|---|`` line, nor that line."""

    rows: list[list[str]] = []
    for line in text.split("\n"):
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells):
            rows = rows[:-1]  # the row above was the header
        else:
            rows.append(cells)
    return rows


#: "Nora's action items", "the tasks assigned to Ida": whose lines of a list are wanted.
_OWNER = re.compile(r"\b([A-Z][a-z]+)['\u2019]s\s+(?:[a-z-]+\s+){0,2}?(?:items?|tasks?|actions?|to-?dos?)\b|"
                    r"\b(?:[Ii]tems?|[Tt]asks?|[Aa]ctions?|[Tt]o-?[Dd]os?)\b(?:\s+[a-z]+){0,2}?\s+(?:for|of|assigned to)"
                    r"\s+([A-Z][a-z]+)\b")
_BULLETS = re.compile(r"\b(?:items?|tasks?|to-?dos?|entries|steps|points)\b", re.IGNORECASE)
_BULLET = r"(?:[-*\u2022]|\d+[.)])[ \t]+(?:\[[ xX]?\][ \t]*)?"
_HEADING_LINE = re.compile(r"(?m)^(#{1,6})[ \t]+(.+?)[ \t]*$")
_RELEASE = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+)+)(?![\w.]*\d)")
_WRITTEN_DATE = re.compile(rf"\b\d{{4}}-\d\d-\d\d\b|\b\d{{1,2}}(?:st|nd|rd|th)? (?:{'|'.join(_MONTHS)}),? \d{{4}}\b|"
                           rf"\b(?:{'|'.join(_MONTHS)}) \d{{1,2}}(?:st|nd|rd|th)?,? \d{{4}}\b", re.IGNORECASE)


def _table_records(text: str) -> list[dict[str, str]]:
    """The one Markdown table of the text as rows named by its header, else nothing."""

    tables: list[list[list[str]]] = []
    previous = False
    for line in text.split("\n"):
        row = line.strip().startswith("|")
        if row:
            if not previous:
                tables.append([])
            tables[-1].append([c.strip() for c in line.strip().strip("|").split("|")])
        previous = row
    if len(tables) != 1 or len(tables[0]) < 3 or not all(set(c) <= set("-: ") for c in tables[0][1]):
        return []
    header = [re.sub(r"[^a-z0-9]+", "_", c.casefold()).strip("_") or f"column_{i + 1}" for i, c in enumerate(tables[0][0])]
    return [dict(zip(header, row)) for row in tables[0][2:]]


def _heading_records(text: str) -> list[dict[str, str]]:
    """Headings that each carry a version or a date ("## 3.2 (2026-04-10)") as one record each."""

    levels: dict[int, list[dict[str, str]]] = {}
    for hashes, line in _HEADING_LINE.findall(text):
        record: dict[str, str] = {}
        if date := _WRITTEN_DATE.search(line):
            record["date"], line = date[0], line.replace(date[0], " ")
        if release := _RELEASE.search(line):
            record["version"], line = release[1], line[:release.start()] + " " + line[release.end():]
        if not record:
            continue
        title = " ".join(re.sub(r"\(\s*\)|\[\s*\]", " ", line).split()).strip(" :,|-\u2013\u2014")
        if title and title.casefold() not in ("version", "release"):
            record["title"] = title
        levels.setdefault(len(hashes), []).append(record)
    best = max(levels.values(), key=len, default=[])
    keys = set.intersection(*(set(r) for r in best)) if len(best) > 1 else set()
    return [{k: r[k] for k in ("version", "date", "title") if k in keys} for r in best] if keys - {"title"} else []


def listed(text: str, question: str) -> list[dict[str, str]] | None:
    """A list the text writes out, read in code; None when it writes none in a form that is exact.

    A person's lines ("Nora: ...") for "Nora's action items"; a table's rows or
    the versioned headings of a changelog as records; else the bulleted or
    numbered lines for "items" or "tasks".
    """

    if owner := _OWNER.search(question):
        name = owner[1] or owner[2]
        lines = re.findall(rf"(?m)^[ \t]*(?:{_BULLET})?{name}(?:[ \t]*:|[ \t]+[\u2013\u2014-])[ \t]+(\S.*?)[ \t]*$", text)
        return [{"item": line} for line in lines] or None
    records = _table_records(text) or _heading_records(text)
    named = records and any(re.search(rf"\b{re.escape(key)}s?\b|\breleases?\b", question, re.IGNORECASE)
                            for key in records[0])
    if not named and _BULLETS.search(question):
        if lines := re.findall(rf"(?m)^[ \t]*{_BULLET}(\S.*?)[ \t]*$", text):
            return [{"item": line} for line in lines]
    return records or None


def _sections(text: str) -> list[str]:
    parts: list[list[str]] = [[]]
    for line in text.split("\n"):
        if _HEADING.match(line) and parts[-1]:
            parts.append([])
        parts[-1].append(line)
    return ["\n".join(p) for p in parts if p]


def passage(text: str, question: str) -> str:
    """The section (or lines) that say the question's rarest words, within the extractor's bound."""

    wanted = {w.lower() for w in _WORD.findall(question)} - _STOP
    sections = _sections(text)
    if len(sections) > 1 and wanted:
        held = [{w.lower() for w in _WORD.findall(s)} for s in sections]
        spread = {w: sum(w in h for h in held) for w in wanted}
        scores = [sum(1.0 / spread[w] for w in wanted if w in h) for h in held]
        best = max(range(len(sections)), key=scores.__getitem__)
        if scores[best] > 0:
            return sections[best][:SPAN_CHARS]
    if len(text) <= SPAN_CHARS:
        return text
    lines = text.split("\n")
    scores = [len(wanted & {w.lower() for w in _WORD.findall(line)}) for line in lines]
    best = max(range(len(lines)), key=scores.__getitem__)
    start = end = best
    size = len(lines[best])
    while size < SPAN_CHARS and (start > 0 or end < len(lines) - 1):
        if start > 0:
            start -= 1
            size += len(lines[start]) + 1
        if end < len(lines) - 1 and size < SPAN_CHARS:
            end += 1
            size += len(lines[end]) + 1
    return "\n".join(lines[start:end + 1])[:SPAN_CHARS]


def stated(value: Any, text: str) -> bool:
    """Whether the text holds the value as written (numbers without a spurious ``.0``)."""

    if isinstance(value, bool):
        return True  # a yes/no reading has no literal form; the evidence keeps the passage
    needle = f"{value:g}" if isinstance(value, float) else str(value)
    flat = " ".join(text.split()).casefold()
    needle = " ".join(needle.split()).casefold()
    if not needle:
        return False
    if re.fullmatch(r"[-+]?\d+(\.\d+)?", needle):
        zeros = "0*" if "." in needle else r"(?:\.0+)?"  # 52 is written "52.00" too
        return re.search(rf"(?<![\d.]){re.escape(needle)}{zeros}(?!\d|\.\d)", flat.replace(",", "")) is not None
    return needle in flat
