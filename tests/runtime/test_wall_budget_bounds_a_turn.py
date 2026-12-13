"""The wall budget must bound the awaits INSIDE a turn, not just the gap between
turns (live C25 root cause).

`_agent_loop` checks `wall_deadline` at the top of each iteration and breaks with a
typed `wall_budget_exhausted` terminal, preserving whatever `history` holds. But
nothing bounds the awaits *within* a turn to the budget that remains, so a turn
that starts with 90s left can spend the driver's full `HYDRA_CLAUDE_TIMEOUT` (120s
by default) and blow straight past the deadline. `run()` also mounts BEFORE the
loop, so mount has already eaten part of the same budget.

LIVE C25 (eventbrite, keyless), second sample:
    genuine_pass=0  steps=0  wall=415.9
    evidence: "HARD TIMEOUT after 390s (Hydra's own wall budget did not stop it)"
The harness's outer `asyncio.wait_for` had to kill the run, and because the loop
never returned, every bit of progress was lost and it reported steps=0 -- exactly
the measurement blindness the wall budget was built to remove. The first sample of
the same class passed (`answered`/`synthesized`, 6 steps), so this is the difference
between a pass and a total loss on identical code.

The fix is not a new mechanism: it makes the EXISTING budget enforceable by
clamping each in-turn await to the time actually left, so the loop returns its own
typed terminal with partial progress instead of being killed from outside.
"""
from __future__ import annotations

import asyncio
import importlib

import pytest

from hydra_aci.sdk import HydraSDK


def _mounted(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "tools": [
            {
                "name": "read_thing",
                "description": "reads the thing",
                "parameters": {"type": "object", "properties": {}},
                "meta": {"action": "extract_content"},
            }
        ],
        "capabilities": [],
        "browser_launched": False,
    }


async def _drive(orch, session_id, mounted, goal, policy, wall_budget):
    return await orch._agent_loop(
        session_id,
        mounted,
        goal,
        8,
        policy,
        wall_deadline=__import__("time").monotonic() + wall_budget,
    )


@pytest.mark.asyncio
async def test_a_turn_cannot_outrun_the_remaining_wall_budget():
    """A driver call slower than the remaining budget must not be allowed to run to
    completion -- the loop has to give up on its OWN terms and hand back partial
    progress, well before an outer killer would fire."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = orchestrator_module.RuntimeOrchestrator(sdk)

    calls = {"n": 0}

    async def slow_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("read_thing", {})
        # Second turn: the driver wedges for far longer than the budget allows.
        await asyncio.sleep(60)
        return ("done", {"answer": "too late"})

    async def fake_call_tool(session_id, tool_name, arguments):
        return {
            "step": 1,
            "tool": tool_name,
            "status": "completed",
            "success": True,
            "output": {"content": "the thing says 42"},
        }

    orch.call_tool = fake_call_tool
    sdk.refresh_schemas = __import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock()

    try:
        # 2s of budget against a 60s driver stall. Bounded generously at 25s so a
        # PASS cannot be an artifact of the assertion timeout.
        result = await asyncio.wait_for(
            _drive(orch, "s-wall", _mounted("s-wall"), "what does the thing say?",
                   slow_policy, wall_budget=2.0),
            timeout=25.0,
        )
    except (asyncio.TimeoutError, TimeoutError):
        pytest.fail(
            "the loop never returned: a turn outran the wall budget, so an outer "
            "killer must fire and ALL partial progress is lost (live C25: steps=0)"
        )
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert result.get("status") == "wall_budget_exhausted", (
        f"expected the loop's own typed terminal, got {result.get('status')!r}"
    )
    # The first turn's real work must survive. Asserted on `steps` rather than
    # `trace`: this test stubs `call_tool`, which bypasses the trace builder, so an
    # empty trace here is a scaffold artifact. `steps` is what the live symptom
    # actually reported (C25: steps=0 with real work done) and what the board reads.
    assert result.get("steps", 0) >= 1, (
        f"partial progress was discarded: steps={result.get('steps')!r}"
    )
    assert calls["n"] == 2, (
        "the wedged second driver call must have been entered and then abandoned"
    )


# --- the clamp must be INERT when the budget is ample -----------------------
#
# The no-regression sweep after c6a4e00/4d0aabf was scoped by the READ GUARD's
# reachability ("18 of 28 board classes cannot fire it"). That argument does not
# transfer to this clamp, which wraps the driver await on EVERY class that carries a
# wall budget -- including the fast structured/read classes (C1-C9, C14) that finish
# in 1-2 steps well inside a 120-240s budget. Rather than assert the sweep covered
# them, pin the property the sweep actually needs: with time to spare, the clamp
# changes nothing at all.


@pytest.mark.asyncio
async def test_clamp_is_inert_when_the_budget_is_ample():
    """A fast read-shaped run must complete identically with a generous budget --
    no early termination, no wall_budget_exhausted, every step preserved."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = orchestrator_module.RuntimeOrchestrator(sdk)

    calls = {"n": 0}

    async def quick_policy(goal, tools, history):
        calls["n"] += 1
        # Real (small) latency on purpose. With an instant-returning stub this test
        # PASSED even against a deliberately over-eager clamp (timeout=0.001), i.e.
        # it looked like protection while detecting nothing. A driver call always
        # takes real time, so the stub must too.
        await asyncio.sleep(0.2)
        if calls["n"] <= 2:
            return ("read_thing", {})
        return ("done", {"answer": "the thing says 42"})

    async def fake_call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"content": "the thing says 42"},
        }

    orch.call_tool = fake_call_tool
    sdk.refresh_schemas = __import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock()

    try:
        result = await asyncio.wait_for(
            _drive(orch, "s-ample", _mounted("s-ample"), "what does the thing say?",
                   quick_policy, wall_budget=300.0),
            timeout=30.0,
        )
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert result.get("status") != "wall_budget_exhausted", (
        "the clamp terminated a run that had 300s of budget for sub-second work -- "
        "that would silently truncate every fast read class on the board"
    )
    assert calls["n"] >= 3, f"the run was cut short: only {calls['n']} driver calls"
    assert result.get("steps", 0) >= 2, f"steps lost: {result.get('steps')}"


@pytest.mark.asyncio
async def test_clamp_allows_a_call_that_fits_the_remaining_budget():
    """Boundary: a driver call slower than nothing-in-particular but comfortably
    inside what's left must NOT be cut. Guards against an off-by-one that would
    clamp to zero and fail every turn."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = orchestrator_module.RuntimeOrchestrator(sdk)

    calls = {"n": 0}

    async def slowish_policy(goal, tools, history):
        calls["n"] += 1
        await asyncio.sleep(0.5)          # real latency, far inside the budget
        if calls["n"] <= 2:
            return ("read_thing", {})
        return ("done", {"answer": "the thing says 42"})

    async def fake_call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"content": "the thing says 42"},
        }

    orch.call_tool = fake_call_tool
    sdk.refresh_schemas = __import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock()

    try:
        result = await asyncio.wait_for(
            _drive(orch, "s-fits", _mounted("s-fits"), "what does the thing say?",
                   slowish_policy, wall_budget=20.0),
            timeout=30.0,
        )
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert result.get("status") != "wall_budget_exhausted"
    assert calls["n"] >= 3, f"a call that fit the budget was clamped: {calls['n']} calls"
