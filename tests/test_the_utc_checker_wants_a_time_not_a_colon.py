"""C5 was graded by the presence of a colon.

The goal is "What is the current UTC time, according to a public time API?" and
the verifier was `make_contains_verifier([":"])`. A single colon. So
"Error: could not reach the API" passes, and so does any sentence with a list,
a ratio or a URL in it. It does not measure whether a time was stated at all.

Fourth confirmed instance of the class, after C14 (60cd9d7), C20 (b05ebf6) and
C25 (6658271); C21 and C4 remain, tracked in `hydra-contains-verifier-audit`.

Graded now on the claim: the answer must state a CLOCK TIME.

Deliberately NOT also requiring the literal token "UTC". The question already
establishes UTC, so a correct answer has no obligation to repeat it -- and
requiring a word a correct answer need not contain is the exact defect this
whole series is removing (C14 demanded "label" from a list of label names, OB03
demanded one notation for a number). An ISO-8601 stamp, a bare `14:32`, and
"14:32 UTC" are all accepted.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_c5" in sys.modules:
        return sys.modules["_board_c5"]
    spec = importlib.util.spec_from_file_location("_board_c5", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_c5"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _verify(answer: str) -> bool:
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C5")
    ok, _ = asyncio.run(spec.verifier(answer, {}))
    return bool(ok)


@pytest.mark.parametrize(
    "answer",
    [
        "The current UTC time is 14:32.",
        "14:32 UTC",
        "2026-08-09T14:32:00Z",
        "It is 09:05:33 UTC according to worldtimeapi.org.",
        "The API reports 23:59 UTC.",
    ],
)
def test_an_answer_that_states_a_time_passes(answer):
    assert _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "Error: could not reach the time API.",
        "The response was: unavailable, please try again later.",
        "See: https://worldtimeapi.org/api/timezone/Etc/UTC",
        "The ratio of successes to failures was 3:1.",
    ],
)
def test_a_colon_alone_no_longer_passes(answer):
    """THE REGRESSION -- every one of these satisfied `contains([':'])`."""
    assert not _verify(answer), answer


def test_the_utc_token_is_deliberately_not_required():
    """The question already establishes UTC. Demanding the word back is the
    defect this series exists to remove."""
    assert _verify("The current time is 14:32.")


def test_the_verifier_still_marks_itself_dump_greppable():
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C5")
    assert getattr(spec.verifier, "is_contains_verifier", False) is True
