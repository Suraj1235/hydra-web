"""Plan once for a node: shortlist, one model call, the check, one retry (§13.2, A1).

Why here: the harness, not the model, carries the task. It reads typed inputs
from the goal before the call, repairs and checks the reply, sends back one
precise rejection (widening the shortlist when the model asked for a command
that was not offered), and reports ``fallback`` for step-by-step planning when
the second program still fails. Every model call is counted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any, cast

from ..ports import (Clock, Event, EventSink, EventType, ModelProvider, ModelUsage, PlanFinding, PlanPreview,
                     PlanRequest, Retriever, SafetyPolicy, Shortlisted, SideEffectClassifier)
from ..schema import PERSON, Caller, Capability, ConstraintLedger, Grant, HydraError, call_bound, constants
from .check import CheckSettings
from .compiler import CheckedPlan, HydraPlanCompiler
from .decide_bridge import GoalFacts, GoalReader, read_goal
from .render import site_labels, tell_apart

REJECTION_MAX_FINDINGS = 6
# Model errors that mean "it answered, unusably": retried once like a failed check.
_UNUSABLE = frozenset({"model_output"})


@dataclass(frozen=True)
class PlanOutcome:
    checked: CheckedPlan
    inputs: GoalFacts
    shortlist: tuple[Shortlisted, ...]
    model_calls: int
    usage: ModelUsage
    attempts: tuple[str, ...] = ()  # the model's programs, for the trace
    rejections: tuple[str, ...] = ()

    @property
    def fallback(self) -> bool:
        """True: the spine plans this node step by step (SPN-11)."""

        return not self.checked.ok

    def preview(self, sites: Sequence[str] = ()) -> PlanPreview:
        program = self.checked.program if self.checked.ok else None
        return PlanPreview(program=program, model_calls_bound=self.checked.bound, pauses=self.checked.pauses,
                           sites=tuple(sites) or tuple(sorted({s.capability.site for s in self.shortlist})))


def _add(left: ModelUsage, right: ModelUsage) -> ModelUsage:
    return ModelUsage(left.input_tokens + right.input_tokens, left.cached_input_tokens + right.cached_input_tokens,
                      left.output_tokens + right.output_tokens, left.requests + right.requests,
                      left.wall_ms + right.wall_ms)


def rejection_text(previous: str, findings: Sequence[PlanFinding]) -> str:
    """The delta of the retry: the last program and exactly what is wrong with it."""

    lines = [f"- {f.path}: {f.message}" for f in findings[:REJECTION_MAX_FINDINGS]]
    shown = f"\nPrevious program:\n{previous.strip()[:1500]}" if previous.strip() else ""
    return (f"Your previous program was rejected.{shown}\nProblems:\n" + "\n".join(lines)
            + "\nWrite the whole corrected program, and nothing else: no explanation.")


class NodePlanner:
    def __init__(self, model: ModelProvider, retriever: Retriever, *, compiler: HydraPlanCompiler | None = None,
                 clock: Clock | None = None, events: EventSink | None = None,
                 policy: SafetyPolicy | None = None, classifier: SideEffectClassifier | None = None,
                 goal_reader: GoalReader = read_goal) -> None:
        self.model = model
        self.retriever = retriever
        self.compiler = compiler or HydraPlanCompiler()
        self.clock = clock
        self.events = events
        self.policy = policy
        self.classifier = classifier
        self.goal_reader = goal_reader

    def _today(self) -> date:
        now = self.clock.now() if self.clock else datetime.now(timezone.utc)
        return now.astimezone().date()

    async def plan(self, goal: str, *, sites: Sequence[str] = (), grant: Grant | None = None,
                   asked_by: Caller = PERSON, page_summary: str | None = None,
                   constraints: ConstraintLedger | None = None, today: date | None = None, read_only: bool = False,
                   confirm_reversible: bool = False, subnodes: frozenset[str] = frozenset(),
                   task: str | None = None, node: str | None = None,
                   include: Sequence[Capability] = (),
                   answer_fields: tuple[tuple[str, str], ...] = ()) -> PlanOutcome:
        today = today or self.compiler.today or self._today()
        inputs = self.goal_reader(goal, today)
        settings = CheckSettings(asked_by=asked_by, grant=grant, read_only=read_only,
                                 confirm_reversible=confirm_reversible, subnodes=subnodes, policy=self.policy,
                                 classifier=self.classifier)
        constraints = constraints or ConstraintLedger()
        found: dict[str, Any] = {"include": tuple(include)} if include else {}  # this run's discoveries
        shortlist = await self.retriever.shortlist(goal, sites=sites, grant=grant, limit=constants.SHORTLIST_SIZE,
                                                   **found)
        usage = ModelUsage(requests=0)
        labels = site_labels(goal, sites)
        attempts: list[str] = []
        rejections: list[str] = []
        rejection: str | None = None
        checked = CheckedPlan(None)
        for attempt in range(1 + constants.PLAN_RETRIES_PER_NODE):
            compiler = HydraPlanCompiler(settings=replace(settings, drop_unasked=attempt > 0), today=today)
            capabilities = tell_apart([s.capability for s in shortlist], labels)
            site = sites[0] if len(sites) == 1 else None
            request = PlanRequest(goal=goal, capabilities=capabilities, inputs=cast(Mapping[str, Any], inputs),
                                  page_summary=page_summary, constraints=constraints, rejection=rejection, site=site,
                                  answer_fields=answer_fields)
            program = ""
            try:
                reply = await self.model.plan(request)
            except HydraError as exc:
                if exc.code not in _UNUSABLE:
                    raise
                usage = _add(usage, getattr(exc, "usage", ModelUsage()))
                checked = CheckedPlan(None, (PlanFinding("program", exc.code, str(exc)),),
                                      bound=call_bound(0, 0, attempt))
            else:
                usage = _add(usage, reply.usage)
                program = reply.program
                checked = compiler.compile(program, shortlist=capabilities, inputs=inputs, repairs_used=attempt)
            attempts.append(program)
            await self._emit(checked, attempt, task, node, program)
            if checked.ok:
                break
            rejection = rejection_text(program, checked.findings)
            rejections.append(rejection)
            if any(f.code == "off_shortlist" for f in checked.findings):
                shortlist = await self.retriever.shortlist(goal, sites=sites, grant=grant,
                                                           limit=constants.SHORTLIST_WIDENED, **found)
        return PlanOutcome(checked, inputs, tuple(shortlist), len(attempts), usage, tuple(attempts),
                           tuple(rejections))

    async def _emit(self, checked: CheckedPlan, attempt: int, task: str | None, node: str | None,
                    program: str = "") -> None:
        if self.events is None:
            return
        at = self.clock.now() if self.clock else datetime.now(timezone.utc)
        if checked.ok:
            noun = "step" if checked.steps == 1 else "steps"
            line = f"plan: {checked.steps} {noun}, at most {checked.bound} model calls"
            event = Event(EventType.PLAN, at, task, node, line, {"repairs": list(checked.repairs),
                                                                 "bound": checked.bound})
        else:
            line = "the plan did not pass the check" + (", asking again" if attempt == 0 else "")
            event = Event(EventType.REJECTED, at, task, node, line,
                          {"findings": [f"{f.code} {f.path}: {f.message}"[:300] for f in checked.findings],
                           "program": program[:1500]})
        await self.events.emit(event)
