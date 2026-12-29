"""Project what a site returned into timed, typed values (§11.8, §15.8).

Why: the answer is built from values, not from text a model wrote. Every value
keeps its read time, freshness class and the evidence that holds it; rows keep
a stable key so a re-read finds the same record and not merely the same place.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from ..schema import (BadPath, FreshnessClass, OutputSchema, TimedValue, Validator, canonical_json, constants,
                      freeze_json, json_path_values, jsonable, parse_json_path, redact)

__all__ = ["Cell", "Shaped", "extend", "find_items", "row_key", "shape", "stamp"]

# Keys that usually hold the list a response is about, in the order they are tried.
_COLLECTIONS = ("items", "results", "data", "records", "products", "entries", "flights", "offers", "hotels", "cars",
                "rooms", "slots", "books", "events", "orders", "loans", "listings", "hits", "rows", "list", "values")
_KEY_FIELDS = ("id", "uid", "key", "sku", "code", "ref", "reference", "number", "slug", "handle")
_ENVELOPES = frozenset({"data", "result", "response", "payload"})
_STABLE = (FreshnessClass.SCHEDULE, FreshnessClass.SLOW_RECORD, FreshnessClass.RARE_RECORD)
_MAX_CELL_NODES = 2_000
_FLATTEN_DEPTH = 3


@dataclass(frozen=True)
class Cell:
    name: str  # dotted field name
    value: Any
    path: str  # JSON path, list positions as [*]
    cls: FreshnessClass


@dataclass(frozen=True)
class Shaped:
    scalars: tuple[Cell, ...]
    rows: tuple[tuple[Cell, ...], ...]
    keys: tuple[str, ...]  # one stable key per row
    items_path: str | None
    total_rows: int  # rows the data held (``rows`` may be capped)
    items: tuple[Any, ...] = ()

    @property
    def cut(self) -> bool:
        return self.total_rows > len(self.rows)

    def scalar_data(self) -> dict[str, Any]:
        return {c.name: c.value for c in self.scalars}

    def row_data(self, start: int = 0, stop: int | None = None) -> list[dict[str, Any]]:
        return [{c.name: c.value for c in row} for row in self.rows[start:stop]]


def _child(path: str, key: str) -> str:
    return f"{path}.{key}" if re.fullmatch(r"[\w-]+", key) else path + "['" + key.replace("\\", "\\\\").replace("'", "\\'") + "']"


def _segments(path: str) -> tuple[str | int, ...] | None:
    try:
        return parse_json_path(path)
    except BadPath:
        return None


def _freshness(name: str) -> FreshnessClass:
    from ..resolve.schemas import freshness_of

    return freshness_of(name, {})


class _Classes:
    def __init__(self, output: OutputSchema) -> None:
        self.declared = {_segments(c.path): c.freshness for c in output.classes}
        self.scaled = {_segments(p) for p in output.source_paths} if output.scale else set()
        self.factor = output.scale.factor if output.scale else 1.0

    def cell(self, name: str, value: Any, path: str, leaf: str) -> Cell:
        segments = _segments(path)
        cls = self.declared.get(segments) if segments is not None else None
        if segments in self.scaled and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = value / self.factor
        elif "cents" in re.split(r"[^a-z]+", leaf.lower()) and type(value) is int:
            value = value / 100  # minor units, as the name says: converted here only, so nothing converts twice
        return Cell(name=name, value=_fit(value), path=path, cls=cls or _freshness(leaf))


def _fit(value: Any) -> Any:
    try:
        freeze_json(value, max_nodes=_MAX_CELL_NODES)
    except ValueError:
        return "[omitted: too large for one value]"
    return value


def _leaves(item: Mapping[str, Any], path: str, prefix: str = "", depth: int = 0) -> Iterable[tuple[str, Any, str, str]]:
    """(dotted name, value, path, leaf key) of an object, a few levels deep."""

    for key, value in item.items():
        key = str(key)
        where = _child(path, key)
        if isinstance(value, Mapping) and value and depth < _FLATTEN_DEPTH:
            yield from _leaves(value, where, f"{prefix}{key}.", depth + 1)
        else:
            yield f"{prefix}{key}", value, where, key


def _list_key(node: Mapping[str, Any]) -> str | None:
    candidates = [k for k, v in node.items() if isinstance(v, list) and (
        any(isinstance(x, Mapping) for x in v) or str(k).lower() in _COLLECTIONS)]
    if len(candidates) == 1:
        return str(candidates[0])
    lowered = {str(k).lower(): str(k) for k in candidates}
    return next((lowered[name] for name in _COLLECTIONS if name in lowered), None)


def find_items(data: Any, output: OutputSchema, hint: str | None = None) -> tuple[str | None, str]:
    """``(items path or None, root path of the scalar fields)``."""

    for path in ([hint] if hint else []):
        found = json_path_values(data, path)
        if len(found) == 1 and isinstance(found[0], list):
            return path, "$"
    for path in output.source_paths:
        if "[*]" in path:
            prefix = path[: path.rfind("[*]")]
            found = json_path_values(data, prefix)
            if found and all(isinstance(f, list) for f in found):
                return prefix, "$"
            continue
        found = json_path_values(data, path)
        if len(found) == 1 and isinstance(found[0], list):
            return path, "$"
        if len(found) == 1 and isinstance(found[0], Mapping):
            key = _list_key(found[0])
            return (_child(path, key) if key else None), path
    if isinstance(data, list):
        return "$", "$"
    path, node = "$", data
    for _ in range(_FLATTEN_DEPTH):  # {"data": {"events": [...]}}: look through pure wrappers only
        if not isinstance(node, Mapping):
            break
        key = _list_key(node)
        if key:
            return _child(path, key), "$"
        inner = next((k for k in node if str(k).lower() in _ENVELOPES or len(node) == 1), None)
        if inner is None:
            break
        path, node = _child(path, str(inner)), node[inner]
    return None, "$"


def row_key(item: Any) -> str:
    """A key that names the record: its id, else its stable fields."""

    if isinstance(item, Mapping):
        for name in _KEY_FIELDS:
            if isinstance(item.get(name), (str, int)) and str(item.get(name)):
                return f"{name}={item[name]}"
        for name, value in item.items():
            if re.search(r"(_id|Id)$", str(name)) and isinstance(value, (str, int)) and str(value):
                return f"{name}={value}"
        stable = {name: value for name, value, _, leaf in _leaves(item, "$")
                  if _freshness(leaf) in _STABLE and isinstance(value, (str, int))}
        if stable:
            return canonical_json(stable).decode()
    return canonical_json(jsonable(item)).decode()


def shape(data: Any, output: OutputSchema, *, items_path: str | None = None) -> Shaped:
    """The typed cells of one response: scalar fields and, where there is a list, rows."""

    data = redact(jsonable(data))
    classes = _Classes(output)
    path, root_path = find_items(data, output, items_path)
    items: list[Any] = []
    rows: list[tuple[Cell, ...]] = []
    if path is not None:
        found = json_path_values(data, path) if path != "$" else [data]
        for block in found:
            items.extend(block if isinstance(block, list) else [block])
        total = len(items)
        items = items[: constants.ROWS_PER_TABLE]
        row_path = f"{path}[*]"
        for item in items:
            if isinstance(item, Mapping):
                rows.append(tuple(classes.cell(name, value, where, leaf)
                                  for name, value, where, leaf in _leaves(item, row_path)))
            else:
                rows.append((classes.cell("value", item, row_path, "value"),))
    else:
        total = 0
    root = json_path_values(data, root_path)[0] if root_path != "$" and json_path_values(data, root_path) else data
    scalars: list[Cell] = []
    if isinstance(root, Mapping):
        skip = _segments(path) if path else None
        for name, value, where, leaf in _leaves(root, root_path):
            segments = _segments(where)
            if skip is not None and segments is not None and segments[: len(skip)] == skip:
                continue
            scalars.append(classes.cell(name, value, where, leaf))
    elif path is None:
        scalars.append(classes.cell("value", data, "$", "value"))
    return Shaped(scalars=tuple(scalars), rows=tuple(rows), keys=tuple(row_key(i) for i in items),
                  items_path=path, total_rows=total, items=tuple(items))


def extend(first: Shaped, page: Shaped) -> tuple[Shaped, int]:
    """``first`` plus the records of ``page`` it does not hold yet, and how many were new."""

    seen = {canonical_json(i) for i in first.items}
    fresh = [(row, key, item) for row, key, item in zip(page.rows, page.keys, page.items)
             if canonical_json(item) not in seen]
    merged = replace(first, rows=first.rows + tuple(f[0] for f in fresh), keys=first.keys + tuple(f[1] for f in fresh),
                     items=first.items + tuple(f[2] for f in fresh), total_rows=first.total_rows + len(fresh))
    return merged, len(fresh)


def stamp(cells: Sequence[Cell], *, read_at: datetime, evidence: str, validator: Validator | None = None,
          prefix: str = "") -> dict[str, TimedValue]:
    """The cells as values that say when they were read and which record holds them."""

    return {c.name: TimedValue(name=f"{prefix}{c.name}"[:2000], value=c.value, class_=c.cls, read_at=read_at,
                               validator=validator, evidence=evidence) for c in cells}
