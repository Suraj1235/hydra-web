"""A clock time is a kind of value the web is full of, and Hydra could not see it.

MEASURED on R09 across three baseline passes -- "What is the current UTC time
right now, to the minute? Give it as HH:MM and say it is UTC":

    status=budget_exhausted  steps=4   (identical in all three passes)
    answer: ""                          <- the empty string

An empty answer is the worst shape a run has: not a wrong value, not a partial
one, nothing at all. The cause is that `time` is not one of the value kinds:

    goal_value_types("...current UTC time... as HH:MM...")  ->  []

With no kind, every kind-aware behaviour downstream switches itself off, and each
one is individually correct to do so:

  * `retain_value_lines` retains nothing, so the line carrying "09:42" is not
    protected from the top-N cut;
  * `_search_text_payload`'s reserve reserves nothing, so a time page's ranked
    lines are chosen purely by word overlap with a question whose words ("current",
    "right now") appear nowhere near the digits;
  * `_run_came_back_empty` exempts the goal, so the better-source fallback never
    fires for it;
  * destination ranking loses its data-kind fitness signal for the goal.

Four mechanisms went quiet at once, which is why the answer came back empty
rather than merely wrong.

Clock times are not a niche: opening hours, departure and arrival times, schedule
rows, "last updated" stamps and event listings are all times, and none of them
are dates. `date` does not cover them -- "09:42" contains no year, no month name
and no slash-separated triple, so every existing pattern misses it.

The keyword side is word-bounded for the reason recorded three times already in
this codebase: `time` inside `sometimes`, `timeline` and `timezone` would
classify half the web's goals as time goals, exactly as `version` inside
`conversion` and `order` inside `author order` did.
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import (
    VALUE_PATTERNS,
    goal_value_types,
    retain_value_lines,
)


# -- the goal implies a time -------------------------------------------------


@pytest.mark.parametrize(
    "goal",
    [
        "What is the current UTC time right now, to the minute? Give it as HH:MM.",
        "what time does the store open",
        "when does the next train depart, give the time",
        "what are the opening hours on Sunday",
        "at what o'clock does the session start",
    ],
)
def test_a_goal_asking_for_a_clock_time_says_so(goal):
    assert "time" in goal_value_types(goal), goal


@pytest.mark.parametrize(
    "goal",
    [
        "sometimes the build fails, why",          # 'time' inside 'sometimes'
        "explain the project timeline",            # inside 'timeline'
        "what timezone is the server in",          # inside 'timezone'
        "how many times did it retry",             # 'times' as a count word
    ],
)
def test_the_substring_trap_is_avoided(goal):
    """`version` inside `conversion` and `order` inside `author order` each cost
    a live failure earlier in this campaign. A four-letter word makes it likelier,
    not less."""
    assert "time" not in goal_value_types(goal), goal


# -- the pattern finds one ---------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "09:42",
        "The current time is 21:07 UTC.",
        "Doors open at 7:30 pm",
        "Departs 06:05:30",
        "Last updated 2026-05-20T09:42:28Z",
    ],
)
def test_a_clock_time_is_recognised_in_text(text):
    assert VALUE_PATTERNS["time"].search(text), text


@pytest.mark.parametrize(
    "text",
    [
        "Version 3.14.6",
        "Released 2010-04-16",
        "1,438,069,596 people",
        "a ratio of 16:9",          # an aspect ratio is not a time
    ],
)
def test_things_that_are_not_times_are_not_matched(text):
    assert not VALUE_PATTERNS["time"].search(text), text


# -- and it survives the cut -------------------------------------------------


def test_the_time_line_is_retained_from_a_page_of_prose():
    """The whole point: the answer line carries no word from the question, so
    only kind-aware retention can keep it."""
    goal = "What is the current UTC time right now, to the minute?"
    lines = (
        ["Notes about how this clock is synchronised and why it may drift."] * 30
        + ["09:42"]
    )
    kept = retain_value_lines(lines, goal)
    assert any("09:42" in line for _, line in kept), kept


def test_a_goal_wanting_a_time_and_a_date_keeps_both():
    goal = "what date and what time does the event start"
    kinds = goal_value_types(goal)
    assert {"date", "time"} <= set(kinds), kinds
    kept = retain_value_lines(["Starts 2026-05-20", "at 19:30"], goal)
    body = " ".join(line for _, line in kept)
    assert "2026-05-20" in body and "19:30" in body


# -- a percentage is a kind too, found the same way ------------------------


@pytest.mark.parametrize(
    "goal",
    [
        "What share of the worldwide browser market does Chrome have? Give the "
        "percentages to one decimal place.",
        "what percentage of users are on mobile",
        "what proportion of the budget goes to salaries",
    ],
)
def test_a_goal_asking_for_a_percentage_says_so(goal):
    """MEASURED on R12, the same shape as R09: `goal_value_types` returned [] for
    a market-share question, so every kind-aware mechanism went quiet and the run
    returned the page's own text with "Chrome 68.22 %" buried in it."""
    assert "percent" in goal_value_types(goal), goal


def test_a_file_sharing_question_is_not_a_percentage_goal():
    """"share" alone would match "shared"/"shares" through the inflection allowance
    -- the substring trap again."""
    assert "percent" not in goal_value_types("where is the shared drive")


@pytest.mark.parametrize(
    "text,hit",
    [
        ("Chrome 68.22 %", True),
        ("Safari 16.47%", True),
        ("68 percent of users", True),
        ("a 50 per cent cut", True),
        ("version 3.14.6", False),
        ("1,438,069,596 people", False),
    ],
)
def test_a_percentage_is_recognised_in_text(text, hit):
    assert bool(VALUE_PATTERNS["percent"].search(text)) is hit, text


def test_the_share_line_survives_the_cut():
    goal = "What share of the browser market does Chrome have?"
    kept = retain_value_lines(
        ["Browsers Percentage Market Share", "Chrome 68.22 %", "Safari 16.47 %"],
        goal,
    )
    assert any("68.22" in line for _, line in kept), kept


def test_the_suite_phrasing_is_recognised():
    """MEASURED on R09: the live goal is "the exact time in UTC", which no phrase
    list contained. A keyword may now be a compiled pattern used verbatim, so the
    kind expresses "the word time, never times" instead of enumerating every
    phrasing that might contain it."""
    assert "time" in goal_value_types(
        "What is the exact time in UTC right now, to the minute? Tell me where "
        "you read it."
    )


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("how many times did it retry", "count"),   # plural means a count
        ("set a timer for 5 minutes", None),
        ("explain the project timeline", None),
        ("what timezone is the server in", None),
    ],
)
def test_the_inflection_allowance_no_longer_swallows_these(goal, expected):
    kinds = goal_value_types(goal)
    assert "time" not in kinds, goal
    if expected:
        assert expected in kinds, goal


def test_an_empty_answer_is_empty_handed_whatever_the_goal_seeks():
    """MEASURED on R09: `answer: None`, `came_back_empty: False`, zero fallback
    calls -- the no-kind check short-circuited above the empty check, so a run
    producing literally nothing was exempt from every recovery path."""
    from hydra_aci.runtime.orchestrator import _run_came_back_empty

    assert _run_came_back_empty({"answer": None}, "what is the refund policy")
    assert _run_came_back_empty({"answer": ""}, "summarise this page")
    assert not _run_came_back_empty(
        {"answer": "Refunds are allowed within 30 days."},
        "what is the refund policy",
    )


# -- a hex identifier is a kind too: the same gap, a fourth time -----------


@pytest.mark.parametrize(
    "goal",
    [
        "Use an online SHA-256 hash generator to hash `hydra-aci` and give me "
        "the full hex digest it produces.",
        "what is the commit sha of the latest release",
        "what is the md5 checksum of the download",
        "what uuid does the api return",
        "what is the etag on that response",
    ],
)
def test_a_goal_asking_for_a_hex_identifier_says_so(goal):
    """MEASURED on R10, byte-identical across BOTH passes -- deterministic, not
    flaky: the run answered `{"SHA-256 hash value": "256-bit 64 chars"}`, a
    DESCRIPTION of a digest rather than a digest. With no kind, nothing retained
    a hex line, nothing reserved budget for one, and the empty-answer check
    exempted the goal so no recovery fired -- the same four mechanisms that went
    quiet for a clock time and for a percentage."""
    assert "hexid" in goal_value_types(goal), goal


@pytest.mark.parametrize(
    "text,hit",
    [
        ("eabdb8ed8ff1a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f607182930", True),
        ("a1b2c3d", True),                                   # abbreviated commit sha
        ("#ff8800", True),                                   # hex colour
        ("550e8400-e29b-41d4-a716-446655440000", True),      # uuid
        ("256-bit 64 chars", False),                         # the live placeholder
        ("facade", False),                                   # hex-shaped English
        ("decade", False),
        ("version 3.14.6", False),
    ],
)
def test_a_hex_identifier_is_recognised_in_text(text, hit):
    assert bool(VALUE_PATTERNS["hexid"].search(text)) is hit, text


def test_hash_alone_is_not_a_keyword():
    """`#hashtag` and "hash out a plan" are ordinary English. A too-eager keyword
    is the trap that cost live failures for compare/comparison, order/author
    order, version/conversion and time/times."""
    assert "hexid" not in goal_value_types("list the trending hashtags")
    assert "hexid" not in goal_value_types("let us hash out the plan")
