"""A page 2 nothing tells the agent about does not exist.

`Link: rel="next"` is now parsed by the ladder and stored as
`FetchResult.metadata["next_url"]` -- but `read_web_page` is the tool a driver
actually calls, and it built its own output dict from `markdown` and `links`
only. So the field was populated and never read by anything: the agent finished
page 1 of a result set and answered as though it were the whole set, which is a
wrong answer that looks exactly like a right one.

Same defect class as an inert ranking term or a function with no caller -- work
that exists right up until the moment it would matter.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.data.provenance import Provenance


def _ladder_result(*, next_url: str | None, markdown: str = "Result 1\nResult 2"):
    meta = {"title": "Results"}
    if next_url:
        meta["next_url"] = next_url
    return SimpleNamespace(
        markdown=markdown,
        links=[],
        metadata=meta,
        provenance=Provenance(
            method="static",
            source_url="https://forum.example.com/t/abc",
            fetched_at=0.0,
            status=200,
            engine="httpx",
        ),
    )


def _executor_reading(result) -> ActionExecutor:
    """`_web_read` goes through `sdk._get_fetch_ladder().fetch_document(...)`,
    so the fake has to sit exactly there -- a fixture wired to a plausible-
    sounding method the code never calls proves nothing."""
    sdk = MagicMock()

    class FakeLadder:
        async def fetch_document(self, _url, **_kw):
            return result

    sdk._get_fetch_ladder = lambda: FakeLadder()
    sdk.kernel.sessions.get.return_value = None
    return ActionExecutor(sdk)


@pytest.mark.asyncio
async def test_a_read_tells_the_agent_there_is_a_next_page():
    executor = _executor_reading(_ladder_result(next_url="https://forum.example.com/t/abc?page=2"))

    out = await executor._web_read({"url": "https://forum.example.com/t/abc"}, "s1")

    assert out["success"] is True
    assert out.get("next_url") == "https://forum.example.com/t/abc?page=2"
    assert "next" in out["details"].lower(), (
        "the driver reads details; a field it is never pointed at is not an offer"
    )


@pytest.mark.asyncio
async def test_a_read_of_a_single_page_says_nothing_about_pagination():
    """The offer must be evidence-bearing: no Link header, no claim."""
    executor = _executor_reading(_ladder_result(next_url=None))

    out = await executor._web_read({"url": "https://forum.example.com/t/abc"}, "s1")

    assert out["success"] is True
    assert "next_url" not in out
    assert "next page" not in out["details"].lower()
