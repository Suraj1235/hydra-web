"""A rate limit is "come back later", not "not you" -- and the run says so.

MEASURED on wayfair (2026-09-02, twice): the door answered HTTP 429; the walled
branch then ran every recovery rung it has -- the browserless read of the SAME
site, the API guess, the archive -- and each one that re-asked wayfair paid
egress's bounded rate-limit wait again. 155 s, then 68 s, and no answer either
time; the result was stamped like any refusal.

`wall_kind` names the wall (rate_limit / challenge / unauthorized / forbidden /
wall) from the same evidence `_looks_walled` reads. On a rate limit the branch
skips the rungs that re-ask the limiting host, lets the API guess serve only
from another host, still tries the archive (another host), and stamps the
result `stop_reason=rate_limited, recoverable=True` -- a retry-later, never a
BLOCKED-style do-not-retry.
"""
from __future__ import annotations

import inspect

import pytest

from hydra_aci.runtime import orchestrator as orch

WALLED = "https://www.wayfair.com/furniture/sb0/sofas-c413892.html"
NAV_429 = {
    "status": "failed",
    "stop_reason": "navigation_failed",
    "steps": 0,
    "error": {"type": "navigation_failed", "message": f"Navigation to {WALLED} returned HTTP 429 -- this is an error page"},
    "route_plan": {},
}


def test_wall_kind_names_the_kinds_and_keeps_looks_walled_verdict():
    assert orch.wall_kind(NAV_429) == orch.WALL_RATE_LIMIT
    assert orch.wall_kind({"status": "failed", "steps": 0, "error": "Navigation to x returned HTTP 403"}) == orch.WALL_FORBIDDEN
    # a 401 is not a wall to _looks_walled today (reuters, measured 2026-09-02: 0 steps, no
    # recovery); naming the kinds must not widen that by accident
    assert orch.wall_kind({"status": "failed", "steps": 0, "error": "Navigation to x returned HTTP 401"}) is None
    assert orch.wall_kind({"status": "failed", "steps": 0, "error": "Just a moment... Checking your browser"}) == orch.WALL_CHALLENGE
    assert orch.wall_kind({"status": "failed", "steps": 0, "error": "Navigation to x returned HTTP 404"}) is None
    assert orch.wall_kind({"status": "completed", "answer": "fine"}) is None
    # a numeric status field wins over the text
    assert orch.wall_kind({"status_code": 429, "status": "failed", "steps": 0}) == orch.WALL_RATE_LIMIT
    # the verdict agrees with the predicate it refines
    for r in (NAV_429, {"status": "failed", "steps": 0, "error": "HTTP 404"}, {"status": "completed"}):
        assert (orch.wall_kind(r) is not None) == orch._looks_walled(r)


def test_a_rate_limited_result_is_stamped_as_a_retry_later():
    result = dict(NAV_429, route_plan={})
    orch._stamp_rate_limited(result)
    assert result["stop_reason"] == "rate_limited"
    assert result["recoverable"] is True
    assert result["route_plan"]["rate_limited"] is True
    assert result["status"] == "failed", "the stamp names the kind; it does not invent success"


def test_the_run_contract_maps_a_rate_limit_to_failed_but_recoverable():
    from hydra_aci.runtime.run_contract import RunStatus, _map_legacy_status
    status, recoverable, resume = _map_legacy_status({"status": "failed", "stop_reason": "rate_limited", "steps": 0})
    assert status == RunStatus.FAILED and recoverable is True and resume is None
    # an ordinary navigation failure is unchanged
    ordinary = _map_legacy_status({"status": "failed", "stop_reason": "navigation_failed", "steps": 0})
    assert ordinary[1] is False


@pytest.mark.asyncio
async def test_the_api_guess_may_not_re_ask_the_rate_limited_host():
    class _Ladder:
        calls: list = []

        async def fetch_structured(self, url, *, sdk):
            self.calls.append(url)
            raise AssertionError("must not be reached for a same-host proposal")

    class _Sdk:
        def _get_fetch_ladder(self):
            return _Ladder()

    async def propose(goal, walled_url):
        return "https://www.wayfair.com/api/v1/sofas?sort=popular"

    out = await orch._api_fallback_for_wall(_Sdk(), "first three sofas", WALLED, propose_api_url=propose, avoid_host="www.wayfair.com")
    assert out is None and _Ladder.calls == []


def test_the_branch_skips_the_same_site_read_on_a_rate_limit_and_still_reaches_the_archive():
    """Structural, like the neighbouring ordering test: on a rate limit the
    same-site read is not in the path, the API guess carries the host to avoid,
    and the archive (another host) is still tried afterwards."""
    src = inspect.getsource(orch.HydraOrchestrator._run_one_destination)
    assert "kind = wall_kind(nav_failed)" in src
    ordinary = src.split("if kind is not None and kind != WALL_RATE_LIMIT:", 1)[1].split("elif kind == WALL_RATE_LIMIT:", 1)[0]
    # an ordinary wall still reads the named site BEFORE guessing an API
    assert "_browserless_read_of_same_site" in ordinary.split("_api_fallback_for_wall", 1)[0]
    rate_block = src.split("elif kind == WALL_RATE_LIMIT:", 1)[1].split("_should_escalate_to_profile", 1)[0]
    assert "_browserless_read_of_same_site" not in rate_block
    assert "_stamp_rate_limited(nav_failed)" in rate_block
    assert "avoid_host=" in rate_block
    after = src.split("elif kind == WALL_RATE_LIMIT:", 1)[1]
    assert "_archived_copy_of" in after, "the archive is still the last resort for every kind"
