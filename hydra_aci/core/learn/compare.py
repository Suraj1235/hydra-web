"""Does the page show the same values as a re-run returned (§15.3, LRN-44)?

Why its own check: a learned read is validated only when every bound field
matches the page's value for the same item. A decoy field close to the shown
one (a base price next to the displayed total) is shown nowhere, so it fails
here. Each returned row must be found within a few consecutive lines of the
page's text, and no two rows may claim the same lines.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .text import date_forms, fold, is_iso_date

WINDOW_LINES = 3
_NUMBER = re.compile(r"[-+]?\d(?:[\d ,.'\u00a0]*\d)?(?:\s?[kKM](?![A-Za-z]))?")


@dataclass(frozen=True)
class Comparison:
    matched: bool
    checked: int = 0
    reason: str = ""


def _readings(token: str) -> list[tuple[float, int]]:
    """``(value, decimals)`` for each way a shown number's separators can be read."""

    scale = 1.0
    token = token.strip()
    if token[-1:] in ("k", "K"):
        scale, token = 1e3, token[:-1]
    elif token[-1:] == "M":
        scale, token = 1e6, token[:-1]
    raw = token.replace("\u00a0", " ").replace("'", " ")
    sign = -1.0 if raw.startswith("-") else 1.0
    raw = raw.lstrip("+-")
    found: list[tuple[float, int]] = []
    for decimal in (".", ","):
        head, mark, tail = raw.rpartition(decimal)
        if not mark:
            head, tail = raw, ""
        if (mark and not tail.isdigit()) or (decimal in head):
            continue
        # Digit groups: 1-3 digits, then threes (or Indian twos before the last three).
        groups = re.split("[ ,]" if decimal == "." else r"[ .]", head)
        if not all(g.isdigit() for g in groups):
            continue
        if len(groups) > 1 and not (len(groups[0]) <= 3 and len(groups[-1]) == 3
                                    and all(len(g) in (2, 3) for g in groups[1:-1])):
            continue
        number = float(f"{''.join(groups)}.{tail or 0}")
        found.append((sign * number * scale, len(tail) if scale == 1.0 else 0))
    return found


def _shown_number(value: float, window: str) -> bool:
    for match in _NUMBER.finditer(window):
        pieces = [match.group()] + match.group().split()  # "3 4" may be two numbers
        for piece in pieces:
            for reading, decimals in _readings(piece):
                if abs(reading - value) <= 0.5 * 10.0 ** -decimals if decimals else reading == value:
                    return True
    return False


def _shown(value: Any, window: str, folded: str, scale: float) -> bool:
    if isinstance(value, bool) or value is None:
        return True  # a flag is drawn as words or icons; it is not a bound value to compare
    if isinstance(value, (int, float)):
        return _shown_number(value / scale, window) or (scale != 1.0 and _shown_number(float(value), window))
    text = str(value)
    if is_iso_date(text):
        return any(f" {form} " in f" {folded} " for form in date_forms(text))
    wanted = fold(text)
    if not wanted:
        return True
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return _shown_number(float(text) / scale, window)
    return f" {wanted} " in f" {folded} "


def _leaf_of(path: str) -> str:
    """The row field a bound path fills: the part after the last list step."""

    tail = path.rsplit("[*]", 1)[-1] if "[*]" in path else path[1:]
    return tail.lstrip(".").replace("['", "").replace("']", "")


def page_shows(rows: Sequence[Mapping[str, Any]], values: Mapping[str, Any], bound_paths: Sequence[str],
               page_text: str, *, scale: float = 1.0, expected_rows: int | None = None) -> Comparison:
    """Whether every bound value of every row (and every bound scalar) is shown for its item."""

    if not bound_paths:
        return Comparison(False, reason="no field is bound to what the page shows")
    lines = [line for line in page_text.splitlines() if line.strip()]
    scale = scale or 1.0
    row_fields = [_leaf_of(p) for p in bound_paths if "[*]" in p]
    scalar_fields = [_leaf_of(p) for p in bound_paths if "[*]" not in p]
    checked = 0
    for field in scalar_fields:
        if field not in values:
            return Comparison(False, checked, f"the bound field {field} is missing")
        if not _shown(values[field], page_text, fold(page_text), scale):
            return Comparison(False, checked, f"the page does not show {field} = {str(values[field])[:40]!r}")
        checked += 1
    if not row_fields:
        return Comparison(checked > 0, checked, "" if checked else "nothing was compared")
    if expected_rows is not None and len(rows) != expected_rows:
        return Comparison(False, checked, f"{len(rows)} items came back, the page showed {expected_rows}")
    if not rows:
        return Comparison(False, checked, "no item came back to compare")
    used: set[int] = set()
    for index, row in enumerate(rows):
        missing = [f for f in row_fields if f not in row]
        if missing:
            return Comparison(False, checked, f"item {index + 1} lacks the bound field {missing[0]}")
        window = _window_for([row[f] for f in row_fields], lines, used, scale)
        if window is None:
            shown = ", ".join(f"{f}={str(row[f])[:20]}" for f in row_fields[:4])
            return Comparison(False, checked, f"item {index + 1} ({shown}) is not shown as one item")
        used.update(window)
        checked += len(row_fields)
    return Comparison(True, checked)


def _window_for(values: Sequence[Any], lines: Sequence[str], used: set[int], scale: float) -> range | None:
    """The smallest run of unused lines that shows every value of one item."""

    for size in range(1, WINDOW_LINES + 1):
        for start in range(len(lines) - size + 1):
            window = range(start, start + size)
            if used.intersection(window):
                continue
            text = "\n".join(lines[i] for i in window)
            folded = fold(text)
            if all(_shown(value, text, folded, scale) for value in values):
                return window
    return None
