"""A merged JS constant must escape exactly like the constants it merges.

⚠ THIS FILE EXISTS BECAUSE THE ENTIRE UNIT SUITE PASSED WHILE THE PAGE-READ PATH
WAS DEAD IN EVERY REAL BROWSER.

`JS_EXTRACT_PAGE_TEXT` merges `JS_EXTRACT_CONTENT` and `JS_EXTRACT_TRUNCATIONS`
so a page read costs ONE browser round trip instead of two. Assembling it
double-escaped the backslashes, so Chromium raised

    SyntaxError: Invalid regular expression

on EVERY page -- books.toscrape, quotes.toscrape, news.ycombinator, wikipedia and
example.com alike -- and 6,500+ tests stayed green, because they stub
`page.evaluate` with a mock. A stubbed evaluate cannot tell valid JavaScript from
invalid; only a browser can, and the unit suite does not have one.

So this asserts the one thing a fixture CAN check: every escape-bearing line of
the merged constant must appear VERBATIM in one of the two constants it was
merged from, both of which are live-verified. No escape literals are written
here -- writing them by hand is precisely what went wrong.
"""

from __future__ import annotations

from hydra_aci.action_executor import (
    JS_EXTRACT_CONTENT,
    JS_EXTRACT_PAGE_TEXT,
    JS_EXTRACT_TRUNCATIONS,
)

BACKSLASH = chr(92)


def _escape_lines(js: str) -> list[str]:
    return [ln.strip() for ln in js.splitlines() if BACKSLASH in ln]


def _escape_tails(js: str) -> list[str]:
    """Each escape-bearing line from its FIRST backslash onward.

    Compared as tails, not whole lines: merging legitimately changes a statement's
    prefix (`return clone.innerText...` became `const text = clone.innerText...`),
    and that is not what this test is about. Everything from the first backslash
    is the escaping, which is what must survive byte-for-byte."""
    return [ln[ln.index(BACKSLASH):] for ln in _escape_lines(js)]


def test_the_merge_kept_every_escape_exactly() -> None:
    """THE DEFECT: the merged copy's regexes were double-escaped and every one
    of them was invalid."""
    sources = _escape_tails(JS_EXTRACT_CONTENT) + _escape_tails(JS_EXTRACT_TRUNCATIONS)

    for tail in _escape_tails(JS_EXTRACT_PAGE_TEXT):
        assert tail in sources, (
            f"escaping is not verbatim from a live-verified constant: {tail!r}"
        )


def test_the_references_still_carry_escapes() -> None:
    """Guards the guard: if the constants stop containing backslashes the test
    above passes vacuously."""
    assert _escape_tails(JS_EXTRACT_CONTENT)
    assert _escape_tails(JS_EXTRACT_TRUNCATIONS)
    assert _escape_tails(JS_EXTRACT_PAGE_TEXT)


def test_no_backslash_is_doubled() -> None:
    """The exact shape of the bug: a JS regex escape written twice over."""
    assert BACKSLASH * 2 not in JS_EXTRACT_PAGE_TEXT
    assert BACKSLASH * 2 not in JS_EXTRACT_CONTENT
    assert BACKSLASH * 2 not in JS_EXTRACT_TRUNCATIONS


def test_the_merged_constant_returns_both_halves() -> None:
    """It must ask for the text AND the repairs, or the merge silently dropped
    one of its two jobs."""
    assert "truncations" in JS_EXTRACT_PAGE_TEXT
    assert "innerText" in JS_EXTRACT_PAGE_TEXT
    assert "getAttribute('title')" in JS_EXTRACT_PAGE_TEXT
