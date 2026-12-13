"""When the human page is walled, take the site's own public API.

MEASURED live -- "How many questions on Stack Overflow are tagged 'python'?":

    https://stackoverflow.com/questions/tagged/python
        status=200  len=158  "Title: Just a moment...\\n\\nURL Source: ..."
    RUN: status=failed  steps=0
        destinations: ('https://stackoverflow.com/questions/tagged/python?tab=Newest',)
        answer: "Navigation ... returned HTTP 403 -- this is an error page"

    https://api.stackexchange.com/2.3/tags/python/info?site=stackoverflow
        status=200  {"items":[{... "count":2219381, "name":"python"}]}

Hydra fetches that API perfectly today. The exact answer is one GET away, on a
host that is not walled, and the run ends at zero steps having never considered
it. The whole gap is ROUTING, not retrieval.

Why the generic probe cannot close it: `ProtocolScout.scout()` walks ~30
well-known paths at the target's OWN origin, and Stack Overflow's API is neither
at `stackoverflow.com/api` nor at `api.stackoverflow.com` -- it is
`api.stackexchange.com`, a different registrable domain, with a path and query
(`/2.3/tags/{tag}/info?site=stackoverflow`) no path-walker constructs. Measured
earlier in this campaign: every well-known path returns 400 or 403. A sibling-host
rule would fail on the very case it was written for.

What CAN construct it is the driver, which already knows public APIs the way it
knows anything else. So the wall triggers ONE policy call asking for a public API
url that answers this goal for this site, and the answer is then checked rather
than trusted:

  * it must parse as JSON from the fetch ladder's own `_from_api` rung;
  * it must satisfy `goal_value_types(goal)` -- a JSON blob that carries no value
    of the kind the goal seeks is not an answer, it is a different page;
  * it must be a different ORIGIN or path from the walled url, so "retry the
    same thing" cannot masquerade as a fallback.

Bounded to once per run and to walls only (403/429/challenge interstitial). A 404
is a wrong url, not a wall -- pinned, because treating it as one would fire this
on every typo and spend a policy call plus a fetch on each.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime import orchestrator as orch


WALLED = "https://stackoverflow.com/questions/tagged/python"
API = "https://api.stackexchange.com/2.3/tags/python/info?site=stackoverflow"
GOAL = "How many questions on Stack Overflow are tagged 'python'? Exact count."
PAYLOAD = {"items": [{"count": 2219381, "name": "python"}]}


# -- the wall predicate -----------------------------------------------------


@pytest.mark.parametrize("status", [403, 429])
def test_a_403_or_429_is_a_wall(status):
    assert orch._looks_walled({"status": status, "error": "blocked"})


def test_a_404_is_not_a_wall():
    """A wrong url is not a wall. Firing here would spend a policy call and a
    fetch on every typo."""
    assert not orch._looks_walled({"status": 404, "error": "not found"})


def test_a_challenge_interstitial_is_a_wall():
    """Measured: the reader proxy returns HTTP 200 for the walled page, with
    "Just a moment..." as the whole body. Status alone would miss it."""
    assert orch._looks_walled(
        {"status": 200, "content": "Title: Just a moment...\n\nURL Source: x"}
    )


def test_an_ordinary_page_is_not_a_wall():
    assert not orch._looks_walled(
        {"status": 200, "content": "Newest questions tagged python - Stack Overflow"}
    )


# -- the payload check ------------------------------------------------------


def test_a_payload_carrying_the_sought_value_is_accepted():
    assert orch._api_payload_answers(PAYLOAD, GOAL)


def test_a_payload_with_no_value_of_the_sought_kind_is_rejected():
    """A JSON blob that carries nothing the goal asked for is a different page,
    not an answer -- accepting it would turn a wall into a confident wrong
    answer, which is worse than reporting the wall."""
    assert not orch._api_payload_answers({"items": [{"name": "python"}]}, GOAL)


def test_an_empty_payload_is_rejected():
    assert not orch._api_payload_answers({}, GOAL)
    assert not orch._api_payload_answers(None, GOAL)


# -- the hop ----------------------------------------------------------------


class _Ladder:
    """Stands in for the real FetchLadder. `fetch_structured` is (cache, api)
    ONLY -- never static, never browser -- so a proposal that is not really an
    API endpoint yields nothing instead of being scraped into a plausible
    answer. Using the same entry point here keeps that guarantee under test."""

    def __init__(self, owner):
        self._owner = owner

    async def fetch_structured(self, url, *, sdk=None, **kw):
        self._owner.asked.append(url)
        if self._owner._payload is None:
            raise RuntimeError("no api here")
        return type("R", (), {"data": self._owner._payload, "provenance": None})()


class _SDK:
    def __init__(self, payload=PAYLOAD):
        self._payload = payload
        self.asked: list[str] = []

    def _get_fetch_ladder(self):
        return _Ladder(self)


@pytest.mark.asyncio
async def test_the_walled_run_serves_the_api_payload():
    sdk = _SDK()
    proposed = AsyncMock(return_value=API)
    out = await orch._api_fallback_for_wall(
        sdk, GOAL, WALLED, propose_api_url=proposed
    )
    assert out is not None, "the api that answers the goal was never fetched"
    assert sdk.asked == [API]
    assert "2219381" in str(out["content"])


@pytest.mark.asyncio
async def test_a_proposal_at_the_walled_url_is_refused():
    """"Retry the same thing" is not a fallback."""
    sdk = _SDK()
    proposed = AsyncMock(return_value=WALLED)
    assert await orch._api_fallback_for_wall(
        sdk, GOAL, WALLED, propose_api_url=proposed
    ) is None
    assert sdk.asked == [], "the walled url was fetched again as its own fallback"


@pytest.mark.asyncio
async def test_a_payload_that_does_not_answer_is_refused():
    sdk = _SDK(payload={"items": [{"name": "python"}]})
    proposed = AsyncMock(return_value=API)
    assert await orch._api_fallback_for_wall(
        sdk, GOAL, WALLED, propose_api_url=proposed
    ) is None


@pytest.mark.asyncio
async def test_no_proposal_is_not_an_error():
    """A model that does not know the site's API must degrade to the ordinary
    walled result, not raise."""
    sdk = _SDK()
    assert await orch._api_fallback_for_wall(
        sdk, GOAL, WALLED, propose_api_url=AsyncMock(return_value=None)
    ) is None


@pytest.mark.asyncio
async def test_a_dead_api_url_is_not_an_error():
    sdk = _SDK(payload=None)
    assert await orch._api_fallback_for_wall(
        sdk, GOAL, WALLED, propose_api_url=AsyncMock(return_value=API)
    ) is None
