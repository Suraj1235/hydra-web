"""Telling a driver that page 2 exists is not the same as reading it.

8187861 made `read_web_page` name the server-declared next page. Measured live
against `https://api.github.com/repos/python/cpython/issues?per_page=2` the read
still returns ONE page and a sentence -- so "list all open issues" is answered
from two rows, and every further page costs a whole driver round trip (~85% of
wall). This wires the bounded harvest in `hydra_aci.data.pagination` into the
tool a driver actually calls.

Opt-in on goal wording, never automatic: an always-on harvest multiplies every
read's egress and shows up as rate limiting on real sites.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.data.provenance import Provenance

HOST = "https://api.example.com"


def _page(url: str, markdown: str, next_url: str | None):
    meta: dict[str, object] = {"title": "Results"}
    if next_url:
        meta["next_url"] = next_url
    return SimpleNamespace(
        markdown=markdown,
        links=[],
        tables=[],
        metadata=meta,
        provenance=Provenance(
            method="static", source_url=url, fetched_at=0.0, status=200, engine="httpx"
        ),
    )


class _Ladder:
    def __init__(self, n: int):
        self.n = n
        self.requested: list[str] = []

    async def fetch_document(self, url, **_kw):
        self.requested.append(str(url))
        try:
            i = int(str(url).rsplit("=", 1)[-1])
        except ValueError:
            return None
        if i > self.n:
            return None
        nxt = f"{HOST}/items?page={i + 1}" if i < self.n else None
        return _page(str(url), f"issue-{i}: the {i}th row of the set", nxt)


def _executor(ladder) -> ActionExecutor:
    sdk = MagicMock()
    sdk._get_fetch_ladder = lambda: ladder
    sdk.kernel.sessions.get.return_value = None
    return ActionExecutor(sdk)


@pytest.mark.asyncio
async def test_a_quantified_goal_harvests_the_whole_chain_in_one_tool_call():
    ladder = _Ladder(3)
    executor = _executor(ladder)

    out = await executor._web_read(
        {"url": f"{HOST}/items?page=1", "query": "list all the issues"}, "s1"
    )

    assert out["success"] is True
    assert out["pages_fetched"] == 3
    assert out["pagination_complete"] is True
    assert len(ladder.requested) == 3, "one tool call, three fetches, zero driver round trips"
    for i in (1, 2, 3):
        assert f"issue-{i}" in out["content"], f"page {i} never reached the driver"
    assert "next_url" not in out, (
        "the walk finished; telling the driver to re-fetch a page it already has "
        "is a guaranteed wasted round trip"
    )


@pytest.mark.asyncio
async def test_an_unquantified_goal_still_reads_exactly_one_page():
    """No over-triggering: a single-fact read must not multiply its egress."""
    ladder = _Ladder(3)
    executor = _executor(ladder)

    out = await executor._web_read(
        {"url": f"{HOST}/items?page=1", "query": "who opened the newest issue"}, "s1"
    )

    assert ladder.requested == [f"{HOST}/items?page=1"]
    assert "pages_fetched" not in out
    assert out.get("next_url") == f"{HOST}/items?page=2", "the one-page advisory survives"


@pytest.mark.asyncio
async def test_a_truncated_set_is_never_presented_as_a_whole_one():
    """The bound fired, so the answer says so IN WORDS -- `details` is what a
    driver reads, and a truncated result set presented as whole is the
    wrong-answer-that-looks-right this cluster exists to kill."""
    ladder = _Ladder(50)
    executor = _executor(ladder)

    out = await executor._web_read(
        {"url": f"{HOST}/items?page=1", "query": "how many issues in total", "max_pages": 2},
        "s1",
    )

    assert out["pages_fetched"] == 2
    assert out["pagination_complete"] is False
    assert out["pagination_stop_reason"] == "pagination_max_pages"
    details = out["details"].lower()
    assert "incomplete" in details or "not the whole" in details, details
    assert out.get("next_url") == f"{HOST}/items?page=3", "the frontier stays followable"


@pytest.mark.asyncio
async def test_an_explicit_all_pages_flag_harvests_without_the_wording():
    ladder = _Ladder(2)
    executor = _executor(ladder)

    out = await executor._web_read(
        {"url": f"{HOST}/items?page=1", "all_pages": True}, "s1"
    )

    assert out["pages_fetched"] == 2
    assert out["pagination_complete"] is True


@pytest.mark.asyncio
async def test_an_html_pager_is_walked_by_the_same_loop_without_a_link_header():
    """Most of the web declares its next page in a "Next" LINK on the page, not
    in an RFC 8288 header. The orchestrator already owns reading that
    (`_next_page_url`); the harvest reuses it rather than growing a second
    find-the-next-page implementation -- the failure this repo keeps repeating.
    Verified live on books.toscrape.com, which ships no Link header at all."""

    class _HtmlPagerLadder:
        def __init__(self, n: int):
            self.n = n
            self.requested: list[str] = []

        async def fetch_document(self, url, **_kw):
            self.requested.append(str(url))
            i = int(str(url).rsplit("page-", 1)[-1].split(".")[0])
            if i > self.n:
                return None
            body = f"book-{i} on this page\n"
            if i < self.n:
                body += f"[next](https://shop.example.com/catalogue/page-{i + 1}.html)"
            page = _page(str(url), body, None)
            page.metadata = {"title": "Books"}  # no Link header anywhere
            return page

    ladder = _HtmlPagerLadder(3)
    executor = _executor(ladder)

    out = await executor._web_read(
        {
            "url": "https://shop.example.com/catalogue/page-1.html",
            "query": "how many books are there in total",
        },
        "s1",
    )

    assert out["pages_fetched"] == 3
    assert out["pagination_complete"] is True
    for i in (1, 2, 3):
        assert f"book-{i}" in out["content"]


@pytest.mark.asyncio
async def test_a_cross_origin_next_link_on_the_page_is_not_followed():
    """A "Next" link pointing off-site is not this list's next page; following
    it would hand navigation to page content, which is how a bounded harvest
    quietly becomes a crawl of the web."""

    class _OffsiteLadder:
        def __init__(self):
            self.requested: list[str] = []

        async def fetch_document(self, url, **_kw):
            self.requested.append(str(url))
            page = _page(str(url), "row 1\n[next](https://ads.example.net/page-2)", None)
            page.metadata = {}
            return page

    ladder = _OffsiteLadder()
    out = await _executor(ladder)._web_read(
        {"url": "https://shop.example.com/page-1", "query": "list all rows"}, "s1"
    )

    assert ladder.requested == ["https://shop.example.com/page-1"]
    # `_next_page_url` refuses the off-origin link outright, so there is no
    # chain to harvest at all -- the same stop, one layer earlier.
    assert out.get("pages_fetched") in (None, 1)
    assert out.get("pagination_complete") is not True


@pytest.mark.asyncio
async def test_fetching_every_page_and_then_truncating_it_is_said_out_loud():
    """The same wrong answer one layer down. `content` is capped for the prompt,
    so ten harvested pages do not fit -- and a driver counting rows out of a
    silently cut window undercounts while `pagination_complete: True` tells it
    the set is whole. Measured live: four pages of the GitHub issues axis are
    ~30k characters against a 20k window."""

    class _FatLadder(_Ladder):
        async def fetch_document(self, url, **_kw):
            page = await super().fetch_document(url, **_kw)
            if page is not None:
                page.markdown = page.markdown + " padding" * 3000
            return page

    executor = _executor(_FatLadder(4))

    out = await executor._web_read(
        {"url": f"{HOST}/items?page=1", "query": "how many issues in total"}, "s1"
    )

    assert out["pagination_complete"] is True, "all four pages really were fetched"
    assert out["content_truncated"] is True
    assert out["harvest_chars"] > len(out["content"])
    assert "not state a total" in out["details"] or "NOT state a total" in out["details"]


@pytest.mark.asyncio
async def test_a_harvest_that_fits_says_nothing_about_truncation():
    executor = _executor(_Ladder(2))

    out = await executor._web_read(
        {"url": f"{HOST}/items?page=1", "query": "list every issue"}, "s1"
    )

    assert "content_truncated" not in out
    assert "WARNING" not in out["details"]


@pytest.mark.asyncio
async def test_the_harvested_urls_are_named_so_the_driver_does_not_rewalk_them():
    ladder = _Ladder(3)
    executor = _executor(ladder)

    out = await executor._web_read(
        {"url": f"{HOST}/items?page=1", "query": "every issue"}, "s1"
    )

    assert out["pages_read"] == [f"{HOST}/items?page={i}" for i in (1, 2, 3)]
