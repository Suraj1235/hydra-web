"""Per-node budgets and the one deadline each timeout derives from (§13.6)."""

from __future__ import annotations

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.kernel import NodeBudget, SqliteKernel
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import FakeClock


def test_waiting_and_pauses_do_not_spend_wall_time() -> None:
    """SPN-90: waiting and suspension never count; the wait is reported."""

    clock = FakeClock()
    node = NodeBudget("n", s.Budget(wall_seconds=600), clock)
    clock.advance(100)
    node.hold("lease")
    node.hold("person")
    clock.advance(1_000)
    node.unhold("lease")
    clock.advance(1_000)
    node.unhold("person")
    clock.advance(10)
    usage = node.usage
    assert (usage.active_seconds, usage.waited_seconds) == (110, 2_000)
    assert node.remaining_seconds() == 490
    assert node.deadline() == clock.monotonic() + 490


def test_every_timeout_shrinks_with_the_node() -> None:
    """One deadline source: step, settle and wall waits never outlast the node."""

    clock = FakeClock()
    node = NodeBudget("n", s.Budget(wall_seconds=100), clock)
    assert node.timeout() == s.constants.STEP_TIMEOUT_S
    assert node.timeout(s.constants.SETTLE_BUDGET_S) == 3
    clock.advance(98)
    assert node.timeout() == 2 and node.timeout(s.constants.WALL_HANDLING_S) == 2
    clock.advance(2)
    with pytest.raises(s.BudgetExhaustedError) as spent:
        node.timeout()
    assert spent.value.field == "wall_seconds" and node.exhausted() == ("wall_seconds",)


def test_model_calls_stop_at_the_bound_n_plus_2_plus_e_plus_r() -> None:
    """SPN-72, SPN-74: enforced, not only reported."""

    node = NodeBudget("n", s.Budget(), FakeClock())
    assert node.set_call_bound(steps=2, extractor_reads=1) == 5
    node.charge_model_call("plan")
    node.charge_model_call("plan")  # the one retry after a failed check
    with pytest.raises(s.BudgetExhaustedError, match="plan"):
        node.charge_model_call("plan")
    node.charge_model_call("choose", step=1)
    with pytest.raises(s.BudgetExhaustedError, match="per step"):
        node.charge_model_call("check", step=1)
    node.charge_model_call("extract")
    node.charge_model_call("write")
    with pytest.raises(s.BudgetExhaustedError) as spent:
        node.charge_model_call("write")
    assert spent.value.field == "model_calls" and node.usage.model_calls == 5
    assert node.exhausted() == ("model_calls",)


def test_four_repairs_per_site_per_node() -> None:
    """SPN-71: no site can spend another's repairs."""

    node = NodeBudget("n", s.Budget(), FakeClock())
    for _ in range(s.constants.REPAIR_CALLS_PER_SITE_PER_NODE):
        node.charge_model_call("repair", site="a.example")
    with pytest.raises(s.BudgetExhaustedError, match="a.example"):
        node.charge_model_call("repair", site="a.example")
    node.charge_model_call("repair", site="b.example")
    with pytest.raises(ValueError):
        node.charge_model_call("repair")


def test_a_child_is_carved_from_its_parent_and_never_outspends_it() -> None:
    """SPN-06, SPN-25."""

    clock = FakeClock()
    root = NodeBudget("t", s.Budget(wall_seconds=100, model_calls=4, steps=3), clock)
    clock.advance(40)
    child = root.carve("n", s.Budget(wall_seconds=600, model_calls=10))
    assert root.budget.covers(child.budget)
    assert (child.budget.wall_seconds, child.budget.model_calls, child.budget.steps) == (60, 4, 3)
    child.charge_model_call("write")
    child.charge_step()
    assert root.usage.model_calls == 1 and root.usage.steps == 1
    for _ in range(3):
        root.charge_model_call("write")
    with pytest.raises(s.BudgetExhaustedError):
        child.charge_model_call("write")
    child.charge_step()
    child.charge_step()
    with pytest.raises(s.BudgetExhaustedError, match="step bound"):
        child.charge_step()
    assert set(child.exhausted()) == {"model_calls", "steps"}


def test_a_parent_waits_only_while_all_its_children_wait() -> None:
    """A join's time is the parent's while any child works."""

    clock = FakeClock()
    root = NodeBudget("t", s.Budget(), clock)
    first, second = root.carve("a"), root.carve("b")
    first.hold("lease")
    clock.advance(10)
    second.hold("rate")
    clock.advance(20)
    first.unhold("lease")
    clock.advance(5)
    second.close()
    first.close()
    assert (root.usage.active_seconds, root.usage.waited_seconds) == (15, 20)


@pytest.mark.asyncio
async def test_the_kernel_holds_a_nodes_clock_while_its_state_waits(kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-90: states drive the meters, so no caller can forget to stop the clock."""

    root = kernel.task_meter("t", nodes=3)
    assert root.budget.wall_seconds == 3 * s.constants.NODE_WALL_S
    node = kernel.node_meter("t", "n")
    assert kernel.node_meter("t", "n") is node
    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.apply_node("t", "n", "ready")
    await kernel.apply_node("t", "n", "run")
    for enter, leave in (("wait", "resume"), ("pause", "resume")):
        await kernel.apply_node("t", "n", enter)
        clock.advance(50)
        await kernel.apply_node("t", "n", leave)
    await kernel.apply_task("t", "suspend")
    clock.advance(3_600)
    await kernel.apply_task("t", "resume")
    clock.advance(1)
    assert node.usage.active_seconds == 1 and node.usage.waited_seconds == 3_700
    await kernel.apply_node("t", "n", "finish", to=s.NodeStatus.DONE)
    clock.advance(10)
    assert node.usage.active_seconds == 1
    assert kernel.node_meter("t", "n") is not node  # a finished node's meter is dropped


@pytest.mark.asyncio
async def test_a_restart_keeps_only_what_was_left(store: SqliteStore, clock: FakeClock) -> None:
    """EXE-132, SPN-123: calls, steps, repairs and wall time spent survive; waiting does not count."""

    kernel = SqliteKernel(store)
    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.apply_node("t", "n", "ready")
    await kernel.apply_node("t", "n", "run")
    kernel.task_meter("t", nodes=2)
    node = kernel.node_meter("t", "n")
    node.set_call_bound(steps=3)
    node.charge_model_call("plan")
    node.charge_model_call("choose", step=1)
    node.charge_model_call("repair", site="a.example")
    node.charge_step()
    clock.advance(100)
    await kernel.apply_node("t", "n", "wait")
    clock.advance(1_000)

    restarted = SqliteKernel(store)
    again = restarted.node_meter("t", "n")
    usage = again.usage
    assert (usage.model_calls, usage.steps, usage.active_seconds, usage.waited_seconds) == (3, 1, 100, 0)
    assert again.held  # still waiting, as its node says
    assert again.budget.model_calls == 5 and again.remaining_seconds() == 500
    with pytest.raises(s.BudgetExhaustedError, match="per step"):
        again.charge_model_call("check", step=1)
    again.charge_model_call("plan")
    with pytest.raises(s.BudgetExhaustedError, match="plan"):
        again.charge_model_call("plan")
    again.charge_model_call("write")
    with pytest.raises(s.BudgetExhaustedError, match="model-call bound"):
        again.charge_model_call("write")
    root = restarted.task_meter("t")
    assert root.usage.model_calls == 5 and root.budget.wall_seconds == 2 * s.constants.NODE_WALL_S


def test_nested_loops_of_one_node_share_its_per_node_bounds() -> None:
    """SPN-71: a repair loop opened inside a node cannot spend four more repairs."""

    node = NodeBudget("n", s.Budget(), FakeClock())
    for _ in range(3):
        node.charge_model_call("repair", site="a.example")
    nested = node.carve("n")
    nested.charge_model_call("repair", site="a.example")
    for meter in (nested, node):
        with pytest.raises(s.BudgetExhaustedError, match="repairs"):
            meter.charge_model_call("repair", site="a.example")
    node.carve("child-node").charge_model_call("repair", site="a.example")  # its own node, its own four


@pytest.mark.asyncio
async def test_the_task_budget_grows_with_the_plan(kernel: SqliteKernel) -> None:
    """§13.6: task wall time is node wall times the number of nodes."""

    assert kernel.task_meter("t").budget.wall_seconds == s.constants.NODE_WALL_S
    assert kernel.task_meter("t", nodes=4).budget.wall_seconds == 4 * s.constants.NODE_WALL_S
    assert kernel.task_meter("t").budget.wall_seconds == 4 * s.constants.NODE_WALL_S
