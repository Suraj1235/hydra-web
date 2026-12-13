"""Raw-web mode: the entry point a real user would give, navigation left undone.

Ten default targets pre-solve the task in the URL -- the API endpoint and question
id handed over (C1/C3/C12), the page already in edit mode (C15), the route computed
into the query string (C16), the job search already run (C23), the category already
open (C9), the exact doc page named (C7/C8). A curated deep link measures reading,
not operating.

The conversion is NOT "drop the target": measured, goal-only discovery lands C12 on
educative.io and C16 on distancesfrom.com -- different sites, silently changing what
those classes test -- and returns nothing for C23. So each override keeps the
DESTINATION and removes only the pre-solved part.
"""
from __future__ import annotations

from urllib.parse import urlparse

import benchmarks.realsite_board as board


def _by_name(tasks):
    return {t.n: t for t in tasks}


def test_build_tasks_is_still_the_curated_series():
    """`build_tasks()` stays the historical, pre-solved list -- `apply_raw_web`
    transforms it. Only the CLI DEFAULT flipped (`--curated` opts back in), so
    the historical series must still be reachable, unchanged, from here."""
    tasks = _by_name(board.build_tasks())
    assert tasks["C15"].target.endswith("?action=edit")
    assert tasks["C1"].target.startswith("https://api.github.com")
    assert "route=" in tasks["C16"].target


def test_raw_web_removes_the_pre_solved_part_of_every_converted_target():
    tasks = _by_name(board.apply_raw_web(board.build_tasks()))

    # already in edit mode -> must click Edit itself
    assert tasks["C15"].target == "https://en.wikipedia.org/wiki/Wikipedia:Sandbox"
    # API endpoint handed over -> must work from the repo page
    assert urlparse(tasks["C1"].target).hostname == "github.com"
    assert urlparse(tasks["C3"].target).hostname == "github.com"
    # route precomputed in the query -> must enter both endpoints
    assert urlparse(tasks["C16"].target).query == ""
    # search already executed -> must run the search
    assert urlparse(tasks["C23"].target).query == ""
    # category already open -> must navigate to it
    assert tasks["C9"].target == "https://books.toscrape.com"
    # the API route was the answer -> start from the human page
    assert urlparse(tasks["C12"].target).hostname == "stackoverflow.com"


def test_parameters_lost_from_the_url_are_restated_in_the_goal():
    """Stripping a query must not make the task unanswerable."""
    tasks = _by_name(board.apply_raw_web(board.build_tasks()))
    # The landmarks must match the coordinates verify_c16's ground truth measures
    # (-0.1194,51.5033 -> -0.1246,51.5007 == London Eye -> Big Ben). An earlier
    # revision of this test asserted "Trafalgar Square", which was the bug.
    c16 = tasks["C16"].goal.lower()
    assert "london eye" in c16 and "big ben" in c16
    c23 = tasks["C23"].goal.lower()
    assert "python" in c23 and "india" in c23
    assert "science" in tasks["C9"].goal.lower()


def test_classes_that_are_already_raw_are_untouched():
    before = _by_name(board.build_tasks())
    after = _by_name(board.apply_raw_web(board.build_tasks()))
    for name in ("C2", "C10", "C11", "C13", "C19", "C20", "C21", "C24", "C25", "C26"):
        assert after[name].target == before[name].target, name
        assert after[name].goal == before[name].goal, name


def test_goal_only_classes_stay_goal_only():
    after = _by_name(board.apply_raw_web(board.build_tasks()))
    assert after["C4"].target is None
    assert after["C5"].target is None


def test_verifiers_and_budgets_are_preserved():
    """Converting the entry point must not quietly relax how a class is scored."""
    before = _by_name(board.build_tasks())
    after = _by_name(board.apply_raw_web(board.build_tasks()))
    for name in board._RAW_WEB:
        # build_tasks() makes a fresh closure per call, so compare identity by
        # qualname rather than `is` -- the point is that the SAME verifier still
        # scores the class, not that it is the same object.
        b, a = before[name].verifier, after[name].verifier
        assert (b is None) == (a is None), name
        if b is not None:
            assert a.__qualname__ == b.__qualname__, name
        assert after[name].max_steps == before[name].max_steps, name
        assert after[name].timeout_s == before[name].timeout_s, name


def test_converted_classes_are_marked_in_their_notes():
    after = _by_name(board.apply_raw_web(board.build_tasks()))
    for name in board._RAW_WEB:
        assert "RAW-WEB" in after[name].notes, name
