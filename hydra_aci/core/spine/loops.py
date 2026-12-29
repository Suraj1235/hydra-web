"""The seven loops (§13.3, Table 25): how each is checked, when it gives up, where it goes.

Why as data: every node runs in exactly one loop, and a stalled or abandoned
node changes loop instead of retrying the one that failed. One table used by the
spine and by tests keeps the escalations from drifting apart.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from ..schema import Loop


@dataclass(frozen=True)
class LoopRule:
    model_calls: str
    verified_by: str
    abandoned_when: str
    escalates_to: tuple[Loop, ...]  # in order; none left means suspend for the person
    strikes: int  # the count of failures that abandons the loop


RULES: Final[Mapping[Loop, LoopRule]] = MappingProxyType({
    Loop.PROBE: LoopRule("0 to 1", "the source stamp on the value", "two empty or walled reads",
                         (Loop.EXPLORE,), 2),
    Loop.PROCEDURE: LoopRule("about 1 per task", "each command's postcondition",
                             "a feasibility check fails with no fallback", (Loop.REPAIR,), 1),
    Loop.EXPLORE: LoopRule("the explore budget", "the plan audit of what was found",
                           "the budget is spent or two probes are dead", (Loop.RESEARCH,), 2),
    Loop.RESEARCH: LoopRule("high, bounded", "agreement across sources, or two good probes",
                            "three sources disagree or the budget is spent", (), 3),
    Loop.NEGOTIATE: LoopRule("medium", "a re-read of the state after every turn",
                             "three submissions are rejected", (Loop.RESEARCH,), 3),
    Loop.REPAIR: LoopRule("low", "the command's own postcondition", "two repairs fail", (Loop.EXPLORE,), 2),
    Loop.BUILD: LoopRule("high", "a dry run in prepare mode, never committed", "the plan check rejects it", (), 1),
})


def next_loop(current: Loop, tried: Collection[Loop]) -> Loop | None:
    """Where ``current`` escalates, never to a loop already abandoned (SPN-24); None: suspend."""

    return next((target for target in RULES[current].escalates_to if target not in tried), None)
