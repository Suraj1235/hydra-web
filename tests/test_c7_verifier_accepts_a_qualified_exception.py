"""A caveat is not a contradiction: the C7 negation guard failed correct answers.

MEASURED on board 11 @ bb60abd. C7 asks what `Array.prototype.flatMap` does.
The run answered correctly and the verifier failed it on this clause:

    "array-like objects returned from the callback are not flattened"

That is true, precise MDN behaviour -- flatMap flattens arrays returned by the
callback, but NOT array-LIKE objects. `verify_c7`'s `negated_contract` regex
looks for a negation token within three words of `flatten|map`, so the more
exact the answer, the likelier it is rejected.

THE SHAPE OF THE BUG IS THE POINT, not the regex. "X is not Y" is how correct
technical writing expresses exceptions, so a proximity heuristic between a
negation and a keyword cannot distinguish:

    "flatMap does not flatten the array"          <- actually wrong, must FAIL
    "...but array-like objects are not flattened" <- correct caveat, must PASS

Checking the CLAIM instead of the string: an answer that positively asserts the
contract somewhere has stated the contract, whatever it qualifies afterwards. A
caveat cannot outweigh an explicit positive assertion of the same relation. So
the guard now fires only when the text negates the contract AND never asserts
it -- which is exactly the "answered the opposite" case it was written for.

Left deliberately alone: answers that assert nothing positive and only negate
still fail, because that IS the failure mode C7 guards.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load_board():
    """Import the board module by path -- it is a script, not a package."""
    spec = importlib.util.spec_from_file_location("_realsite_board", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_realsite_board"] = module
    spec.loader.exec_module(module)
    return module


board = _load_board()


def _verify(answer: str):
    import asyncio

    return asyncio.run(board.verify_c7(answer, {}))


# The real board-11 answer shape: correct contract, then the precise caveat.
CORRECT_WITH_CAVEAT = (
    "Array.prototype.flatMap() maps each element of an array using a callback "
    "function and then flattens the result into a new array by one level. "
    "Note that array-like objects returned from the callback are not flattened."
)

CORRECT_PLAIN = (
    "flatMap applies a callback to every element of the array and flattens the "
    "returned arrays one level into a new array."
)

ACTUALLY_WRONG = (
    "Array.prototype.flatMap() applies a callback to each element of the array "
    "but does not flatten the returned arrays at all."
)

ONLY_NEGATION = "flatMap does not flatten arrays and never maps elements."


def test_a_correct_answer_with_a_qualified_exception_passes():
    """THE REGRESSION -- board 11's actual C7 answer."""
    ok, evidence = _verify(CORRECT_WITH_CAVEAT)
    assert ok, f"a correct answer was failed by its own caveat: {evidence}"


def test_a_plain_correct_answer_still_passes():
    ok, evidence = _verify(CORRECT_PLAIN)
    assert ok, evidence


def test_an_answer_that_denies_the_contract_still_fails():
    """The guard must keep doing its job -- this is why it exists."""
    ok, evidence = _verify(ACTUALLY_WRONG)
    assert not ok, f"an answer denying flattening was accepted: {evidence}"


def test_an_answer_that_only_negates_still_fails():
    ok, _ = _verify(ONLY_NEGATION)
    assert not ok


@pytest.mark.parametrize(
    "caveat",
    [
        "However, strings returned from the callback are not flattened.",
        "Sparse arrays are not flattened by this method.",
        "Nested arrays beyond one level are not flattened.",
    ],
)
def test_the_fix_generalises_to_other_true_caveats(caveat):
    """Any correct answer may qualify itself; none of these are denials."""
    ok, evidence = _verify(f"{CORRECT_PLAIN} {caveat}")
    assert ok, evidence
