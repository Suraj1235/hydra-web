"""A multi-destination goal must actually try its alternates.

Found running the real flight case: "cheapest Air India flight Vizag -> Delhi on
30 Aug, check more than one booking platform, compare the fares".

Discovery found FIVE usable platforms (travelocity, flightconnections, goibibo,
kayak, directflights) and _select_multi kept several as `alternates`. But run()
does `primary, *alternates = selected` and mounts only the primary -- the rest are
recorded in route_summary_extra as metadata and never visited. Live, travelocity
answered HTTP 429 and the whole run died at 0 steps, holding four working
alternatives it never tried.

Doubly wrong for a goal whose entire point is comparing across platforms.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.sdk import HydraSDK


def _orch():
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(HydraSDK(config=HydraConfig()))


WALLED = {"status": "failed", "steps": 0,
          "error": {"message": "returned HTTP 429 -- this is an error page"}}
GOOD = {"status": "completed", "steps": 4, "trace": [{"action": "click"}]}


def test_a_door_level_failure_is_recognised_as_worth_another_destination():
    orch = _orch()
    assert orch._primary_failed_at_the_door(WALLED) is True


def test_a_run_that_made_progress_is_not_retried_elsewhere():
    """If it worked, do not spend budget on another platform."""
    orch = _orch()
    assert orch._primary_failed_at_the_door(GOOD) is False
    assert orch._primary_failed_at_the_door(
        {"status": "failed", "steps": 6, "error": {"message": "429"}}
    ) is False


@pytest.mark.asyncio
async def test_the_next_alternate_is_tried_when_the_primary_is_walled():
    orch = _orch()
    tried: list[str] = []

    async def attempt(url: str):
        tried.append(url)
        return dict(GOOD) if url == "https://goibibo.example" else dict(WALLED)

    out = await orch._try_alternate_destinations(
        WALLED, ["https://flightconnections.example", "https://goibibo.example"], attempt
    )
    assert tried == ["https://flightconnections.example", "https://goibibo.example"]
    assert out["status"] == "completed"
    assert out.get("used_alternate_destination") == "https://goibibo.example"


@pytest.mark.asyncio
async def test_all_alternates_walled_returns_the_original():
    orch = _orch()

    async def attempt(url: str):
        return dict(WALLED)

    out = await orch._try_alternate_destinations(WALLED, ["https://a.example"], attempt)
    assert out is WALLED, "must not report a different site's failure as the outcome"


@pytest.mark.asyncio
async def test_an_exception_in_an_alternate_does_not_kill_the_run():
    orch = _orch()

    async def attempt(url: str):
        raise RuntimeError("mount exploded")

    out = await orch._try_alternate_destinations(WALLED, ["https://a.example"], attempt)
    assert out is WALLED


@pytest.mark.asyncio
async def test_no_alternates_is_a_no_op():
    orch = _orch()
    calls = {"n": 0}

    async def attempt(url: str):
        calls["n"] += 1
        return dict(GOOD)

    out = await orch._try_alternate_destinations(WALLED, [], attempt)
    assert calls["n"] == 0
    assert out is WALLED
