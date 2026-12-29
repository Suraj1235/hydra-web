"""Typed tables (§14.6.3): rectangular, typed by column, counted in code.

Why refuse ambiguity: "1.234" is twelve hundred and thirty-four in Berlin and
a little over one in Boston. The column's other values or the page's language
decide; if neither can, the cell is refused, never guessed. The page's own
strings stay beside every parsed value, and sums, maxima, sorts and filters are
computed here so a model never counts a table by reading it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from ..schema import constants

__all__ = ["Aggregate", "ColumnType", "Parsed", "TypedColumn", "TypedTable", "cap_tables", "date_order",
           "decimal_mark", "digest", "from_records", "parse_date", "parse_number", "typed_table"]

_CODES = ("USD EUR GBP CHF JPY CNY INR CAD AUD NZD SEK NOK DKK PLN CZK HUF RON BGN TRY RUB BRL MXN ARS CLP COP "
          "PEN ZAR EGP NGN KES AED SAR QAR ILS HKD SGD TWD KRW THB MYR IDR PHP VND PKR BDT LKR UAH ISK RSD MAD "
          "KWD BHD OMR JOD TND").split()
_SYMBOLS = {"US$": "USD", "A$": "AUD", "C$": "CAD", "NZ$": "NZD", "HK$": "HKD", "S$": "SGD", "R$": "BRL",
            "€": "EUR", "£": "GBP", "¥": "¥", "₹": "INR", "₩": "KRW", "₽": "RUB", "₺": "TRY", "₫": "VND",
            "฿": "THB", "₱": "PHP", "₦": "NGN", "₴": "UAH", "$": "$", "zł": "PLN", "Kč": "CZK", "Fr.": "CHF",
            "Rs.": "INR", "Rs": "INR"}
_CURRENCY = re.compile("|".join(re.escape(s) for s in sorted(_SYMBOLS, key=len, reverse=True))
                       + r"|(?<![A-Za-z])(?:" + "|".join(_CODES) + r")(?![A-Za-z])")
_SCALE = re.compile(r"(?:(?<=\d)(?P<letter>k|K|M|B)|\s?(?P<short>mn|bn|Mio\.?|Mrd\.?|[Tt]sd\.?)"
                    r"|\s(?P<word>[Tt]housand|[Mm]illion|[Bb]illion))$")
_MULTIPLIERS = {"k": 1e3, "tsd": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "mio": 1e6, "million": 1e6,
                "b": 1e9, "bn": 1e9, "mrd": 1e9, "billion": 1e9}
_GROUP_SPACES = " '\u2019\u00a0\u202f\u2009\u2007"
_SPACE_GROUPED = re.compile(rf"^\d{{1,3}}(?:[{_GROUP_SPACES}]\d{{3}})+(?:[.,]\d+)?$")
_NUMBERISH = re.compile(rf"^(?:\d[\d.,{_GROUP_SPACES}]*|[.,]\d+)$")
_NUMBER_WITH_UNIT = re.compile(r"^\d+(?:[.,]\d+)?\s?[A-Za-z]{1,3}$")
_CODE = re.compile(r"^(?=[^\s]*[A-Za-z])(?=[^\s]*\d)[A-Za-z0-9][A-Za-z0-9./_-]{2,}$")
_ID_HEADER = re.compile(r"(?:^|[\s_])(?:id|code|sku|isbn|ean|gtin|zip|postcode|iban|ref|reference)$"
                        r"|\b(?:order|booking|flight|account|invoice|ticket|tracking|confirmation|policy)\s*"
                        r"(?:no\.?|number|#|id)$")
_MONEY_HEADER = re.compile(r"\b(price|amount|cost|total|fee|fees|fare|balance|salary|subtotal)\b")
_PLACEHOLDERS = frozenset({"", "-", "\u2014", "\u2013", "n/a", "na", "null", "none", "?", "n.a.", "tba", "tbd"})
_COMMA_LANGS = frozenset("de fr es it pt nl da sv nb nn no fi pl cs sk ru uk tr id vi el ro hu bg hr sl lt lv "
                         "et is ca".split())
_POINT_LANGS = frozenset("en ja zh ko th hi he ms".split())
_MONTHS = {name: number for number, names in enumerate(
    (("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
     ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
     ("dec", "december")), start=1) for name in names}
_ISO_DATE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T ]\S.*)?$")
_DOT_DATE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})$")
_SLASH_DATE = re.compile(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4}|\d{2})$")
_DAY_MONTH = re.compile(r"^(?:[A-Za-z]{3,9},?\s+)?(\d{1,2})(?:st|nd|rd|th)?[\s-]([A-Za-z]{3,9})\.?[\s,-]+(\d{4}|\d{2})$")
_MONTH_DAY = re.compile(r"^(?:[A-Za-z]{3,9},?\s+)?([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$")
_SHARE = 0.8  # of a column's filled cells that must read as the type


@dataclass(frozen=True)
class Parsed:
    value: float | None
    reason: str = ""


def _strip_marks(text: str) -> tuple[str, bool, float]:
    """(digits and separators, negative, multiplier) with currency, sign, percent and scale removed."""

    cleaned = unicodedata.normalize("NFC", text).strip().replace("\u2212", "-")
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1].strip()
    cleaned = _CURRENCY.sub(" ", cleaned).strip()
    cleaned = cleaned.strip("%").strip()
    multiplier = 1.0
    found = _SCALE.search(cleaned)
    if found:
        word = (found.group("letter") or found.group("short") or found.group("word") or "").casefold().rstrip(".")
        multiplier = _MULTIPLIERS[word]
        cleaned = cleaned[: found.start()].strip()
    if cleaned.startswith(("-", "+")):
        negative = negative or cleaned[0] == "-"
        cleaned = cleaned[1:].strip()
    cleaned = cleaned.removesuffix(".-").removesuffix(",-")  # "12,-" means twelve
    return cleaned, negative, multiplier


def _grouping_ok(parts: list[str]) -> bool:
    """1,234,567 (threes) or 1,23,456 (Indian lakhs)."""

    if not parts[0] or len(parts[0]) > 3 or parts[0].startswith("0"):
        return False
    middle, last = parts[1:-1], parts[-1]
    if len(last) != 3:
        return False
    return all(len(p) == 3 for p in middle) or (len(parts[0]) <= 2 and all(len(p) == 2 for p in middle))


def _single_is_ambiguous(parts: list[str]) -> bool:
    """One separator with three digits after it: a group or a decimal."""

    return len(parts) == 2 and len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3 and parts[0] != "0"


def parse_number(text: str, decimal: str | None = None) -> Parsed:
    """The number ``text`` states, or why it is refused. ``decimal`` is the column's or page's mark."""

    core, negative, multiplier = _strip_marks(text)
    if not core or not _NUMBERISH.match(core):
        return Parsed(None, "not a number")
    if any(c in _GROUP_SPACES for c in core):
        if not _SPACE_GROUPED.match(core):
            return Parsed(None, "digits separated by spaces could be two values")
        core = "".join(c for c in core if c not in _GROUP_SPACES)
    marks = [c for c in ".," if c in core]
    if len(marks) == 2:
        point = "." if core.rfind(".") > core.rfind(",") else ","
        whole, _, fraction = core.rpartition(point)
        group = "," if point == "." else "."
        if point in whole or (group in whole and not _grouping_ok(whole.split(group))):
            return Parsed(None, "unreadable separators")
        core = f"{whole.replace(group, '')}.{fraction}"
    elif marks:
        mark = marks[0]
        parts = core.split(mark)
        if len(parts) > 2:
            if not _grouping_ok(parts):
                return Parsed(None, "unreadable separators")
            core = "".join(parts)
        elif _single_is_ambiguous(parts):
            if decimal is None:
                return Parsed(None, f"ambiguous: {text.strip()[:40]!r} can be read two ways")
            core = f"{parts[0]}.{parts[1]}" if mark == decimal else "".join(parts)
        else:
            core = f"{parts[0] or '0'}.{parts[1]}"
    try:
        value = float(core) * multiplier
    except ValueError:
        return Parsed(None, "not a number")
    return Parsed(-value if negative else value)


def _language_mark(lang: str | None) -> str | None:
    if not lang:
        return None
    tag = lang.replace("_", "-").casefold()
    if tag == "de-ch" or tag.endswith("-ch") and tag.startswith(("de", "it")):
        return "."
    base = tag.split("-")[0]
    return "," if base in _COMMA_LANGS else "." if base in _POINT_LANGS else None


def decimal_mark(values: Iterable[str], lang: str | None = None) -> str | None:
    """The decimal separator the column's own values show, else the page language's."""

    votes: set[str] = set()
    for text in values:
        core, _, _ = _strip_marks(text)
        core = "".join(c for c in core if c not in _GROUP_SPACES)
        marks = [c for c in ".," if c in core]
        if len(marks) == 2:
            votes.add("." if core.rfind(".") > core.rfind(",") else ",")
        elif marks:
            parts = core.split(marks[0])
            if len(parts) > 2:
                votes.add("," if marks[0] == "." else ".")
            elif not _single_is_ambiguous(parts):
                votes.add(marks[0])
    if len(votes) == 1:
        return votes.pop()
    return None if votes else _language_mark(lang)


def _build_date(year: int, month: int, day: int) -> date | None:
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date(text: str, order: str | None = None) -> date | None:
    """A date, or None; ``01/02/2027`` needs ``order`` ("dmy" or "mdy")."""

    cleaned = " ".join(str(text).split()).strip(" ,.")
    if found := _ISO_DATE.match(cleaned):
        return _build_date(int(found[1]), int(found[2]), int(found[3]))
    if found := _DOT_DATE.match(cleaned):
        return _build_date(int(found[3]), int(found[2]), int(found[1]))
    if found := _SLASH_DATE.match(cleaned):
        first, second, year = int(found[1]), int(found[2]), int(found[3])
        if first > 12 or (second <= 12 and order == "dmy"):
            return _build_date(year, second, first)
        if second > 12 or order == "mdy":
            return _build_date(year, first, second)
        return None
    if found := _DAY_MONTH.match(cleaned):
        month = _MONTHS.get(found[2].casefold())
        return _build_date(int(found[3]), month, int(found[1])) if month else None
    if found := _MONTH_DAY.match(cleaned):
        month = _MONTHS.get(found[1].casefold())
        return _build_date(int(found[3]), month, int(found[2])) if month else None
    return None


def date_order(values: Iterable[str], lang: str | None = None) -> str | None:
    """"dmy" or "mdy" from values only one order can read, else from the page language."""

    votes: set[str] = set()
    for text in values:
        if found := _SLASH_DATE.match(str(text).strip()):
            first, second = int(found[1]), int(found[2])
            if first > 12 >= second:
                votes.add("dmy")
            elif second > 12 >= first:
                votes.add("mdy")
    if votes:
        return votes.pop() if len(votes) == 1 else None
    tag = (lang or "").replace("_", "-").casefold()
    if tag == "en-us":
        return "mdy"
    return "dmy" if tag and tag != "en" else None


class ColumnType(StrEnum):
    TEXT = "text"
    NUMBER = "number"
    MONEY = "money"
    DATE = "date"
    PERCENTAGE = "percentage"
    IDENTIFIER = "identifier"


@dataclass(frozen=True)
class TypedColumn:
    name: str
    type: ColumnType
    values: tuple[Any, ...]  # float, date, str or None (empty or refused)
    unit: str | None = None  # currency of a money column
    mixed_units: bool = False
    refused: int = 0  # filled cells that could not be read without guessing

    @property
    def numeric(self) -> bool:
        return self.type in (ColumnType.NUMBER, ColumnType.MONEY, ColumnType.PERCENTAGE)


@dataclass(frozen=True)
class Aggregate:
    """A computed value; ``value`` is None with a reason when it would be wrong."""

    value: float | None
    used: int = 0
    missing: int = 0  # rows without a value in the column
    reason: str = ""


def _filled(text: str) -> bool:
    return text.strip().casefold() not in _PLACEHOLDERS


def _fold(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _matches(actual: Any, op: str, value: Any) -> bool:
    """One typed comparison; values of different kinds never compare as ordered."""

    if op == "contains":
        return str(value) in str(actual)
    if op in ("eq", "ne"):
        return (actual == value) == (op == "eq")
    number = isinstance(actual, (int, float)) and isinstance(value, (int, float))
    if not (number or type(actual) is type(value)):
        return False
    lower, higher = actual < value, actual > value
    return {"lt": lower, "le": not higher, "gt": higher, "ge": not lower}[op]


def _infer(header: str, cells: list[str], lang: str | None) -> ColumnType:
    if not cells:
        return ColumnType.TEXT
    total = len(cells)

    def share(test: Any) -> float:
        return sum(1 for c in cells if test(c)) / total

    folded = _fold(header).replace("_", " ")
    digits = [c.strip() for c in cells]
    if (_ID_HEADER.search(folded)
            or share(lambda c: c.strip().isdigit()) >= _SHARE and any(len(c) > 1 and c.startswith("0") for c in digits)
            or share(lambda c: c.strip().isdigit() and len(c.strip()) >= 12) >= _SHARE
            or share(lambda c: bool(_CODE.match(c.strip())) and not _NUMBER_WITH_UNIT.match(c.strip())
                     and not _CURRENCY.search(c)) >= _SHARE):
        return ColumnType.IDENTIFIER
    if share(lambda c: c.strip().endswith("%") or c.strip().startswith("%")) >= _SHARE:
        return ColumnType.PERCENTAGE
    order = date_order(cells, lang)
    if share(lambda c: parse_date(c, order) is not None or bool(_SLASH_DATE.match(c.strip()))) >= _SHARE:
        return ColumnType.DATE

    def numberish(c: str) -> bool:
        core, _, _ = _strip_marks(c)
        return bool(core) and bool(_NUMBERISH.match(core))

    if share(numberish) >= _SHARE:
        if share(lambda c: bool(_CURRENCY.search(c))) >= _SHARE or _MONEY_HEADER.search(folded):
            return ColumnType.MONEY
        return ColumnType.NUMBER
    return ColumnType.TEXT


def _column(name: str, cells: list[str], lang: str | None) -> TypedColumn:
    filled = [c for c in cells if _filled(c)]
    kind = _infer(name, filled, lang)
    values: list[Any] = []
    refused = 0
    units: set[str] = set()
    mark = decimal_mark(filled, lang) if kind in (ColumnType.NUMBER, ColumnType.MONEY, ColumnType.PERCENTAGE) else None
    order = date_order(filled, lang) if kind is ColumnType.DATE else None
    for cell in cells:
        if not _filled(cell):
            values.append(None)
            continue
        value: Any
        if kind in (ColumnType.NUMBER, ColumnType.MONEY, ColumnType.PERCENTAGE):
            value = parse_number(cell, mark).value
            units.update(_SYMBOLS.get(m, m) for m in _CURRENCY.findall(cell))
        elif kind is ColumnType.DATE:
            value = parse_date(cell, order)
        else:
            value = cell.strip()
        refused += value is None
        values.append(value)
    unit = None
    if kind is ColumnType.MONEY:
        header_unit = _CURRENCY.search(name)
        if header_unit and not units:
            units.add(_SYMBOLS.get(header_unit.group(), header_unit.group()))
        unit = next(iter(units)) if len(units) == 1 else None
    return TypedColumn(name=name, type=kind, values=tuple(values), unit=unit,
                       mixed_units=kind is ColumnType.MONEY and len(units) > 1, refused=refused)


@dataclass(frozen=True)
class TypedTable:
    columns: tuple[TypedColumn, ...]
    raw: tuple[tuple[str, ...], ...]  # the source's own strings
    total_rows: int  # rows the source holds
    cut: bool = False
    source: str = ""

    @property
    def n_rows(self) -> int:
        return len(self.raw)

    def column(self, name: str) -> TypedColumn:
        wanted = _fold(name)
        for column in self.columns:
            if _fold(column.name) == wanted:
                return column
        raise KeyError(f"no column named {name!r} in {[c.name for c in self.columns]!r}")

    def _aggregate(self, name: str, how: Any) -> Aggregate:
        column = self.column(name)
        if not column.numeric and column.type is not ColumnType.DATE:
            return Aggregate(None, reason=f"{column.name} is a {column.type} column")
        if self.cut:
            return Aggregate(None, reason=f"the table was cut at {self.n_rows} of {self.total_rows} rows")
        if column.refused:
            return Aggregate(None, reason=f"{column.refused} cells of {column.name} could not be read without guessing")
        if column.mixed_units:
            return Aggregate(None, reason=f"{column.name} mixes currencies")
        present = [v for v in column.values if v is not None]
        missing = len(column.values) - len(present)
        if not present:
            return Aggregate(None, missing=missing, reason="no values")
        return Aggregate(how(present), used=len(present), missing=missing)

    def sum(self, name: str) -> Aggregate:
        if self.column(name).type is ColumnType.DATE:
            return Aggregate(None, reason="dates are not added")
        return self._aggregate(name, sum)

    def maximum(self, name: str) -> Aggregate:
        return self._aggregate(name, max)

    def minimum(self, name: str) -> Aggregate:
        return self._aggregate(name, min)

    def order_by(self, name: str, *, descending: bool = False) -> tuple[int, ...]:
        """Row indexes sorted by the column; rows without a value come last."""

        column = self.column(name)
        present = [i for i, v in enumerate(column.values) if v is not None]
        absent = [i for i, v in enumerate(column.values) if v is None]
        present.sort(key=lambda i: _fold(column.values[i]) if isinstance(column.values[i], str) else column.values[i],
                     reverse=descending)
        return tuple(present + absent)

    def where(self, name: str, op: str, value: Any) -> tuple[int, ...]:
        """Row indexes whose typed cell satisfies ``op`` (eq ne lt le gt ge contains)."""

        column = self.column(name)
        if isinstance(value, str) and column.numeric:
            value = parse_number(value, ".").value
        elif isinstance(value, str) and column.type is ColumnType.DATE:
            value = parse_date(value, "dmy")
        if isinstance(value, str):
            value = _fold(value)
        out = []
        for index, cell in enumerate(column.values):
            if cell is None or value is None:
                continue
            actual = _fold(cell) if isinstance(cell, str) else cell
            if _matches(actual, op, value):
                out.append(index)
        return tuple(out)

    def records(self) -> list[dict[str, str]]:
        return [{c.name: row[i] for i, c in enumerate(self.columns)} for row in self.raw]


def _unique_names(names: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: dict[str, int] = {}
    for index, name in enumerate(names):
        base = " ".join(str(name).split()) or f"column {index + 1}"
        seen[base] = seen.get(base, 0) + 1
        out.append(base if seen[base] == 1 else f"{base} ({seen[base]})")
    return out


def typed_table(columns: Sequence[str] | None, rows: Sequence[Sequence[Any]], *, lang: str | None = None,
                total: int | None = None, source: str = "") -> TypedTable:
    """Rectangular and typed: at most 20,000 rows, the rest reported as cut."""

    width = max([len(columns or ())] + [len(r) for r in rows[: constants.ROWS_PER_TABLE]], default=0)
    names = _unique_names(list(columns or ()) + [""] * (width - len(columns or ())))
    kept = tuple(tuple("" if c is None else str(c) for c in list(row)[:width]) + ("",) * (width - len(row))
                 for row in rows[: constants.ROWS_PER_TABLE])
    typed = tuple(_column(name, [row[i] for row in kept], lang) for i, name in enumerate(names))
    held = max(total or 0, len(rows))
    return TypedTable(columns=typed, raw=kept, total_rows=held, cut=held > len(kept), source=source)


def from_records(records: Sequence[Mapping[str, Any]], *, lang: str | None = None, source: str = "") -> TypedTable:
    """A table of JSON objects: the columns are every key, in first-seen order."""

    names: dict[str, None] = {}
    for record in records[: constants.ROWS_PER_TABLE]:
        for key in record:
            names.setdefault(str(key), None)
    ordered = list(names)
    rows = [["" if record.get(k) is None else record.get(k) for k in ordered]
            for record in records[: constants.ROWS_PER_TABLE]]
    return typed_table(ordered, rows, lang=lang, total=len(records), source=source)


def cap_tables(tables: Sequence[Any]) -> tuple[list[Any], int]:
    """At most 50 tables a page; the count left out is reported, never hidden."""

    return list(tables[: constants.TABLES_PER_PAGE]), max(0, len(tables) - constants.TABLES_PER_PAGE)


def digest(tables: Sequence[TypedTable], goal: str = "") -> str:
    """What the model sees of a table: header, size, edge rows and goal-matching rows, within 6,000 chars."""

    from ...data.table_model import Table, table_digest

    kept, dropped = cap_tables(tables)
    if not kept:
        return ""
    views = [Table(headers=[c.name for c in t.columns], rows=[list(r) for r in t.raw], source=t.source)
             for t in kept]
    head = "DIGEST: a sample of the data, not the whole; the counts are exact.\n"
    if dropped:
        head += f"{dropped} more tables were not read.\n"
    cut = [f"table {i} was cut at {t.n_rows} of {t.total_rows} rows" for i, t in enumerate(kept, 1) if t.cut]
    if cut:
        head += "; ".join(cut) + ".\n"
    body = table_digest(views, goal, budget=constants.TABLE_DIGEST_CHARS - len(head))
    return (head + body)[: constants.TABLE_DIGEST_CHARS]
