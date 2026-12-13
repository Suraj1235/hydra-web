"""One read is enough to know a page did not carry what the goal asked for.

`_url_needing_a_browser` needs TWO reads to conclude anything: either
`_UNRENDERABLE_READS_BEFORE_BROWSER` failures, or `_DISTINCT_URLS_SAME_CONTENT`
different urls answering with the same shell fingerprint. Both are evidence about
the PATH, and both are cheap and correct once you have them.

The case they cannot see is the single read that SUCCEEDS and is missing what was
asked for. MEASURED live -- R03, "India's total population for the most recent
year, and which year is it for":

    status=budget_exhausted  steps=3  browser=False
    answer: "The most recent year is 2025, but the corresponding population
             value is missing."

Three steps, no answer, no escalation. The read succeeded and returned a real
page, so the unrenderable signal could not fire; each url was distinct, so the
duplicate-fingerprint signal could not either. The run said in its own words that
the value it was sent for was not there, and still never opened a browser.

There is a signal available on the FIRST read that neither existing one uses:
what the goal is looking for. `goal_value_types` says this goal seeks a date AND
a count; `retain_value_lines` finds the year and no population. A substantial page
missing a kind of value the question asks for is either the wrong page or an
unrendered one, and both are answered by opening it properly.

ANY missing kind, not all of them -- see
`test_a_page_missing_ONE_of_two_sought_kinds_escalates`. The first version of
this required every kind to be absent, which made exactly the R03 page look
answered.

Honest about its reach: this does NOT fix R14, which the first draft of this file
claimed. Measured, R14's reads are not shells at all --
`github.com/pallets/flask/releases` carries versions and dates in 20,000 chars;
the first release is simply on the LAST page of a long list and the run walks
forward from the first. That is a pagination-direction defect and needs its own
change. A test written against an assumed cause would have passed while the axis
stayed broken.

Bounded deliberately, because escalating costs a browser launch:
  * only when the goal seeks a TYPED value -- a prose question ("what is the
    refund policy") implies no kind and is exempt entirely;
  * only when the read SUCCEEDED and returned substantial text -- an empty or
    failed read is the other signal's business, and this must not double-count
    it;
  * the two-read signals still win when they fire, because evidence about the
    path is stronger than evidence about one page.

NOT link density, which was the first design here and was measured wrong: the
live shell had a 0.00 link-to-text ratio while real content pages ran 0.75-0.90.
The signal was inverted, and shipping it would have escalated on exactly the
pages that were fine.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.orchestrator import _url_needing_a_browser

VERSION_GOAL = (
    "What was the very first version of Flask ever released, and on what date? "
    "Get it from the project's own repository history."
)
PROSE_GOAL = "What is the refund policy for annual plans?"

SHELL = (
    "Skip to content\nProduct\nSolutions\nResources\nOpen Source\nEnterprise\n"
    "Pricing\nSearch or jump to...\nSign in\nSign up\nLoading...\n"
    "You can't perform that action at this time.\n" * 6
)
REAL = (
    "## 0.1\nReleased 2010-04-16\nInitial public release of Flask.\n"
    "## 0.2\nReleased 2010-05-12\n"
)


def _read(url: str, content: str, ok: bool = True) -> dict:
    return {
        "tool": "read_web_page",
        "args": {"url": url},
        "success": ok,
        "status": "success" if ok else "failed",
        "content": content,
    }


def test_one_read_carrying_no_sought_value_asks_for_a_browser():
    history = [_read("https://github.com/pallets/flask/tags", SHELL)]
    assert _url_needing_a_browser(history, goal=VERSION_GOAL) == (
        "https://github.com/pallets/flask/tags"
    )


def test_a_page_that_carries_the_value_is_left_alone():
    history = [_read("https://github.com/pallets/flask/tags", REAL)]
    assert _url_needing_a_browser(history, goal=VERSION_GOAL) is None


def test_the_live_shape_escalates_on_the_first_read_not_the_twenty_sixth():
    """R14: 26 steps, every read a DIFFERENT url with DIFFERENT bytes, so the
    duplicate-fingerprint signal could never fire."""
    history = [
        _read(f"https://github.com/pallets/flask/tags?page={i}", SHELL + f"\npage {i}")
        for i in range(1, 5)
    ]
    assert _url_needing_a_browser(history, goal=VERSION_GOAL) is not None


# -- the bounds -------------------------------------------------------------


def test_a_goal_seeking_no_typed_value_never_escalates_this_way():
    """A prose question implies no kind, so "carries none of them" is vacuous and
    would fire on every page."""
    history = [_read("https://example.com/policy", SHELL)]
    assert _url_needing_a_browser(history, goal=PROSE_GOAL) is None


def test_a_failed_read_is_not_counted_here():
    """That is the other signal's business; double-counting it would escalate a
    single transport blip."""
    history = [_read("https://example.com/x", "", ok=False)]
    assert _url_needing_a_browser(history, goal=VERSION_GOAL) is None


def test_a_thin_read_is_not_counted_here():
    history = [_read("https://example.com/x", "Loading")]
    assert _url_needing_a_browser(history, goal=VERSION_GOAL) is None


def test_no_goal_keeps_the_old_behaviour_exactly():
    """Every existing caller that passes no goal must be byte-for-byte
    unchanged."""
    history = [_read("https://example.com/x", SHELL)]
    assert _url_needing_a_browser(history) is None


@pytest.mark.parametrize(
    "goal,content",
    [
        ("what is the price of the annual plan", "Sign in\nMenu\nLoading...\n" * 40),
        ("when was it released", "Skip to content\nSearch\nSign up\n" * 40),
    ],
)
def test_it_generalises_across_value_types(goal, content):
    """Sized past `_VALUELESS_READ_MIN_CHARS` on purpose -- the live shell was
    9,134 chars, and a 200-char fixture would be testing the thin-read exemption
    rather than this signal."""
    history = [_read("https://example.com/p", content)]
    assert _url_needing_a_browser(history, goal=goal) == "https://example.com/p"


def test_a_page_missing_ONE_of_two_sought_kinds_escalates():
    """MEASURED on R03 -- "India's total population for the most recent year, and
    which year". `goal_value_types` is ['date', 'count']; the page carried the
    year and not the population, and the run answered "the most recent year is
    2025, but the corresponding population value is missing."

    Requiring every kind to be absent made that page look answered: one type
    matched, the retained list was non-empty, and a read missing the actual
    subject of the question passed as content."""
    goal = "India's total population for the most recent year, and which year is it for"
    year_only = (
        "Indicator: Population, total\nCountry: India\nMost recent year: 2025\n"
        + "Notes about the dataset and its collection methodology.\n" * 20
    )
    history = [_read("https://data.worldbank.org/indicator/SP.POP.TOTL", year_only)]
    assert _url_needing_a_browser(history, goal=goal) is not None, (
        "a page carrying the year but not the population passed as an answer"
    )


def test_a_page_carrying_BOTH_sought_kinds_is_left_alone():
    goal = "India's total population for the most recent year, and which year is it for"
    both = (
        "Population, total - India\n2025\n1,438,069,596\n"
        + "Notes about the dataset and its collection methodology.\n" * 20
    )
    assert _url_needing_a_browser([_read("https://x.test/p", both)], goal=goal) is None
