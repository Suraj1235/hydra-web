"""C12's inverted_direction check must know WHAT is slower, not just see two words.

Board 10, live: C12 failed with every positive sub-check True and
inverted_direction=True. The triggering clause (recoverable only because ba147da
added answer_full) was:

    "with the branchless hack there is none (and in c++ the hack is slightly
     slower than the branch on sorted data)"

The pattern

    \\bslower\\b.{0,24}\\b(?:for|on|with)\\b.{0,24}\\b(?:sorted|...)\\b

matched "slower ... on sorted". But the thing being slower is THE BRANCHLESS HACK,
not sorted data -- and the statement is factually correct: on sorted data branch
prediction is near-perfect, so the ordinary branch beats the branchless trick. It
comes from the Stack Overflow answer itself.

So the verifier punished a MORE COMPLETE answer (2,122 chars vs the ~800 it used to
produce). That is the worst kind of scoring bug: it gets worse as Hydra improves.

The guard must be narrow -- a genuinely inverted claim must still fail.
"""
from __future__ import annotations

import pytest

from benchmarks.realsite_board import verify_c12


_CORRECT_CORE = (
    "Sorted data is faster because the branch predictor can learn the pattern, "
    "so there are almost no branch mispredictions and no pipeline flushes. "
    "With random data the branch is unpredictable and each mispredict costs a "
    "pipeline flush, which is why the unsorted loop is slower. "
)


@pytest.mark.asyncio
async def test_the_real_board10_answer_passes():
    answer = _CORRECT_CORE + (
        "You can also avoid the branch entirely with a branchless trick; with the "
        "branchless hack there is none (and in c++ the hack is slightly slower "
        "than the branch on sorted data)."
    )
    ok, evidence = await verify_c12(answer, {})
    assert ok is True, f"a more complete, factually correct answer was punished: {evidence}"


@pytest.mark.asyncio
async def test_a_genuinely_inverted_claim_still_fails():
    """The guard must not become a hole -- this is the claim C12 exists to catch."""
    answer = (
        "Branch prediction explains it. Sorted data is slower than random data "
        "because the predictor mispredicts and flushes the pipeline."
    )
    ok, evidence = await verify_c12(answer, {})
    assert ok is False, f"an inverted claim was accepted: {evidence}"
    assert "inverted_direction=True" in evidence


@pytest.mark.asyncio
async def test_the_other_inverted_phrasing_still_fails():
    answer = (
        "It is branch prediction. The unsorted array is faster because the "
        "branch predictor handles random data better, so performance improves."
    )
    ok, evidence = await verify_c12(answer, {})
    assert ok is False, f"an inverted claim was accepted: {evidence}"


@pytest.mark.asyncio
async def test_a_correct_answer_without_the_branchless_aside_still_passes():
    ok, evidence = await verify_c12(_CORRECT_CORE, {})
    assert ok is True, evidence


@pytest.mark.asyncio
async def test_the_guard_does_not_excuse_an_inversion_that_merely_mentions_branchless():
    """Mentioning the hack must not license inverting the CORE claim."""
    answer = (
        "Branch prediction is the reason. There is also a branchless hack. "
        "Sorted data is slower than unsorted data here."
    )
    ok, evidence = await verify_c12(answer, {})
    assert ok is False, f"the subject guard became a hole: {evidence}"
