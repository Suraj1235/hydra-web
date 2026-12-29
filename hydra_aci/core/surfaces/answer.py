"""Shape a run's typed values into the JSON object a caller asked for.

Why: callers state the answer they want as a JSON Schema ("typed in, typed out",
§22 rule 2). The model never writes values; this only picks, by field name and
type, among values that already carry evidence. A field with no match is left out
rather than guessed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from ..schema import TimedValue, jsonable
from ..spine.values import show
from ..truth.kinds import as_date, as_time, field_kind_of, short_enough

_INDEX = re.compile(r"\[\d+\]")
_NUMBER = re.compile(r"[-+]?\d{1,3}(?:[,'’ ]\d{3})+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?")


def field_of(value: TimedValue) -> str:
    """``books[0].available`` and ``r1.available`` are both ``available``."""

    return _INDEX.sub("", value.name or "").rsplit(".", 1)[-1]


def _tokens(name: str) -> frozenset[str]:
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return frozenset(t for t in re.split(r"[^a-z0-9]+", split.lower()) if t)


def _coerce(value: Any, schema: Mapping[str, Any], name: str = "", today: date | None = None) -> Any | None:
    kind = field_kind_of(name, schema) if schema.get("type") else None
    if kind == "date":
        return as_date(value, today)
    if kind == "time":
        return as_time(value)
    if isinstance(value, Mapping) and "amount" in value and kind in {"number", "integer"}:
        value = value["amount"]  # a money value: the currency is in the field name or the text
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        lowered = str(value).strip().lower()
        return {"true": True, "yes": True, "false": False, "no": False}.get(lowered)
    if kind in {"number", "integer"}:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            number = value
        else:
            found = _NUMBER.fullmatch(str(value).strip())
            if found is None:
                return None
            number = float(re.sub(r"[,'’ ]", "", found.group()))
        return int(number) if kind == "integer" or float(number).is_integer() else float(number)
    if kind == "string":
        text = value if isinstance(value, str) else str(value)
        return text if short_enough(name, text) else None
    return value


def _row_of(value: TimedValue) -> str:
    """The list row a value came from: ``books[0]`` for ``books[0].title``, else its binding."""

    name = value.name or ""
    return name.rsplit(".", 1)[0] if "." in name else name


#: What a caller may call the site a row came from.
_SITE_WORDS = frozenset({"shop", "store", "site", "seller", "vendor", "provider", "retailer", "supplier", "merchant"})

#: Unit words a schema adds to a name ("balance_chf") that a site's field may leave out.
_UNITS = frozenset({"chf", "eur", "usd", "gbp", "gb", "mb"})


def _matching(values: Sequence[TimedValue], prop: str) -> list[TimedValue]:
    """Values named like ``prop``: the same words, else words contained either way (price, price_chf)."""

    wanted = _tokens(prop)
    if wanted and wanted <= _SITE_WORDS and (sites := [v for v in values if field_of(v) == "site"]):
        return sites
    exact = [v for v in values if _tokens(field_of(v)) == wanted]
    if exact:
        return exact
    core = wanted - _UNITS
    near = [v for v in values if (got := _tokens(field_of(v)) - _UNITS) and core
            and (got <= core or core <= got)]
    return sorted(near, key=lambda v: -len(_tokens(field_of(v)) & wanted))


def _records(values: Sequence[TimedValue], item: Mapping[str, Any],
             today: date | None = None) -> list[dict[str, Any]]:
    """One record per row that answers at least one of the item's properties, in the order read."""

    rows: dict[str, list[TimedValue]] = {}
    for value in values:
        rows.setdefault(_row_of(value), []).append(value)
    properties: Mapping[str, Mapping[str, Any]] = item.get("properties") or {}
    records = []
    for row in rows.values():
        record = typed_answer(row, item, today=today)
        open_text = [p for p, s in properties.items() if p not in record and s.get("type") == "string"]
        identity = [v for v in row if field_of(v) in ("name", "title") and isinstance(v.value, str)]
        if len(open_text) == 1 and len(identity) == 1 and identity[0].value not in record.values():
            record[open_text[0]] = identity[0].value  # a row's name answers the one text field left (a "dish")
        if record:
            records.append(record)
    return records


def _list(values: Sequence[TimedValue], prop: str, spec: Mapping[str, Any], today: date | None = None) -> list[Any]:
    """An array property: records from rows, or one scalar per matching value (a list value is spread)."""

    item = spec.get("items") or {}
    held = [v for v in values if isinstance(jsonable(v.value), list) and _tokens(field_of(v)) == _tokens(prop)]
    if held:
        entries = [e for v in held for e in jsonable(v.value)]
        if item.get("type") != "object":
            return [c for e in entries if (c := _coerce(e, item, prop, today)) is not None]
        nested = [held[0].evolve(value=v, name=f"{prop}[{i}].{k}")
                  for i, e in enumerate(entries) if isinstance(e, Mapping) for k, v in e.items()]
        return _records(nested, item, today)
    if item.get("type") == "object":
        return _records([v for v in values if "[" in (v.name or "")] or values, item, today)
    single = prop[:-1] if prop.endswith("s") else prop
    matches = _matching(values, prop) or _matching(values, single) \
        or [v for v in values if "[" in (v.name or "") and field_of(v) == "item"]  # a list read out of a text
    return [c for v in matches if (c := _coerce(jsonable(v.value), item, prop, today)) is not None]


def labelled_span(text: str, prop: str, values: Sequence[TimedValue]) -> tuple[int, int] | None:
    """Where the text writes ``prop=`` and the one value after it, from the label to the value's end."""

    found = _label(text, prop, values)
    return None if found is None else (found[0], found[1])


def _label(text: str, prop: str, values: Sequence[TimedValue]) -> tuple[int, int, TimedValue] | None:
    found = re.search(rf"(?<![A-Za-z0-9_]){re.escape(prop)}\s*[=:]\s*(?:[A-Z]{{3}}\s*)?", text)
    if found is None:
        return None
    rest = text[found.end():]
    matches = [v for v in values if (shown := show(jsonable(v.value)))
               and (rest == shown or rest.startswith(shown) and not rest[len(shown)].isalnum())]
    if not matches:
        return None
    best = max(matches, key=lambda v: len(show(jsonable(v.value))))
    shown = show(jsonable(best.value))
    after = re.match(r"\s*[;,]\s*(?:[A-Z]{3}\s*)?", rest[len(shown):])
    if after is not None and "[" in (best.name or ""):
        tail = rest[len(shown) + after.end():]
        if any(v is not best and field_of(v) == field_of(best) and _row_of(v) != _row_of(best)
               and tail.startswith(show(jsonable(v.value))) for v in values):
            return None  # the label names a list, so no single figure of it answers a single field
    return found.start(), found.end() + len(shown), best


def _labelled(text: str, prop: str, values: Sequence[TimedValue]) -> TimedValue | None:
    """The value the answer text writes right after ``prop=``: the plan's own naming of its values."""

    found = _label(text, prop, values)
    return None if found is None else found[2]


def typed_answer(values: Sequence[TimedValue], schema: Mapping[str, Any], text: str = "",
                 today: date | None = None) -> dict[str, Any]:
    """One entry per schema property that a value answers: by the text's own label, by name, by name tokens, then
    alone."""

    properties: Mapping[str, Mapping[str, Any]] = schema.get("properties") or {}
    free = list(values)
    answer: dict[str, Any] = {}
    for prop, spec in properties.items():
        if spec.get("type") != "array" and (value := _labelled(text, prop, free)) is not None:
            if (shaped := _coerce(jsonable(value.value), spec, prop, today)) is not None:
                answer[prop] = shaped
                free.remove(value)
    for prop, spec in properties.items():
        if spec.get("type") == "array" and (entries := _list(free, prop, spec, today)):
            answer[prop] = entries
    properties = {p: s for p, s in properties.items() if s.get("type") != "array"}

    def take(prop: str, matches: list[TimedValue]) -> None:
        if prop in answer:
            return
        for value in matches:
            shaped = _coerce(jsonable(value.value), properties[prop], prop, today)
            if shaped is not None:
                answer[prop] = shaped
                free.remove(value)
                return

    for prop in properties:
        take(prop, [v for v in free if _tokens(field_of(v)) == _tokens(prop)])
    for prop in properties:
        if prop not in answer:
            take(prop, _matching(free, prop))
    if len(properties) == 1 and not answer and len(free) == 1:
        take(next(iter(properties)), list(free))
    texts = [p for p, s in properties.items() if p not in answer and s.get("type") == "string"]
    named = [v for v in free if field_of(v) in ("name", "title")]
    if len(texts) == 1 and len(named) == 1:  # "product", "dish": the thing's own name answers it
        take(texts[0], named)
    return answer
