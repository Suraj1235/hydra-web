"""The seven loops' table (SPN-18) and the stall counts (SPN-22)."""

from __future__ import annotations

import pytest

from hydra_aci.core.schema import Budget, Loop
from hydra_aci.core.spine import RULES, LocalMeter, LocalStallCounter, next_loop
from hydra_aci.core.testing import FakeClock

TABLE = [
    (Loop.PROBE, 2, Loop.EXPLORE),
    (Loop.PROCEDURE, 1, Loop.REPAIR),
    (Loop.EXPLORE, 2, Loop.RESEARCH),
    (Loop.RESEARCH, 3, None),  # suspend
    (Loop.NEGOTIATE, 3, Loop.RESEARCH),
    (Loop.REPAIR, 2, Loop.EXPLORE),
    (Loop.BUILD, 1, None),  # suspend
]


@pytest.mark.parametrize(("loop", "strikes", "escalates"), TABLE)
def test_each_loop_gives_up_by_its_rule_and_escalates(loop: Loop, strikes: int, escalates: Loop | None) -> None:
    """SPN-18."""

    assert RULES[loop].strikes == strikes and RULES[loop].verified_by and RULES[loop].abandoned_when
    assert next_loop(loop, {loop}) == escalates


def test_an_abandoned_loop_is_never_escalated_back_into() -> None:
    """SPN-24."""

    assert next_loop(Loop.NEGOTIATE, {Loop.NEGOTIATE, Loop.RESEARCH}) is None
    assert set(RULES) == set(Loop)


def test_paging_with_a_new_result_each_time_is_not_a_stall() -> None:
    """A "next month" button pressed many times is progress while the page changes."""

    counts = LocalStallCounter()
    for month in range(5):
        assert counts.step("click:next-month", f"month-{month}", changed=True) == ()


@pytest.mark.parametrize(("run", "sign"), [
    (lambda c: [c.step(f"a{i}", f"r{i}", changed=False) for i in range(3)], "no_change"),
    (lambda c: [c.step("a", "r", changed=True) for _ in range(2)], "repeated_action"),
    (lambda c: [c.feasibility("search", 0.9), c.feasibility("search", 0.7)], "feasibility_fell"),
    (lambda c: [c.deferral(True) for _ in range(3)], "deferrals"),
])
def test_each_stall_sign_is_seen(run, sign: str) -> None:  # type: ignore[no-untyped-def]
    """SPN-22: one case per sign."""

    counts = LocalStallCounter()
    run(counts)
    assert sign in counts.signs()


def test_a_budget_burning_ahead_of_progress_is_a_stall() -> None:
    """SPN-22: the fifth sign."""

    clock = FakeClock()
    meter = LocalMeter("n", Budget(wall_seconds=100), clock)
    clock.advance(60)
    assert "budget_ahead" in LocalStallCounter().progress(meter, done=1, planned=4)


def test_waiting_is_not_node_time_and_a_child_never_outspends_its_parent() -> None:
    """SPN-75/SPN-25."""

    clock = FakeClock()
    parent = LocalMeter("p", Budget(wall_seconds=100, model_calls=3), clock)
    child = parent.carve("c", Budget(model_calls=10))
    parent.hold("pause")
    clock.advance(500)
    parent.unhold("pause")
    assert parent.remaining_seconds() == 100
    for index in range(3):
        child.charge_model_call("choose", step=index)
    from hydra_aci.core.schema import BudgetExhaustedError

    with pytest.raises(BudgetExhaustedError):
        child.charge_model_call("choose", step="x")
    assert parent.usage.model_calls == 3
