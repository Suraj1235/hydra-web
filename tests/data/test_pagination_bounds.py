"""One bounded pagination loop, and the bounds are the point.

`read_web_page` learned to SAY "the server names a next page" (8187861) and
nothing ever walked it: a driver that answers "how many open issues" from page
one of a cursor-paginated API returns a truncated result set presented as a
whole one -- a wrong answer that looks exactly like a right one.

This module is the single owner of that walk, and of the bound constants the
infinite-scroll loop shares, so an operator reading a trace sees ONE budget and
not two. Every test here is about a bound, because an unattended loop over
someone else's server is only as good as the thing that stops it.
"""
from __future__ import annotations

import pytest

from hydra_aci.data.pagination import (
    MAX_PAGES_CEILING,
    MAX_PAGES_DEFAULT,
    MAX_TOTAL_BYTES,
    MAX_WALL_SECONDS,
    SCROLL_MAX_ROUNDS,
    SCROLL_MAX_SECONDS,
    SCROLL_SETTLE_SECONDS,
    FetchedPage,
    PaginationBounds,
    ScrollProgress,
    goal_wants_every_page,
    harvest_pages,
)


class _Server:
    """A stub result set. Records every URL actually requested, because
    "did not follow it" is only provable by the request that never happened."""

    def __init__(self, pages: dict[str, FetchedPage]):
        self.pages = pages
        self.requested: list[str] = []

    async def fetch(self, url: str) -> FetchedPage | None:
        self.requested.append(url)
        return self.pages.get(url)


def _chain(n: int, *, host: str = "https://api.example.com", size: int = 20) -> _Server:
    pages: dict[str, FetchedPage] = {}
    for i in range(1, n + 1):
        nxt = f"{host}/items?page={i + 1}" if i < n else None
        pages[f"{host}/items?page={i}"] = FetchedPage(text=f"row-{i} " * size, next_url=nxt)
    return _Server(pages)


async def _harvest(server: _Server, first: str, **kw):
    page = server.pages[first]
    return await harvest_pages(
        first_url=first,
        first_text=page.text,
        next_url=page.next_url,
        fetch_page=server.fetch,
        **kw,
    )


@pytest.mark.asyncio
async def test_a_chain_of_three_is_walked_to_the_end_and_reported_complete():
    server = _chain(3)

    out = await _harvest(server, "https://api.example.com/items?page=1")

    assert out.pages_fetched == 3
    assert out.complete is True
    assert out.stop_reason == "pagination_server_offered_no_next_page"
    assert [u.rsplit("=", 1)[-1] for u in out.urls] == ["1", "2", "3"]
    assert "row-3" in "\n".join(out.texts)


@pytest.mark.asyncio
async def test_a_next_link_pointing_at_itself_stops_on_the_first_repeat():
    """No hang, and no second request -- the visited set is checked BEFORE the
    fetch, so a self-referential pager costs zero extra egress."""
    url = "https://api.example.com/items?page=1"
    server = _Server({url: FetchedPage(text="row-1", next_url=url)})

    out = await _harvest(server, url)

    assert out.pages_fetched == 1
    assert out.complete is False
    assert out.stop_reason == "pagination_repeated_url"
    assert server.requested == [], "a repeat must be refused before it is fetched"


@pytest.mark.asyncio
async def test_max_pages_stops_short_and_says_so():
    server = _chain(10)

    out = await _harvest(
        server,
        "https://api.example.com/items?page=1",
        bounds=PaginationBounds(max_pages=2),
    )

    assert out.pages_fetched == 2
    assert out.complete is False
    assert out.stop_reason == "pagination_max_pages"
    assert out.next_url == "https://api.example.com/items?page=3", (
        "an incomplete harvest must hand back the frontier so the run can continue"
    )


@pytest.mark.asyncio
async def test_a_cross_origin_next_link_is_not_followed():
    first = "https://api.example.com/items?page=1"
    server = _Server(
        {
            first: FetchedPage(text="row-1", next_url="https://evil.example.net/items?page=2"),
            "https://evil.example.net/items?page=2": FetchedPage(text="row-2", next_url=None),
        }
    )

    out = await _harvest(server, first)

    assert out.pages_fetched == 1
    assert out.complete is False
    assert out.stop_reason == "pagination_cross_origin_stop"
    assert server.requested == []


@pytest.mark.asyncio
async def test_the_byte_bound_fires_before_memory_does():
    server = _chain(10, size=4000)

    out = await _harvest(
        server,
        "https://api.example.com/items?page=1",
        bounds=PaginationBounds(max_pages=10, max_total_bytes=30_000),
    )

    assert out.complete is False
    assert out.stop_reason == "pagination_max_total_bytes"
    assert out.total_bytes <= 30_000 + 24_000, "stops at the first page PAST the bound"


@pytest.mark.asyncio
async def test_the_wall_clock_bound_fires_on_a_slow_server():
    """Injected clock, so the bound is proven without spending 60 real seconds."""
    server = _chain(10)
    ticks = iter([0.0] + [i * 30.0 for i in range(1, 40)])

    out = await _harvest(
        server,
        "https://api.example.com/items?page=1",
        bounds=PaginationBounds(max_wall_seconds=45.0),
        clock=lambda: next(ticks),
    )

    assert out.complete is False
    assert out.stop_reason == "pagination_max_wall_seconds"
    assert out.pages_fetched < 10


@pytest.mark.asyncio
async def test_a_page_with_no_new_records_stops_the_walk():
    """A server that keeps offering `next` but returns nothing more is the
    unbounded case this exists to kill. Reported INCOMPLETE, never as a whole
    set: under-claiming is the safe direction."""
    first = "https://api.example.com/items?page=1"
    server = _Server(
        {
            first: FetchedPage(text="row-1", next_url="https://api.example.com/items?page=2"),
            "https://api.example.com/items?page=2": FetchedPage(
                text="   ", next_url="https://api.example.com/items?page=3"
            ),
        }
    )

    out = await _harvest(server, first)

    assert out.pages_fetched == 1
    assert out.complete is False
    assert out.stop_reason == "pagination_no_new_records"


@pytest.mark.asyncio
async def test_a_failed_page_never_reports_the_set_as_complete():
    first = "https://api.example.com/items?page=1"
    server = _Server({first: FetchedPage(text="row-1", next_url="https://api.example.com/items?page=2")})

    out = await _harvest(server, first)

    assert out.pages_fetched == 1
    assert out.complete is False
    assert out.stop_reason == "pagination_fetch_failed"


def test_the_caller_may_raise_the_page_bound_but_not_past_the_ceiling():
    assert PaginationBounds.for_request(None).max_pages == MAX_PAGES_DEFAULT
    assert PaginationBounds.for_request(20).max_pages == 20
    assert PaginationBounds.for_request(500).max_pages == MAX_PAGES_CEILING
    assert PaginationBounds.for_request(0).max_pages == 1
    assert PaginationBounds.for_request("not a number").max_pages == MAX_PAGES_DEFAULT
    assert MAX_TOTAL_BYTES == 8 * 1024 * 1024
    assert MAX_WALL_SECONDS == 60.0


def test_the_harvest_is_opt_in_on_the_goal_and_matches_whole_words_only():
    """Substring keyword tables are this repo's most-measured defect class
    (compare/comparison, order/author-order). `all` must not fire on `call`."""
    for wanted in (
        "list all open issues",
        "how many books are there in total",
        "every release of flask",
        "count the entries",
        "give me the full list of TLDs",
        "each of the subcommands",
    ):
        assert goal_wants_every_page(wanted) is True, wanted
    for unwanted in (
        "what is the call sign of the station",
        "who is the totally best author",
        "the price of the listing agent's home",
        "what does the account balance say",
        "",
        None,
    ):
        assert goal_wants_every_page(unwanted) is False, unwanted


def test_scroll_shares_one_budget_with_pagination_and_stops_when_growth_stops():
    """Two consecutive rounds with no growth in BOTH height and item count --
    a lazy loader that adds height without items is still loading."""
    progress = ScrollProgress()
    assert progress.observe(height=1000, items=10, elapsed=0.0) is None
    assert progress.observe(height=2000, items=20, elapsed=1.0) is None
    assert progress.observe(height=2000, items=20, elapsed=2.0) is None, "one flat round is not enough"
    assert progress.observe(height=2000, items=20, elapsed=3.0) == "scroll_exhausted"


def test_scroll_growth_in_either_dimension_resets_the_stable_counter():
    progress = ScrollProgress()
    progress.observe(height=1000, items=10, elapsed=0.0)
    assert progress.observe(height=1000, items=10, elapsed=1.0) is None
    assert progress.observe(height=1400, items=10, elapsed=2.0) is None, "height grew"
    assert progress.observe(height=1400, items=10, elapsed=3.0) is None
    assert progress.observe(height=1400, items=10, elapsed=4.0) == "scroll_exhausted"


def test_scroll_is_bounded_by_rounds_and_by_wall_clock():
    """A list that never stops growing still terminates. The round count is the
    BACKSTOP; the wall clock is what actually binds -- 40 rounds each paying the
    3s settle is 120s, so `scroll_max_seconds` fires long before the backstop on
    anything slow, and the backstop only catches a pathological zero-cost round.
    """
    rounds = ScrollProgress()
    stop = None
    for i in range(SCROLL_MAX_ROUNDS + 5):
        stop = rounds.observe(height=1000 + i * 100, items=10 + i, elapsed=0.01 * i)
        if stop:
            break
    assert stop == "scroll_max_rounds"
    assert rounds.rounds == SCROLL_MAX_ROUNDS

    clocked = ScrollProgress()
    assert clocked.observe(height=1000, items=10, elapsed=0.0) is None
    assert clocked.observe(height=2000, items=20, elapsed=999.0) == "scroll_max_seconds"
    assert SCROLL_MAX_ROUNDS * SCROLL_SETTLE_SECONDS > SCROLL_MAX_SECONDS, (
        "the wall clock must be the binding bound, not the round count"
    )
