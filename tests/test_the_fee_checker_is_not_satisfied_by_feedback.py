"""C25 was graded by the substring "fee".

The goal is: "...proceed far enough to see whether a service fee is added to the
price. If the fee changes the price you first saw, explicitly note that."

`make_contains_verifier(["fee"])` matches "**fee**dback" and "cof**fee**" -- the
exact substring trap `_keyword_pattern` was written for, and which memory
already records costing live failures for `version` inside `conversion` and
`order` inside `author order`. It also passes a bare mention of fees that never
says what they do to the price, which is the whole question.

Third confirmed instance of the class after C14 (60cd9d7) and C20 (b05ebf6);
C5, C21 and C4 remain, tracked in memory `hydra-contains-verifier-audit` and
fixed one per commit so the board baseline stays readable.

Graded now on the claim: the fee must be named as a WORD, and the answer must
say what it does to the price -- an amount, or an explicit statement that none
applies. "There are fees." states neither and no longer passes, because the task
is not "mention fees", it is "say whether the price changed".
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_c25" in sys.modules:
        return sys.modules["_board_c25"]
    spec = importlib.util.spec_from_file_location("_board_c25", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_c25"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _verify(answer: str) -> bool:
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C25")
    ok, _ = asyncio.run(spec.verifier(answer, {}))
    return bool(ok)


@pytest.mark.parametrize(
    "answer",
    [
        "The ticket is $25.00 and a $3.37 service fee is added, total $28.37.",
        "Ticket price 20.00 plus a service fee of 2.49 at checkout.",
        "The event is free to attend and no service fee is added.",
        "Ticket selection showed no additional service fees.",
    ],
)
def test_an_answer_that_states_what_the_fee_does_passes(answer):
    assert _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "We value your feedback on this event listing.",
        "I found an upcoming coffee tasting meetup in the area.",
        "The organiser offers free coffee and welcomes feedback.",
    ],
)
def test_feedback_and_coffee_are_not_a_fee(answer):
    """THE REGRESSION -- the substring trap."""
    assert not _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "There are fees.",
        "The page mentions a fee somewhere.",
    ],
)
def test_naming_a_fee_without_saying_what_it_does_is_not_enough(answer):
    """The task is not "mention fees", it is "say whether the price changed"."""
    assert not _verify(answer), answer


def test_the_verifier_still_marks_itself_dump_greppable():
    """A raw dump satisfying it must score `dump_grep`, never `answered`."""
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C25")
    assert getattr(spec.verifier, "is_contains_verifier", False) is True
