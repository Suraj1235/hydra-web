"""Repeating an identical correction eight times is not a correction.

LIVE (2026-08-03), captured history from the flask-releases scenario -- the same
shape killed 5 of 14 capability scenarios:

    0 read_web_page  success=True   url=github.com/pallets/flask/releases
    1 read_web_page  success=True   url=github.com/pallets/flask/releases
    2 read_web_page  synthetic=True  "You already ran 'read_web_page' twice ..."
    3 read_web_page  synthetic=True  "You already ran 'read_web_page' twice ..."
    4..9  the SAME refusal, verbatim, six more times
    -> stopped after 8 corrective driver turns with 2 successful tool steps

Eight LLM round-trips and eight turns of the caller's budget bought nothing. A
corrective note that did not change behaviour the first time will not change it
the eighth; the loop kept paying for the same message.

The wording made it worse: "use a DIFFERENT tool (e.g. read_web_page to read
another URL/source)" names, as its example of a different tool, the very tool it
is refusing.

So: the second time the same correction is ignored, escalate it into a concrete
one -- and if that is ignored too, stop burning turns. The existing
`_MAX_CORRECTIVE_DRIVER_TURNS` ceiling stays exactly where it is as the outer
backstop; this only stops the loop from spending its whole allowance restating
one sentence.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = "what was the very first version released"
URL = "https://github.com/pallets/flask/releases"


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


async def _stubborn_run(max_steps=26):
    """A driver that keeps proposing the identical read, exactly as observed."""
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())
    turns = {"n": 0}

    async def call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"data": "Flask 3.1.3 released. Flask 3.1.2 released."},
        }

    orch.call_tool = call_tool

    def policy(goal_, tools, history):
        # Exactly the live shape: the identical call, proposed again and again.
        turns["n"] += 1
        return ("read_web_page", {"url": URL})

    result = await orch._agent_loop("s1", _mounted("s1"), GOAL, max_steps, policy)
    return result, turns["n"], orch


def _refusals(result):
    return [
        e for e in (result.get("results") or [])
        if isinstance(e, dict) and e.get("synthetic") and e.get("error")
    ]


@pytest.mark.asyncio
async def test_the_same_correction_is_not_restated_over_and_over():
    result, turns, _ = await _stubborn_run()

    texts = [str(e["error"]) for e in _refusals(result)]
    identical = len(texts) - len(set(texts))
    assert identical <= 1, (
        f"the loop restated the same correction {identical + 1} times "
        f"across {turns} driver turns -- each one a paid round-trip that bought "
        "nothing"
    )


@pytest.mark.asyncio
async def test_an_ignored_correction_escalates_to_a_concrete_one():
    result, _, _ = await _stubborn_run()

    texts = [str(e["error"]) for e in _refusals(result)]
    assert len(texts) >= 2, "expected at least one escalation"
    assert texts[1] != texts[0], "the second correction is a verbatim repeat"


@pytest.mark.asyncio
async def test_a_stubborn_driver_stops_costing_turns():
    """It must terminate well inside the outer corrective ceiling."""
    result, turns, _ = await _stubborn_run()

    assert turns < orch_mod.RuntimeOrchestrator._MAX_CORRECTIVE_DRIVER_TURNS, (
        f"a driver repeating one refused call still spent {turns} turns"
    )
    assert isinstance(result, dict) and result.get("status")


@pytest.mark.asyncio
async def test_a_correction_the_driver_OBEYS_is_not_penalised():
    """Escalation must not punish a driver that changes course after one nudge."""
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())
    turns = {"n": 0}

    async def call_tool(session_id, tool_name, arguments):
        return {"step": 1, "tool": tool_name, "status": "completed", "success": True,
                "output": {"data": "Flask 0.1 released 2010-04-16"}}

    orch.call_tool = call_tool

    def policy(goal_, tools, history):
        turns["n"] += 1
        if turns["n"] <= 2:
            return ("read_web_page", {"url": URL})
        if turns["n"] == 3:
            return ("read_web_page", {"url": URL})          # refused once
        if turns["n"] == 4:
            return ("read_web_page", {"url": URL + "?page=7"})  # obeys
        return ("done", {"answer": "Flask 0.1, released 2010-04-16"})

    result = await orch._agent_loop("s2", _mounted("s2"), GOAL, 26, policy)

    assert result["status"] == "completed", (
        f"a driver that obeyed the correction was still stopped: {result['status']}"
    )
    assert "0.1" in (result.get("answer") or "")
