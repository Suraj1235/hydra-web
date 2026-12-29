"""The base model and the JSON value types every schema type is built from.

Why these rules (§11 "each has a one-to-one JSON form"): a record that reads
back differently, or hashes differently on two hosts, breaks command ids,
signatures and the store. So models are frozen and refuse unknown fields,
free-form JSON is frozen and strict (I-JSON: finite numbers, string keys, safe
integers), timestamps are aware and normalised to UTC, and the canonical bytes
are RFC 8785.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from typing import Annotated, Any, Final, Self

import rfc8785
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, StringConstraints

from . import constants

SCHEMA_VERSION: Final = "3.0.0"
MAX_SAFE_INTEGER: Final = 2**53 - 1


class FrozenDict(dict[str, Any]):
    """A read-only ``dict`` that still dumps, copies, pickles and hashes.

    Why a ``dict`` subclass: the first Hydra froze JSON in a custom mapping,
    after which ``model_dump_json``, ``deepcopy`` and ``pickle`` all raised.
    """

    __slots__ = ()

    def _refuse(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("schema values are immutable; build a new record instead")

    __setitem__ = _refuse
    __delitem__ = _refuse
    __ior__ = _refuse
    clear = _refuse
    pop = _refuse
    popitem = _refuse
    setdefault = _refuse
    update = _refuse

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(tuple(sorted((k, _hashable(v)) for k, v in self.items())))

    def __reduce__(self) -> tuple[type[FrozenDict], tuple[dict[str, Any]]]:
        return (FrozenDict, (dict(self),))

    def __deepcopy__(self, memo: dict[int, Any]) -> FrozenDict:
        return FrozenDict({k: copy.deepcopy(v, memo) for k, v in self.items()})


def _hashable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return tuple(sorted((k, _hashable(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_hashable(v) for v in value)
    return value


def freeze_json(value: Any, *, max_depth: int = constants.JSON_MAX_DEPTH,
                max_nodes: int = constants.JSON_MAX_NODES) -> Any:
    """Validate one strict JSON value and return an immutable copy.

    Raises ``ValueError`` on non-string keys, non-finite numbers, integers
    outside ±(2**53-1) (they change in JavaScript and Kotlin consumers: send
    them as strings), lone surrogates, non-JSON types and size limits.
    """

    nodes = 0

    def visit(item: Any, depth: int) -> Any:
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes:
            raise ValueError(f"JSON value exceeds {max_nodes} nodes")
        if depth > max_depth:
            raise ValueError(f"JSON value is nested deeper than {max_depth}")
        if item is None or isinstance(item, bool):
            return item
        if isinstance(item, int):
            if abs(item) > MAX_SAFE_INTEGER:
                raise ValueError("integer exceeds the JSON safe range; use a string")
            return int(item)
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("JSON numbers must be finite")
            return float(item)
        if isinstance(item, str):
            item.encode("utf-8")  # refuses lone surrogates
            return str(item)
        if isinstance(item, Mapping):
            out: dict[str, Any] = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError("JSON object keys must be strings")
                out[str(key)] = visit(child, depth + 1)
            return FrozenDict(out)
        if isinstance(item, (list, tuple)):
            return tuple(visit(child, depth + 1) for child in item)
        raise ValueError(f"{type(item).__name__} is not a JSON value")

    return visit(value, 0)


def thaw_json(value: Any) -> Any:
    """Return plain ``dict``/``list`` data for a frozen JSON value."""

    if isinstance(value, Mapping):
        return {k: thaw_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json(v) for v in value]
    return value


def jsonable(value: Any) -> Any:
    """Make observed data storable: big integers become strings, NaN becomes None.

    Why: ids read from a site (64-bit order numbers) must not make evidence
    recording fail, and must not be silently rounded either.
    """

    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value) if abs(value) > MAX_SAFE_INTEGER else value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return str(value)


def json_shape(value: Any) -> tuple[int, int]:
    """Return ``(depth, nodes)`` of a JSON-like value without recursion."""

    depth = 0
    nodes = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        item, level = stack.pop()
        nodes += 1
        depth = max(depth, level)
        if nodes > constants.JSON_MAX_NODES:
            break
        if isinstance(item, Mapping):
            stack.extend((child, level + 1) for child in item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend((child, level + 1) for child in item)
    return depth, nodes


def canonical_json(value: Any) -> bytes:
    """RFC 8785 bytes of a model or JSON value: the one form that is hashed and signed."""

    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", by_alias=True)
    else:
        value = thaw_json(value)
    return rfc8785.dumps(value)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


Timestamp = Annotated[datetime, AfterValidator(_utc)]
"""An aware instant, stored in UTC so equal instants serialise identically."""

JsonValue = Annotated[Any, AfterValidator(freeze_json)]
"""Any strict JSON value, frozen on validation."""


def _freeze_object(value: Any) -> Any:
    frozen = freeze_json(value)
    if not isinstance(frozen, FrozenDict):
        raise ValueError("expected a JSON object")
    return frozen


JsonObject = Annotated[Any, BeforeValidator(lambda v: {} if v is None else v), AfterValidator(_freeze_object)]
"""A frozen JSON object (``None`` reads as ``{}``)."""

Id = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[^\s\x00-\x1f]+$")]
ShortText = Annotated[str, StringConstraints(max_length=2_000)]
NonEmpty = Annotated[str, StringConstraints(min_length=1, max_length=2_000)]
Text = Annotated[str, StringConstraints(max_length=65_536)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")]
"""A plan variable or workflow node name."""


class SchemaModel(BaseModel):
    """Frozen, closed base of every schema type."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_default=True,
        serialize_by_alias=True,
        validate_by_name=True,
        validate_by_alias=True,
        ser_json_timedelta="float",
    )

    def evolve(self, **changes: Any) -> Self:
        """Return a revalidated copy with ``changes`` applied.

        Why not ``model_copy(update=...)``: that skips validation, so a change
        could break an invariant such as "a pausing write names its pause".
        """

        data = {name: getattr(self, name) for name in type(self).model_fields}
        data.update(changes)
        return type(self).model_validate(data, by_name=True)

    def to_json(self) -> bytes:
        """Canonical JSON bytes (RFC 8785)."""

        return canonical_json(self)

    def to_dict(self) -> dict[str, Any]:
        """The JSON form as plain Python data."""

        return self.model_dump(mode="json", by_alias=True)


def iter_strings(value: Any, path: str = "$") -> Iterator[tuple[str, str]]:
    """Yield ``(path, string)`` for every string value in JSON-like data."""

    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, child in value.items():
            yield from iter_strings(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            yield from iter_strings(child, f"{path}[{index}]")
