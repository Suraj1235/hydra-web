"""C21 was graded by the presence of the characters "3" and "x".

The goal is "Using Wolfram Alpha, what is the derivative of x^3?" and the
verifier was `make_contains_verifier(["3", "x"])`. Both tokens are in the
QUESTION, so any answer that echoes the question satisfies it -- and this is not
hypothetical. It is recorded in the board's own source:

    live C21: required=['3','x'] found=['3','x'] inside WolframAlpha's page
    chrome -- no derivative present at all

Fifth confirmed instance of the class, after C14 (60cd9d7), C20 (b05ebf6),
C25 (6658271) and C5; only C4 remains, tracked in
`hydra-contains-verifier-audit`.

Graded now on the claim: the answer must state the DERIVATIVE, 3x². Accepted in
the notations a correct answer actually uses -- `3x^2`, `3x²`, `3*x**2`,
`3 x^2`, `3(x^2)` -- because pinning one spelling is the OB03 defect (a correct
GiB answer failed for writing `1024^3` instead of `2^30`).
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_c21" in sys.modules:
        return sys.modules["_board_c21"]
    spec = importlib.util.spec_from_file_location("_board_c21", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_c21"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _verify(answer: str) -> bool:
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C21")
    ok, _ = asyncio.run(spec.verifier(answer, {}))
    return bool(ok)


@pytest.mark.parametrize(
    "answer",
    [
        "The derivative of x^3 is 3x^2.",
        "d/dx(x^3) = 3x²",
        "3*x**2",
        "The result is 3 x^2.",
        "It equals 3(x^2).",
        "Wolfram Alpha gives 3 x ^ 2 as the derivative.",
    ],
)
def test_an_answer_that_states_the_derivative_passes(answer):
    assert _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "The derivative of x^3 could not be computed.",
        "Wolfram Alpha - Computational Intelligence - x^3 - Examples for 3 topics",
        "I searched Wolfram Alpha for x^3 but the result panel did not load.",
    ],
)
def test_echoing_the_question_no_longer_passes(answer):
    """THE REGRESSION -- '3' and 'x' both appear in the QUESTION, so page chrome
    around it satisfied the old check with no derivative present."""
    assert not _verify(answer), answer


def test_a_wrong_derivative_fails():
    assert not _verify("The derivative of x^3 is 2x.")


def test_the_verifier_still_marks_itself_dump_greppable():
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C21")
    assert getattr(spec.verifier, "is_contains_verifier", False) is True
