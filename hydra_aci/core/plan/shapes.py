"""Types of earlier results, walked through a capability's output schema.

Why: a plan passes values between calls by path (``r.items[0].id``), so the
check can reject a field the command never returns, or an integer where text is
required, before anything runs. A copy lives here rather than an import from
decide/, because plan/ meets other modules only through ports and schema.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

Schema = Mapping[str, Any]


def deref(node: Any, root: Schema) -> Schema:
    """Follow local ``#/...`` references; an unusable schema is unknown (empty)."""

    for _ in range(16):
        if not isinstance(node, Mapping):
            return {}
        ref = node.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return node
        target: Any = root
        for token in ref[2:].split("/"):
            target = target.get(token.replace("~1", "/").replace("~0", "~")) if isinstance(target, Mapping) else None
        node = target
    return {}


def types_of(node: Schema) -> set[str]:
    kind = node.get("type")
    if isinstance(kind, str):
        return {kind}
    if isinstance(kind, (list, tuple)):
        return set(kind)
    if "properties" in node:
        return {"object"}
    if "items" in node:
        return {"array"}
    if "enum" in node:
        return {"string"}
    return set()


def walk(root: Schema, path: Sequence[int | str]) -> tuple[Schema | None, str | None]:
    """``(subschema, problem)``; an unknown part gives ``({}, None)``."""

    node = deref(root, root)
    for index, segment in enumerate(path):
        kinds = types_of(node)
        shown = ".".join(str(p) for p in path[:index]) or "it"
        if isinstance(segment, int):
            if not kinds:
                return {}, None
            if "array" not in kinds:
                return None, f"{shown} is not a list, so it has no [{segment}]"
            node = deref(node.get("items", {}), root)
            continue
        if not kinds:
            return {}, None
        if "array" in kinds and "object" not in kinds:
            return None, f"{shown} is a list; pick an item first, e.g. [0].{segment}"
        properties = node.get("properties")
        if isinstance(properties, Mapping) and segment in properties:
            node = deref(properties[segment], root)
            continue
        if isinstance(properties, Mapping) and properties:
            return None, f"there is no field {segment!r}; the fields are {', '.join(properties)}"
        if "object" in kinds:
            return {}, None
        return None, f"{shown} has no fields"
    return node, None


def list_field(node: Schema, root: Schema) -> str | None:
    """The one property holding a list (``items`` of a search result), if exactly one."""

    properties = node.get("properties")
    if not isinstance(properties, Mapping):
        return None
    lists = [name for name, value in properties.items() if "array" in types_of(deref(value, root))]
    return lists[0] if len(lists) == 1 else None


def repair_path(root: Schema, path: Sequence[int | str]) -> tuple[int | str, ...]:
    """Fix the unambiguous slips: ``.items`` on a list, an index on a result with one list, a
    wrong name for the one list (``items`` for ``slots``), ``.books[0]`` on a single record (one
    row already chosen), or ``slot_id`` for the ``id`` of a row of ``slots``."""

    node = deref(root, root)
    segments = list(path)
    properties = node.get("properties")
    if segments and isinstance(segments[0], str) and "object" in types_of(node) and isinstance(properties, Mapping) \
            and properties and segments[0] not in properties:
        indexed = len(segments) > 1 and isinstance(segments[1], int)
        if indexed or segments[0] == "items":
            name = list_field(node, root)
            segments = [name, *segments[1:]] if name else segments[2 if indexed else 1:]
    out: list[int | str] = []
    listed = ""  # the name of the list whose row is being read
    for segment in segments:
        kinds = types_of(node)
        if segment == "items" and "array" in kinds:
            continue
        if isinstance(segment, int) and "object" in kinds and "array" not in kinds:
            name = list_field(node, root)
            if name:
                out.append(name)
                listed = name
                node = deref(node["properties"][name], root)
                kinds = types_of(node)
        fields = node.get("properties")
        if isinstance(segment, str) and isinstance(fields, Mapping) and segment not in fields:
            if listed and segment == f"{listed.removesuffix('s')}_id" and "id" in fields:
                segment = "id"
        if isinstance(segment, str) and "array" in types_of(deref((fields or {}).get(segment), root)):
            listed = segment
        out.append(segment)
        sub, _ = walk(node, (segment,)) if kinds else (None, None)
        node = sub if sub is not None else {}
    return tuple(out)


def compatible(source: Schema, target: Schema) -> bool:
    """May a value of ``source`` type fill a parameter of ``target`` type?"""

    have, want = types_of(source), types_of(target)
    if not have or not want:
        return True
    if "string" in want and have & {"string", "integer", "number"}:
        return True
    if "number" in want and have & {"number", "integer"}:
        return True
    return bool(have & want)


def describe(node: Schema, root: Schema | None = None, depth: int = 0) -> str:
    """A compact type for prompts and findings: ``{items: [{id, price}]}``."""

    root = root if root is not None else node
    node = deref(node, root)
    kinds = types_of(node)
    if "enum" in node:
        return "|".join(str(v) for v in node["enum"])
    if node.get("format") in ("date", "time", "date-time"):
        return str(node["format"])
    if "array" in kinds:
        return f"[{describe(node.get('items', {}), root, depth + 1)}]"
    properties = node.get("properties")
    if isinstance(properties, Mapping) and properties:
        if depth >= 2:
            return "{" + ", ".join(properties) + "}"
        parts = []
        for name, value in properties.items():
            sub = deref(value, root)
            nested = types_of(sub) & {"array", "object"}
            parts.append(f"{name}: {describe(sub, root, depth + 1)}" if nested else name)
        return "{" + ", ".join(parts) + "}"
    names = {"integer": "int", "boolean": "bool"}
    return names.get(next(iter(sorted(kinds)), ""), next(iter(sorted(kinds)), "value"))
