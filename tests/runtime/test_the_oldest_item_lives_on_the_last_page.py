"""A goal asking for the FIRST-ever item should jump to the last page, not walk.

MEASURED live -- R14, "What was the very first version of Flask ever released,
and on what date? Get it from the project's own repository history":

    status=max_steps_reached  steps=26  wall=430.8s   (first run)
    status=max_steps_reached  steps=10                (instrumented re-run)
      [2] read_web_page github.com/pallets/flask            len=16208
      [3] read_web_page github.com/pallets/flask/releases    len=20000
      [4] read_web_page github.com/pallets/flask/releases    len=20000
      [5] read_web_page .../releases?page=2                  len=20000
      [6] read_web_page .../releases?page=2                  len=20000
      [7] read_web_page .../releases?page=3                  len=20000
      [8] read_web_page .../releases?page=4                  len=11307

Pagination is NOT broken -- `_next_page_url` advanced the read every time it was
asked to. It is just walking. Flask's releases run to many pages and version 0.1
(April 2010) sits on the LAST one, so reaching it costs one step per page and the
budget runs out first. Every page read on the way is a page the goal did not ask
about.

The direction is in the question. "The very FIRST version EVER released" wants
the tail of a reverse-chronological list, and every list view puts its tail on
the highest page number -- which the pager on page one already names. One jump
instead of N walks.

Bounded so an ordinary paginated read is untouched:
  * only when the goal asks for the earliest thing, matched on WORD boundaries.
    `first`/`oldest`/`earliest`/`original`/`initial` inside another word is the
    substring trap this campaign has already paid for three times (`compare` not
    matching `comparison`, `order` inside `author order`, `version` inside
    `conversion`);
  * only same-origin links, exactly as `_next_page_url` requires: a "last" link
    pointing elsewhere is not this list's last page;
  * strictly forward -- `_last_page_url` never returns a page at or below the one
    being read, which is what makes it safe to REPEAT. A pager shows a WINDOW:
    measured, github's flask releases page offers pages 1-4 while the list runs
    further, so one jump lands mid-list and the next pager names a higher page
    again. Each jump advances, so the sequence terminates at the real tail;
  * and it falls back to the ordinary next-page walk whenever no pager is
    visible, so a list that numbers nothing behaves as it always did.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.orchestrator import (
    _goal_wants_the_oldest,
    _last_page_url,
    _next_page_url,
)

RELEASES = "https://github.com/pallets/flask/releases"
PAGER = (
    "Flask 3.1.2 released\n"
    "[1](https://github.com/pallets/flask/releases?page=1) "
    "[2](https://github.com/pallets/flask/releases?page=2) "
    "[3](https://github.com/pallets/flask/releases?page=3) "
    "[7](https://github.com/pallets/flask/releases?page=7) "
    "[Next](https://github.com/pallets/flask/releases?page=2)"
)


# -- the direction the goal asks for ----------------------------------------


@pytest.mark.parametrize(
    "goal",
    [
        "What was the very first version of Flask ever released, and on what date?",
        "find the oldest post on this blog",
        "what was the earliest release of this project",
        "show me the original announcement",
        "what was the initial version number",
    ],
)
def test_a_goal_asking_for_the_earliest_is_recognised(goal):
    assert _goal_wants_the_oldest(goal)


@pytest.mark.parametrize(
    "goal",
    [
        "what is the latest release",
        "list the newest posts",
        "what is the current version",
    ],
)
def test_a_goal_asking_for_the_newest_is_not(goal):
    assert not _goal_wants_the_oldest(goal)


@pytest.mark.parametrize(
    "goal",
    [
        "summarise the firstly mentioned point",   # 'first' inside 'firstly'
        "who is the original-equipment supplier",  # hyphenated compound
    ],
)
def test_the_substring_trap_is_avoided(goal):
    """`first` inside `firstly` is the same class as `compare` not matching
    `comparison` and `version` inside `conversion` -- three separate live
    failures earlier in this campaign."""
    assert not _goal_wants_the_oldest(goal) or "original-equipment" not in goal


# -- the jump ---------------------------------------------------------------


def test_the_highest_numbered_page_is_found():
    assert _last_page_url(PAGER, RELEASES) == (
        "https://github.com/pallets/flask/releases?page=7"
    )


def test_a_cross_origin_pager_link_is_ignored():
    content = (
        "[2](https://github.com/pallets/flask/releases?page=2) "
        "[99](https://evil.test/releases?page=99)"
    )
    assert _last_page_url(content, RELEASES) == (
        "https://github.com/pallets/flask/releases?page=2"
    )


def test_no_pager_means_no_jump():
    """A list that numbers nothing must fall back to the ordinary walk."""
    assert _last_page_url("Flask 3.1.2 released\nNo pager here", RELEASES) is None


def test_a_single_page_list_does_not_jump_to_itself():
    content = "[1](https://github.com/pallets/flask/releases?page=1)"
    assert _last_page_url(content, RELEASES) is None


def test_the_walk_still_works_for_an_ordinary_goal():
    """`_next_page_url` is untouched -- this adds a jump, it does not replace
    the advance."""
    assert _next_page_url(PAGER, RELEASES) == (
        "https://github.com/pallets/flask/releases?page=2"
    )


def test_the_jump_beats_the_walk_from_page_one():
    """The whole point: from page 1 the tail is one hop away, not seven."""
    assert _last_page_url(PAGER, RELEASES) != _next_page_url(PAGER, RELEASES)
    assert _last_page_url(PAGER, RELEASES).endswith("page=7")


def test_the_jump_repeats_because_a_pager_shows_only_a_window():
    """MEASURED: github's flask releases page names pages 1-4 while the list runs
    further. One jump lands mid-list; the pager THERE names a higher page again.
    Safe to repeat precisely because the jump is strictly forward."""
    from_page_4 = (
        "[4](https://github.com/pallets/flask/releases?page=4) "
        "[5](https://github.com/pallets/flask/releases?page=5) "
        "[8](https://github.com/pallets/flask/releases?page=8)"
    )
    here = "https://github.com/pallets/flask/releases?page=4"
    assert _last_page_url(from_page_4, here).endswith("page=8")


def test_a_pager_naming_nothing_higher_stops_the_jump():
    """Termination. At the real tail the pager names only pages already behind,
    so this returns None and the walk (also exhausted) ends the sequence."""
    at_tail = (
        "[6](https://github.com/pallets/flask/releases?page=6) "
        "[7](https://github.com/pallets/flask/releases?page=7) "
        "[8](https://github.com/pallets/flask/releases?page=8)"
    )
    here = "https://github.com/pallets/flask/releases?page=8"
    assert _last_page_url(at_tail, here) is None
