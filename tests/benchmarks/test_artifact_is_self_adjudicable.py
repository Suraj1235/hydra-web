"""A board artifact must let you re-check the verdict it recorded.

Hit live: C12 was recorded `inverted_direction=True` and the verdict could NOT be
adjudicated from the artifact, because the verifier reads the FULL answer while
the artifact stores `answer[:800]`. The deciding phrase sat past char 800, so the
evidence for the score was not in the file that reported the score.

The module already applies exactly this reasoning to the trace -- it persists a
compact `raw_trace` because "the synthesized step_trace drops the args a
shortcut-proof verifier depends on". The answer needs the same treatment.
"""
from __future__ import annotations

import benchmarks.realsite_board as board


def test_answer_full_is_persisted_so_a_verdict_can_be_rechecked():
    long_answer = ("filler " * 200) + "THE DECIDING PHRASE"
    assert len(long_answer) > 800

    spec = board.TaskSpec("CX", "test", "https://example.test", "goal", max_steps=1)
    result = board.mk_result(spec, answered=True, verified="completed", correct=True)
    board._attach_answer(result, long_answer)

    assert len(result["answer"]) <= 800, "the compact field stays compact"
    assert result["answer_full"] == long_answer, (
        "the artifact must carry the text the VERIFIER read, or its verdict "
        "cannot be re-checked from the artifact"
    )
    assert "THE DECIDING PHRASE" in result["answer_full"]


def test_short_answers_do_not_duplicate_the_payload():
    spec = board.TaskSpec("CX", "test", "https://example.test", "goal", max_steps=1)
    result = board.mk_result(spec, answered=True, verified="completed", correct=True)
    board._attach_answer(result, "short and complete")

    assert result["answer"] == "short and complete"
    assert "answer_full" not in result, "no second copy when the first one is whole"


def test_answer_full_is_bounded():
    spec = board.TaskSpec("CX", "test", "https://example.test", "goal", max_steps=1)
    result = board.mk_result(spec, answered=True, verified="completed", correct=True)
    board._attach_answer(result, "x" * 500_000)

    assert len(result["answer_full"]) <= board._ANSWER_FULL_MAX
