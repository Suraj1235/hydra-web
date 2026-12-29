"""The stall supervisor (§13.3.2, SPN-22/23): five signs, then another loop.

Why the thresholds read results, not just actions: a date picker's "next month"
or a "load more" button is pressed many times on purpose. A repeat counts only
when the same action brought the same result, and "no change" means the page,
the server's answer or what was learned stayed the same (the guard that keys on
actions alone aborts legitimate paging).
"""

from __future__ import annotations

from typing import Final

from ..schema import constants
from .interfaces import Meter

FEASIBILITY_FALL: Final = 0.1  # ours: a drop larger than this in the next command's score
BUDGET_LEAD: Final = 0.25  # ours: share of a budget spent ahead of the share of steps done

NO_CHANGE: Final = "no_change"
REPEATED_ACTION: Final = "repeated_action"
FEASIBILITY_FELL: Final = "feasibility_fell"
DEFERRALS: Final = "deferrals"
BUDGET_AHEAD: Final = "budget_ahead"

SIGN_LINES: Final = {
    NO_CHANGE: "nothing changed for three steps",
    REPEATED_ACTION: "the same action brought the same result again",
    FEASIBILITY_FELL: "the next command looks less possible than before",
    DEFERRALS: "three decisions in a row needed the model",
    BUDGET_AHEAD: "the budget is running out faster than the work gets done",
}


class LocalStallCounter:
    """The same counts as ``kernel.StallCounter``, for hosts without the kernel."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._unchanged = 0
        self._last: tuple[str, str] | None = None
        self._same = 0
        self._deferrals = 0
        self._scores: dict[str, float] = {}
        self._fell = False
        self._ahead = False

    def step(self, action: str, result: str, *, changed: bool) -> tuple[str, ...]:
        self._unchanged = 0 if changed else self._unchanged + 1
        self._same = self._same + 1 if (action, result) == self._last else 1
        self._last = (action, result)
        return self.signs()

    def deferral(self, deferred: bool) -> tuple[str, ...]:
        self._deferrals = self._deferrals + 1 if deferred else 0
        return self.signs()

    def feasibility(self, command: str, score: float) -> tuple[str, ...]:
        before = self._scores.get(command)
        self._fell = before is not None and score < before - FEASIBILITY_FALL
        self._scores[command] = score
        return self.signs()

    def progress(self, meter: Meter, *, done: int, planned: int) -> tuple[str, ...]:
        usage, budget = meter.usage, meter.budget
        spent = [usage.active_seconds / budget.wall_seconds if budget.wall_seconds else 1.0]
        if budget.model_calls:
            spent.append(usage.model_calls / budget.model_calls)
        if budget.steps:
            spent.append(usage.steps / budget.steps)
        self._ahead = planned > 0 and max(spent) - done / planned > BUDGET_LEAD
        return self.signs()

    def signs(self) -> tuple[str, ...]:
        found = []
        if self._unchanged >= constants.STALL_STEPS_WITHOUT_CHANGE:
            found.append(NO_CHANGE)
        if self._same >= constants.STALL_REPEATED_ACTIONS:
            found.append(REPEATED_ACTION)
        if self._fell:
            found.append(FEASIBILITY_FELL)
        if self._deferrals >= constants.STALL_DEFERRALS_IN_A_ROW:
            found.append(DEFERRALS)
        if self._ahead:
            found.append(BUDGET_AHEAD)
        return tuple(found)


def describe(signs: tuple[str, ...] | list[str]) -> str:
    return "; ".join(SIGN_LINES.get(str(s), str(s)) for s in signs)
