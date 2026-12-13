"""A citation year satisfied "how many", and "the 3rd" satisfied nothing.

MEASURED live on OB09/OB10/OB11, instrumented: each ran ONE `static_data_query`
step, returned page chrome, and reported `stop_reason=verified_success` with
ZERO synthetic refusals. `_run_came_back_empty` is the gate that would have sent
those runs to a better source, and it let them through:

    OB11  kinds=['count']  "...state population totals ... for years 2020 to 2025"
          -> count matched '2020','2025'          -> came_back_empty = False
    OB09  kinds=['date']   "OECD (2023) - with minor processing by Our World in Data"
          -> date  matched '2023'                 -> came_back_empty = False

The cause is not the gate's logic, it is the value patterns it asks:

    VALUE_PATTERNS["count"] == r"\\b\\d[\\d,]{1,}(?:\\.\\d+)?\\b"    # any 2+ digit number

which is wrong in BOTH directions at once, and the second direction is the one
that matters more:

  TOO BROAD  -- a bare year is a number, so `2023` in a citation and `2020 to
     2025` in navigation chrome both count as "a count was found". A year is
     already the DATE kind; letting it double as count evidence means two
     distinct kinds share one piece of evidence.

  TOO NARROW -- the CORRECT answer to OB11, "Florida is the 3rd most populous
     U.S. state.", matches NOTHING. `\\b\\d[\\d,]{1,}` needs two digit
     characters and `3rd` has one. So the right answer to an ordinal question
     was judged empty-handed, and the run would have kept hunting after finding
     it.

A ranking question ("which is the third most populous") is answered by an
ORDINAL, and the count pattern could not see one. Fixed in the pattern itself
rather than at the gate, because a year is not a count anywhere in this system
and an ordinal is a count everywhere -- `retain_value_lines` and
`_compress_dump_to_values` ask the same question and had the same blind spot.

Bounded deliberately: only a BARE `19xx`/`20xx` year is excluded, which is
exactly what the date pattern already recognises. "1500 employees", "2,020
units" and "84.1" keep their count evidence, so an ordinary quantity is
untouched.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.orchestrator import _run_came_back_empty
from hydra_aci.text_scoring import VALUE_PATTERNS, goal_value_types

OB11_GOAL = (
    "According to the U.S. Census Bureau's latest population estimates, "
    "which U.S. state is the third most populous?"
)
OB11_CHROME = (
    "This page features files containing state population totals and components "
    "of change for years 2020 to 2025. For the most recent data available, "
    "please refer to"
)


def _count(text: str):
    return VALUE_PATTERNS["count"].findall(text)


def test_a_bare_year_is_not_count_evidence():
    """THE REGRESSION, half one -- a citation year answered "how many"."""
    assert not _count("2023")
    assert not _count("OECD (2023)")
    assert not _count("for years 2020 to 2025")


def test_a_year_is_still_date_evidence():
    """It was never the date kind that was wrong."""
    assert VALUE_PATTERNS["date"].search("OECD (2023)")
    assert VALUE_PATTERNS["date"].search("for years 2020 to 2025")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1500 employees", "1500"),
        ("2,020 units shipped", "2,020"),
        ("84.1", "84.1"),
        ("a population of 23,190,000", "23,190,000"),
        ("20200 items", "20200"),
    ],
)
def test_an_ordinary_quantity_keeps_its_count_evidence(text, expected):
    """The exclusion is a bare 19xx/20xx year and nothing else."""
    assert expected in _count(text), text


@pytest.mark.parametrize(
    "text", ["the 3rd most populous", "ranked 21st overall", "the third most populous"]
)
def test_an_ordinal_is_count_evidence(text):
    """THE REGRESSION, half two -- a ranking question is answered by an ordinal
    and the pattern could not see one."""
    assert _count(text), text


def test_the_chrome_that_passed_now_reads_as_empty_handed():
    """THE MEASURED CASE -- this reported verified_success at one step."""
    assert goal_value_types(OB11_GOAL) == ["count"]
    assert _run_came_back_empty({"answer": OB11_CHROME}, OB11_GOAL) is True


@pytest.mark.parametrize(
    "answer",
    [
        "Florida is the 3rd most populous U.S. state.",
        "Florida is the third most populous U.S. state.",
    ],
)
def test_the_correct_answer_is_not_judged_empty(answer):
    """It was, before -- so the run would have kept hunting after finding it."""
    assert _run_came_back_empty({"answer": answer}, OB11_GOAL) is False


def test_a_dated_measurement_still_carries_both_kinds():
    """OB09's shape: the figure is the count, the year is the date. Neither may
    stand in for the other."""
    good = "Japan life expectancy at birth was 84.1 years in 2023."
    assert "84.1" in _count(good)
    assert VALUE_PATTERNS["date"].search(good)


def test_a_citation_alone_does_not_answer_a_count_goal():
    """OB09's actual answer, judged against a goal that seeks a figure."""
    assert _run_came_back_empty(
        {"answer": "OECD (2023) - with minor processing by Our World in Data"},
        "how many years is the life expectancy figure shown",
    ) is True


def test_an_empty_or_absent_answer_is_still_empty():
    """The common path must not move."""
    assert _run_came_back_empty({"answer": ""}, OB11_GOAL) is True
    assert _run_came_back_empty({}, OB11_GOAL) is True
