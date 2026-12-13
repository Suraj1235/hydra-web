"""A driver that keeps making progress must not be killed by old fumbles.

`corrective_driver_turns` counts turns the driver spent being corrected instead
of acting (an unregistered tool name, a replayed mutation, a repeated read). It
is capped at `_MAX_CORRECTIVE_DRIVER_TURNS = 8`, and its own comment describes it
as "one global ceiling independent of their per-guard caps".

But it was initialised once and never reset, so it measured fumbles over the
WHOLE run rather than consecutive ones. On a long multi-step task -- exactly the
real-world shape, where a driver occasionally guesses a tool name wrong and then
recovers -- the eighth lifetime fumble ended a run that was progressing fine.
Contrast `consecutive_no_execution`, which resets on every executed step and is
what "the driver is stuck" actually means.

The runaway guard it exists for is unaffected: a driver that never executes
anything still trips the cap, because nothing ever resets it.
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
async def test_a_fumbling_but_progressing_driver_is_not_cut_off():
    """Typo a tool name every other turn while genuinely making progress."""
    turns = {"n": 0}

    def policy(goal_, tools, history):
        turns["n"] += 1
        if turns["n"] > 40:
            return ("done", {"answer": "INR 909"})
        if turns["n"] % 2 == 1:
            return ("no_such_tool_here", {})
        return ("direct_fetch_data", {"path": f"items.{turns['n']}.price"})

    orch = _orch()
    result = await orch._agent_loop("s1", _mounted("s1"), GOAL, 12, policy)

    assert result.get("stop_reason") != "corrective_turn_budget_exhausted", (
        f"a progressing driver was cut off after {len(result.get('trace') or [])} "
        "real steps because old, already-recovered fumbles never aged out"
    )


@pytest.mark.asyncio
async def test_a_driver_that_never_executes_anything_still_terminates():
    """The runaway guard must survive -- nothing resets it when nothing runs."""
    turns = {"n": 0}

    def policy(goal_, tools, history):
        turns["n"] += 1
        return ("no_such_tool_here", {})

    orch = _orch()
    result = await orch._agent_loop("s2", _mounted("s2"), GOAL, 200, policy)

    assert turns["n"] <= orch_mod.RuntimeOrchestrator._MAX_CORRECTIVE_DRIVER_TURNS + 2
    assert isinstance(result, dict) and result.get("status")
