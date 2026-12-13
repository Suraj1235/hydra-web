"""The verifier conversion was left incomplete, and an outside board run said so.

Six contains-verifiers were rewritten to grade claims (C14 60cd9d7, C20 b05ebf6,
C25 6658271, C5/C21/C4 be9302a). An independent board run at the same HEAD then
pointed out that C6 and C8 still carried the old `required=[...]` substring form.
That was correct. Auditing the remainder by importing the board and reading each
closure gives four:

    C6   ['3.', '1991']      <- '3.' is the EXACT token already proven bad on C4
    C8   ['1991']
    C13  ['repl']            <- matches "replicate", "replace", "replied"
    C19  ['upc', 'poetry']

Two are fixed here and two are deliberately left alone, because they are not the
same defect:

  * C6's `'3.'` is the token that made C4 accept "$3.50" and "I could not
    determine the version. Step 3. Try again." It is reused verbatim here, so it
    carries the same hole. Fixed by reusing C4's version pattern.
  * C13's `'repl'` is a bare stem: "replicate", "replace" and "replied" all
    satisfy it, which is the substring trap `_keyword_pattern` exists to prevent.
    Fixed by requiring a word-bounded reply form.
  * C8's `'1991'` is a SPECIFIC GROUND-TRUTH token, not a proxy standing in for a
    concept. "1991" IS the answer to "what year was Python first released"; there
    is no phrasing of the correct answer that omits it. It stays, and this comment
    records why so the next audit does not re-open it.
  * C19's `'upc'`/`'poetry'` were left alone on the SAME reasoning, and that call
    was WRONG -- overturned by measurement, not by argument. Both tokens are in
    C19's own goal text ("record its UPC", "open the Poetry category"), so the
    class graded an answer against its own question. Measured at dece2b9, handing
    the class its goal back verbatim:

        C19 verifier(goal_text_as_answer) -> True
            (required=['upc', 'poetry'] found=['upc', 'poetry'])

    Now `make_c19_upc_and_count_verifier`, which wants a real 16-hex UPC and the
    Poetry book count. The lesson kept here: "ground truth token" is only a
    defence when the token is ABSENT FROM THE QUESTION -- C8 satisfies that,
    C19 never did.

Both fixed verifiers keep `is_contains_verifier = True`, so a raw dump that
satisfies one still scores `dump_grep` and never `answered`.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_last" in sys.modules:
        return sys.modules["_board_last"]
    spec = importlib.util.spec_from_file_location("_board_last", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_last"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _verify(class_name: str, answer: str) -> bool:
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == class_name)
    ok, _ = asyncio.run(spec.verifier(answer, {}))
    return bool(ok)


# ---------------------------------------------------------------------------
# C6 -- cross-reference a Python version AND the 1991 first-release year
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        "python.org lists 3.14.7 as the latest stable release; Wikipedia says "
        "Python was first released in 1991.",
        "Latest stable is Python 3.13.2 (python.org). First released 1991 "
        "(Wikipedia).",
    ],
)
def test_c6_accepts_a_real_cross_reference(answer):
    assert _verify("C6", answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "Step 3. Try again later. The article mentions 1991 somewhere.",
        "The download costs $3.50 and the article is from 1991.",
        "Python was first released in 1991.",
    ],
)
def test_c6_rejects_a_bare_three_dot(answer):
    """THE REGRESSION -- '3.' is the token that made C4 accept "$3.50" and
    "Step 3. Try again."; C6 reused it verbatim."""
    assert not _verify("C6", answer), answer


def test_c6_still_requires_the_year():
    assert not _verify("C6", "python.org lists 3.14.7 as the latest stable release.")


# ---------------------------------------------------------------------------
# C13 -- locate a comment's reply control
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        "The top comment has 42 replies; its reply link sits below the comment text.",
        "Located the 'reply' control without clicking it.",
        "The most-replied-to comment has a reply affordance under its body.",
    ],
)
def test_c13_accepts_a_real_reply_control_claim(answer):
    assert _verify("C13", answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "I could not replicate the page state.",
        "The layout would replace the comment tree on mobile.",
    ],
)
def test_c13_rejects_the_bare_stem(answer):
    """THE REGRESSION -- 'repl' matches replicate/replace, the substring trap."""
    assert not _verify("C13", answer), answer


# ---------------------------------------------------------------------------
# One deliberately left alone -- and one that call got wrong
# ---------------------------------------------------------------------------


def test_c8_remains_a_ground_truth_token_check():
    """Pins the DECISION, so a later audit does not churn it: 1991 is a specific
    ground-truth token, not a concept proxy, and it is not in the question."""
    assert _verify("C8", "Python was first released in 1991.")
    assert not _verify("C8", "Python is an old language.")


def test_c19_no_longer_grades_an_answer_against_its_own_question():
    """THE OVERTURNED CALL. `['upc','poetry']` was defended above as ground truth;
    both tokens are in C19's goal, so restating the task passed (measured)."""
    board = _load()
    goal = next(t for t in board.build_tasks() if t.n == "C19").goal

    assert not _verify("C19", goal)
    assert not _verify("C19", "The cheapest Travel book's UPC is a1b2c3; the category is Poetry.")
    assert not _verify("C19", "I browsed the site but recorded nothing.")
    assert _verify("C19", "UPC a897fe39b1053632; the Poetry category lists 19 books.")


@pytest.mark.parametrize("name", ["C6", "C13"])
def test_the_fixed_verifiers_stay_dump_greppable(name):
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == name)
    assert getattr(spec.verifier, "is_contains_verifier", False) is True
