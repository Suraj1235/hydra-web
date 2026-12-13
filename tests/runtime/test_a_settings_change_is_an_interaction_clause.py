""""Switch Safe Search on" is work the goal asked for, and the policy could not see it.

MEASURED on C17c (mojeek preferences), which fails 0 of 3 with the identical
two-step trace `navigate -> click Save`. Running it at INFO -- the board runs at
WARNING, which is why this was invisible for four boards -- gives the reason:

    GOAL: ... open the 'Search Results' tab and change two settings: set
          'Results per page' to 20 results, and switch 'Safe Search' on.
          Click Save. Then load the preferences page again and report ...

    CLAUSES the policy sees (2):
       0. verb='open'  text="open the 'search results' tab"
       1. verb='click' text='click save'

    UNCOVERED AT DONE (0 of 2)
    PREMATURE-DONE GATE FIRED: 0 time(s)

The gate was not broken and did not misfire. It stayed silent because Hydra
BELIEVED the goal was complete: `_INTERACTION_CLAUSE_VERBS` carries `toggle`,
`select`, `choose`, `click` and `open`, but not `set` or `switch` -- so the two
settings changes, which are the entire substance of the task, were never
clauses at all. Hydra clicked Save on an unchanged form and correctly reported
that it had done everything it could see.

BLAST RADIUS, MEASURED across all 29 board goals before changing anything:
adding `set` and `switch` changes the clause count for EXACTLY ONE class --
C17c, 2 -> 3. Every other goal parses bit-identically, so the gate behaves
exactly as it does today everywhere else. That is why these two verbs and not
the others: `search`/`pick` would have touched C10, C11 and C23, all of which
pass, for no measured gain.

Matching is anchored (`frag == v or frag.startswith(v + " ")`), so `set` cannot
fire on "settings", "reset" or "offset". That is asserted below, because a
substring match on `set` would be far worse than the defect it fixes.
"""

from __future__ import annotations

from hydra_aci.llm_policy import (
    _goal_interaction_clauses,
    _ordered_uncovered_goal_actions,
)

C17C_GOAL = (
    "On Mojeek's Preferences page, open the 'Search Results' tab and change two "
    "settings: set 'Results per page' to 20 results, and switch 'Safe Search' on. "
    "Click Save. Then load the preferences page again and report both saved "
    "settings and the cookieless Preferences URL the page now shows."
)


def _verbs(goal: str):
    return [c["verb"] for c in _goal_interaction_clauses(goal)]


def test_switching_a_setting_on_is_an_interaction_clause() -> None:
    """THE DEFECT: the substance of C17c was invisible to the completion notion."""
    assert "switch" in _verbs(C17C_GOAL), _verbs(C17C_GOAL)


def test_setting_a_value_is_an_interaction_clause() -> None:
    assert "set" in _verbs("Set the currency to EUR, then click Apply.")


def test_c17c_now_has_the_settings_change_as_work_to_cover() -> None:
    """A run that only navigated and clicked Save must be seen as incomplete --
    that is what makes the premature-done gate fire instead of accepting it."""
    history = [
        {"tool": "navigate", "status": "completed", "success": True,
         "trace": [{"action": "navigate"}]},
        {"tool": "click_save", "status": "completed", "success": True,
         "trace": [{"action": "click"}]},
    ]
    uncovered = _ordered_uncovered_goal_actions(C17C_GOAL, history)
    assert any("safe search" in text for text in uncovered), uncovered


def test_set_does_not_fire_on_settings_or_reset() -> None:
    """THE BOUND. A substring match here would be worse than the defect: every
    goal mentioning "settings" would grow a phantom clause."""
    for goal in (
        "Open the settings page and read the current values.",
        "Reset the form and read the result.",
        "Report the offset used by the calculator.",
    ):
        assert "set" not in _verbs(goal), (goal, _verbs(goal))


def test_the_other_board_goals_are_untouched() -> None:
    """The measured blast radius: exactly one class changes. These are the
    shapes that must NOT gain a clause, because they pass today."""
    unchanged = {
        "Search for any upcoming concert event, pick a date and a seating section, "
        "and state the price including any dynamic/service fees shown.": "search/pick",
        "According to MDN, what does Array.prototype.flatMap() return?": "read-only",
    }
    for goal in unchanged:
        for verb in _verbs(goal):
            assert verb not in {"set", "switch"}, (goal, verb)


def test_subscribing_is_an_interaction_clause() -> None:
    """SAME CLASS, SECOND INSTANCE. C17d produced ZERO clauses, so nothing
    enforced reaching the confirm step and the class floats at 1 of 3.
    Blast radius measured: exactly one board goal changes (C17d, 0 -> 1)."""
    goal = (
        "Subscribe an example.com email address to one newsletter up to the "
        "confirm/opt-in step. Do NOT complete the actual opt-in / double confirm."
    )
    assert "subscribe" in _verbs(goal), _verbs(goal)
