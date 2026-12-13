"""A value the page must COMPUTE cannot be read off the page beforehand.

MEASURED on R10 -- "Use an online SHA-256 hash generator to hash `hydra-aci` and
give me the full hex digest it produces."

Classifying the goal as needing a browser was the first fix and it worked:
`browser=True` in both verification passes, where 9 of 10 earlier runs never
launched one. `input_*` / `click_*` tools were compiled and available. And the
driver still only READ:

    pass1  browser=True  {"SHA256 hash result": "SHA256"}
    pass2  browser=True  {"SHA-256 hash value": "256-bit 64 chars"}

A field label and a hint string, scraped off the page. The digest of a string
does not exist on the page until the string is typed in, so no amount of reading
can produce it -- a `done` with zero producing steps is a premature done BY
CONSTRUCTION.

The surrounding gate already rejects premature dones for goals whose named
actions have not been executed. It requires 2+ interaction clauses, so a
single-action produce goal ("use a converter", "generate a password") never
reached it. This adds exactly that case and reuses the gate's own re-prompt and
its steer-once progress state, so an insisting model is never looped.

One clause, not a clause list, on purpose: the requirement is only that
SOMETHING was operated. Which control, and in what order, is the driver's job.
"""
from __future__ import annotations

import pytest

from hydra_aci.llm_policy import _produce_goal_still_needs_an_action

PRODUCE = "Use an online SHA-256 hash generator to hash `hydra-aci` and give the digest."
READ = "What is the latest stable version of Python?"


def _step(tool="read_web_page", action="web_read", ok=True):
    return {
        "tool": tool,
        "action": action,
        "success": ok,
        "status": "success" if ok else "failed",
    }


def test_a_produce_goal_with_only_reads_still_needs_an_action():
    history = [_step(), _step(tool="extract_page_content", action="extract_content")]
    assert _produce_goal_still_needs_an_action(PRODUCE, history)


def test_an_empty_history_still_needs_an_action():
    assert _produce_goal_still_needs_an_action(PRODUCE, [])


@pytest.mark.parametrize(
    "tool,action",
    [
        ("input_text_field", "input"),
        ("click_generate_button", "click"),
        ("select_algorithm", "select"),
        ("press_enter", "press"),
        ("some_tool", "browser_mutation"),
    ],
)
def test_any_producing_step_satisfies_it(tool, action):
    history = [_step(), _step(tool=tool, action=action)]
    assert not _produce_goal_still_needs_an_action(PRODUCE, history)


def test_a_failed_producing_step_does_not_count():
    """Nothing was produced if the click failed."""
    history = [_step(tool="click_generate", action="click", ok=False)]
    assert _produce_goal_still_needs_an_action(PRODUCE, history)


def test_a_read_goal_is_never_gated():
    """This must not make ordinary reads unanswerable -- the ~9 in 10 goals that
    reading satisfies."""
    assert not _produce_goal_still_needs_an_action(READ, [])
    assert not _produce_goal_still_needs_an_action(READ, [_step()])


@pytest.mark.parametrize(
    "goal",
    [
        "how many questions are tagged python",
        "what share of the browser market does Chrome have",
        "what is the current UTC time",
        "what is the conversion rate between USD and EUR today",
    ],
)
def test_ordinary_read_goals_stay_ungated(goal):
    assert not _produce_goal_still_needs_an_action(goal, [])


def test_an_empty_goal_is_not_gated():
    assert not _produce_goal_still_needs_an_action("", [])
    assert not _produce_goal_still_needs_an_action(None, [])


def test_it_generalises_past_hashing():
    for goal in (
        "convert 41.6 pounds to kilograms using an online converter",
        "generate a strong password on a password generator site",
        "encode this text as base64 with an online encoder",
    ):
        assert _produce_goal_still_needs_an_action(goal, [_step()]), goal
