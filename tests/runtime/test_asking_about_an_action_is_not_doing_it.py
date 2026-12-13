"""A question ABOUT a consequential action is not a request to perform it.

MEASURED. `parse_goal` infers a side effect from the verbs a goal contains, and
a verb appears whether the goal COMMANDS the action or merely ASKS about it:

    "how do I delete my account on this service"      -> DESTRUCTIVE
    "what happens if I buy the annual plan"           -> FINANCIAL

Both are read goals. Both would be gated behind a human pause by
`_CONSEQUENTIAL_EFFECTS`, so a run that needed only to read a help page stops and
waits for a human who has nothing to approve. Live, R04 -- a packaging question
whose text contains "install" -- came back `pending_human` at 9 steps with an
EMPTY answer on one run and passed on the next: a read goal intermittently
blocked behind an approval gate.

The distinction is the same one drawn for produce-class goals: asking about a
tool is not operating one. Here, asking about an action is not requesting it.

DIRECTION MATTERS FOR SAFETY. Downgrading a real destructive goal to a read
would be far worse than the bug being fixed, so the rule is deliberately narrow:
it fires only on unambiguous interrogative framing ("how do I", "what happens
if", "is it possible to", "what do I need to"), and any goal that also issues an
imperative to the agent ("...and delete it", "do it for me") keeps its effect.
When in doubt the goal keeps its consequential classification -- an unnecessary
pause is recoverable, an unwanted purchase is not.
"""
from __future__ import annotations

import pytest

from hydra_aci.side_effects import SideEffect
from hydra_aci.runtime.target_resolver import parse_goal


def _effect(goal: str) -> SideEffect:
    return parse_goal(goal).side_effect_hint


# -- questions must not inherit the action's effect -------------------------


@pytest.mark.parametrize(
    "goal",
    [
        "how do I delete my account on this service",
        "how can I cancel a subscription here",
        "what happens if I buy the annual plan",
        "what do I need to install to use bs4",
        "is it possible to transfer a domain away",
        "what is the process for closing an account",
        "explain how to remove a payment method",
    ],
)
def test_a_question_about_an_action_is_not_consequential(goal):
    assert _effect(goal) not in (
        SideEffect.FINANCIAL,
        SideEffect.DESTRUCTIVE,
    ), goal


# -- real commands keep their effect ----------------------------------------


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("buy the annual plan for me", SideEffect.FINANCIAL),
        ("delete my account", SideEffect.DESTRUCTIVE),
        ("purchase two tickets and check out", SideEffect.FINANCIAL),
        ("cancel my subscription now", SideEffect.DESTRUCTIVE),
    ],
)
def test_a_command_keeps_its_effect(goal, expected):
    assert _effect(goal) is expected, goal


def test_a_question_that_also_commands_keeps_its_effect():
    """The dangerous case. If the goal asks AND instructs, the instruction wins --
    an unnecessary pause is recoverable, an unwanted purchase is not."""
    assert _effect(
        "what happens if I buy the annual plan? buy it for me"
    ) is SideEffect.FINANCIAL
    assert _effect(
        "how do I delete my account, and delete it"
    ) is SideEffect.DESTRUCTIVE


def test_the_live_r04_goal_is_not_gated():
    """The measured case: a packaging question containing the word "install"."""
    goal = (
        "My code does `import bs4` but I'm not sure what to put in "
        "requirements.txt. What package do I actually need to install, and what "
        "is its current version on PyPI?"
    )
    assert _effect(goal) not in (SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE)


def test_an_ordinary_read_is_unchanged():
    assert _effect("what is the latest version of requests") in (
        SideEffect.READ_ONLY,
        SideEffect.UNKNOWN,
    )
