"""Plan once per node, under one call bound for the run (§13.2, §13.5.11).

Why one place: the first plan and every later one (promotion, a re-plan after the
person's words or after an escalation) must be counted the same way: n is every
plan and lane step, a later plan's calls are repairs (r), and each later plan is
its own node so "one plan call and one retry per node" still holds.
"""

from __future__ import annotations

from typing import Any

from ..ports import EventType
from ..schema import site_key
from .context import emit
from .interfaces import Meter, PlanResult, SpineDeps
from .state import RunState

PLANNED = "planned"


def bound_run(state: RunState, *, upcoming: int = 0) -> None:
    """calls <= n + 2 + e + r over the whole run; ``upcoming`` counts the step about to be chosen."""

    state.meter.set_call_bound(state.plan_steps + state.lane_steps + upcoming, extractor_reads=state.extracts,
                               repairs=state.repairs)


def _sites(state: RunState) -> list[str]:
    """The start site and the other sites the goal names."""

    return list(dict.fromkeys([*([state.site] if state.site else []), *(site_key(u) for u in state.others)]))


async def plan_once(deps: SpineDeps, state: RunState, why: str,
                    page_summary: str | None = None) -> tuple[str, Meter, PlanResult]:
    """The planner's one call (and the check's one retry), on the root or a new child node."""

    later = state.journal.get(PLANNED) is not None
    node = state.root
    if later:
        node = await state.tree.add(why, parent=state.root)
        await state.tree.start(node)
    found = [state.commands[i] for i in sorted(state.found_now) if i in state.commands]  # usable this run only
    this_run: dict[str, Any] = {"include": found} if found else {}
    outcome = await deps.planner.plan(
        state.goal, sites=_sites(state), asked_by=state.options.asked_by,
        **this_run,
        page_summary=page_summary, constraints=state.constraints, read_only=state.options.read_only,
        confirm_reversible=state.options.show_plan_before_write or state.dry_run, task=state.task.id, node=node,
        answer_fields=state.options.answer_fields)
    state.journal.record(PLANNED, node=node)
    state.add_usage(outcome.usage)
    meter = state.meter
    if later:
        state.repairs += outcome.model_calls
        bound_run(state)
        meter = state.meter.carve(node)
    else:
        state.repairs += max(0, outcome.model_calls - 1)
    for _ in range(outcome.model_calls):
        meter.charge_model_call("plan")
    checked = outcome.checked
    if checked.ok and not checked.question and checked.program is not None:
        state.plan_steps += checked.steps
        bound_run(state)
        await state.tree.set(node, plan=checked.program)
        limit = state.meter.budget.model_calls
        noun = "step" if checked.steps == 1 else "steps"  # the same line as the planner's, shown once
        await emit(deps, state, EventType.PLAN, f"plan: {checked.steps} {noun}, at most {limit} model calls",
                   node=node, bound=limit)
    return node, meter, outcome
