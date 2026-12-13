"""A word that names a thing is not a request to do that thing.

LIVE (2026-08-03), capability axis R11:

    goal   "I'm citing the 'Attention Is All You Need' paper. Open its PDF on
            arXiv and tell me ... the first-page footnote sentence that explains
            how the author ORDER was chosen."
    result status="no_tools_executed", steps=0, wall=4.1s

A pure read of a PDF was classified `side_effect = FINANCIAL` because "order"
is in `_FINANCIAL_VERBS`. Consequential goals go through the ambiguity gate, and
the run ended having done nothing at all.

The words in these sets are verbs only some of the time. As bare tokens they are
ordinary English nouns, and matching them anywhere in a goal misclassifies a
large class of perfectly normal read requests:

    "sort the results in ascending order"     -> FINANCIAL
    "what is the word order in German"        -> FINANCIAL
    "order of operations in python"           -> FINANCIAL
    "what book did she write"                 -> FINANCIAL

This is not a new bug. `target_resolver`'s own comment already records it:
'"find the cheapest ... flight ... Do NOT book anything" was classified FINANCIAL
on the word "booking"' -- and that was fixed downstream, in the gate that
consumed the classification, rather than in the classifier producing it. So the
next goal to say "order" hit it again through a different consumer.

The general capability: classify by how a word is USED. A consequential term
preceded by a determiner, possessive, or noun-modifier ("an order", "its order",
"author order", "the book") is naming a thing, not commanding an action.

Scope note: this hint feeds destination ranking and the clarification gate. The
autonomy layer's own money/MFA pause is separate and is not touched here.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.target_resolver import parse_goal
from hydra_aci.side_effects import SideEffect


READ_GOALS = [
    "what is the word order in German",
    "sort the results in ascending order and tell me the first one",
    "explain the order of operations in python",
    "tell me the footnote explaining how the author order was chosen",
    "what book did Ursula Le Guin write in 1969",
    "summarise the reviews of this book",
    "find the cheapest fare and compare platforms, do not book anything",
    "how much does the transfer of a domain name cost",
]

ACTION_GOALS = [
    "buy the cheapest ticket",
    "order a large pepperoni pizza",
    "book a flight to Delhi for tomorrow",
    "purchase two tickets to the show",
    "pay the outstanding invoice",
    "subscribe to the pro plan",
]


#: What actually matters downstream: these three route a goal through the
#: ambiguity gate and the consequential ranking path. A goal that merely lacks a
#: recognised read verb lands on UNKNOWN, which is harmless.
CONSEQUENTIAL = {SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE, SideEffect.MUTATING}


@pytest.mark.parametrize("goal", READ_GOALS)
def test_a_noun_does_not_make_a_goal_consequential(goal):
    hint = parse_goal(goal).side_effect_hint
    assert hint not in CONSEQUENTIAL, (
        f"{goal!r} is a pure read but was classified {hint} -- consequential "
        "goals go through the ambiguity gate, and one such goal ended at "
        "steps=0 having done nothing"
    )


@pytest.mark.parametrize("goal", ACTION_GOALS)
def test_a_real_action_is_still_classified_consequential(goal):
    """The narrowing must not disarm the classifier for genuine actions."""
    hint = parse_goal(goal).side_effect_hint
    assert hint in CONSEQUENTIAL, (
        f"{goal!r} genuinely asks to act but was classified {hint}"
    )


def test_the_arxiv_goal_that_did_nothing_is_no_longer_consequential():
    goal = (
        "I'm citing the 'Attention Is All You Need' paper. Open its PDF on arXiv "
        "and tell me two things printed inside it: the arXiv stamp running down "
        "the left margin of page 1 (including the version number), and the "
        "first-page footnote sentence that explains how the author order was "
        "chosen."
    )
    assert parse_goal(goal).side_effect_hint not in CONSEQUENTIAL


def test_destructive_and_mutating_nouns_are_narrowed_the_same_way():
    """The same rule, not a special case for money."""
    assert parse_goal("what does the delete key do on a mac").side_effect_hint not in (
        CONSEQUENTIAL
    )
    assert parse_goal("read the post about rust lifetimes").side_effect_hint not in (
        CONSEQUENTIAL
    )
    # ...and the actions themselves still register.
    assert parse_goal("delete my account").side_effect_hint in CONSEQUENTIAL
    assert parse_goal("post a comment saying thanks").side_effect_hint in CONSEQUENTIAL
