"""`wall_budget_seconds` must bound the WHOLE run, not just the agent loop.

LIVE C17d (theguardian.com/email-newsletters), reproduced twice at 9c07ccf:
`steps=0, trace=[], wall=403.8s`, "HARD TIMEOUT after 390s (Hydra's own wall
budget did not stop it)" -- while the log shows TWO real compiles (47 and 63
tools). The run did real work and scored zero.

Root cause: run() measured the deadline AFTER mount, so the caller's total was
mount_duration + budget. On a heavy page mount is slow, the caller's own killer
fires first, the coroutine is cancelled, and every step already taken is
discarded -- the worst failure shape there is, real capability scored as nothing.

The original "measure after mount" rationale (a slow mount must not leave the
loop zero turns) is preserved by BOUNDING mount to a share of the budget instead
of excluding it: mount gets at most half, so the loop is always guaranteed the
rest, and the total honors what the caller asked for.
"""
from __future__ import annotations

import asyncio
import importlib
import time

import pytest

from hydra_aci.sdk import HydraSDK


def _orch(sdk):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(sdk)


def _req(**kw):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RunRequest(**kw)


async def _drive(orch, *, budget, mount_delay):
    """Run run() with a slow mount; return (elapsed, captured wall_deadline)."""
    captured = {}

    async def slow_mount(target, goal=None, probe=None, **kw):
        await asyncio.sleep(mount_delay)
        return {"session_id": "s1", "tools": [], "catalog_id": "c1"}

    async def fake_loop(session_id, mounted, goal, max_steps, policy, *, req, wall_deadline, **kwargs):
        captured["wall_deadline"] = wall_deadline
        captured["at_loop_start"] = time.monotonic()
        return {"status": "completed", "steps": 0, "trace": []}

    orch.mount = slow_mount
    orch._agent_loop = fake_loop

    t0 = time.monotonic()
    await orch.run(_req(target="https://example.test", goal="g", max_steps=3),
                   wall_budget_seconds=budget)
    captured["t0"] = t0
    return time.monotonic() - t0, captured


@pytest.mark.asyncio
async def test_wall_deadline_is_measured_from_the_start_of_the_run():
    """The caller asked for a total, not "a total plus however long mount takes"."""
    orch = _orch(HydraSDK())
    budget = 2.0
    _, captured = await _drive(orch, budget=budget, mount_delay=0.6)

    deadline = captured["wall_deadline"]
    assert deadline is not None
    total = deadline - captured["t0"]
    assert total <= budget + 0.25, (
        f"the run may overrun its {budget}s budget by the whole mount duration "
        f"(deadline is {total:.2f}s after the run started)"
    )


@pytest.mark.asyncio
async def test_a_slow_mount_still_leaves_the_loop_a_usable_share():
    """The original rationale must survive: mount cannot starve the loop."""
    orch = _orch(HydraSDK())
    budget = 2.0
    _, captured = await _drive(orch, budget=budget, mount_delay=0.8)

    deadline = captured["wall_deadline"]
    assert deadline is not None
    remaining = deadline - captured["at_loop_start"]
    assert remaining >= budget * 0.4, (
        f"a slow mount starved the loop: only {remaining:.2f}s left of {budget}s"
    )


@pytest.mark.asyncio
async def test_mount_is_bounded_by_the_caller_budget_not_only_by_its_own_watchdog():
    """A 240s mount watchdog is no help to a caller who asked for 20s."""
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "mount_timeout_seconds", 240.0)
    orch = _orch(sdk)

    entered = {"n": 0}

    async def hanging_mount(target, goal=None, probe=None, **kw):
        entered["n"] += 1
        await asyncio.sleep(3600)

    async def fake_loop(*a, **kw):
        return {"status": "completed", "steps": 0, "trace": []}

    orch.mount = hanging_mount
    orch._agent_loop = fake_loop

    t0 = time.monotonic()
    result = await asyncio.wait_for(
        orch.run(_req(target="https://example.test", goal="g", max_steps=3),
                 wall_budget_seconds=2.0),
        timeout=30.0,
    )
    elapsed = time.monotonic() - t0

    assert entered["n"] == 1
    assert elapsed < 10.0, f"mount ignored the caller's 2s budget ({elapsed:.1f}s)"
    assert isinstance(result, dict) and result.get("status"), "must be a typed result"
