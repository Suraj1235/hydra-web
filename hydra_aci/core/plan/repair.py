"""Repair replies: one or two operations over the offered candidates (§20.3.1, SUR-19).

Why: a repair may change only how a step reaches its target. It names only the
candidates it was shown, at most two operations, and takes values by reference,
so it can neither invent a value nor change what a write sends.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from ..schema import ArgValue, GoalRef, VarRef, Verb
from .parser import PlanSyntaxError, _Cursor, _logical_lines, _Parser, _unquote

REPAIR_MAX_OPS: Final = 2
REPAIR_VERBS: Final = (Verb.CLICK, Verb.TYPE, Verb.CHOOSE, Verb.SCROLL, Verb.WAIT, Verb.BACK, Verb.READ)
_NEEDS_TARGET: Final = frozenset({Verb.CLICK, Verb.TYPE, Verb.CHOOSE, Verb.READ})
_NEEDS_VALUE: Final = frozenset({Verb.TYPE, Verb.CHOOSE})
_FORMS: Final = "click|read <id>, type|choose <id> <goal.name or result.path>, scroll, wait, back"


@dataclass(frozen=True)
class RepairStep:
    verb: Verb
    target: str | None = None  # a candidate id
    value: ArgValue | None = None  # a GoalRef or VarRef


@dataclass(frozen=True)
class RepairPlan:
    steps: tuple[RepairStep, ...] = ()
    question: str | None = None  # nothing offered can work; ask the person


def _candidate(text: str, candidates: Sequence[str]) -> str | None:
    """The id as written, or the 1-based number the prompt listed it under."""

    if text in candidates:
        return text
    if text.isdigit() and 1 <= int(text) <= len(candidates):
        return candidates[int(text) - 1]
    return None


def parse_repair(text: str, candidates: Sequence[str]) -> RepairPlan:
    """The operations, or :class:`PlanSyntaxError` naming what is wrong."""

    steps: list[RepairStep] = []
    for line in _logical_lines(text):
        cursor = _Cursor(line)
        word = cursor.next().text.lower()
        if word == "pause":
            cursor.accept("clarification")
            question = _unquote(cursor.next().text) if cursor.peek_kind() == "string" else ""
            cursor.finish()
            if steps or not question:
                raise PlanSyntaxError(line.number, 'write only: pause clarification "<what is missing>"')
            return RepairPlan(question=question)
        try:
            verb = Verb(word)
        except ValueError:
            raise PlanSyntaxError(line.number, f"unknown operation {word!r}; use {_FORMS}") from None
        if verb not in REPAIR_VERBS:
            raise PlanSyntaxError(line.number, f"{word!r} is not a repair operation; use {_FORMS}")
        target = None
        if verb in _NEEDS_TARGET:
            written = cursor.next().text
            target = _candidate(written, candidates)
            if target is None:
                listed = ", ".join(candidates) or "none"
                raise PlanSyntaxError(line.number, f"{written!r} is not a candidate; the candidates are: {listed}")
        value: ArgValue | None = None
        if verb in _NEEDS_VALUE:
            cursor.accept("value")
            cursor.accept("=")
            parsed, _ = _Parser([]).value(cursor)
            if not isinstance(parsed, (GoalRef, VarRef)):
                raise PlanSyntaxError(line.number, "a repair takes values by reference: goal.<name> or a result path")
            value = parsed
        cursor.finish()
        steps.append(RepairStep(verb, target, value))
        if len(steps) > REPAIR_MAX_OPS:
            raise PlanSyntaxError(line.number, f"a repair is at most {REPAIR_MAX_OPS} operations")
    if not steps:
        raise PlanSyntaxError(0, f"no operation; use {_FORMS}")
    return RepairPlan(tuple(steps))
