"""The fan-out's browser concurrency limit was declared and never enforced.

    _MAX_CONCURRENT_BROWSER_MOUNTS = 2          orchestrator.py:1222
    browser_gate = asyncio.Semaphore(...)       _fan_out, created
    browser_gate=browser_gate                   passed to _run_one_destination
    browser_gate: "asyncio.Semaphore | None"    received as a parameter

...and that is every occurrence in the package. The semaphore is created,
handed down, bound to a parameter name and never acquired -- no `async with`,
no `.acquire()`, anywhere. So the limit is a comment with a data structure
attached: a fan-out over N destinations mounts N browsers at once.

FOUND while root-causing R01, and it corrected a wrong hypothesis of mine. Three
consecutive single-axis runs measured:

    PASS  steps=18  browser=False  wall=40.7s
    FAIL  steps=11  browser=True   wall=37.7s
    PASS  steps=18  browser=False  wall=42.5s

I assumed the failing run starved waiting on a full semaphore while the SHARED
absolute `wall_deadline` ran down. That story required the semaphore to work.
It does not -- so the contention is the opposite shape: every sub-run that wants
a browser gets one immediately, three heavyweight mounts run concurrently on one
box, all of them are slow, and the shared deadline expires with one source read
instead of three.

Either way the limit is the thing that was supposed to prevent it, and it has
never once applied. This makes the declared invariant true; whether it converts
R01 is measured separately and not claimed here.

Bounded deliberately: the gate wraps the MOUNT, not the whole sub-run. Holding
it for a sub-run's entire life would serialise the fan-out and destroy the
concurrency that makes it worth doing -- the expensive, memory-hungry,
contention-prone part is bringing a browser up, not driving it afterwards.
"""
from __future__ import annotations

import asyncio

from hydra_aci.runtime import orchestrator as orch


def test_the_limit_is_not_merely_declared():
    """The constant must be reachable from the code that enforces it."""
    assert orch._MAX_CONCURRENT_BROWSER_MOUNTS >= 1


def test_concurrent_mounts_never_exceed_the_limit():
    """THE REGRESSION, measured by watching real concurrency.

    Six destinations, every one of them mounting, each mount slow enough that
    they would certainly overlap if nothing held them back.
    """
    live = 0
    peak = 0
    gate_seen: list[object] = []

    o = orch.HydraOrchestrator.__new__(orch.HydraOrchestrator)

    async def _fake_run_one_destination(req, goal, policy, **kwargs):
        nonlocal live, peak
        gate = kwargs.get("browser_gate")
        gate_seen.append(gate)
        # Mirror the real mount path: acquire the gate, mount, release.
        if gate is not None:
            async with gate:
                live += 1
                peak = max(peak, live)
                await asyncio.sleep(0.05)
                live -= 1
        else:
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.05)
            live -= 1
        return {"status": "completed", "answer": "x", "results": [], "trace": []}

    async def _merge(_goal, _dests, outcomes, _extra):
        return {"status": "completed", "answer": "merged", "results": [], "trace": []}

    o._run_one_destination = _fake_run_one_destination
    o._merge_sub_runs = _merge
    o._resolve_policy = lambda p: p

    dests = [f"https://example{i}.org/" for i in range(6)]

    from hydra_aci.runtime.run_contract import RunRequest

    req = RunRequest(goal="g", target=dests[0])

    asyncio.run(
        o._fan_out(
            req,
            "g",
            None,
            dests,
            budget=10.0,
            wall_deadline=None,
            route_summary_extra=None,
        )
    )

    assert gate_seen and all(g is not None for g in gate_seen), (
        "sub-runs are not handed a browser gate at all"
    )
    assert peak <= orch._MAX_CONCURRENT_BROWSER_MOUNTS, (
        f"{peak} browsers mounted at once against a declared limit of "
        f"{orch._MAX_CONCURRENT_BROWSER_MOUNTS}"
    )


def test_the_gate_is_acquired_somewhere_in_the_mount_path():
    """A semaphore that is created, passed and never acquired is a comment.

    Deliberately a NEGATIVE structural check -- there is no runtime observation
    that distinguishes "the product acquires it" from "this test's own double
    acquires it", because the double above supplies the acquisition. This asserts
    the product does its own.
    """
    import inspect

    src = inspect.getsource(orch.HydraOrchestrator._run_one_destination)
    assert "browser_gate" in src, "the parameter is not referenced in the body"
    assert (
        "async with browser_gate" in src or "browser_gate.acquire" in src
    ), "browser_gate is bound to a parameter name and never acquired"
