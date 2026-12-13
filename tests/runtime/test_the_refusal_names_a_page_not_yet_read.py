"""The refusal said "read a different URL" and named none. Now it can.

MEASURED on OB09 and OB05, both dying `corrective_turn_budget_exhausted`:

    correction 1: "...reading it again ... makes no progress. Reply done with
                   the answer from what you already have, or use a DIFFERENT
                   tool (e.g. read_web_page to read another URL/source)."
    correction 2: "...Proposing it once more ends the run with no answer ...
                   available: direct_fetch_data, read_web_page. If what you read
                   did not contain the answer, it may be on a LATER PAGE or a
                   different URL of the same site."

Advice with no address. The driver re-proposed the same call and the run ended.

I TRIED NAMING A URL TWICE BEFORE AND REVERTED BOTH TIMES -- once sourced from
`_first_unread_goal_url` (only returns urls named in the GOAL, and the goal named
none), once from `_next_page_url` (only understands pagination, and an index page
has none). Neither had a candidate to offer.

That changed when reads began carrying their page's own links. Measured on OB05,
eight history entries now hold 3-12 same-site links apiece. The candidate source
finally exists, so the refusal can stop giving directions without an address.

Chooses the most RECENT read's links first -- that page is where the driver
currently is -- and skips anything already read, because naming a page it has
seen is the re-read loop the guard exists to break.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import _unread_link_from_history

A = "https://www.debian.org/doc/manuals/project-history/index.en.html"
B = "https://www.debian.org/doc/manuals/project-history/releases.en.html"
C = "https://www.debian.org/doc/manuals/project-history/detailed.en.html"


def _read(url, links):
    return {"tool": "read_web_page", "args": {"url": url}, "links": list(links)}


def test_it_names_a_link_from_the_page_just_read():
    """THE REGRESSION -- a candidate exists and was not offered."""
    assert _unread_link_from_history([_read(A, [B, C])]) in (B, C)


def test_it_never_names_a_page_already_read():
    """Naming a page the driver has seen is the re-read loop itself."""
    history = [_read(A, [B, C]), _read(B, [A, C])]
    assert _unread_link_from_history(history) == C


def test_it_prefers_the_most_recent_page_s_links():
    """The latest read is where the driver currently is."""
    history = [_read(A, ["https://www.debian.org/old.html"]), _read(B, [C])]
    assert _unread_link_from_history(history) == C


def test_everything_read_means_no_suggestion():
    """Offering nothing is right when there is nothing new -- a wrong address is
    worse than none."""
    history = [_read(A, [B]), _read(B, [A])]
    assert _unread_link_from_history(history) is None


def test_no_links_anywhere_is_not_an_error():
    assert _unread_link_from_history([_read(A, [])]) is None
    assert _unread_link_from_history([]) is None


def test_trailing_slash_differences_still_count_as_read():
    """`/x` and `/x/` are the same page; suggesting one having read the other
    would restart the loop."""
    history = [_read(A + "/", [A])]
    assert _unread_link_from_history(history) is None


def test_malformed_entries_are_skipped():
    history = ["not a dict", {"tool": "x"}, _read(A, [B])]
    assert _unread_link_from_history(history) == B
