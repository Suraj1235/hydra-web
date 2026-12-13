"""THE 100 item 5 is ALREADY FIXED — refuted by measurement, kept as a guard.

The plan records: "`corrective_driver_turns` resets after **any** executed step
including a *failed* one (orchestrator.py:7256), so a driver alternating one
failing call with seven refusals never trips the ceiling."

Reading the source supports that: the reset sits at the turn loop's top level,
under no success check. MEASURED AT HEAD, it does not hold -- a driver
alternating a corrective turn with a FAILING call stops after 18 turns, while
the same shape with SUCCEEDING calls runs on:

    succeeds=False   turns=18   steps=9    stopped
    succeeds=True    turns=63   steps=30   ran to the policy's own limit

So a failed execution does NOT forgive the fumble, and there is nothing to fix.
Recorded here rather than in a commit message so the next reader measures before
rebuilding it. ⚠ The source READ was not enough; only running it settled this.

What is kept is the one property no existing test covered:
`test_corrective_turns_measure_consecutive_fumbles` guards a driver that NEVER
executes anything, and a driver whose executions all FAIL is a different case --
it does execute. That case must still terminate.
"""

from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = "read the page and report the price"


def _mounted() -> dict:
    return {
        "session_id": "s1",
        "tools": [
            {
                "name": "direct_fetch_data",
                "description": "reads the page",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
                "meta": {"action": "static_data_query"},
            }
        ],
        "capabilities": [],
        "browser_launched": False,
    }


def _orch_that_always_fails():
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())

    async def call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "failed", "success": False,
            "error": "the upstream refused this call",
        }

    orch.call_tool = call_tool
    return orch


@pytest.mark.asyncio
async def test_a_driver_whose_every_step_fails_still_terminates() -> None:
    """It EXECUTES, so the never-executes watchdog does not cover it. Without a
    terminal of its own such a run would thrash for the whole wall budget."""
    turns = {"n": 0}

    def policy(goal_, tools, history):
        turns["n"] += 1
        if turns["n"] > 60:
            return ("done", {"answer": "giving up"})
        if turns["n"] % 2 == 1:
            return ("no_such_tool_here", {})
        return ("direct_fetch_data", {"path": f"items.{turns['n']}.price"})

    result = await _orch_that_always_fails()._agent_loop(
        "s1", _mounted(), GOAL, 40, policy
    )

    assert turns["n"] < 60, (
        f"the driver spent {turns['n']} turns alternating a correction with a "
        "FAILING call and only stopped at the policy's own limit"
    )
    assert isinstance(result, dict) and result.get("status")
    assert result.get("stop_reason"), result
