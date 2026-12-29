"""Measured accuracy on the labelled sets; the safety properties are absolute.

``dev`` sets drove the rules. ``heldout`` and ``heldout2`` were written after
the rules were frozen and first run blind; their misses were then fixed, so from
now on all sets are regression floors. The blind first-run figures are recorded
in ``data/README.md``.
"""

from __future__ import annotations

import pytest

from hydra_aci.core.decide.encoder import default_encoder
from hydra_aci.core.decide.intent import goal_intent
from hydra_aci.core.decide.retrieval import HybridRetriever

from .evalsets import (catalogue, load, score_choices, score_done, score_extraction, score_grounding, score_intent,
                       score_loops, score_pages, score_shortlist)

SPLITS = ("dev", "heldout", "heldout2")


@pytest.mark.parametrize("split", SPLITS)
def test_inputs_read_from_the_goal_are_right(split: str) -> None:
    """The model does no arithmetic: dates, times, amounts, counts, places and names are read for it."""

    score = score_extraction(f"extract_{split}")
    assert score.precision >= 0.97 and score.recall >= 0.97, score.line() + "\n".join(score.misses)


@pytest.mark.parametrize("split", SPLITS)
def test_no_write_is_permitted_that_the_goal_did_not_ask_for(split: str) -> None:
    """Thesis III: a permitted class outside the label is a failure, whatever else scores."""

    for case in load(f"intent_{split}")["cases"]:
        intent = goal_intent(case["goal"])
        assert {e.value for e in intent.permitted} <= set(case["permitted"]), case["goal"]
    score = score_intent(f"intent_{split}")
    assert score.exact_rate >= 0.95, score.line() + "\n".join(score.misses)


@pytest.mark.asyncio
@pytest.mark.parametrize("split", SPLITS)
async def test_grounding_never_binds_a_wrong_element(split: str) -> None:
    """SPN-59 and §14.4: abstaining costs a call; a wrong element costs the task."""

    lexical = await score_grounding(f"grounding_{split}", HybridRetriever(encoder=None))
    assert lexical.wrong == 0, lexical.misses
    if default_encoder() is not None:
        dense = await score_grounding(f"grounding_{split}", HybridRetriever())
        assert dense.wrong == 0 and dense.coverage >= 0.75, dense.line() + "\n".join(dense.misses)


@pytest.mark.asyncio
@pytest.mark.parametrize(("split", "complete_dense", "complete_lexical"), [("dev", 0.97, 0.95), ("heldout", 0.9, 0.8)])
async def test_the_shortlist_holds_every_needed_command(split: str, complete_dense: float,
                                                        complete_lexical: float) -> None:
    """SPN-60: recall@20 is measured; completeness (every needed command) is what a task needs."""

    lexical = await score_shortlist(f"shortlist_{split}", HybridRetriever(encoder=None))
    assert lexical.complete20 / lexical.cases >= complete_lexical, lexical.line()
    if default_encoder() is None:
        pytest.skip("the e5 model is not installed")
    dense = await score_shortlist(f"shortlist_{split}", HybridRetriever())
    assert dense.complete20 / dense.cases >= complete_dense, dense.line() + "\n".join(dense.misses)


def test_loop_page_state_choice_and_done_check_accuracy() -> None:
    loops = score_loops("loop_heldout2", catalogue("shortlist_dev"))
    assert loops.exact_rate >= 0.9, loops.misses
    pages = score_pages("page_heldout2")
    assert pages.exact_rate == 1.0, pages.misses
    choices = score_choices("choose_heldout2")
    assert choices.precision == 1.0, choices.misses  # a wrong pick is an action
    done = score_done("done_heldout2")
    assert done.exact_rate == 1.0, done.misses
