"""OB03's checker graded the notation, not the number.

`_mentions_gib_base` accepts the byte count as `1,073,741,824`, `1073741824`,
`2^30`, `2**30`, or TWO occurrences of "1024" -- so a correct answer written

    1024^3        1024**3        1024 cubed        1024³

FAILS, because each contains "1024" exactly once and none matches the `2^30`
pattern. `1024 * 1024 * 1024` passes only because the token happens to appear
three times. The check is counting characters, not reading a number.

THIRD CONFIRMED INSTANCE OF ONE CLASS in this benchmark:

    C7   `contract_negated`               failed an answer for a TRUE caveat
    OB06 `_states_idempotent_definition`  required the literal word "same"
    OB03 `_mentions_gib_base`             requires a particular notation

Each grades a keyword proxy instead of the claim, and each failed answers that
were correct. That means some portion of every score this project has reported
is phrasing luck rather than capability -- which matters most when a number is
used to decide whether a change helped.

Nothing is loosened beyond notation: the answer must still show the byte count
or a recognisable derivation of it, so a vague or wrong answer fails exactly as
it did.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_SCEN = (
    pathlib.Path(__file__).resolve().parents[1]
    / "benchmarks" / "live" / "offboard_scenarios.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("_ob_gib", _SCEN)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_ob_gib"] = module
    sys.path.insert(0, str(_SCEN.parent))
    spec.loader.exec_module(module)
    return module


check = _load()._mentions_gib_base


@pytest.mark.parametrize(
    "answer",
    [
        "A GiB is 1024^3 bytes.",
        "A GiB is 1024**3 bytes.",
        "A GiB is 1024³ bytes.",
        "One gibibyte is 1024 cubed bytes.",
        "It is 1024 to the power of 3 bytes.",
    ],
)
def test_the_notations_that_used_to_fail_now_pass(answer):
    """THE REGRESSION -- every one of these states the right number."""
    assert check(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "A GiB is 1,073,741,824 bytes.",
        "A GiB is 1073741824 bytes.",
        "A GiB is 2^30 bytes.",
        "A GiB is 2**30 bytes.",
        "A GiB is 1024 * 1024 * 1024 bytes.",
        "1024 x 1024 x 1024",
    ],
)
def test_the_notations_that_already_passed_still_pass(answer):
    """The common path must not move."""
    assert check(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "A GiB is a unit of digital information.",
        "A gibibyte is bigger than a gigabyte.",
        "It is about 1.07 billion bytes.",
        "A GiB is 1000^3 bytes.",
        "There are 1024 megabytes in a gibibyte.",
    ],
)
def test_a_vague_or_wrong_answer_still_fails(answer):
    """The base-2 derivation must still be stated. A single '1024' on its own is
    a different claim (MB per GiB), and 1000^3 is the decimal unit -- the exact
    confusion this class exists to catch."""
    assert not check(answer), answer
