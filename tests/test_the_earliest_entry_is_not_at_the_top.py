"""A goal asking for the EARLIEST entry must not be answered from the newest.

INVESTIGATED on R14 -- "What was the very first version of Flask ever released,
and on what date?" The changelog IS fetched in full (73,507 chars, no
truncation), and `retain_value_lines` then walks lines in ASCENDING index order,
takes the first match per type, and breaks. Its own docstring says why: "the head
of a page is the likeliest answer location for a value read."

That is right for most pages and exactly backwards here. CHANGES.rst is
reverse-chronological, so the first version-shaped and date-shaped lines in the
document are the NEWEST release. MEASURED, the answer began:

    Version 3.2.0
    -------------
    Unreleased
    - Drop support for Python 3.9.

Flask 0.1 and its 2010 date are at the END of the file.

`_goal_wants_the_oldest` already exists and correctly matches "very first" --
but its only call site feeds `_last_page_url`, i.e. it is wired solely to
page-walking. A raw file has no pager, so the signal cannot reach retention even
in principle.

The class is order-blind retention: changelogs, release notes, commit logs,
newest-first forum archives and "latest posts" listings are all
reverse-chronological, and a goal can explicitly ask for the other end.

WIDENS, never flips. Blindly preferring the last match breaks a
forward-chronological source (a timeline written oldest-first, a numbered list
where item 1 already is earliest) and risks landing on a trailing footer line
instead of real content. So both ends are retained and the composer sees the
range it must choose from.
"""
from __future__ import annotations

from hydra_aci.text_scoring import retain_value_lines

CHANGELOG = [
    "Version 3.2.0",
    "Unreleased",
    "Drop support for Python 3.9.",
    "Version 3.1.2",
    "Released 2025-07-14",
    "Version 1.0",
    "Released 2018-04-26",
    "Version 0.1",
    "Released 2010-04-16",
    "First public release.",
]

OLDEST_GOAL = "What was the very first version of Flask ever released, and on what date?"
NEWEST_GOAL = "What is the latest version of Flask and when was it released?"


def test_the_earliest_entry_is_retained():
    kept = " ".join(line for _, line in retain_value_lines(CHANGELOG, OLDEST_GOAL))
    assert "0.1" in kept or "2010-04-16" in kept, kept


def test_the_newest_entry_is_still_retained_for_a_latest_goal():
    kept = " ".join(line for _, line in retain_value_lines(CHANGELOG, NEWEST_GOAL))
    assert "3.2.0" in kept or "3.1.2" in kept, kept


def test_an_oldest_goal_keeps_both_ends():
    """WIDENS, never flips: a forward-chronological source must not be broken by
    blindly preferring the tail, so both ends survive and the composer chooses."""
    kept = " ".join(line for _, line in retain_value_lines(CHANGELOG, OLDEST_GOAL))
    assert ("3.2.0" in kept or "3.1.2" in kept) and ("0.1" in kept or "2010" in kept)


def test_reading_order_is_preserved():
    rows = retain_value_lines(CHANGELOG, OLDEST_GOAL)
    assert [i for i, _ in rows] == sorted(i for i, _ in rows)


def test_a_forward_chronological_source_still_works():
    """A timeline written oldest-first: the earliest entry IS at the top, and
    preferring the tail would have answered with the newest."""
    timeline = [
        "1991 - first release",
        "2000 - version 2.0",
        "2026 - version 3.0",
    ]
    kept = " ".join(line for _, line in retain_value_lines(timeline, "what year was it first released"))
    assert "1991" in kept, kept


def test_a_goal_with_no_direction_is_unchanged():
    kept = retain_value_lines(CHANGELOG, "what versions are listed")
    assert kept  # still retains, just no direction preference applied


def test_an_empty_page_is_safe():
    assert retain_value_lines([], OLDEST_GOAL) == []
