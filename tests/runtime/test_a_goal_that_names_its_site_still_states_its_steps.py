"""Naming the site a task happens on must not erase the task.

A clause is only recognised when the fragment STARTS with an interaction verb.
People habitually open with the destination -- "On example.com, enter X and
submit" -- and that prefix hides the verb, so the whole data-entry step becomes
invisible to Hydra.

MEASURED on the live guard's own readback goal:

    "On https://httpbin.org/forms/post enter customer name 'Ada Lovelace',
     telephone '5551234', email 'ada@example.com', then submit the order."

    WITH  the "On <url>" prefix : clauses ['submit']
    WITHOUT it                  : clauses ['enter', 'submit']

And the consequence is not cosmetic. Asked what remains owed after a run has
done nothing but click submit on an EMPTY form:

    WITH  the prefix : _uncovered_goal_actions(...) -> []          <-- "all done"
    WITHOUT it       : -> ["enter customer name 'ada lovelace", 'submit the order']

So Hydra believed a single empty submit had completed a three-field form. That
is the silent-wrongness case: nothing was left owed, so nothing steered the run,
and it could report done having entered nothing. A LIVE run against that page
duly submitted the empty form as its FIRST action, navigated back, filled the
fields, and submitted a second time -- on a checkout that is a duplicate order.

⚠ THE STRIP MUST NOT EAT A REAL CLAUSE. It fires only for a leading PREPOSITION
followed by a site-shaped token. "open example.com and ..." already starts with
the verb `open` and must be untouched.

⚠ BLAST RADIUS, measured before the edit against the repo's own live scenario
sets: 0 of 26 real goals change their clause count. Same standard the
`set`/`switch` verb work held itself to.
"""

from __future__ import annotations

from hydra_aci.llm_policy import (
    _goal_interaction_clauses,
    _uncovered_goal_actions,
)

_GOAL = (
    "On https://httpbin.org/forms/post enter customer name 'Ada Lovelace', "
    "telephone '5551234', email 'ada@example.com', then submit the order."
)
_BARE_SUBMIT = [
    {
        "tool": "click_submit_order",
        "action": "click",
        "status": "success",
        "success": True,
        "args": {},
        "result": {"content": "ok"},
    }
]


def _verbs(goal: str) -> list[str]:
    return [str(c.get("verb")) for c in _goal_interaction_clauses(goal)]


def test_naming_the_site_does_not_erase_the_step() -> None:
    """THE MEASURED CASE."""
    assert "enter" in _verbs(_GOAL), (
        "the data-entry step is invisible because the goal named its site first"
    )
    assert "submit" in _verbs(_GOAL)


def test_an_empty_submit_does_not_satisfy_a_form_goal() -> None:
    """THE ONE THAT MATTERS. Nothing owed means nothing steers the run."""
    uncovered = _uncovered_goal_actions(_GOAL, _BARE_SUBMIT)

    assert uncovered, (
        "a single click on an EMPTY form was accepted as covering a goal that "
        "names three values to enter"
    )
    assert any("enter" in u for u in uncovered)


def test_every_common_way_of_naming_the_destination() -> None:
    for lead in ("On", "At", "From", "Using", "Via", "Go to", "Navigate to"):
        goal = f"{lead} example.com enter the name 'Ada' and submit the form"
        assert "enter" in _verbs(goal), f"{lead!r} still hides the verb"


def test_a_goal_that_opens_with_its_verb_is_untouched() -> None:
    """THE BOUND: the strip fires only for a PREPOSITION plus a site token, so a
    fragment already starting with an interaction verb keeps its clause."""
    assert _verbs("open example.com and read the price") == ["open"]
    assert "download" in _verbs("download the report from example.com")


def test_a_read_only_goal_still_has_no_interaction_clauses() -> None:
    """A question is not an instruction, however it names its site."""
    for goal in (
        "On example.com what is the price of the first book",
        "what is the price of the first book",
        "From wikipedia.org, how tall is Everest",
    ):
        assert _goal_interaction_clauses(goal) == [], goal


def test_a_bare_site_phrase_alone_is_not_a_clause() -> None:
    assert _goal_interaction_clauses("On example.com") == []
    assert _goal_interaction_clauses("Go to https://example.com/page") == []
