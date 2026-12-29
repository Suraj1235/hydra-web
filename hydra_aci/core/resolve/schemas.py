"""JSON Schemas from sites: dereferenced, bounded, cleaned, or inferred from data.

Why: site schemas can reference documents elsewhere, recurse forever or carry
credentials and instructions. Only local references are followed (never
fetched), to a bounded depth and node count; the result must pass the schema
package's safety check or it is reduced to its bare type.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ..schema import (FieldClass, FreshnessClass, FrozenDict, UnsafeSchema, canonical_name, check_json_schema,
                      disclosure_class, find_secrets, is_credential_name, normalize_label)
from .text import PARAM_DESCRIPTION_MAX, parse_date, strip_instructions

MAX_DEPTH = 8
MAX_NODES = 1_500
MAX_PROPERTIES = 64
MAX_ENUM = 200
MAX_ENUM_CHARS = 1_000

_DROP = frozenset({
    "$schema", "$id", "$anchor", "$dynamicAnchor", "$comment", "$vocabulary", "$defs", "definitions", "components",
    "$dynamicRef", "$recursiveRef", "$recursiveAnchor", "example", "examples", "xml", "discriminator",
    "externalDocs", "deprecated", "readOnly", "writeOnly", "nullable",
})
_SCHEMA_VALUED = frozenset({"items", "additionalProperties", "not", "contains", "propertyNames", "if", "then", "else"})
_SCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})


def pointer(root: Any, ref: str) -> Any:
    """Follow a local ``#/a/b`` reference; ``None`` when it does not resolve."""

    if not ref.startswith("#"):
        return None
    node = root
    for raw in ref[1:].split("/"):
        if not raw:
            continue
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and token in node:
            node = node[token]
        elif isinstance(node, (list, tuple)) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            return None
    return node


def resolve(node: Any, root: Any) -> Mapping[str, Any]:
    """Follow a chain of local references (bounded); an empty mapping if broken."""

    seen: set[str] = set()
    while isinstance(node, Mapping) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in seen:
            return {}
        seen.add(ref)
        node = pointer(root, ref)
    return node if isinstance(node, Mapping) else {}


class _Budget:
    def __init__(self, nodes: int) -> None:
        self.nodes = nodes


def _copy(node: Any, root: Any, depth: int, budget: _Budget, seen: frozenset[str]) -> Any:
    budget.nodes -= 1
    if isinstance(node, bool):
        return node
    if not isinstance(node, Mapping):
        return {}
    if depth > MAX_DEPTH or budget.nodes < 0:
        return {}
    ref = node.get("$ref")
    if isinstance(ref, str):
        target = pointer(root, ref)
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        if ref in seen or not isinstance(target, Mapping):
            kind = target.get("type") if isinstance(target, Mapping) else None
            return {"type": kind} if isinstance(kind, str) else {}
        return _copy({**target, **siblings}, root, depth, budget, seen | {ref})
    out: dict[str, Any] = {}
    for key, value in node.items():
        key = str(key)
        if key in _DROP or key.startswith("x-") or key == "$ref":
            continue
        if key in ("description", "title"):
            text, _ = strip_instructions(value, PARAM_DESCRIPTION_MAX)
            if text:
                out[key] = text
        elif key == "default":
            if isinstance(value, (str, int, float, bool)) and not find_secrets({"value": value}):
                out[key] = value
        elif key in ("properties", "patternProperties") and isinstance(value, Mapping):
            out[key] = {str(name): _copy(sub, root, depth + 1, budget, seen)
                        for name, sub in list(value.items())[:MAX_PROPERTIES]}
        elif key == "required" and isinstance(value, (list, tuple)):
            out[key] = [str(v) for v in value][:MAX_PROPERTIES]
        elif key in _SCHEMA_VALUED:
            out[key] = value if isinstance(value, bool) else _copy(value, root, depth + 1, budget, seen)
        elif key in _SCHEMA_LISTS and isinstance(value, (list, tuple)):
            out[key] = [_copy(sub, root, depth + 1, budget, seen) for sub in value[:16]]
        elif key == "enum" and isinstance(value, (list, tuple)):
            values = [v for v in value[:MAX_ENUM] if isinstance(v, (str, int, float, bool)) or v is None]
            if sum(len(str(v)) for v in values) <= MAX_ENUM_CHARS:
                out[key] = values
        elif key in ("type", "format", "pattern", "const", "minimum", "maximum", "exclusiveMinimum",
                     "exclusiveMaximum", "minLength", "maxLength", "minItems", "maxItems", "multipleOf",
                     "uniqueItems", "minProperties", "maxProperties", "contentMediaType", "contentEncoding"):
            out[key] = list(value) if isinstance(value, tuple) else value
    # OpenAPI 3.0 and Swagger 2 spellings.
    if node.get("nullable") and isinstance(out.get("type"), str):
        out["type"] = [out["type"], "null"]
    for bound, limit in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if isinstance(out.get(bound), bool):
            if out.pop(bound) and limit in out:
                out[bound] = out.pop(limit)
    return out


def safe_schema(schema: Any, root: Any = None) -> FrozenDict:
    """A dereferenced, bounded schema that the schema package accepts."""

    if schema is None:
        return FrozenDict()
    copied = _copy(schema, root if root is not None else schema, 0, _Budget(MAX_NODES), frozenset())
    if isinstance(copied, bool):
        copied = {} if copied else {"not": {}}
    try:
        return check_json_schema(copied)
    except (UnsafeSchema, ValueError):
        kind = copied.get("type") if isinstance(copied, Mapping) else None
        return FrozenDict({"type": kind}) if isinstance(kind, str) else FrozenDict()


def is_secret_field(name: str, schema: Any) -> bool:
    """A field that takes a credential: by its name, or because it declares a password."""

    return is_credential_name(name) or (isinstance(schema, Mapping) and schema.get("format") == "password")


def without_credentials(schema: Mapping[str, Any], *, depth: int = 0) -> tuple[FrozenDict, bool]:
    """``(schema without nested credential fields, True if one of them was required)``.

    Why: ``login(input: {email, password})`` or ``{"auth": {"api_key": ...}}``
    would otherwise ask the model for a secret. Secrets come from the vault.
    """

    needed = False

    def strip(node: Any, depth: int) -> Any:
        nonlocal needed
        if not isinstance(node, Mapping) or depth > MAX_DEPTH:
            return node
        out = dict(node)
        properties = out.get("properties")
        if isinstance(properties, Mapping):
            required = [str(r) for r in out.get("required") or ()]
            kept = {}
            for name, sub in properties.items():
                if is_secret_field(str(name), sub):
                    needed = needed or str(name) in required
                    continue
                kept[name] = strip(sub, depth + 1)
            out["properties"] = kept
            if required:
                out["required"] = [r for r in required if r in kept or r not in properties]
        for key in ("items", "additionalProperties"):
            if isinstance(out.get(key), Mapping):
                out[key] = strip(out[key], depth + 1)
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            if isinstance(out.get(key), (list, tuple)):
                out[key] = [strip(sub, depth + 1) for sub in out[key]]
        return out

    return FrozenDict(strip(schema, depth)), needed


def types_of(schema: Mapping[str, Any]) -> set[str]:
    value = schema.get("type")
    if isinstance(value, str):
        return {value}
    return {str(v) for v in value} if isinstance(value, (list, tuple)) else set()


def value_schema(value: Any) -> dict[str, Any]:
    """The type of one observed input value (dates keep their format)."""

    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if parse_date(value) is not None:
        return {"type": "string", "format": "date"}
    if isinstance(value, (list, tuple)):
        return {"type": "array", "items": value_schema(value[0]) if value else {}}
    if isinstance(value, Mapping):
        return {"type": "object"}
    return {"type": "string"}


def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    if not a:
        return b
    if not b:
        return a
    ta, tb = types_of(a), types_of(b)
    kinds = ta | tb
    if "integer" in kinds and "number" in kinds:
        kinds.discard("integer")
    out: dict[str, Any] = {"type": sorted(kinds)[0] if len(kinds) == 1 else sorted(kinds)}
    if "object" in kinds:
        props: dict[str, Any] = dict(a.get("properties", {}))
        for name, sub in b.get("properties", {}).items():
            props[name] = _merge(props.get(name, {}), sub)
        out["properties"] = props
    if "array" in kinds:
        out["items"] = _merge(a.get("items", {}), b.get("items", {}))
    if a.get("format") and a.get("format") == b.get("format"):
        out["format"] = a["format"]
    return out


def infer_schema(value: Any, depth: int = 0) -> dict[str, Any]:
    """The shape of an observed response: types, properties and item types."""

    if depth > MAX_DEPTH:
        return {}
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return {"type": "string", "format": "date"}
        if re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
            return {"type": "string", "format": "date-time"}
        return {"type": "string"}
    if isinstance(value, (list, tuple)):
        items: dict[str, Any] = {}
        for item in value[:50]:
            items = _merge(items, infer_schema(item, depth + 1))
        return {"type": "array", "items": items}
    if isinstance(value, Mapping):
        return {"type": "object", "properties": {
            str(k): infer_schema(v, depth + 1) for k, v in list(value.items())[:MAX_PROPERTIES]}}
    return {}


_PRICE_WORDS = frozenset("price prices total subtotal fee fees tax amount discount currency fare cost rate".split())
_LIVE_WORDS = frozenset("availability available stock seats slots remaining free capacity".split())
_STATUS_WORDS = frozenset("status state balance".split())
_SCHEDULE_WORDS = frozenset("date time depart departure arrive arrival start end due delivery schedule".split())


def freshness_of(name: str, schema: Mapping[str, Any]) -> FreshnessClass:
    parts = set(normalize_label(name).split("_"))
    if parts & _PRICE_WORDS:
        return FreshnessClass.PRICE
    if parts & _LIVE_WORDS:
        return FreshnessClass.LIVE_INVENTORY
    if parts & _STATUS_WORDS:
        return FreshnessClass.BALANCE_STATUS
    if parts & _SCHEDULE_WORDS or schema.get("format") in ("date", "date-time", "time"):
        return FreshnessClass.SCHEDULE
    return FreshnessClass.SLOW_RECORD


def field_classes(schema: Mapping[str, Any], *, limit: int = 64) -> tuple[FieldClass, ...]:
    """A freshness and disclosure class for each leaf of an output schema (§15.8, §20.5.6).

    A field with no canonical name gets no disclosure class, so it is withheld
    from outside callers.
    """

    found: list[FieldClass] = []

    def visit(node: Mapping[str, Any], path: str, name: str, depth: int) -> None:
        if len(found) >= limit or depth > MAX_DEPTH:
            return
        properties = node.get("properties")
        if isinstance(properties, Mapping) and properties:
            for key, sub in properties.items():
                safe = f".{key}" if re.fullmatch(r"[\w-]+", str(key)) else f"['{key}']"
                if isinstance(sub, Mapping) and "'" not in str(key):
                    visit(sub, path + safe, str(key), depth + 1)
        elif "items" in node and isinstance(node.get("items"), Mapping):
            visit(node["items"], path + "[*]", name, depth + 1)
        elif name and not is_credential_name(name):
            canonical = canonical_name(name)
            found.append(FieldClass(path=path, freshness=freshness_of(name, node),
                                    disclosure=disclosure_class(canonical) if canonical else None))

    visit(schema, "$", "", 0)
    return tuple(found)
