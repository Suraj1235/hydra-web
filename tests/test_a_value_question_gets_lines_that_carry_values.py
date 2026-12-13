"""A question seeking a typed value must get back lines that CARRY that value.

MEASURED live -- "what is the latest stable version of Go", target
go.dev/doc/devel/release, the page that lists every Go release:

    [1] tool=direct_fetch_data  len=1797
        matches: [{"path": "line:84", "value": "This page summarizes the changes
                   between official stable releases of Go."},
                  {"path": "line:91", ...
        first version anywhere in the result: go1.12.2
    answer: "The latest stable version of Go is Go 1"

The page carries `go1.26.5`. The driver was handed prose ABOUT releases and one
stale version line, re-queried, was refused by the repeated-read guard, and
answered "Go 1" -- the phrase in the page's opening sentence.

The cause is structural, not a tuning miss. `rank_lines` scores a line by
IDF-weighted overlap with the query's words, and

    "go1.26.5 (released 2026-07-08)"

shares NO word with "latest stable version" -- it scores ~0 and can never enter
the top-N -- while

    "This page summarizes the changes between official stable releases of Go."

shares three and ranks first. A value line then gets ONE force-kept slot after
the ranking, which on a page listing a hundred releases is whichever appears
first in the file.

So the ranking is asking the wrong question. "What is the latest stable version"
is not answered by the line that talks the most about versions; it is answered by
a line that CONTAINS one. When the query seeks a typed value, part of the budget
is reserved for lines carrying that type, ordered by their own relevance, and the
rest keeps working exactly as it does -- headings and context still come through,
because a bare list of numbers with no labels is its own failure.

A query implying no typed value reserves nothing and is byte-for-byte unchanged.
"""
from __future__ import annotations

import re

import pytest

from hydra_aci.action_executor import ActionExecutor

# Shaped like the live page: prose that matches the query words, and version
# lines that match none of them.
GO_PAGE = "\n".join(
    [
        "# Release History",
        "This page summarizes the changes between official stable releases of Go.",
        "See the Go release policy for more about release scheduling.",
        "Note that the latest stable release is always recommended.",
        "## go1.26.5",
        "go1.26.5 (released 2026-07-08) includes security fixes to the runtime.",
        "## go1.26.4",
        "go1.26.4 (released 2026-06-10) includes fixes to the compiler.",
        "## go1.12.2",
        "go1.12.2 (released 2019-04-05) includes fixes to the go command.",
    ]
    + [f"Filler prose about stable release scheduling number {i}." for i in range(40)]
)

QUERY = "latest stable version"


def _values(matches):
    return [m["value"] for m in matches]


def test_a_version_line_is_returned_at_all():
    got = " ".join(_values(ActionExecutor._search_text_payload(GO_PAGE, QUERY)))
    assert re.search(r"go1\.26\.5", got), (
        f"the page's current version never reached the driver: {got[:400]!r}"
    )


def test_more_than_one_version_line_survives():
    """One retained line cannot answer "which is latest" on a page of releases --
    the driver needs enough of them to see the ordering."""
    got = _values(ActionExecutor._search_text_payload(GO_PAGE, QUERY))
    versions = {
        m.group(0) for line in got for m in re.finditer(r"go1\.\d+(?:\.\d+)?", line)
    }
    assert len(versions) >= 2, f"only {versions} survived the cut"


def test_context_still_comes_through():
    """A bare column of numbers is its own failure -- the driver needs the
    headings and prose that say what they ARE."""
    got = " ".join(_values(ActionExecutor._search_text_payload(GO_PAGE, QUERY)))
    assert "stable releases of Go" in got or "Release History" in got


def test_the_result_stays_bounded():
    got = ActionExecutor._search_text_payload(GO_PAGE, QUERY, limit=15)
    assert len(got) <= 15


# -- the same rule for the other value types --------------------------------


@pytest.mark.parametrize(
    "query,payload,needle",
    [
        (
            "what is the price of the annual plan",
            "\n".join(
                ["Our pricing page explains every plan and its price in detail."]
                + [f"Plan detail line about price and billing {i}." for i in range(40)]
                + ["Annual", "$149.00"]
            ),
            "$149.00",
        ),
        (
            "when was it released",
            "\n".join(
                ["This page records the release date of every published edition."]
                + [f"Notes about release scheduling and dates {i}." for i in range(40)]
                + ["Published", "14 March 2026"]
            ),
            "14 March 2026",
        ),
    ],
)
def test_it_generalises_across_value_types(query, payload, needle):
    got = " ".join(_values(ActionExecutor._search_text_payload(payload, query)))
    assert needle in got, f"{needle!r} never reached the driver"


# -- the no-value path is untouched -----------------------------------------


def test_a_query_seeking_no_typed_value_is_unchanged():
    payload = "\n".join(
        [f"Paragraph {i} about the refund policy and how returns work." for i in range(30)]
    )
    query = "what is the refund policy"
    got = ActionExecutor._search_text_payload(payload, query)
    assert got, "a non-value query must still return its ranked lines"
    assert all("refund" in m["value"] or "return" in m["value"] for m in got)


def test_reading_order_is_preserved():
    got = ActionExecutor._search_text_payload(GO_PAGE, QUERY)
    indices = [int(m["path"].split(":")[1]) for m in got if m["path"].startswith("line:")]
    assert indices == sorted(indices), f"lines came back out of order: {indices}"


def test_each_sought_type_gets_reserve_of_its_own():
    """A goal seeking a date AND a count, on a page where year-like numbers
    appear far more often than the count. Allocating the reserve to "any value
    pattern" spends it all on the abundant type and never keeps the rare one --
    the exact failure `retain_value_lines` was built to stop. Round-robin per
    type keeps both."""
    page = "\n".join(
        [f"Indicator note for the year 20{10 + i} on this dataset." for i in range(30)]
        + ["Population, total", "1,438,069,596"]
    )
    query = "what is the total population for the most recent year"
    got = " ".join(_values(ActionExecutor._search_text_payload(page, query)))
    assert "1,438,069,596" in got, f"the count was crowded out by dates: {got[:300]!r}"
    assert re.search(r"\b20\d{2}\b", got), "the date was crowded out by the count"
