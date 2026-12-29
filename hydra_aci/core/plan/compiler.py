"""The plan compiler: text to a checked, repaired, ordered program.

``parse`` and ``check`` implement :class:`~hydra_aci.core.ports.PlanCompiler`.
:meth:`HydraPlanCompiler.compile` is what the spine runs: the port's ``check``
returns only findings, so the repaired program (real ids, inserted pauses,
goal-sourced values, read order) can only come back from ``compile``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from ..ports import PlanFinding
from ..schema import (Caller, Capability, ForEachOp, HumanOp, IfOp, ObserveOp, CallOp, PauseReason, PlanOp,
                      PlanProgram, call_bound)
from .check import CheckSettings, Review, check_program
from .decide_bridge import GoalFacts
from .order import order_reads
from .parser import OpNote, ParsedPlan, PlanSyntaxError, parse_plan


@dataclass(frozen=True)
class CheckedPlan:
    """``program`` may run only when ``findings`` is empty."""

    program: PlanProgram | None
    findings: tuple[PlanFinding, ...] = ()
    repairs: tuple[str, ...] = ()
    pauses: tuple[PauseReason, ...] = ()
    weak: tuple[str, ...] = ()  # op paths whose postcondition is not exact
    likely_reread: tuple[str, ...] = ()
    steps: int = 0
    bound: int = 0
    question: str | None = None  # set when the program only asks the person

    @property
    def ok(self) -> bool:
        return self.program is not None and not self.findings


def count_steps(ops: Sequence[PlanOp]) -> int:
    """n of the call bound: calls, human steps and observes on the longest path."""

    total = 0
    for op in ops:
        if isinstance(op, (CallOp, HumanOp, ObserveOp)):
            total += 1
        elif isinstance(op, IfOp):
            total += max(count_steps(op.then), count_steps(op.otherwise))
        elif isinstance(op, ForEachOp):
            total += op.max * count_steps(op.body)
    return total


class HydraPlanCompiler:
    """The plan language and its check (``ports.PlanCompiler``)."""

    def __init__(self, *, settings: CheckSettings | None = None, today: date | None = None) -> None:
        self.settings = settings or CheckSettings()
        self.today = today

    def parse(self, text: str) -> PlanProgram:
        return parse_plan(text).program

    def check(self, program: PlanProgram, *, shortlist: Sequence[Capability], inputs: Mapping[str, Any],
              asked_by: Caller) -> list[PlanFinding]:
        """What stops this exact program from running; anything ``compile`` would repair counts.

        The port passes no grant, so for an outside caller the grant in the compiler's
        settings applies; without one, everything is refused.
        """

        review = check_program(self._reparsed(program), shortlist=shortlist, inputs=inputs,
                               settings=replace(self.settings, asked_by=asked_by), today=self.today)
        findings = list(review.findings)
        if not findings and review.program.ops != program.ops:
            changed = "; ".join(review.repairs) or "capability names are not yet resolved to ids"
            findings.append(PlanFinding(path="ops", code="needs_compile", message=changed))
        return findings

    def compile(self, text: str, *, shortlist: Sequence[Capability], inputs: GoalFacts | Mapping[str, Any],
                asked_by: Caller | None = None, settings: CheckSettings | None = None,
                repairs_used: int = 0) -> CheckedPlan:
        """Parse, check and repair; ``repairs_used`` is r in the bound n+2+e+r."""

        base = settings or self.settings
        if asked_by is not None:
            base = replace(base, asked_by=asked_by)
        try:
            parsed = parse_plan(text)
        except PlanSyntaxError as exc:
            return CheckedPlan(None, (PlanFinding(path="program", code="parse_error", message=str(exc)),),
                               bound=call_bound(0, 0, repairs_used))
        review: Review = check_program(parsed, shortlist=shortlist, inputs=inputs, settings=base, today=self.today)
        program: PlanProgram = review.program
        early: tuple[str, ...] = ()
        if not review.findings:
            program, early = order_reads(review.program, shortlist, review.after)
        steps = count_steps(program.ops)
        return CheckedPlan(program, review.findings, review.repairs, review.pauses, review.weak, early, steps,
                           call_bound(steps, 0, repairs_used), review.question)

    def _reparsed(self, program: PlanProgram) -> ParsedPlan:
        """Recover the names and annotations from the source, if it still matches."""

        if program.source:
            try:
                parsed = parse_plan(program.source)
            except PlanSyntaxError:
                pass
            else:
                if parsed.program.ops == program.ops:
                    return parsed
        return ParsedPlan(program, tuple(OpNote() for _ in program.walk()))
