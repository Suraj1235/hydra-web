"""Rank listed offers by price per unit when the goal compares that way (§14.6.3).

Why: "the cheapest per kilogram" is not the lowest price on the page. A plan
sorts by price and takes the first row; the division is exact, so code does it
before any step takes a row. Only when every row states one price and one
quantity of the asked unit; otherwise the rows are left as they came.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from ..schema import TimedValue, jsonable

#: unit word -> (canonical unit, factor into it)
_UNITS: dict[str, tuple[str, float]] = {
    "kg": ("kg", 1.0), "kgs": ("kg", 1.0), "kilo": ("kg", 1.0), "kilos": ("kg", 1.0), "kilogram": ("kg", 1.0),
    "kilograms": ("kg", 1.0), "g": ("kg", 0.001), "gram": ("kg", 0.001), "grams": ("kg", 0.001),
    "l": ("litre", 1.0), "litre": ("litre", 1.0), "litres": ("litre", 1.0), "liter": ("litre", 1.0),
    "liters": ("litre", 1.0), "cl": ("litre", 0.01), "ml": ("litre", 0.001),
    "piece": ("piece", 1.0), "pieces": ("piece", 1.0), "unit": ("piece", 1.0), "units": ("piece", 1.0),
    "item": ("piece", 1.0), "items": ("piece", 1.0), "capsule": ("capsule", 1.0), "capsules": ("capsule", 1.0),
    "pod": ("pod", 1.0), "pods": ("pod", 1.0), "tablet": ("tablet", 1.0), "tablets": ("tablet", 1.0),
    "sheet": ("sheet", 1.0), "sheets": ("sheet", 1.0), "roll": ("roll", 1.0), "rolls": ("roll", 1.0),
    "bag": ("bag", 1.0), "bags": ("bag", 1.0), "serving": ("serving", 1.0), "servings": ("serving", 1.0),
    "m³": ("litre", 1000.0), "m3": ("litre", 1000.0), "cubic metre": ("litre", 1000.0),
    "cubic metres": ("litre", 1000.0), "cubic meter": ("litre", 1000.0), "cubic meters": ("litre", 1000.0),
    "dl": ("litre", 0.1), "hl": ("litre", 100.0), "mg": ("kg", 0.000001), "tonne": ("kg", 1000.0),
    "tonnes": ("kg", 1000.0), "t": ("kg", 1000.0), "lb": ("kg", 0.45359237), "lbs": ("kg", 0.45359237),
    "m": ("metre", 1.0), "metre": ("metre", 1.0), "metres": ("metre", 1.0), "meter": ("metre", 1.0),
    "meters": ("metre", 1.0), "cm": ("metre", 0.01), "mm": ("metre", 0.001),
    "m²": ("square_metre", 1.0), "m2": ("square_metre", 1.0), "sqm": ("square_metre", 1.0),
}
_WORD = "|".join(sorted(_UNITS, key=len, reverse=True))
_PER = re.compile(rf"(?i)\b(?:per|a|each)\s+(?:(\d+)\s?)?({_WORD})(?!\w)|\b(?:price|cost)\s*/\s*({_WORD})(?!\w)")
_LOW = re.compile(r"(?i)\b(?:cheapest|lowest|least expensive|smallest price|best (?:value|price|deal))\b")
_HIGH = re.compile(r"(?i)\b(?:most expensive|highest|dearest)\b")
_PRICE = ("price", "monthly", "cost", "amount", "fee", "total", "rate")
_STATED = re.compile(rf"(?i)(?<![\d.,/])(\d+(?:[.,]\d+)?)\s?({_WORD})(?![\w²³])(?!\s*/)")


def asked_unit(goal: str) -> tuple[str, bool] | None:
    """The unit the goal compares prices by, and whether the highest is wanted."""

    found = _PER.search(goal)
    low, high = _LOW.search(goal), _HIGH.search(goal)
    if found is None or not (low or high):
        return None
    return _UNITS[(found[2] or found[3]).lower()][0], high is not None and low is None


def asked_amounts(goal: str) -> dict[str, float]:
    """The columns the goal names beyond the plain unit price: "per 100 litres" -> its column and factor."""

    out: dict[str, float] = {}
    for count, word, _ in _PER.findall(goal):
        if count and int(count) > 1:
            out[f"price_per_{count}_{word.lower().replace(' ', '_')}"] = int(count) * _UNITS[word.lower()][1]
    return out


def _number(cell: TimedValue) -> float | None:
    value = jsonable(cell.value)
    if isinstance(value, Mapping):
        value = value.get("amount")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _quantity(row: Mapping[str, TimedValue], unit: str) -> float | None:
    """The row's amount of ``unit``: a column named for it, else the one figure its text states."""

    for name, cell in row.items():
        parts = name.lower().split("_")
        if any(p in parts for p in _PRICE) or "per" in parts:
            continue
        for part in parts:
            if part in _UNITS and _UNITS[part][0] == unit and (number := _number(cell)) is not None:
                return number * _UNITS[part][1]
    stated = {round(float(n.replace(",", ".")) * _UNITS[u.lower()][1], 9)
              for cell in row.values() if isinstance(cell.value, str)
              for n, u in _STATED.findall(cell.value) if _UNITS[u.lower()][0] == unit}
    return stated.pop() if len(stated) == 1 else None


def _price(row: Mapping[str, TimedValue]) -> float | None:
    for word in _PRICE:
        cells = [c for name, c in row.items() if word in name.lower().split("_") and "per" not in name.lower()]
        if len(cells) == 1 and (number := _number(cells[0])) is not None:
            return number
    return None


def per_unit(goal: str, rows: Sequence[Mapping[str, TimedValue]]) -> tuple[str, list[float], list[int]] | None:
    """The column name, each row's price per unit and the rows' order; None when the goal asks for no
    such comparison or a row lacks a price or a quantity."""

    asked = asked_unit(goal)
    if asked is None or len(rows) < 2:
        return None
    unit, highest = asked
    name = f"price_per_{unit}"
    if any(name in row for row in rows):
        return None  # the site states it, or it was ranked already
    figures = []
    for row in rows:
        price, quantity = _price(row), _quantity(row, unit)
        if price is None or not quantity or quantity <= 0:
            return None
        figures.append(round(price / quantity, 6))
    return name, figures, sorted(range(len(rows)), key=figures.__getitem__, reverse=highest)


def converted(text: str) -> set[float]:
    """Each stated amount in its base unit too: "0.5 m³" is also 500 (litres)."""

    return {round(float(n.replace(",", ".")) * _UNITS[u.lower()][1], 9) for n, u in _STATED.findall(text)}
