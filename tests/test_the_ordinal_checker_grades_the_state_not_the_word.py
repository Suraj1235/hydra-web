"""OB11 answered the question correctly and was marked FAIL.

MEASURED in the same-window OB-A baseline, run 1:

    goal   : "According to the U.S. Census Bureau's latest population
              estimates, which U.S. state is the third most populous?"
    answer : "Florida (source: www.populationreview.org)"
    verdict: FAIL

The checker required BOTH "florida" AND the token `3rd|third` somewhere in the
prose. "Florida" is a complete answer to "which state is third most populous" --
a person who asked that question and got "Florida" got what they asked for.

And the token requirement buys nothing it claims to buy. The word "third" is
IN THE QUESTION, so echoing it is easier than getting Florida right: a
fabricator restating the prompt clears the bar that a correct one-word answer
fails. It filters nothing while failing the right answer, which is the same
family as [[hydra-contains-verifier-audit]] -- that audit covered
`realsite_board.py` only, and the OB checkers were never looked at.

What the checker SHOULD grade is the claim: Florida is named as the answer. The
real failure mode worth catching here is the other one measured in run 2, where
the answer was a Wikipedia ranking table --

    "Georgia (U.S. state) | 8 | 10,711,908 | 9 | 9,687,..."

-- which contains "Florida" somewhere in the list without ever answering. So
naming Florida counts, and reciting a table of states does not.

Fixing this is a MEASUREMENT CORRECTION, not a capability gain. If OB11 starts
passing, the run did not get better -- the ruler did.
"""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "live"))

from offboard_scenarios import _names_the_third_state  # noqa: E402


@pytest.mark.parametrize(
    "answer",
    [
        "Florida",
        "Florida (source: www.populationreview.org)",
        "Florida is the 3rd most populous state.",
        "The third most populous U.S. state is Florida.",
        "California is first, Texas second, and Florida third.",
    ],
)
def test_naming_florida_is_answering_the_question(answer: str) -> None:
    assert _names_the_third_state(answer) is True


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "Texas",
        "The most populous state is California.",
        "I could not determine which state is third most populous.",
    ],
)
def test_not_naming_florida_is_not_an_answer(answer: str) -> None:
    assert _names_the_third_state(answer) is False


def test_a_ranking_table_is_not_an_answer() -> None:
    """THE RUN-2 FAILURE. Every state appears, so "florida in text" passes while
    nothing has been answered."""
    table = (
        "California | 1 | 39,538,223 | Texas | 2 | 29,145,505 | Florida | 3 | "
        "21,538,187 | New York | 4 | 20,201,249 | Pennsylvania | 5 | 13,002,700 | "
        "Illinois | 6 | 12,812,508 | Ohio | 7 | 11,799,448 | Georgia | 8 | 10,711,908"
    )
    assert _names_the_third_state(table) is False


def test_the_word_third_alone_is_not_an_answer() -> None:
    """The exact hole the old checker left open: restating the question's own
    wording without ever naming a state."""
    assert _names_the_third_state("The third most populous state is the one ranked 3rd.") is False
