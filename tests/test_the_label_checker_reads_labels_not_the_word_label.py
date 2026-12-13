"""C14 graded the word "label", not whether labels were named.

MEASURED live on the board, same driver, before and after the dump-compressor
fix landed:

  BEFORE (scored a PASS):
    {'success': False, 'error': 'Path not found: issues'} | --- |
    {'success': False, 'error': "Path not found: issues[0:3].labels"} | ...
    evidence: required=['label', '-'] found=['label', '-']

  AFTER (scored a FAIL):
    type-feature, build, awaiting core review, topic-argument-clinic
    evidence: required=['label', '-'] found=['-']

The passing answer was a dump of FAILED TOOL CALLS. It passed because the
literal token "label" appears inside `issues[0:3].labels` and a hyphen appears
in the `---` separators. The failing answer is four real cpython labels.

`make_contains_verifier(["label", "-"])` carries the comment "the answer must
actually name labels" -- which is the right intent and is not what it measures.
A correct answer that lists label NAMES has no reason to contain the English
word "label", exactly as a correct GiB answer had no reason to write `2^30`.

FOURTH CONFIRMED INSTANCE OF THE SAME CLASS:

    C7   contract_negated               failed an answer for a TRUE caveat
    OB06 _states_idempotent_definition  required the literal word "same"
    OB03 _mentions_gib_base             required a particular notation
    C14  contains(["label","-"])        required the word "label"

Each grades a keyword proxy instead of the claim; each failed a CORRECT answer;
and this one also PASSED a wrong one, which the other three did not. A checker
that does both is not measuring anything.

Graded here by what a cpython label looks like -- a lowercase hyphenated slug
(`type-bug`, `interpreter-core`, `topic-argument-clinic`) -- so an answer that
names them passes however it is phrased, while an empty or evasive one still
fails.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_c14" in sys.modules:
        return sys.modules["_board_c14"]
    spec = importlib.util.spec_from_file_location("_board_c14", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_c14"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _verify(answer: str) -> bool:
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C14")
    ok, _ = asyncio.run(spec.verifier(answer, {}))
    return bool(ok)


@pytest.mark.parametrize(
    "answer",
    [
        "type-feature, build, awaiting core review, topic-argument-clinic",
        "type-bug, interpreter-core, 3.14",
        "The three issues carry: type-crash, topic-asyncio, and pending.",
    ],
)
def test_an_answer_that_names_labels_passes_however_it_is_phrased(answer):
    """THE REGRESSION -- these name real cpython labels."""
    assert _verify(answer), answer


def test_the_old_phrasing_still_passes():
    """The common path must not move."""
    assert _verify("The labels are type-bug, interpreter-core and topic-asyncio.")


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "I could not determine the labels for those issues.",
        "The three most recently opened issues are #1, #2 and #3.",
        "No labels were found.",
    ],
)
def test_an_empty_or_evasive_answer_still_fails(answer):
    """The check exists to bar a trivially-empty pass; it must still do that."""
    assert not _verify(answer), answer


def test_a_dump_of_failed_tool_calls_is_not_a_pass():
    """MEASURED: this exact shape scored a PASS."""
    garbage = (
        "{'success': False, 'error': 'Path not found: issues', 'path': 'issues'}\n"
        " --- \n"
        "{'success': False, 'error': \"Path not found: issues[0:3].labels\"}\n"
        " --- \n"
    )
    assert not _verify(garbage)
