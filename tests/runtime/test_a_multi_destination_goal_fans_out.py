"""A goal needing several sources runs several isolated sub-runs, then merges.

LIVE, capability axis R01: "the latest stable versions of Python, Node.js and Go,
each from that project's own website". The resolver picks the right three
destinations and the pre-loop sweep FETCHES all three --

    proactive multi-source read: fetching https://devguide.python.org/versions/
    proactive multi-source read: fetching https://go.dev/doc/devel/release

-- and the answer still covers one project. Not a retrieval failure. Every defect
under it is a symptom of N independent sub-tasks sharing ONE context and ONE
budget:

  * 9 evidence blocks fair-shared into a 12,000-char window -> ~1,300 chars each,
    which is nav chrome, not the version;
  * one page read three times took three of those shares;
  * a three-part question answered all-or-nothing;
  * the driver drifting to nodejs.org/about/partners and versionlog.com/nextjs,
    because one loop with one goal has nothing scoping it to "find Node's version".

Three isolated sub-runs -- own mount, own step budget, own full evidence window --
make all four structurally impossible.

Bounds this pins, each for a measured reason:
  * ONE session per sub-run, one shared SDK (shared archive/ladder/rate-limiter).
  * A FRESH policy per sub-run: `_agent_loop`'s finally calls `policy.aclose()`,
    so a shared policy would have the first finisher kill the keyless claude-code
    subprocess for every other sub-run -- and sub-runs of one fan-out share a goal
    string, colliding on `LLMPolicy._steered_uncovered[goal]`.
  * Concurrent BROWSER-launching mounts capped at 2: parallel browser launches are
    measured to exhaust process creation on this box, and there is no admission
    control anywhere else in the codebase.
  * A single-destination goal keeps the one-mount path byte-for-byte.
"""
from __future__ import annotations

import asyncio
import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

MULTI_GOAL = (
    "what are the latest stable versions of Python, Node.js and Go right now? "
    "Get each one from that project's own website and tell me which site you read "
    "each from."
)
SINGLE_GOAL = "what does HTTP status 418 mean"


def _make(sdk):
    orch = orch_mod.RuntimeOrchestrator(sdk)
    orch.close = AsyncMock(return_value={"status": "closed"})
    return orch


def _candidates(*hosts):
    from hydra_aci.runtime import search_backends as sb
    from hydra_aci.runtime.target_resolver import parse_goal

    parse = parse_goal(MULTI_GOAL)
    return tuple(
        sb._well_known_candidate(
            {"url": f"https://{h}/x", "title": f"{h} version release",
             "snippet": "", "keywords": ()},
            parse, 1.0 + i,
        )
        for i, h in enumerate(hosts)
    )


# --- the gate ---------------------------------------------------------------

def test_a_multi_destination_goal_fans_out_to_every_destination():
    picked = orch_mod._fanout_destinations(
        MULTI_GOAL, _candidates("python.org", "nodejs.org", "go.dev")
    )
    assert len(picked) == 3, (
        "the resolver found three destinations for a goal that names three "
        f"projects and only {len(picked)} would be run"
    )


def test_a_single_destination_goal_does_not_fan_out():
    """The one-mount path must stay exactly as it was."""
    single = _candidates("python.org")
    assert orch_mod._fanout_destinations(MULTI_GOAL, single[0]) == []
    assert orch_mod._fanout_destinations(MULTI_GOAL, single) == []


def test_a_goal_that_wants_one_source_does_not_fan_out():
    """Several destinations are carried for RECOVERY on every run now, so their
    mere presence must never trigger a fan-out -- only the goal's own intent does."""
    assert orch_mod._fanout_destinations(
        SINGLE_GOAL, _candidates("mdn.example", "w3c.example", "other.example")
    ) == []


# --- isolation --------------------------------------------------------------

@pytest.mark.asyncio
async def test_each_sub_run_gets_its_own_policy():
    """A shared policy would be closed by whichever sub-run finished first."""
    sdk = HydraSDK()
    orch = _make(sdk)
    handed_out: list[object] = []
    real_resolve = orch._resolve_policy

    def _spy(policy):
        made = real_resolve(policy)
        handed_out.append(made)
        return made

    orch._resolve_policy = _spy
    orch._run_one_destination = AsyncMock(
        side_effect=lambda req, goal, policy, **kw: {
            "status": "completed", "steps": 1, "trace": [],
            "results": [{"tool": "read_web_page", "success": True,
                         "args": {"url": req.target},
                         "output": {"data": f"content from {req.target}"}}],
            "route_plan": {}, "browser_launched": False, "verification": None,
        }
    )
    try:
        await orch._fan_out(
            orch_mod.RunRequest(goal=MULTI_GOAL, target=None, max_steps=6),
            MULTI_GOAL, None,
            ["https://python.org/x", "https://nodejs.org/x", "https://go.dev/x"],
            budget=None, wall_deadline=None, route_summary_extra=None,
        )
    finally:
        await sdk.stop()

    # Resolved ONCE PER SUB-RUN. With no LLM key configured `_resolve_policy`
    # returns None for every call, so identity cannot be the assertion -- what
    # matters is that a real LLMPolicy would be constructed fresh for each,
    # rather than one object being shared and then aclose()d by whoever finishes
    # first.
    assert len(handed_out) == 3, (
        f"_resolve_policy was called {len(handed_out)} times for 3 sub-runs"
    )
    distinct = [p for p in handed_out if p is not None]
    assert len({id(p) for p in distinct}) == len(distinct), (
        "sub-runs shared a live policy object"
    )


@pytest.mark.asyncio
async def test_every_destination_is_actually_run():
    sdk = HydraSDK()
    orch = _make(sdk)
    seen: list[str] = []

    async def _one(req, goal, policy, **kw):
        seen.append(req.target)
        return {"status": "completed", "steps": 1, "trace": [],
                "results": [{"tool": "read_web_page", "success": True,
                             "args": {"url": req.target},
                             "output": {"data": f"value from {req.target}"}}],
                "route_plan": {}, "browser_launched": False, "verification": None}

    orch._run_one_destination = _one
    urls = ["https://python.org/x", "https://nodejs.org/x", "https://go.dev/x"]
    try:
        await orch._fan_out(
            orch_mod.RunRequest(goal=MULTI_GOAL, target=None, max_steps=6),
            MULTI_GOAL, None, urls,
            budget=None, wall_deadline=None, route_summary_extra=None,
        )
    finally:
        await sdk.stop()

    assert sorted(seen) == sorted(urls)


# --- merge ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_merged_result_carries_every_source_and_destination():
    sdk = HydraSDK()
    orch = _make(sdk)

    async def _one(req, goal, policy, **kw):
        return {"status": "completed", "steps": 2, "trace": [{"tool": "read_web_page"}],
                "results": [{"tool": "read_web_page", "success": True,
                             "args": {"url": req.target},
                             "output": {"data": f"the answer at {req.target}"}}],
                "route_plan": {}, "browser_launched": False, "verification": None}

    orch._run_one_destination = _one
    urls = ["https://python.org/x", "https://nodejs.org/x"]
    try:
        merged = await orch._fan_out(
            orch_mod.RunRequest(goal=MULTI_GOAL, target=None, max_steps=6),
            MULTI_GOAL, None, urls,
            budget=None, wall_deadline=None, route_summary_extra=None,
        )
    finally:
        await sdk.stop()

    assert merged["steps"] == 4, "steps must be the total actually spent"
    assert len(merged["results"]) >= 2, "every sub-run's evidence must survive"
    assert set(merged.get("destinations") or ()) == set(urls)


@pytest.mark.asyncio
async def test_a_failed_sub_run_is_named_not_swallowed_or_fatal():
    """R01's real shape: two of three sources answerable. A partial answer beats
    none, and the failure has to stay visible."""
    sdk = HydraSDK()
    orch = _make(sdk)

    async def _one(req, goal, policy, **kw):
        if "go.dev" in req.target:
            raise RuntimeError("HTTP 403 at the door")
        return {"status": "completed", "steps": 1, "trace": [],
                "results": [{"tool": "read_web_page", "success": True,
                             "args": {"url": req.target},
                             "output": {"data": f"value from {req.target}"}}],
                "route_plan": {}, "browser_launched": False, "verification": None}

    orch._run_one_destination = _one
    try:
        merged = await orch._fan_out(
            orch_mod.RunRequest(goal=MULTI_GOAL, target=None, max_steps=6),
            MULTI_GOAL, None,
            ["https://python.org/x", "https://nodejs.org/x", "https://go.dev/x"],
            budget=None, wall_deadline=None, route_summary_extra=None,
        )
    finally:
        await sdk.stop()

    assert merged["status"] == "completed", "two good sources must not be discarded"
    failed = merged.get("route_plan", {}).get("failed_destinations") or []
    assert any("go.dev" in str(f) for f in failed), (
        f"the failed destination was swallowed instead of named: {failed}"
    )


@pytest.mark.asyncio
async def test_concurrent_browser_mounts_are_capped():
    """Parallel browser launches exhaust process creation on this box."""
    sdk = HydraSDK()
    orch = _make(sdk)
    live = 0
    peak = 0

    async def _one(req, goal, policy, *, browser_gate=None, **kw):
        nonlocal live, peak
        async with browser_gate:
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.02)
            live -= 1
        return {"status": "completed", "steps": 1, "trace": [], "results": [],
                "route_plan": {}, "browser_launched": True, "verification": None}

    orch._run_one_destination = _one
    try:
        await orch._fan_out(
            orch_mod.RunRequest(goal=MULTI_GOAL, target=None, max_steps=6),
            MULTI_GOAL, None,
            [f"https://s{i}.example/x" for i in range(5)],
            budget=None, wall_deadline=None, route_summary_extra=None,
        )
    finally:
        await sdk.stop()

    assert peak <= orch_mod._MAX_CONCURRENT_BROWSER_MOUNTS, (
        f"{peak} browser mounts ran at once"
    )


# --- slot coverage ----------------------------------------------------------
# MEASURED by a fresh-context acceptance run of the three-project goal:
#
#   destinations: [devguide.python.org/versions,
#                  nodejs.org/en/download,
#                  www.python.org/downloads]
#   answer:       Python 3.14.6 | Node v24.19.0 | Go: UNKNOWN
#
# TWO of the three slots went to Python -- different ORIGINS but the same site --
# so Go never got a sub-run at all. It was not walled and did not fail; it was
# never attempted, which is why it is invisible in `failed_destinations`.
# `_select_multi` dedups by origin, which is right for recovery runway (a second
# python.org host IS a useful fallback) but wrong for fan-out, where each slot
# should buy a DIFFERENT site.

def test_two_hosts_of_one_site_do_not_take_two_slots():
    picked = orch_mod._fanout_destinations(
        MULTI_GOAL,
        _candidates("devguide.python.org", "www.python.org", "go.dev"),
    )
    hosts = [u.split("/")[2] for u in picked]
    assert "go.dev" in hosts, (
        f"two python.org hosts consumed the slots and go.dev never ran: {hosts}"
    )
    assert len(picked) == 2, f"expected one slot per site, got {hosts}"


def test_distinct_sites_all_keep_their_slots():
    picked = orch_mod._fanout_destinations(
        MULTI_GOAL, _candidates("python.org", "nodejs.org", "go.dev")
    )
    assert len(picked) == 3


def test_the_highest_ranked_host_of_a_site_is_the_one_kept():
    """Rank order is preserved -- the first candidate for a site wins its slot."""
    picked = orch_mod._fanout_destinations(
        MULTI_GOAL, _candidates("www.python.org", "devguide.python.org", "go.dev")
    )
    assert picked[0].split("/")[2] == "www.python.org"


def test_a_bare_domain_and_its_www_are_one_site():
    picked = orch_mod._fanout_destinations(
        MULTI_GOAL, _candidates("python.org", "www.python.org", "go.dev")
    )
    assert len(picked) == 2
