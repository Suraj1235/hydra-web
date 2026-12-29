"""The task tree and the plan language's operations (§11.6, §13.6).

Why: the model writes a small program with no recursion, no code and bounded
loops, so it can be checked before anything runs. Values pass between nodes as
typed values with evidence ids, never as page text for the model to carry.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator

from . import constants
from .base import FrozenDict, Id, Identifier, NonEmpty, SchemaModel, ShortText
from .bindings import ArgMap, HumanStep
from .enums import Loop, NodeStatus, PauseReason
from .keys import CapabilityId
from .refs import ArgValue, GoalRef, VarRef
from .values import TypedValue


def call_bound(steps: int, extractor_reads: int = 0, repairs: int = 0) -> int:
    """Model calls a node may make: n + 2 + e + r (§13.6)."""

    return steps + 2 + extractor_reads + repairs


class Usage(SchemaModel):
    """What a node or run has spent. Waiting time never counts against wall time."""

    model_calls: Annotated[int, Field(ge=0)] = 0
    steps: Annotated[int, Field(ge=0)] = 0
    active_seconds: Annotated[float, Field(ge=0)] = 0.0
    waited_seconds: Annotated[float, Field(ge=0)] = 0.0


class Budget(SchemaModel):
    """A node's bounds (§13.6); a child's is carved from its parent's."""

    model_calls: Annotated[int, Field(ge=0)] | None = None  # the computed bound; None before planning
    wall_seconds: Annotated[float, Field(ge=0)] = constants.NODE_WALL_S
    steps: Annotated[int, Field(ge=0)] | None = None
    repair_calls_per_site: Annotated[int, Field(ge=0)] = constants.REPAIR_CALLS_PER_SITE_PER_NODE
    step_seconds: Annotated[float, Field(gt=0)] = constants.STEP_TIMEOUT_S

    def exhausted(self, usage: Usage) -> tuple[str, ...]:
        """Names of the budgets spent; an exhausted budget ends a node partial."""

        out = []
        if self.model_calls is not None and usage.model_calls >= self.model_calls:
            out.append("model_calls")
        if usage.active_seconds >= self.wall_seconds:
            out.append("wall_seconds")
        if self.steps is not None and usage.steps >= self.steps:
            out.append("steps")
        return tuple(out)

    def covers(self, child: Budget) -> bool:
        """A child never exceeds its parent."""

        def within(c: float | None, p: float | None) -> bool:
            return p is None or (c is not None and c <= p)

        return (within(child.model_calls, self.model_calls) and child.wall_seconds <= self.wall_seconds
                and within(child.steps, self.steps))


_COMPARE = {"eq", "ne", "lt", "le", "gt", "ge", "contains"}


class Predicate(SchemaModel):
    """A typed condition; there is no expression language to evaluate."""

    op: Literal["eq", "ne", "lt", "le", "gt", "ge", "contains", "empty", "not_empty", "and", "or", "not"]
    left: ArgValue | None = None
    right: ArgValue | None = None
    clauses: tuple[Predicate, ...] = ()

    @model_validator(mode="after")
    def _arity(self) -> Predicate:
        op = self.op
        ok = ((op in _COMPARE and self.left is not None and self.right is not None and not self.clauses)
              or (op in ("empty", "not_empty") and self.left is not None and self.right is None and not self.clauses)
              or (op in ("and", "or") and len(self.clauses) >= 2 and self.left is None and self.right is None)
              or (op == "not" and len(self.clauses) == 1 and self.left is None and self.right is None))
        if not ok:
            raise ValueError(f"wrong operands for {op}")
        return self


class ObserveKind(SchemaModel):
    """What an ``observe`` asks: a value of an expected type from the settled page or a result."""

    expect: NonEmpty  # type name, e.g. "Offer"
    of: VarRef | None = None
    also: tuple[VarRef, ...] = ()  # further lists a total adds up, or a choice picks from
    question: ShortText | None = None


_PLACEHOLDER = re.compile(r"\{\{|\}\}|\{([^{}]*)\}|[{}]")
_REF = re.compile(r"^([A-Za-z_]\w*)((?:\.[A-Za-z_]\w*|\[\d+\])*)$")


def template_refs(text: str) -> tuple[VarRef | GoalRef, ...]:
    """The references in an answer template: ``{best.price}``, ``{goal.city}``; ``{{`` is a brace."""

    refs: list[VarRef | GoalRef] = []
    for match in _PLACEHOLDER.finditer(text):
        if match.group() in ("{{", "}}"):
            continue
        inner = match.group(1)
        parsed = _REF.match(inner or "")
        if not parsed:
            raise ValueError(f"bad template placeholder {match.group()!r}")
        name, tail = parsed.groups()
        path = tuple(int(i) if i else n for n, i in re.findall(r"\.([A-Za-z_]\w*)|\[(\d+)\]", tail))
        if name == "goal" and path and isinstance(path[0], str):
            refs.append(GoalRef(key=".".join(map(str, path))))
        else:
            refs.append(VarRef(name=name, path=path))
    return tuple(refs)


class AnswerTemplate(SchemaModel):
    """``done``'s answer: the executor fills it from typed values with evidence ids."""

    text: ShortText

    @model_validator(mode="after")
    def _references_parse(self) -> AnswerTemplate:
        template_refs(self.text)
        return self

    def refs(self) -> tuple[VarRef | GoalRef, ...]:
        return template_refs(self.text)


class CallOp(SchemaModel):
    type: Literal["call"] = "call"
    cap: CapabilityId
    args: ArgMap = Field(default_factory=lambda: FrozenDict())
    bind: Identifier | None = None


class HumanOp(SchemaModel):
    type: Literal["human"] = "human"
    step: HumanStep
    bind: Identifier | None = None

    @model_validator(mode="after")
    def _no_driver_gestures(self) -> HumanOp:
        if self.step.verb.driver_only:
            raise ValueError("driver gestures are not plan operations")
        return self


class ObserveOp(SchemaModel):
    type: Literal["observe"] = "observe"
    question: ObserveKind
    bind: Identifier


class IfOp(SchemaModel):
    type: Literal["if"] = "if"
    cond: Predicate
    then: tuple[PlanOp, ...]
    otherwise: tuple[PlanOp, ...] = ()


class ForEachOp(SchemaModel):
    type: Literal["for_each"] = "for_each"
    over: VarRef
    item: Identifier
    body: Annotated[tuple[PlanOp, ...], Field(min_length=1)]
    max: Annotated[int, Field(ge=1, le=constants.FOREACH_MAX_ITERATIONS)]


class SubOp(SchemaModel):
    type: Literal["sub"] = "sub"
    node: Id


class PauseOp(SchemaModel):
    type: Literal["pause"] = "pause"
    reason: PauseReason


class DoneOp(SchemaModel):
    type: Literal["done"] = "done"
    answer: AnswerTemplate


PlanOp = Annotated[
    CallOp | HumanOp | ObserveOp | IfOp | ForEachOp | SubOp | PauseOp | DoneOp,
    Field(discriminator="type"),
]
IfOp.model_rebuild()
ForEachOp.model_rebuild()


class PlanProgram(SchemaModel):
    ops: Annotated[tuple[PlanOp, ...], Field(min_length=1)]
    source: ShortText | None = None  # the model's text, for the trace

    def walk(self) -> Iterator[tuple[str, PlanOp]]:
        """Yield ``(path, op)`` depth first, e.g. ``ops[1].then[0]``."""

        def visit(ops: tuple[PlanOp, ...], prefix: str, depth: int) -> Iterator[tuple[str, PlanOp]]:
            if depth > constants.PLAN_MAX_NESTING:
                raise ValueError("plan is nested too deeply")
            for index, op in enumerate(ops):
                path = f"{prefix}[{index}]"
                yield path, op
                if isinstance(op, IfOp):
                    yield from visit(op.then, f"{path}.then", depth + 1)
                    yield from visit(op.otherwise, f"{path}.otherwise", depth + 1)
                elif isinstance(op, ForEachOp):
                    yield from visit(op.body, f"{path}.body", depth + 1)

        yield from visit(self.ops, "ops", 1)

    @model_validator(mode="after")
    def _bounded(self) -> PlanProgram:
        if sum(1 for _ in self.walk()) > constants.PLAN_MAX_OPS:
            raise ValueError("plan has too many operations")
        return self

    def calls(self) -> tuple[CallOp, ...]:
        return tuple(op for _, op in self.walk() if isinstance(op, CallOp))


TypedMap = Annotated[dict[str, TypedValue], AfterValidator(FrozenDict)]


class TaskNode(SchemaModel):
    """§11.6 ``TaskNode``; ``loop`` is our addition (every node is in one loop, SPN-16)."""

    id: Id
    goal: ShortText
    inputs: TypedMap = Field(default_factory=lambda: FrozenDict())
    outputs: TypedMap = Field(default_factory=lambda: FrozenDict())
    status: NodeStatus = NodeStatus.PENDING
    plan: PlanProgram | None = None
    children: tuple[Id, ...] = ()
    evidence: tuple[Id, ...] = ()
    budget: Budget = Field(default_factory=lambda: Budget())
    loop: Loop = Loop.PROBE
