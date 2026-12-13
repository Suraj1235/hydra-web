"""A step that ran must appear in the trace, whatever shape its result had.

LIVE (2026-08-03), two capability scenarios and a direct diagnostic:

    status='budget_exhausted'  stop_reason='corrective_turn_budget_exhausted'
    steps = 5
    trace: 0 entries
    answer: 'The latest stable release for Node.js is "v26.5.1 ..." from nodejs.org'

Five tool steps executed, an answer was composed from what they read, and the
trace was EMPTY. `steps` counts `executed_tool_steps`; `trace` was only extended
when the result happened to carry its own `trace` list:

    if isinstance(last_result.get("trace"), list):
        trace.extend(last_result["trace"])

Those compact records are added by `call_tool` for REGISTRY tools. Tools
dispatched by a registry BYPASS -- `read_web_page` today, `navigate` and
`recompile_page` on the same path -- return no `trace` list at all, so they
execute, count against the budget, and leave no record anywhere.

The consequence is general and it compounds: every board artifact, every
`raw_trace`, every post-hoc diagnosis reads `trace`. A run whose work is
invisible cannot be debugged -- which is exactly why the driver fumbling eight
consecutive turns could not be diagnosed from the run itself.

The identical bug was already fixed for the pre-loop sweep, whose comment says
it outright: "Visibility must not depend on the result shape -- that dependency
is what kept this read out of every board artifact." The main loop kept the
dependency. Both now go through one helper rather than two copies of the rule.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = "what is the latest stable version"


def _mounted(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "tools": [
            {
                "name": "read_web_page",
                "description": "reads any url",
                "parameters": {"type": "object", "properties": {"url": {"type": "string"}}},
                "meta": {"action": "web_read", "always_available": True},
            }
        ],
        "capabilities": [],
        "browser_launched": False,
    }


def _orch(call_tool):
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())
    orch.call_tool = call_tool
    return orch


async def _run(orch, turns):
    """Drive the loop through `turns` tool calls, then done."""
    seen = {"n": 0}

    def policy(goal_, tools, history):
        seen["n"] += 1
        if seen["n"] > turns:
            return ("done", {"answer": "version 26.5.1"})
        return ("read_web_page", {"url": f"https://s{seen['n']}.example/x"})

    return await orch._agent_loop("s1", _mounted("s1"), GOAL, 12, policy)


@pytest.mark.asyncio
async def test_a_bypass_tool_with_no_trace_list_is_still_recorded():
    """The live shape: a direct executor dispatch returns no `trace` key."""
    async def call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"data": "the latest stable release is 26.5.1"},
        }

    result = await _run(_orch(call_tool), turns=3)

    assert result["steps"] == 3
    assert len(result["trace"]) == result["steps"], (
        f"{result['steps']} steps executed but the trace holds "
        f"{len(result['trace'])} -- work that ran is invisible to every consumer "
        "that reads the trace"
    )


@pytest.mark.asyncio
async def test_the_recorded_entry_names_the_tool_and_its_url():
    async def call_tool(session_id, tool_name, arguments):
        return {"step": 1, "tool": tool_name, "status": "completed", "success": True,
                "output": {"data": "x"}}

    result = await _run(_orch(call_tool), turns=1)

    entry = result["trace"][0]
    assert entry.get("tool") == "read_web_page"
    assert "s1.example" in str(entry.get("args") or entry)


@pytest.mark.asyncio
async def test_a_registry_tool_that_brings_its_own_trace_is_not_duplicated():
    """Registry tools already carry compact records -- keep them, do not double."""
    async def call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"data": "x"},
            "trace": [{"tool": tool_name, "action": "web_read", "status": "completed"}],
        }

    result = await _run(_orch(call_tool), turns=3)

    assert len(result["trace"]) == 3, (
        f"expected one record per step, got {len(result['trace'])} -- the "
        "result's own trace was both extended and synthesized"
    )


@pytest.mark.asyncio
async def test_a_failed_step_is_recorded_too():
    """A failure that consumed a step must be as visible as a success."""
    async def call_tool(session_id, tool_name, arguments):
        return {"step": 1, "tool": tool_name, "status": "failed", "success": False,
                "error": "HTTP 429"}

    result = await _run(_orch(call_tool), turns=2)

    assert len(result["trace"]) >= 2
    assert any(str(e.get("status")) == "failed" for e in result["trace"])
