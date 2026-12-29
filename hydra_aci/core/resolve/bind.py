"""Binding what the page shows to the field in captured data that holds it (§14.6.1).

Why: a value shown in a chart, table or badge should be read as typed, exact
data next time. The binder parses each displayed format (currency, thousands,
12.3k, European decimals) with a rounding tolerance, lists wildcard paths
through captured responses, tries scales 1, 100 and 1,000, and binds the one
path whose values match the displayed column in order. Several matches are
decided by the column label or a second view, and otherwise it abstains:
it never guesses.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from ..ports import Snapshot
from ..schema import ComponentKind, canonical_name, normalize_label

SCALES = (1.0, 100.0, 1000.0)
MAX_PATHS = 2_000
MAX_VALUES = 5_000

_CURRENCY = re.compile(r"[$€£¥₹₩₽₺₫฿₴₦₱]|(?<![A-Za-z])(?:CHF|USD|EUR|GBP|JPY|INR|CAD|AUD|SEK|NOK|DKK|PLN|CZK|"
                       r"HUF|BRL|MXN|ZAR|CNY|HKD|SGD|NZD|KRW|Fr\.|Rs\.?)(?![A-Za-z])")
_NUMBER = re.compile(r"(?<![A-Za-z\d])([-+]?(?:\d{1,3}(?:[ ']\d{3})+(?:[.,]\d+)?|\d+(?:[.,']\d+)*))"
                     r"(?:\s?(k|K|Mio|M|bn|B|Mrd|tsd|%)(?![A-Za-z]))?(?![A-Za-z\d])")
_SUFFIX = {"k": 1e3, "K": 1e3, "tsd": 1e3, "M": 1e6, "Mio": 1e6, "bn": 1e9, "B": 1e9, "Mrd": 1e9}
_DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%a %d %b %Y",
                 "%a, %d %b %Y", "%A, %d %B %Y", "%d/%m/%Y", "%m/%d/%Y")


@dataclass(frozen=True)
class Column:
    """Displayed values that belong together, in page order, with their label."""

    values: tuple[str, ...]
    label: str | None = None


@dataclass(frozen=True)
class FieldBinding:
    path: str  # JSON path, list positions as [*]
    scale: float  # shown = raw / scale
    document: int  # which captured response
    label: str | None
    how: Literal["unique", "label", "views"]


@dataclass(frozen=True)
class BindOutcome:
    binding: FieldBinding | None
    candidates: tuple[tuple[int, str, float], ...] = ()  # (document, path, scale)


def _split_number(token: str) -> list[tuple[float, int]]:
    """``(value, decimals)`` for every way the separators can be read."""

    sign = -1.0 if token.startswith("-") else 1.0
    raw = token.lstrip("+-").replace(" ", "").replace("'", "")
    if "." in raw and "," in raw:
        decimal = "." if raw.rfind(".") > raw.rfind(",") else ","
        whole, _, fraction = raw.rpartition(decimal)
        digits = re.sub(r"[.,]", "", whole)
        return [(sign * float(f"{digits}.{fraction}"), len(fraction))]
    for mark in (",", "."):
        if mark not in raw:
            continue
        parts = raw.split(mark)
        grouped = all(len(p) == 3 for p in parts[1:]) or (  # 1,234,567 or Indian 1,23,456
            mark == "," and len(parts[-1]) == 3 and all(len(p) == 2 for p in parts[1:-1]))
        readings: list[tuple[float, int]] = []
        if grouped and 1 <= len(parts[0]) <= 3 and parts[0] != "0":
            readings.append((sign * float("".join(parts)), 0))
        if len(parts) == 2:
            readings.append((sign * float(f"{parts[0]}.{parts[1]}"), len(parts[1])))
        return readings
    return [(sign * float(raw), 0)]


def display_readings(text: str) -> tuple[tuple[float, float, float], ...]:
    """``(value, below, above)`` readings of one displayed number; empty if it is not one number.

    A shown value stands for raw values within half its last digit. An
    abbreviated one (12.3k) also allows truncation: up to a whole unit above.
    """

    cleaned = unicodedata.normalize("NFKC", text).replace("−", "-").replace("’", "'")
    cleaned = re.sub(r"[.,][-–—]+", "", _CURRENCY.sub(" ", cleaned))
    matches = list(_NUMBER.finditer(cleaned))
    if len(matches) != 1 or re.search(r"\d", cleaned[: matches[0].start()] + cleaned[matches[0].end():]):
        return ()  # "2 stops · 1h 20m" is several values, not one
    token, suffix = matches[0].group(1), matches[0].group(2)
    found: list[tuple[float, float, float]] = []
    for value, decimals in _split_number(token):
        place = 10.0 ** -decimals
        if suffix in _SUFFIX:
            unit = place * _SUFFIX[suffix]
            found.append((value * _SUFFIX[suffix], unit / 2, unit))
        else:
            found.append((value, place / 2, place / 2))
            if suffix == "%":
                found.append((value / 100, place / 200, place / 200))
    return tuple(found)


def _dates(text: str) -> frozenset[str]:
    cleaned = " ".join(text.replace("\u00a0", " ").split())
    found = set()
    for fmt in _DATE_FORMATS:
        try:
            found.add(datetime.strptime(cleaned, fmt).date().isoformat())
        except ValueError:
            continue
    return frozenset(found)


def _fold(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass(frozen=True)
class _Shown:
    text: str
    readings: tuple[tuple[float, float, float], ...]
    dates: frozenset[str]

    @classmethod
    def of(cls, text: str) -> _Shown:
        dates = _dates(text)
        return cls(_fold(text), () if dates else display_readings(text), dates)

    def matches(self, raw: Any, scale: float) -> bool:
        if isinstance(raw, bool) or raw is None or isinstance(raw, (dict, list)):
            return False
        if scale == 1.0 and isinstance(raw, str) and _fold(raw) == self.text:  # "12B" is a seat, not 12e9
            return True
        if self.readings:
            try:
                number = float(raw)
            except (TypeError, ValueError):
                return False
            shown = number / scale
            return any(value - below - 1e-9 <= shown <= value + above + 1e-9
                       for value, below, above in self.readings)
        if scale != 1.0:
            return False
        value = _fold(str(raw))
        if self.dates:
            return value[:10] in self.dates
        if self.text.endswith(("…", "...")):
            stem = self.text.rstrip(".…").strip()
            return len(stem) >= 4 and value.startswith(stem)
        if re.fullmatch(r"\d{1,2}:\d{2}", self.text) and re.match(r"\d{4}-\d{2}-\d{2}t\d{2}:\d{2}", value):
            return value[11:16] == self.text.zfill(5)
        return value == self.text


def leaf_columns(document: Any) -> dict[str, list[Any]]:
    """Every leaf path (list positions as ``[*]``) with its values in order."""

    columns: dict[str, list[Any]] = {}

    def visit(node: Any, path: str, depth: int) -> None:
        if depth > 24:
            return
        if isinstance(node, Mapping):
            for key, child in node.items():
                if "'" in str(key):
                    continue
                safe = f".{key}" if re.fullmatch(r"[\w-]+", str(key)) else f"['{key}']"
                visit(child, path + safe, depth + 1)
        elif isinstance(node, (list, tuple)):
            for child in node:
                visit(child, path + "[*]", depth + 1)
        elif len(columns) < MAX_PATHS or path in columns:
            values = columns.setdefault(path, [])
            if len(values) < MAX_VALUES:
                values.append(node)

    visit(document, "$", 0)
    return columns


def _subsequence(shown: Sequence[_Shown], raw: Sequence[Any], scale: float) -> bool:
    position = 0
    for item in shown:
        while position < len(raw) and not item.matches(raw[position], scale):
            position += 1
        if position == len(raw):
            return False
        position += 1
    return True


def _candidates(column: Column, documents: Sequence[Any]) -> list[tuple[int, str, float]]:
    shown = [_Shown.of(v) for v in column.values[:200] if v.strip()]
    if not shown:
        return []
    numeric = all(s.readings for s in shown)
    exact: list[tuple[int, str, float]] = []
    loose: list[tuple[int, str, float]] = []
    for index, document in enumerate(documents):
        for path, raw in leaf_columns(document).items():
            if len(raw) < len(shown):
                continue
            for scale in SCALES if numeric else (1.0,):
                if all(s.matches(r, scale) for s, r in zip(shown, raw)):  # the same rows, or the first ones
                    exact.append((index, path, scale))
                elif len(shown) >= 3 and len(raw) > len(shown) and _subsequence(shown, raw, scale):
                    loose.append((index, path, scale))  # the page shows some rows, in order
    return exact or loose


def _by_label(label: str | None, candidates: Sequence[tuple[int, str, float]]) -> list[tuple[int, str, float]]:
    if not label:
        return []
    wanted = normalize_label(label)
    canonical = canonical_name(label)

    def leaf(path: str) -> str:
        return normalize_label(re.sub(r"\[\*\]", "", path).rsplit(".", 1)[-1])

    equal = [c for c in candidates if leaf(c[1]) == wanted or (canonical and canonical_name(leaf(c[1])) == canonical)]
    if equal:
        return equal
    tokens = set(wanted.split("_"))
    return [c for c in candidates if tokens & set(leaf(c[1]).split("_"))]


def _decide(candidates: list[tuple[int, str, float]], label: str | None, how: Literal["unique", "views"],
            ) -> BindOutcome:
    found = tuple(dict.fromkeys(candidates))
    if len(found) == 1:
        index, path, scale = found[0]
        return BindOutcome(FieldBinding(path, scale, index, label, how), found)
    narrowed = _by_label(label, found)
    if len(narrowed) == 1:
        index, path, scale = narrowed[0]
        return BindOutcome(FieldBinding(path, scale, index, label, "label"), found)
    return BindOutcome(None, found)


def bind_column(column: Column, documents: Sequence[Any]) -> BindOutcome:
    """Bind one displayed column to one path, or abstain."""

    return _decide(_candidates(column, documents), column.label, "unique")


def bind_views(views: Sequence[tuple[Column, Sequence[Any]]]) -> BindOutcome:
    """The path that explains every view of the same column (another page, a re-sort)."""

    if not views:
        return BindOutcome(None)
    common = _candidates(views[0][0], views[0][1])
    for column, documents in views[1:]:
        other = set(_candidates(column, documents))
        common = [c for c in common if c in other]
    return _decide(common, views[0][0].label, "views")


# Typed values a row shows; words and bare counts vary between rows ("1 stop" / "Nonstop").
_ROW_TOKEN = re.compile(
    r"(?P<money>(?:CHF|USD|EUR|GBP|JPY|INR|CAD|AUD|SEK|NOK|DKK|PLN|[$€£¥₹])\s?[-−]?\d[\d.,'’]*\d|[$€£¥₹]\s?\d"
    r"|\d[\d.,'’]*\s?(?:CHF|USD|EUR|GBP|Fr\.|€))"
    r"|(?P<date>\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})"
    r"|(?P<time>\b\d{1,2}:\d{2}\b)"
    r"|(?P<code>\b(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{3,12}\b)"
)


def _text_tables(text: str) -> list[Column]:
    """Tables as the page runtime writes them: ``cell | cell`` lines, the first one the header."""

    blocks: list[list[list[str]]] = [[]]
    for line in text.splitlines()[:2_000]:
        if " | " in line:
            blocks[-1].append([cell.strip() for cell in line.strip().split("|")])
        elif blocks[-1]:
            blocks.append([])
    columns: list[Column] = []
    for block in blocks:
        if len(block) < 2:
            continue
        header = block[0] if not any(re.search(r"\d", cell) for cell in block[0]) else []
        rows = block[1:] if header else block
        for i in range(max(len(r) for r in rows)):
            values = tuple(r[i] for r in rows if i < len(r) and r[i])
            columns.append(Column(values, header[i] if i < len(header) and header[i] else None))
    return columns


def _line_columns(text: str) -> list[Column]:
    """Columns of rows rendered as plain lines: same kinds of typed values in the same order."""

    groups: dict[tuple[str, ...], list[list[str]]] = {}
    for line in text.splitlines()[:2_000]:
        line = line.strip()
        if not line or " | " in line or line.startswith(("[", "#", "- [")):  # tables, handles, headings
            continue
        found = [(m.lastgroup or "", m.group()) for m in _ROW_TOKEN.finditer(line)]
        if found:
            groups.setdefault(tuple(kind for kind, _ in found), []).append([value for _, value in found])
    return [Column(tuple(row[i] for row in rows)) for kinds, rows in groups.items() if len(rows) >= 2
            for i in range(len(kinds))]


def columns_from_snapshot(snapshot: Snapshot) -> list[Column]:
    """Displayed columns: tables and lists, repeated row items, and ``label: value`` lines."""

    columns: list[Column] = []
    for component in snapshot.components:
        if component.kind not in (ComponentKind.TABLE, ComponentKind.LIST):
            continue
        names, listed = component.state.get("columns"), component.state.get("rows")
        names = list(names) if isinstance(names, (list, tuple)) else []
        # The page runtime reports only a row count here; the cells are in the snapshot's text.
        rows = [r for r in listed if isinstance(r, (list, tuple, Mapping))] if isinstance(listed, (list, tuple)) else []
        width = len(names) or max((len(r) for r in rows), default=0)
        for i in range(width):
            name = str(names[i]) if i < len(names) else None
            cells = [r.get(name) if isinstance(r, Mapping) else r[i] if i < len(r) else None for r in rows]
            columns.append(Column(tuple(str(c) for c in cells if c is not None), name))

    rows_by_key: dict[str, list[Any]] = {}
    for element in snapshot.elements:
        key = element.descriptor.row_key
        if key is not None:
            rows_by_key.setdefault(key, []).append(element)
    cells_by_signature: dict[tuple[str, ...], list[str]] = {}
    labels: dict[tuple[str, ...], str | None] = {}
    for elements in rows_by_key.values():
        seen: dict[tuple[str, ...], int] = {}
        for element in elements:
            d = element.descriptor
            field = d.attrs.get("data-field") or d.attrs.get("data-testid") or ""
            base = (d.role, d.region or "", field or d.attrs.get("class", ""))
            seen[base] = seen.get(base, 0) + 1
            signature = (*base, str(seen[base]))
            text = element.text or element.value or d.name or ""
            if text.strip():
                cells_by_signature.setdefault(signature, []).append(text.strip())
                labels.setdefault(signature, field or None)
    columns.extend(Column(tuple(values), labels[signature]) for signature, values in cells_by_signature.items()
                   if not (len(values) > 1 and len(set(values)) == 1 and not re.search(r"\d", values[0])))

    for line in snapshot.text.splitlines()[:2_000]:
        match = re.match(r"\s*([^:]{2,40}):\s+(\S.{0,80}?)\s*$", line)
        if match and re.search(r"\d", match.group(2)):
            columns.append(Column((match.group(2),), match.group(1).strip()))
    columns.extend(_text_tables(snapshot.text))
    columns.extend(_line_columns(snapshot.text))
    return [c for c in columns if c.values][:100]


def bind_snapshot(snapshot: Snapshot, documents: Sequence[Any]) -> list[FieldBinding]:
    """Every displayed column that binds to exactly one path."""

    found: dict[tuple[int, str], FieldBinding] = {}
    for column in columns_from_snapshot(snapshot):
        binding = bind_column(column, documents).binding
        if binding is not None:
            found.setdefault((binding.document, binding.path), binding)
    return list(found.values())
