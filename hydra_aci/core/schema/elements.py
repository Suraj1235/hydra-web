"""Element descriptors and expectations (§11.4, §11.5, §14.5).

Why: ids name elements, not positions, and a step's success is stated in exact
parts that are checked without a model. An expectation with no exact part is
weak and counts as unsure (§13.5.11); ``text`` is for the model and is never
checked.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BeforeValidator, Field, PlainSerializer, StringConstraints, model_validator

from .base import FrozenDict, JsonValue, NonEmpty, SchemaModel, ShortText, canonical_json
from .enums import Strength
from .paths import JsonPath, UrlPattern
from .refs import ValueRef

AriaRole = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
RegionKey = Annotated[str, StringConstraints(min_length=1, max_length=512)]
VecRef = Annotated[str, StringConstraints(min_length=1, max_length=256)]
"""Id of a meaning vector held by the store."""


def _small_map(value: dict[str, str]) -> FrozenDict:
    if len(value) > 32 or any(len(k) > 64 or len(v) > 512 for k, v in value.items()):
        raise ValueError("attrs holds at most 32 short stable attributes")
    return FrozenDict(value)


SmallMap = Annotated[dict[str, str], AfterValidator(_small_map)]

# u64 goes over the wire as a decimal string: JavaScript and Kotlin round above 2**53.
U64 = Annotated[
    int,
    BeforeValidator(lambda v: int(v) if isinstance(v, str) and v.isdigit() else v),
    Field(ge=0, lt=2**64),
    PlainSerializer(str, return_type=str, when_used="json"),
]


def element_fingerprint(role: str, name: str | None, target: str | None, region: str | None,
                        row_key: str | None, attrs: dict[str, str] | None) -> int:
    """A stable 64-bit digest of the attributes that identify an element (not its path)."""

    payload = [role, name, target, region, row_key, dict(attrs or {})]
    return int.from_bytes(hashlib.sha256(canonical_json(payload)).digest()[:8], "big")


class ElementDescriptor(SchemaModel):
    """What makes an id name an element rather than a position (§11.5)."""

    role: AriaRole
    name: ShortText | None = None  # accessible name
    name_vec: VecRef | None = None
    target: UrlPattern | None = None  # link or form action
    region: RegionKey | None = None  # landmark, nearest heading
    row_key: ShortText | None = None  # title or id text of a repeated item
    attrs: SmallMap = Field(default_factory=lambda: FrozenDict())
    path: ShortText | None = None  # recorded CSS path, one signal among many
    near: tuple[ShortText, ...] = ()
    fingerprint: U64 = 0

    def evolve(self, **changes: Any) -> ElementDescriptor:
        identity = {"role", "name", "target", "region", "row_key", "attrs"}
        if identity & changes.keys() and "fingerprint" not in changes:
            changes["fingerprint"] = None  # recomputed below
        return super().evolve(**changes)

    @model_validator(mode="before")
    @classmethod
    def _fill_fingerprint(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("fingerprint") is None and "role" in data:
            data = {**data, "fingerprint": element_fingerprint(
                data["role"], data.get("name"), data.get("target"), data.get("region"),
                data.get("row_key"), data.get("attrs"))}
        return data


class PredicateOp(StrEnum):
    EQUALS = "equals"
    CONTAINS = "contains"
    MATCHES = "matches"  # regular expression
    ONE_OF = "one_of"
    EMPTY = "empty"
    NOT_EMPTY = "not_empty"


_NO_OPERAND = {PredicateOp.EMPTY, PredicateOp.NOT_EMPTY}


class ValuePredicate(SchemaModel):
    """A field holds a value: a constant, or the value of a parameter/variable."""

    op: PredicateOp = PredicateOp.EQUALS
    expected: JsonValue = None
    ref: ValueRef | None = None
    field: ElementDescriptor | None = None  # defaults to the expectation's element

    @model_validator(mode="after")
    def _operand(self) -> ValuePredicate:
        if self.op not in _NO_OPERAND and self.expected is None and self.ref is None:
            raise ValueError(f"{self.op} needs an expected value or a ref")
        return self


class ShapePredicate(SchemaModel):
    """A captured response's status and one field."""

    request: UrlPattern | None = None
    status: tuple[int, ...] = ()  # empty means any 2xx
    path: JsonPath | None = None
    predicate: ValuePredicate | None = None

    def status_ok(self, code: int) -> bool:
        return code in self.status if self.status else 200 <= code < 300

    @model_validator(mode="after")
    def _predicate_needs_path(self) -> ShapePredicate:
        if self.predicate is not None and self.path is None:
            raise ValueError("a response predicate needs the field's path")
        return self


class CountChange(SchemaModel):
    of: ElementDescriptor | None = None
    region: RegionKey | None = None
    change: Literal["increase", "decrease", "change"] = "change"
    by: Annotated[int, Field(ge=1)] | None = None

    @model_validator(mode="after")
    def _counts_something(self) -> CountChange:
        if self.of is None and self.region is None:
            raise ValueError("a count change names an element or a region")
        return self


_EXACT_PARTS = ("url", "element", "element_gone", "value", "response", "count", "region_text")


class Expectation(SchemaModel):
    """What success looks like. ``element_gone`` is our addition: §14.5's
    vocabulary has "element gone" and the doc's struct cannot say it."""

    url: UrlPattern | None = None
    element: ElementDescriptor | None = None
    element_gone: ElementDescriptor | None = None
    value: ValuePredicate | None = None
    response: ShapePredicate | None = None
    count: CountChange | None = None
    region_text: tuple[RegionKey, NonEmpty] | None = None
    strength: Strength = Strength.WEAK
    text: ShortText | None = None  # for the model; never checked

    @model_validator(mode="before")
    @classmethod
    def _default_strength(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("strength") is None:
            exact = any(data.get(part) is not None for part in _EXACT_PARTS)
            data = {**data, "strength": Strength.EXACT if exact else Strength.WEAK}
        return data

    @model_validator(mode="after")
    def _exact_needs_a_part(self) -> Expectation:
        if self.strength is Strength.EXACT and not self.exact_parts():
            raise ValueError("an expectation with no exact part is weak")
        return self

    def exact_parts(self) -> tuple[str, ...]:
        return tuple(part for part in _EXACT_PARTS if getattr(self, part) is not None)

    @property
    def is_exact(self) -> bool:
        return self.strength is Strength.EXACT


class ConditionKind(StrEnum):
    """Feasibility checks (§14.3) and verification checks (§14.5); our definition."""

    ELEMENT_RESOLVES = "element_resolves"
    PAGE_MATCHES = "page_matches"
    ENDPOINT_ANSWERS = "endpoint_answers"
    SIGNED_IN = "signed_in"
    SIDE_EFFECT_UNCHANGED = "side_effect_unchanged"
    EXPECT = "expect"


class Condition(SchemaModel):
    kind: ConditionKind
    expect: Expectation | None = None

    @model_validator(mode="after")
    def _has_what_it_checks(self) -> Condition:
        need = {
            ConditionKind.ELEMENT_RESOLVES: "element",
            ConditionKind.PAGE_MATCHES: "url",
            ConditionKind.ENDPOINT_ANSWERS: "response",
            ConditionKind.SIDE_EFFECT_UNCHANGED: "element",
        }.get(self.kind)
        if self.kind is ConditionKind.EXPECT and self.expect is None:
            raise ValueError("an expect condition needs an expectation")
        if need and (self.expect is None or getattr(self.expect, need) is None):
            raise ValueError(f"a {self.kind} condition needs expect.{need}")
        return self
