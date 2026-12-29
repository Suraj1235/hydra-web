"""JSON Schema as data that cannot reach the network or hang the validator.

Why: parameter and output schemas come from sites. The first Hydra accepted an
external ``$dynamicRef`` that a default validator fetches. Here every reference
must be a local fragment that resolves, the validator has a registry that
retrieves nothing, references that loop without consuming the instance are
refused, and regex patterns are bounded.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import AfterValidator, BeforeValidator
from referencing import Registry
from referencing.exceptions import NoSuchResource

from . import constants
from .base import MAX_SAFE_INTEGER, FrozenDict, freeze_json, thaw_json

_REF_KEYS = ("$ref", "$dynamicRef", "$recursiveRef")
# Keywords applied to the same instance: a cycle through them never terminates.
_IN_PLACE_MAPS = ("allOf", "anyOf", "oneOf")
_IN_PLACE_SINGLE = ("not", "if", "then", "else")
_BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
# A repeated group ending in an unbounded atom (optionally followed by one
# optional atom), the common catastrophic shapes: (a+)+, (a*)*, (\w+\s?)*.
# A group that ends in a required separator, like ([a-z]+\.)+, is left alone.
_NESTED_QUANTIFIER = re.compile(r"[+*](?:\\?[^\\()+*?]\?)?\)(?:[+*]|\{\d+,\})")


class UnsafeSchema(ValueError):
    """A JSON Schema that is invalid or unsafe to validate against."""


def _refuse(uri: str) -> Any:
    raise NoSuchResource(uri)


_REGISTRY: Registry = Registry(retrieve=_refuse)  # type: ignore[call-arg]  # stubs lack it


def _drop_unsafe_bounds(node: Any) -> Any:
    """Remove int64 bounds beyond the JSON safe range (``format`` still says int64)."""

    if isinstance(node, Mapping):
        return {
            k: _drop_unsafe_bounds(v)
            for k, v in node.items()
            if not (k in _BOUNDS and isinstance(v, int) and abs(v) > MAX_SAFE_INTEGER)
        }
    if isinstance(node, (list, tuple)):
        return [_drop_unsafe_bounds(v) for v in node]
    return node


def _resolve_pointer(root: Any, fragment: str, anchors: Mapping[str, Any]) -> Any:
    if fragment in ("", "#"):
        return root
    body = fragment[1:]
    if not body.startswith("/"):
        if body in anchors:
            return anchors[body]
        raise UnsafeSchema(f"unresolvable reference {fragment!r}")
    node = root
    for raw in body[1:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and token in node:
            node = node[token]
        elif isinstance(node, (list, tuple)) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise UnsafeSchema(f"unresolvable reference {fragment!r}")
    return node


def _walk(root: Any) -> tuple[list[Mapping[str, Any]], dict[str, Any]]:
    objects: list[Mapping[str, Any]] = []
    anchors: dict[str, Any] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            objects.append(node)
            for key in ("$anchor", "$dynamicAnchor"):
                if isinstance(node.get(key), str):
                    anchors[node[key]] = node
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return objects, anchors


def _check_refs(root: Any) -> None:
    objects, anchors = _walk(root)
    for node in objects:
        for key in _REF_KEYS:
            ref = node.get(key)
            if ref is not None and (not isinstance(ref, str) or not ref.startswith("#")):
                raise UnsafeSchema(f"{key} must be a local '#' reference, got {ref!r}")
        pattern = node.get("pattern")
        patterns = [pattern] if isinstance(pattern, str) else []
        if isinstance(node.get("patternProperties"), Mapping):
            patterns.extend(node["patternProperties"])
        for text in patterns:
            if len(text) > constants.REGEX_PATTERN_MAX_CHARS or _NESTED_QUANTIFIER.search(text):
                raise UnsafeSchema(f"pattern is too long or backtracks: {text[:40]!r}")

    def in_place(node: Mapping[str, Any]) -> list[Any]:
        targets: list[Any] = []
        for key in _REF_KEYS:
            if isinstance(node.get(key), str):
                targets.append(_resolve_pointer(root, node[key], anchors))
        for key in _IN_PLACE_MAPS:
            targets.extend(node.get(key) or ())
        for key in _IN_PLACE_SINGLE:
            if key in node:
                targets.append(node[key])
        dependent = node.get("dependentSchemas")
        if isinstance(dependent, Mapping):
            targets.extend(dependent.values())
        return targets

    state: dict[int, int] = {}

    def visit(node: Any, depth: int) -> None:
        if not isinstance(node, Mapping):
            return
        if depth > constants.SCHEMA_REF_MAX_CHAIN:
            raise UnsafeSchema("reference chain is too deep")
        key = id(node)
        if state.get(key) == 1:
            raise UnsafeSchema("references form a loop that never consumes the value")
        if state.get(key) == 2:
            return
        state[key] = 1
        for target in in_place(node):
            visit(target, depth + 1)
        state[key] = 2

    for node in objects:
        visit(node, 0)


def check_json_schema(schema: Any) -> FrozenDict:
    """Validate and freeze one JSON Schema (Draft 2020-12); raise :class:`UnsafeSchema`."""

    if isinstance(schema, bool):
        schema = {} if schema else {"not": {}}
    if not isinstance(schema, Mapping):
        raise UnsafeSchema("a JSON Schema must be an object")
    raw = _drop_unsafe_bounds(thaw_json(schema))
    frozen = freeze_json(raw)
    try:
        Draft202012Validator.check_schema(raw)
    except SchemaError as exc:
        raise UnsafeSchema(f"invalid JSON Schema: {exc.message}") from exc
    except RecursionError as exc:  # pragma: no cover - bounded by freeze_json
        raise UnsafeSchema("JSON Schema is too deeply nested") from exc
    _check_refs(raw)
    return frozen


def schema_errors(schema: Mapping[str, Any], instance: Any) -> list[str]:
    """Return human-readable violations of ``instance`` against ``schema``.

    The instance is bounded by the same depth and node limits as any JSON value.
    """

    checked = thaw_json(check_json_schema(schema))
    value = thaw_json(freeze_json(instance))
    validator = Draft202012Validator(checked, registry=_REGISTRY)
    try:
        errors = sorted(validator.iter_errors(value), key=lambda e: list(map(str, e.path)))
    except RecursionError:
        return ["schema recursion exceeded"]
    except Exception as exc:  # unresolvable references are wrapped by jsonschema
        return [f"schema could not be applied: {type(exc).__name__}"]
    return [f"{'.'.join(map(str, e.path)) or '$'}: {e.message}" for e in errors[:20]]


JsonSchema = Annotated[Any, BeforeValidator(lambda v: {} if v is None else v), AfterValidator(check_json_schema)]
"""A safe, frozen JSON Schema object (doc type ``JsonSchema``)."""
