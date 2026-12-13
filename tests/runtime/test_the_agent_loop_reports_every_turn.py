"""The agent loop tells an in-process observer what it is doing, turn by turn.

Every diagnosis in this project's history was a manual dig through a finished
`results.jsonl`: the loop kept `executed_tool_steps`, `corrective_driver_turns`
and its wall deadline entirely to itself until the run ended. In particular
`corrective_driver_turns` -- the budget that silently ends off-board runs with
`corrective_turn_budget_exhausted` -- has never been visible to anyone while a
run was alive.

The kernel's telemetry stream is NOT the hook: `HydraSessionRuntime.record_event`
consumes an events budget and raises when it is spent, so a per-turn event there
could end a run that was otherwise fine. This is a plain callback list on the
orchestrator: synchronous, never raises into the loop, one event at the top of
every turn (where `_publish_loop_progress` already publishes progress-so-far)
and one when the loop ends, carrying the terminal the result itself reports.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = "read the page and report the price"


def _mounted(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "tools": [
            {
                "name": "direct_fetch_data",
                "description": "reads the page",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                "meta": {"action": "static_data_query"},
            }
        ],
        "capabilities": [],
        "browser_launched": False,
    }


def _orch():
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())

    async def call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"data": f"price is INR {900 + len(str(arguments))}"},
        }

    orch.call_tool = call_tool
    return orch


@pytest.mark.asyncio
async def test_an_observer_sees_each_turn_and_the_terminal():
    turns = {"n": 0}

    def policy(goal_, tools, history):
        turns["n"] += 1
        if turns["n"] == 1:
            return ("no_such_tool_here", {})          # one corrective turn
        if turns["n"] == 2:
            return ("direct_fetch_data", {"path": "items.0.price"})
        return ("done", {"answer": "INR 927"})

    seen: list[dict] = []
    orch = _orch()
    orch.add_run_observer(seen.append)
    result = await orch._agent_loop("s1", _mounted("s1"), GOAL, 5, policy)

    assert seen, "no event reached the observer"
    assert all(e["event"] == "agent_loop_turn" for e in seen)
    assert seen[0]["phase"] == "turn"
    assert seen[0]["goal"] == GOAL
    assert seen[0]["max_steps"] == 5
    assert seen[0]["max_corrective_turns"] == orch_mod.RuntimeOrchestrator._MAX_CORRECTIVE_DRIVER_TURNS
    assert seen[0]["steps"] == 0 and seen[0]["corrective_turns"] == 0

    # The fumble was counted before the next turn started, and the executed
    # step is visible at the top of the turn after it ran.
    corrective = [e["corrective_turns"] for e in seen]
    steps = [e["steps"] for e in seen]
    assert max(corrective) >= 1, corrective
    assert max(steps) == 1, steps

    end = seen[-1]
    assert end["phase"] == "end"
    assert end["status"] == result["status"]
    assert end["stop_reason"] == result["stop_reason"]
    assert end["run_status"] == result["run_status"]
    assert end["steps"] == result["steps"]
    # The trace the observer holds IS the run's trace, not a summary of it.
    assert list(end["trace"]) == list(result["trace"])
    assert end["browser_launched"] is False
    assert end["wall_remaining_s"] is None  # no wall budget was set


@pytest.mark.asyncio
async def test_a_raising_observer_never_reaches_the_loop():
    def policy(goal_, tools, history):
        return ("done", {"answer": "INR 900"})

    def bad_observer(event):
        raise RuntimeError("observer bug")

    orch = _orch()
    orch.add_run_observer(bad_observer)
    result = await orch._agent_loop("s2", _mounted("s2"), GOAL, 3, policy)
    assert isinstance(result, dict) and result.get("status")


@pytest.mark.asyncio
async def test_a_removed_observer_hears_nothing_more():
    def policy(goal_, tools, history):
        return ("done", {"answer": "INR 900"})

    seen: list[dict] = []
    orch = _orch()
    orch.add_run_observer(seen.append)
    orch.remove_run_observer(seen.append)
    await orch._agent_loop("s3", _mounted("s3"), GOAL, 3, policy)
    assert seen == []


@pytest.mark.asyncio
async def test_a_wall_budget_is_reported_as_seconds_remaining():
    import time

    def policy(goal_, tools, history):
        return ("done", {"answer": "INR 900"})

    seen: list[dict] = []
    orch = _orch()
    orch.add_run_observer(seen.append)
    await orch._agent_loop(
        "s4", _mounted("s4"), GOAL, 3, policy, wall_deadline=time.monotonic() + 60.0
    )
    remaining = seen[0]["wall_remaining_s"]
    assert isinstance(remaining, float) and 0 < remaining <= 60.0
