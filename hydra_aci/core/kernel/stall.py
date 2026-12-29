"""The five signs of a stalled node (§13.3.2, SPN-22).

Why counted here and acted on elsewhere: the supervisor in the spine moves a
stalled node to another loop instead of retrying the one that stalled; this only
counts, per node, so every loop is judged the same way. Where the doc leaves a
threshold unset ("a fall", "burning faster"), the value below is ours.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from ..schema import constants
from .budgets import NodeBudget

FEASIBILITY_FALL: Final = 0.1  # ours: a drop larger than this in the next command's score
BUDGET_LEAD: Final = 0.25  # ours: share of a budget spent ahead of the share of steps verified


class StallSign(StrEnum):
    NO_CHANGE = "no_change"  # no page or server change for three steps
    REPEATED_ACTION = "repeated_action"  # the same action again, with the same result
    FEASIBILITY_FELL = "feasibility_fell"  # the next command looks less possible than before
    DEFERRALS = "deferrals"  # three deferrals to the plugged model in a row
    BUDGET_AHEAD = "budget_ahead"  # spending faster than progressing


class StallCounter:
    """One node's counts; :meth:`reset` after the node changes loop."""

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

    def step(self, action: str, result: str, *, changed: bool) -> tuple[StallSign, ...]:
        """After a step: what was done, what came back, and whether page or server state changed.

        ``action`` and ``result`` are short digests; equal strings are "the same".
        """

        self._unchanged = 0 if changed else self._unchanged + 1
        self._same = self._same + 1 if (action, result) == self._last else 1
        self._last = (action, result)
        return self.signs()

    def deferral(self, deferred: bool) -> tuple[StallSign, ...]:
        """After each local decision: whether it was deferred to the plugged model."""

        self._deferrals = self._deferrals + 1 if deferred else 0
        return self.signs()

    def feasibility(self, command: str, score: float) -> tuple[StallSign, ...]:
        """The feasibility score of the next command, before it runs."""

        before = self._scores.get(command)
        self._fell = before is not None and score < before - FEASIBILITY_FALL
        self._scores[command] = score
        return self.signs()

    def progress(self, meter: NodeBudget, *, done: int, planned: int) -> tuple[StallSign, ...]:
        """Compare what the node has spent with how far its plan has got."""

        usage, budget = meter.usage, meter.budget
        spent = [usage.active_seconds / budget.wall_seconds if budget.wall_seconds else 1.0]
        if budget.model_calls:
            spent.append(usage.model_calls / budget.model_calls)
        if budget.steps:
            spent.append(usage.steps / budget.steps)
        self._ahead = planned > 0 and max(spent) - done / planned > BUDGET_LEAD
        return self.signs()

    def signs(self) -> tuple[StallSign, ...]:
        found = []
        if self._unchanged >= constants.STALL_STEPS_WITHOUT_CHANGE:
            found.append(StallSign.NO_CHANGE)
        if self._same >= constants.STALL_REPEATED_ACTIONS:
            found.append(StallSign.REPEATED_ACTION)
        if self._fell:
            found.append(StallSign.FEASIBILITY_FELL)
        if self._deferrals >= constants.STALL_DEFERRALS_IN_A_ROW:
            found.append(StallSign.DEFERRALS)
        if self._ahead:
            found.append(StallSign.BUDGET_AHEAD)
        return tuple(found)
