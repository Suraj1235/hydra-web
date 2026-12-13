"""A page that lacks the data is answered by a different source, not a browser.

MEASURED across four off-board failures, all one class:

    OB01  read the SEC filing INDEX ("Open 10-Q filed 2026-07-31 ... Open 10-K")
          instead of the statement carrying net sales
    OB11  read the general "List of states and territories" article instead of a
          population ranking
    OB09  right page, wrong element -- returned the citation footer
    OB02  discovery timed out, leaving `{"atomic number": "p"}` placeholders

In each, Hydra reached a page that MENTIONS the subject rather than one that
CONTAINS the value.

When a substantial, successful read carries none of the value kinds the goal
seeks, the only response today is `_url_needing_a_browser` -- escalate and
render. That is right when the page is a JS shell whose content never arrived.
It is useless when the page simply does not hold the data: rendering a filing
index harder still produces a filing index.

The resolver already ranked ALTERNATES for exactly this, and they sit unused
until a run ends. So: when a read carries none of the sought kinds AND an unread
alternate destination exists, read the alternate first; fall back to the browser
when there is nothing left to try.

Bounded so it cannot loop or crowd out the browser path:
  * only for a goal seeking a TYPED value -- otherwise "carries none" is vacuous;
  * only alternates not already read, so a run cannot cycle two sources;
  * the browser escalation is preserved as the fallback, because a shell IS the
    other cause and this must not mask it.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import _next_source_to_try

GOAL = "What were Apple's net sales in the most recent fiscal year?"
INDEX_PAGE = (
    "Open 10-Q filed 2026-07-31 on SEC.gov\nLatest Filing\n10-Q\n"
    "Filed 2026-07-31 Period 2026-06-27 0000320193-26-000020\n"
    "Open 10-K filed 2025-10-31 on SEC.gov\nAnnual Report\n"
) * 3
STATEMENT = "Net sales $383,285 million for fiscal 2023.\n" * 3


def _read(url: str, content: str, ok: bool = True) -> dict:
    return {
        "tool": "read_web_page",
        "args": {"url": url},
        "success": ok,
        "status": "success" if ok else "failed",
        "content": content,
    }


def test_an_unread_alternate_is_preferred_over_a_browser():
    history = [_read("https://www.sec.gov/cgi-bin/browse-edgar", INDEX_PAGE)]
    alternates = [
        "https://www.sec.gov/cgi-bin/browse-edgar",   # already read
        "https://www.sec.gov/Archives/aapl-10k.htm",  # unread
    ]
    assert _next_source_to_try(history, GOAL, alternates) == (
        "https://www.sec.gov/Archives/aapl-10k.htm"
    )


def test_a_page_that_carries_the_value_is_left_alone():
    history = [_read("https://www.sec.gov/Archives/aapl-10k.htm", STATEMENT)]
    assert _next_source_to_try(history, GOAL, ["https://other.test/x"]) is None


def test_no_unread_alternate_means_no_redirect():
    """The browser escalation must still get its turn -- a JS shell is the OTHER
    cause of a valueless read and this must not mask it."""
    history = [_read("https://a.test/x", INDEX_PAGE)]
    assert _next_source_to_try(history, GOAL, ["https://a.test/x"]) is None
    assert _next_source_to_try(history, GOAL, []) is None


def test_a_goal_seeking_no_typed_value_never_redirects():
    history = [_read("https://a.test/x", INDEX_PAGE)]
    assert _next_source_to_try(
        history, "what is this filing about", ["https://b.test/y"]
    ) is None


def test_a_failed_read_does_not_trigger_it():
    """That is the unrenderable signal's business; double-counting a transport
    blip would burn an alternate for nothing."""
    history = [_read("https://a.test/x", "", ok=False)]
    assert _next_source_to_try(history, GOAL, ["https://b.test/y"]) is None


def test_a_thin_read_does_not_trigger_it():
    history = [_read("https://a.test/x", "Loading")]
    assert _next_source_to_try(history, GOAL, ["https://b.test/y"]) is None


def test_the_first_unread_alternate_wins_in_rank_order():
    """Alternates arrive ranked; the redirect must not reorder them."""
    history = [_read("https://a.test/x", INDEX_PAGE)]
    got = _next_source_to_try(
        history, GOAL, ["https://b.test/best", "https://c.test/next"]
    )
    assert got == "https://b.test/best"


def test_an_empty_history_does_nothing():
    assert _next_source_to_try([], GOAL, ["https://b.test/y"]) is None
