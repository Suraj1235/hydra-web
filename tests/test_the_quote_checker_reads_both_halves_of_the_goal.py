"""C20 asked two questions and graded one of them.

The goal is "How many quotes are shown on this page, and name one author?" and
the verifier was `make_contains_verifier(["10"])`. So:

  * an answer that names NO AUTHOR AT ALL passes, because only the count is
    checked -- half the goal was never graded;
  * a correct answer that writes the count as "ten" FAILS;
  * and "10" is a common token in page chrome, so a dump passes on it.

Same two-way shape as C14, whose `contains(["label","-"])` both passed a dump of
failed tool calls and failed four real cpython labels. C14 was fixed in 60cd9d7;
this is the second confirmed instance, out of five flagged by the audit in
`hydra-contains-verifier-audit` (C5 `[':']`, C20, C25 `['fee']` which matches
"feedback", C21 `['3','x']` already measured passing on chrome, C4 `['3.']`).

GROUND TRUTH, fetched live from quotes.toscrape.com/js while writing this:

    quotes on page 1: 10
    authors: Albert Einstein, J.K. Rowling, Jane Austen, Marilyn Monroe,
             Andre Gide, Thomas A. Edison, Eleanor Roosevelt, Steve Martin

Graded now on both halves: the count (in digits or words) AND a named author
from that set. Naming an author is ground truth for this fixed page, not a
keyword proxy -- the page always renders these ten quotes.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_c20" in sys.modules:
        return sys.modules["_board_c20"]
    spec = importlib.util.spec_from_file_location("_board_c20", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_c20"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _verify(answer: str) -> bool:
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C20")
    ok, _ = asyncio.run(spec.verifier(answer, {}))
    return bool(ok)


@pytest.mark.parametrize(
    "answer",
    [
        "There are 10 quotes on the page; one is by Albert Einstein.",
        "10 quotes are shown. One author is J.K. Rowling.",
        "The page shows ten quotes, including one by Jane Austen.",
        "Ten quotes; Marilyn Monroe is one of the authors.",
        "10 quotes, one by Andre Gide.",
        "10 quotes, one by André Gide.",
    ],
)
def test_an_answer_to_both_halves_passes(answer):
    """THE REGRESSION -- the spelled-out count used to fail outright."""
    assert _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "There are 10 quotes on this page.",
        "10",
        "The page shows 10 quotes in total, rendered by JavaScript.",
    ],
)
def test_a_count_without_an_author_no_longer_passes(answer):
    """THE FALSE PASS -- half the goal was never graded."""
    assert not _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "One of the authors is Albert Einstein.",
        "Quotes by Steve Martin and Jane Austen are shown.",
    ],
)
def test_an_author_without_a_count_does_not_pass(answer):
    """The other half must be graded too, not swapped for it."""
    assert not _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "Top 10 quotes to live by - Login - Sign up - Next page",
        "This page requires JavaScript. 10 items could not be loaded.",
    ],
)
def test_chrome_carrying_the_number_is_not_an_answer(answer):
    """`10` is a common token in page furniture."""
    assert not _verify(answer), answer


def test_a_wrong_count_fails_even_with_an_author():
    assert not _verify("There are 25 quotes, one by Albert Einstein.")


def test_the_verifier_still_marks_itself_dump_greppable():
    """It grades answer text, so a raw dump satisfying it must score
    `dump_grep`, never `answered` -- the provenance guard C14 kept."""
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C20")
    assert getattr(spec.verifier, "is_contains_verifier", False) is True
