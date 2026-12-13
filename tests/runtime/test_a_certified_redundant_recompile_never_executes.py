"""A recompile the loop CERTIFIES is useless must never execute, cap or no cap.

`_recompile_would_be_redundant` is not a heuristic and its docstring says so:
after a nav-class action the loop has already awaited `refresh_schemas(...)` and
re-surfaced the tool menu, so a `recompile_page` proposed next is "CERTAIN to
return what the driver was already handed -- so the threshold is one, and there
is no legitimate-repetition case to separate out."

It then contradicted itself on the last line:

    return refusals < self._MAX_REDUNDANT_RECOMPILE_REFUSALS   # the cap was 3

So after three refusals the predicate reports "not redundant" and the call it
just certified as useless EXECUTES, spending a step. The cap was a safety valve
against refusing forever, not a statement that the fourth one is useful.

MEASURED on board 19 (29 classes, claude-code driver, uncapped wall):

    9 refusals total -- 5 reached 1/3, 3 reached 2/3, exactly 1 reached 3/3

and the one class that exhausted the cap was C24, whose trace then shows FOUR
executed `recompile_page` steps (4, 8, 9, 14) inside a 22-step budget it failed
by. C24 completed in 19 steps on the board that passed it.

The valve is not needed, because a bounded one already exists and is better:
`_MAX_CORRECTIVE_DRIVER_TURNS = 8` ends the loop with `correction_budget_
exhausted`, and `corrective_driver_turns` RESETS after any successful step. So a
driver that adapts keeps its full step budget, and one that can only propose a
useless rebuild ends on a typed terminal instead of quietly burning the budget.

This makes the guard STRICTER, never weaker.
"""

from __future__ import annotations

import pytest

from hydra_aci.runtime.orchestrator import RuntimeOrchestrator


@pytest.fixture
def orch() -> RuntimeOrchestrator:
    return RuntimeOrchestrator.__new__(RuntimeOrchestrator)


def test_it_is_still_redundant_after_the_refusal_cap(orch) -> None:
    """THE DEFECT: refusal number four executed the certified-useless call."""
    over_cap = 4  # the old cap was 3
    assert orch._recompile_would_be_redundant(
        "recompile_page", refreshed=True, refusals=over_cap
    ) is True


@pytest.mark.parametrize("refusals", [0, 1, 2, 3, 7, 99])
def test_redundancy_does_not_depend_on_how_often_it_was_already_refused(orch, refusals) -> None:
    """Whether the menu is stale is a fact about the PAGE, not a tally."""
    assert orch._recompile_would_be_redundant(
        "recompile_page", refreshed=True, refusals=refusals
    ) is True


def test_a_stale_menu_is_still_real_work(orch) -> None:
    """The bound that must not move: when the loop's own refresh did NOT run,
    the driver's rebuild is genuine and goes through. C24's own step 7 is this
    case -- it follows `extract_content`, which is not nav-class."""
    for refusals in (0, 3, 99):
        assert orch._recompile_would_be_redundant(
            "recompile_page", refreshed=False, refusals=refusals
        ) is False


def test_other_actions_are_never_touched(orch) -> None:
    for action in ("click", "navigate", "type", "extract_content", "visual_mark"):
        assert orch._recompile_would_be_redundant(
            action, refreshed=True, refusals=0
        ) is False
