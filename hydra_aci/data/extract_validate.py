"""
hydra_aci.data.extract_validate — schema conformance for LLM extraction.

Today ``HydraSDK.extract``'s LLM rung (C-F6 in ``sdk.py``) parses whatever
JSON the LLM returns and hands it back unvalidated — a hallucinated field
name or a wrong type silently reaches the caller. ``validate_against_schema``
gives the extract path a single place to check output conformance against
either a Pydantic model or a plain JSON-Schema dict, ``coerce_to_schema``
does a best-effort type coercion pass before a retry, and ``should_retry``
decides whether a validation failure warrants the single allowed retry —
together these back the Task 13 rule: "LLM output must be schema-conformant;
retry once on mismatch, else honest partial."
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

#: What `JS_SEMANTIC_EXTRACT` writes when NOTHING matched a query
#: (`action_executor.py:133`: ``if (!results[q]) results[q] = "Not found";``).
#: It is the extractor reporting absence, and it must never become a value.
#: The empty/whitespace forms are the same claim arriving without the label.
_NOT_A_VALUE = frozenset({"", "not found"})


def drop_not_found_sentinels(payload: Any) -> Any:
    """Remove the extractor's own "I found nothing" markers from a result.

    MEASURED: ``pydantic_model(**{"name": "Not found"})`` VALIDATES, so a field
    the page never contained came back as a confidently-typed string with a
    validation stamp on it. `sdk.py:3381` feeds the raw JS dict straight into
    the model, and `sdk.py:4426` routes ``extract()``'s **no-LLM-key fallback**
    through ``agentql_query`` -- so this was the default behaviour of the
    zero-config path. `orchestrator.py:1114` records it reaching a real answer:
    ``{"first release": "Not found"}``.

    The rule is `verifier._semantic_data_found`'s (verifier.py:435), which
    already rejects ``"not found"`` case-insensitively -- it was simply never
    consulted by the path that PRODUCES the string. Reused, not re-invented.

    An absent key is honest and every consumer already tolerates one; a
    fabricated string is the silent wrongness the vision calls the worst
    outcome available.

    Matching is EXACT after strip/lower, so a page whose text genuinely reads
    "...returned Not found results..." is content and survives. Non-dict
    payloads and non-string values are returned untouched.
    """
    if not isinstance(payload, dict):
        return payload
    return {
        key: value
        for key, value in payload.items()
        if not (isinstance(value, str) and value.strip().lower() in _NOT_A_VALUE)
    }


#: JSON-Schema ``"type"`` -> predicate. Booleans are excluded from
#: "integer"/"number" because ``bool`` is a subclass of ``int`` in Python.
_JSON_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _constraint_errors(value: Any, schema: Dict[str, Any], label: str) -> List[str]:
    """Value-constraint violations for *value*, or an empty list.

    ⚠ NEVER INVENTS A CONFORMING VALUE. Z11's other half -- `coerce_to_schema`
    filling a missing `price` with a confident `0.0` -- was closed in `e68fac0`,
    and enforcement must not reintroduce invention by another door. A violation
    is reported so the caller (or the model, via the retry prompt) can correct
    it; it is never silently replaced.

    An UNCHECKABLE constraint is skipped, not escalated: a schema is
    caller-supplied data, and an unparseable regex must not turn a bad schema
    into a failed extraction.
    """
    out: List[str] = []

    choices = schema.get("enum")
    if isinstance(choices, (list, tuple)) and choices:
        if not any(value == choice for choice in choices):
            out.append(f"{label}: {value!r} is not one of {list(choices)!r}")

    if isinstance(value, str):
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and pattern:
            try:
                if re.search(pattern, value) is None:
                    out.append(f"{label}: {value!r} does not match pattern {pattern!r}")
            except re.error:
                pass
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            out.append(f"{label}: shorter than minLength {min_length}")
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            out.append(f"{label}: longer than maxLength {max_length}")

    # `bool` is an `int` in Python, and True < 10 is not a meaningful bound.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
            if value < minimum:
                out.append(f"{label}: {value!r} is below minimum {minimum!r}")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
            if value > maximum:
                out.append(f"{label}: {value!r} is above maximum {maximum!r}")

    return out


def _validate_json_schema(value: Any, schema: Dict[str, Any], path: str = "") -> List[str]:
    """Recursively check *value* against a JSON-Schema-shaped *schema*.

    Supports ``type``, ``properties``, ``required``, ``items`` and the value
    constraints ``enum``/``pattern``/``minimum``/``maximum``/``minLength``/
    ``maxLength`` — not the full JSON-Schema spec.

    MEASURED before the constraints were added: only ``type`` was enforced.

        enum     errors=[]   <- 'zzz' against enum ['a','b']
        pattern  errors=[]   <- 'nope' against '^[0-9]+$'
        minimum  errors=[]   <- -5 against minimum 10

    A caller declaring ``{"status": {"enum": ["in_stock", "out_of_stock"]}}``
    and receiving ``"zzz"`` was told the data conformed to a schema it
    violated. The errors are not decoration: ``sdk.py:4588-4600`` feeds them
    back to the model as a correction prompt, so an unenforced constraint does
    not merely fail to complain -- it withholds the feedback that would have
    fixed the answer.
    """
    errors: List[str] = []
    label = path or "<root>"
    schema_type = schema.get("type")

    if schema_type is not None:
        check = _JSON_TYPE_CHECKS.get(schema_type)
        if check is not None and not check(value):
            errors.append(f"{label}: expected type {schema_type!r}, got {type(value).__name__}")
            return errors  # base type is wrong; descending further is noise

    # Value constraints, checked only once the base type is known good -- a
    # type error is already reported above and returns, so a second complaint
    # about a minimum on a string would only make the retry prompt harder to
    # act on.
    errors.extend(_constraint_errors(value, schema, label))

    if isinstance(value, dict) and ("properties" in schema or schema_type == "object"):
        properties = schema.get("properties", {}) or {}
        required = schema.get("required", []) or []
        for req in required:
            if req not in value:
                sub_path = f"{path}.{req}" if path else req
                errors.append(f"{sub_path}: required field missing")
        for key, subschema in properties.items():
            if key in value and isinstance(subschema, dict):
                sub_path = f"{path}.{key}" if path else key
                errors.extend(_validate_json_schema(value[key], subschema, sub_path))

    if isinstance(value, list) and schema_type == "array":
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(value):
                errors.extend(_validate_json_schema(item, item_schema, f"{label}[{i}]"))

    return errors


def validate_against_schema(value: Any, schema: Any) -> Tuple[bool, List[str]]:
    """Validate *value* against *schema*.

    Parameters
    ----------
    value:
        The candidate structured data (typically a ``dict`` parsed from
        an LLM's JSON response, or an API rung's payload).
    schema:
        Either a ``pydantic.BaseModel`` subclass or a plain JSON-Schema
        ``dict`` (``{"type": "object", "properties": {...}}``).

    Returns
    -------
    (ok, errors):
        ``ok`` is ``True`` iff *value* conforms to *schema*. ``errors``
        is a list of human-readable validation error strings (empty when
        ``ok`` is ``True``).
    """
    if isinstance(schema, type):
        try:
            from pydantic import BaseModel, ValidationError
        except ImportError:  # pragma: no cover - pydantic is a hard dep here
            pass
        else:
            if issubclass(schema, BaseModel):
                try:
                    schema.model_validate(value)
                    return True, []
                except ValidationError as exc:
                    errors: List[str] = []
                    for err in exc.errors():
                        loc = ".".join(str(part) for part in err.get("loc", ()))
                        msg = err.get("msg", "invalid")
                        errors.append(f"{loc}: {msg}" if loc else msg)
                    return False, errors
                except Exception as exc:  # defensive: non-dict input etc.
                    return False, [str(exc)]

    if isinstance(schema, dict):
        errors = _validate_json_schema(value, schema)
        return (len(errors) == 0, errors)

    return False, [f"unsupported schema type: {type(schema).__name__}"]


def _coerce_leaf(value: Any, json_type: Any) -> Any:
    """Best-effort coercion of a single leaf value to *json_type*."""
    # A NULL MEANS ABSENT, AND ABSENCE HAS NO TYPE TO REPAIR. Coercion exists to
    # fix the type of a value that is PRESENT ("9.99" -> 9.99); manufacturing one
    # is the opposite job. MEASURED live on arxiv.org/pdf/1706.03762: the extract
    # prompt ends "If a field cannot be found, use null", the model complied, and
    # `str(None)` turned that honest null into the string "None" -- which then
    # VALIDATED, so it was returned as a real extracted value. `bool(None)` is
    # worse still: a field the page never mentioned comes back a confident False.
    if value is None:
        return None
    try:
        if json_type == "number":
            return float(value)
        if json_type == "integer":
            return int(value)
        if json_type == "string":
            return str(value)
        if json_type == "boolean":
            if isinstance(value, str):
                if value.strip().lower() in ("true", "1", "yes"):
                    return True
                if value.strip().lower() in ("false", "0", "no"):
                    return False
            return bool(value)
    except (TypeError, ValueError):
        return value
    return value


def coerce_to_schema(value: Any, schema: Any) -> Any:
    """Best-effort coercion of *value*'s fields towards *schema*'s types.

    Never raises: fields that fail to coerce are left as-is. This is a
    cheap pre-pass before the single allowed retry — e.g. turning a
    stringified ``"9.99"`` price into ``9.99`` — not a substitute for
    validation.
    """
    if isinstance(schema, dict) and isinstance(value, dict):
        properties = schema.get("properties", {}) or {}
        coerced = dict(value)
        for key, subschema in properties.items():
            if key not in coerced or not isinstance(subschema, dict):
                continue
            sub_value = coerced[key]
            sub_type = subschema.get("type")
            if sub_type == "object":
                coerced[key] = coerce_to_schema(sub_value, subschema)
            elif sub_type == "array" and isinstance(sub_value, list):
                item_schema = subschema.get("items")
                if isinstance(item_schema, dict):
                    coerced[key] = [coerce_to_schema(item, item_schema) for item in sub_value]
            else:
                coerced[key] = _coerce_leaf(sub_value, sub_type)
        return coerced

    if isinstance(schema, type):
        try:
            from pydantic import BaseModel
        except ImportError:  # pragma: no cover
            return value
        if issubclass(schema, BaseModel):
            try:
                # `exclude_unset=True` because a plain `model_dump()` emits EVERY
                # field, so a model default MATERIALISES as though the page had
                # supplied it. MEASURED: `coerce_to_schema({"name": "Widget A"},
                # Product)` returned `price: 0.0` -- a free product, invented.
                #
                # The caller makes that worse by design (sdk.py:4372): coercion
                # RESCUES a payload that already failed validation, so "required
                # field missing" became a defaulted value that then passed. Not
                # filling defaults drops that branch into the retry-then-honest-
                # partial path the same block already documents.
                #
                # Type coercion -- the reason this function exists, turning
                # "9.99" into 9.99 -- is unaffected: a field that WAS supplied is
                # set, so it survives. A page that genuinely says 0.0 is data and
                # is kept; only never-supplied fields disappear.
                return schema.model_validate(value).model_dump(exclude_unset=True)
            except Exception:
                return value

    return value


def map_json_to_schema(data: Any, schema: Any) -> Any:
    """Best-effort, LLM-free structural remap of *data* towards *schema*'s
    shape (Task 13's "map JSON to schema directly" step for the fetch
    ladder's discovered-API rung).

    Handles exactly one common real-world shape mismatch: a bare top-level
    JSON array when *schema* is an object with exactly one top-level
    ``"array"``-typed property (e.g. a schema shaped like
    ``{"products": [...]}`` against an API that returns the bare list
    directly) — wraps the list under that property name. Every other shape
    (an already-conformant dict, a schema this heuristic doesn't recognize,
    a non-dict schema) passes *data* through unchanged. This is a pure
    best-effort pre-pass, never a substitute for ``validate_against_schema``.
    """
    if not isinstance(schema, dict) or not isinstance(data, list):
        return data
    properties = schema.get("properties", {}) or {}
    array_props = [
        key for key, subschema in properties.items()
        if isinstance(subschema, dict) and subschema.get("type") == "array"
    ]
    if len(array_props) == 1:
        return {array_props[0]: data}
    return data


def should_retry(errors: List[str]) -> bool:
    """Return ``True`` iff *errors* indicates the single allowed retry is
    warranted (i.e. validation failed at all).

    Callers should only retry once regardless of what this returns on the
    second attempt — this helper just answers "did validation fail?"; it
    does not track attempt counts itself.
    """
    return bool(errors)
