"""When the answer is further down a paginated list, advance to the next page.

LIVE (2026-08-03), capability axis R14 -- captured trace:

    0 read_web_page  ok       github.com/pallets/flask/releases
    1 read_web_page  ok       github.com/pallets/flask/releases   (same url)
    2 read_web_page  refused  "you already ran this twice ..."
    3 read_web_page  refused  "... it may be on a LATER PAGE ... try the next page"
    -> run over, answer = a raw page dump

Flask's first release (0.1, 2010) is the 69th tag; every list view puts it LAST.
The driver was told -- in the escalated correction, in those words -- that the
value was probably on a later page, and re-proposed the identical read anyway.
Telling a model to paginate does not make it paginate.

Hydra already resolves this shape deterministically: the repeated-read guard
redirects a stuck read to an unread goal-named URL rather than arguing with the
driver ("max task-completion via deterministic tool-steering"). It simply had no
notion of a NEXT PAGE. This teaches that same mechanism to advance, which is a
general capability -- any list whose tail matters (releases, tags, search
results, archives, changelogs) is unreachable without it.

Same-origin only, and the guard's own repeat accounting still bounds it, so this
cannot become a crawl.
"""
from __future__ import annotations

import importlib

import pytest

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


GH = "https://github.com/pallets/flask/releases"


def test_a_next_link_is_followed():
    content = (
        "flask 3.1.3 released\n"
        "[Previous](https://github.com/pallets/flask/releases?page=1)\n"
        "[Next](https://github.com/pallets/flask/releases?page=2)\n"
    )
    assert orch._next_page_url(content, GH) == (
        "https://github.com/pallets/flask/releases?page=2"
    )


def test_a_numbered_page_advances_from_the_current_one():
    content = (
        "[1](https://x.example/list?page=1) "
        "[2](https://x.example/list?page=2) "
        "[3](https://x.example/list?page=3)"
    )
    assert orch._next_page_url(content, "https://x.example/list?page=2") == (
        "https://x.example/list?page=3"
    )


def test_page_two_is_offered_when_the_current_url_has_no_page():
    content = "[2](https://x.example/list?page=2) [3](https://x.example/list?page=3)"
    assert orch._next_page_url(content, "https://x.example/list") == (
        "https://x.example/list?page=2"
    )


def test_a_path_style_pagination_works_too():
    content = "[older](https://blog.example/archive/page/4/)"
    assert orch._next_page_url(content, "https://blog.example/archive/page/3/") == (
        "https://blog.example/archive/page/4/"
    )


@pytest.mark.parametrize(
    "content,current",
    [
        # no pagination at all
        ("just some prose with [a link](https://x.example/other)", "https://x.example/list"),
        # a "next" link on ANOTHER origin is not this list's next page
        ("[Next](https://evil.example/list?page=2)", "https://x.example/list"),
    ],
)
def test_no_next_page_returns_none(content, current):
    assert orch._next_page_url(content, current) is None


def test_lower_numbered_links_do_not_mean_the_list_has_ended():
    """MEASURED: flask's releases page=4 links only to pages 1-4, and pages 5-7
    exist. So "no higher-numbered link" cannot be read as "this is the last
    page" -- doing so is exactly what stopped the live run at page 4. The cost of
    advancing one page too far is a single read that returns nothing."""
    content = "[1](https://x.example/l?page=1) [2](https://x.example/l?page=2)"
    assert orch._next_page_url(content, "https://x.example/l?page=7") == (
        "https://x.example/l?page=8"
    )


def test_a_proven_page_pattern_advances_even_with_no_link():
    """MEASURED: github's releases page exposes links to pages 1-4 ONLY. Page 4
    contains no ?page=5 anywhere, so link-following alone can never reach page 7,
    where flask 0.1 lives.

    The current URL already PROVES the pattern -- it carries ?page=4 and returned
    content -- so advancing that number is not inventing a URL from a slug, which
    is the thing the driver is (rightly) told never to do."""
    content = (
        "[1](https://github.com/pallets/flask/releases?page=1) "
        "[4](https://github.com/pallets/flask/releases?page=4)"
    )
    assert orch._next_page_url(content, GH + "?page=4") == GH + "?page=5"


def test_an_unpaged_url_is_never_guessed_at():
    """Only a URL that already demonstrates the pattern may be advanced."""
    assert orch._next_page_url("some prose, no links at all", GH) is None


def test_it_never_returns_the_page_it_is_already_on():
    content = "[Next](https://x.example/list?page=2)"
    assert orch._next_page_url(content, "https://x.example/list?page=2") is None


def test_empty_input_is_safe():
    assert orch._next_page_url("", GH) is None
    assert orch._next_page_url(None, GH) is None
    assert orch._next_page_url("[Next](https://x.example/l?page=2)", "") is None
