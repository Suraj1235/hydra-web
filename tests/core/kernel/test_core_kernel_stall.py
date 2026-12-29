"""The five stall signs (§13.3.2), and the task's scratch folder and rate-wait cap."""

from __future__ import annotations

import sys

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.kernel import (KernelRefused, NodeBudget, RateWaitTooLong, SqliteKernel, StallCounter, StallSign,
                                   rate_limit_action)
from hydra_aci.core.testing import FakeClock


def test_three_steps_without_change_are_a_stall() -> None:
    """SPN-22."""

    stall = StallCounter()
    assert stall.step("click:a", "r1", changed=False) == ()
    assert stall.step("click:b", "r2", changed=False) == ()
    assert stall.step("click:c", "r3", changed=False) == (StallSign.NO_CHANGE,)
    assert stall.step("click:d", "r4", changed=True) == ()


def test_the_same_action_with_the_same_result_is_a_stall() -> None:
    """SPN-22: a different result (page 2 after page 1) is progress."""

    stall = StallCounter()
    assert stall.step("next", "page 2", changed=True) == ()
    assert stall.step("next", "page 3", changed=True) == ()
    assert stall.step("next", "page 3", changed=True) == (StallSign.REPEATED_ACTION,)
    stall.reset()
    assert stall.signs() == ()


def test_three_deferrals_in_a_row_are_a_stall() -> None:
    """SPN-22."""

    stall = StallCounter()
    for deferred in (True, True, False, True, True):
        assert stall.deferral(deferred) == ()
    assert stall.deferral(True) == (StallSign.DEFERRALS,)


def test_a_falling_feasibility_of_the_same_command_is_a_stall() -> None:
    """SPN-22: another command's lower score is not a fall."""

    stall = StallCounter()
    assert stall.feasibility("search", 0.9) == ()
    assert stall.feasibility("book", 0.4) == ()
    assert stall.feasibility("search", 0.85) == ()  # within noise
    assert stall.feasibility("search", 0.5) == (StallSign.FEASIBILITY_FELL,)


def test_a_budget_burning_faster_than_progress_is_a_stall() -> None:
    """SPN-22: 60% of the calls for 20% of the steps."""

    clock = FakeClock()
    meter = NodeBudget("n", s.Budget(model_calls=5, wall_seconds=600), clock)
    stall = StallCounter()
    meter.charge_model_call("write")
    assert stall.progress(meter, done=1, planned=5) == ()
    meter.charge_model_call("write")
    meter.charge_model_call("write")
    assert stall.progress(meter, done=1, planned=5) == (StallSign.BUDGET_AHEAD,)
    assert stall.progress(meter, done=4, planned=5) == ()


@pytest.mark.asyncio
async def test_stall_counts_live_and_die_with_their_node(kernel: SqliteKernel) -> None:
    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.apply_node("t", "n", "ready")
    await kernel.apply_node("t", "n", "run")
    first = kernel.stall("t", "n")
    assert kernel.stall("t", "n") is first
    await kernel.apply_node("t", "n", "finish", to=s.NodeStatus.DONE)
    assert kernel.stall("t", "n") is not first
    other = kernel.stall("t", "m")
    await kernel.apply_task("t", "cancel")
    assert kernel.stall("t", "m") is not other


@pytest.mark.asyncio
async def test_each_task_has_a_private_folder_removed_when_it_ends(kernel: SqliteKernel) -> None:
    """SPN-128: one task never reads another's files; a path-like id stays inside."""

    await kernel.apply_task("../../t", "plan")
    await kernel.apply_task("../../t", "start")
    mine, other = kernel.scratch_dir("../../t"), kernel.scratch_dir("u")
    assert mine != other and mine.parent == kernel.scratch_root == other.parent
    if sys.platform != "win32":
        assert mine.stat().st_mode & 0o077 == 0
    (mine / "download.pdf").write_bytes(b"x")
    await kernel.apply_task("../../t", "finish", to=s.TaskState.PARTIAL)
    assert not mine.exists() and other.exists()
    with pytest.raises(KernelRefused, match="keeps no files"):
        kernel.scratch_dir("../../t")


@pytest.mark.asyncio
async def test_a_long_rate_wait_is_refused_without_taking_a_slot(kernel: SqliteKernel) -> None:
    """SPN-117: the caller suspends or queues instead of sleeping through it."""

    agent = s.IdentityMode.AGENT
    await kernel.rates.acquire("x.example", agent)
    kernel.rates.penalize("x.example", agent, 900)
    with pytest.raises(RateWaitTooLong) as refused:
        await kernel.rates.acquire("x.example", agent, max_wait_s=s.constants.RATE_SILENT_WAIT_ATTENDED_S)
    assert refused.value.seconds == pytest.approx(900)
    assert rate_limit_action(refused.value.seconds, attended=True, strikes=1) == "suspend"
    assert await kernel.rates.acquire("x.example", agent, max_wait_s=1_000) == pytest.approx(900)
    assert await kernel.rates.acquire("x.example", agent, max_wait_s=5) == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_recovery_removes_folders_a_dead_run_left_behind(kernel: SqliteKernel) -> None:
    """SPN-128: a crash between ending a task and removing its folder must not keep its files."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    left = kernel.scratch_dir("t")
    await kernel.apply_task("t", "cancel")
    left.mkdir()  # as if the process died before removing it
    running = kernel.scratch_dir("u")
    await kernel.recover()
    assert not left.exists() and running.exists()
