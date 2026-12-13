"""One call that fills AND submits has done both things.

`submit_form` is the COMPOUND fill-and-submit: it fills every field it is given,
then clicks the form's submit button. A goal phrased the way people phrase them
-- "enter customer name X, telephone Y, email Z, then submit the order" -- is
fully discharged by that single call.

Coverage did not see it that way, on two counts:

  1. `_coverage_action_matches_verb` maps `submit_form` to
     {log in, login, sign in, sign up, submit} -- never to {enter, fill, type},
     even though filling is literally what it does.
  2. `_ordered_uncovered_goal_actions` advances at most ONE clause per history
     entry, so a compound action satisfying two clauses can only ever be
     credited with one.

MEASURED on the real result a successful call returns
(`{"success": true, "details": "Filled 3 field(s) and submitted the form."}`):

    uncovered after it -> ["enter customer name 'ada lovelace", 'submit the order']

Both clauses still owed after the work was done. The run therefore navigates
back, retypes the fields and submits a SECOND time. Live, k=3 against
https://httpbin.org/forms/post: 2 of 3 runs submitted twice. On a checkout that
is a duplicate order, which is a real-world write nobody asked for.

⚠ CONTEXT, measured, so this is not mistaken for the whole story. Before goal
clauses saw the data-entry step at all, the same three runs submitted
**2, 9 and 9 times** -- the driver had no signal that anything was owed and
simply hammered the button. Naming the step cut that to 1, 2, 2. This change is
the remaining half, not the first one.

⚠ THE BOUND, and it is load-bearing: a submit that did NOT fill the goal's
fields must still leave the clause owed. That falls out of the existing keyword
scoring -- a clause is only covered when its own keywords appear in the entry's
text -- so a button-only form (no fields, no arguments) can never be credited
with an "enter" clause. Tested below, both ways.
"""

from __future__ import annotations

from hydra_aci.llm_policy import _uncovered_goal_actions

_GOAL = (
    "On https://httpbin.org/forms/post enter customer name 'Ada Lovelace', "
    "telephone '5551234', email 'ada@example.com', then submit the order."
)


def _submit_entry(*, args: dict, success: bool = True, filled: int = 3) -> dict:
    """The shape `_submit_form` really returns for a compound fill-and-submit."""
    return {
        "tool": "submit_form_submit_order",
        "action": "submit_form",
        "status": "success" if success else "failed",
        "success": success,
        "args": args,
        "result": {
            "success": success,
            "details": f"Filled {filled} field(s) and submitted the form.",
            "filled_fields": list(args),
            "submitted": success,
        },
    }


_FILLED_ARGS = {
    "customer_name": "Ada Lovelace",
    "telephone": "5551234",
    "e_mail_address": "ada@example.com",
}


def test_a_compound_fill_and_submit_discharges_the_whole_goal() -> None:
    """THE MEASURED CASE: the work was done, so nothing is owed."""
    uncovered = _uncovered_goal_actions(_GOAL, [_submit_entry(args=_FILLED_ARGS)])

    assert uncovered == [], (
        f"a successful fill-and-submit left work owed: {uncovered}"
    )


def test_a_failed_submit_leaves_the_work_owed() -> None:
    entry = _submit_entry(args=_FILLED_ARGS, success=False)

    assert _uncovered_goal_actions(_GOAL, [entry]) != []


def test_a_submit_that_filled_nothing_is_not_credited_with_filling() -> None:
    """THE BOUND. A button-only form submits with no arguments, and must never
    be read as having entered the values the goal named."""
    entry = _submit_entry(args={}, filled=0)

    uncovered = _uncovered_goal_actions(_GOAL, [entry])

    assert any("enter" in u for u in uncovered), (
        f"a submit that filled nothing was credited with entering values: {uncovered}"
    )


def test_a_submit_for_a_different_form_is_not_credited() -> None:
    """Keyword scoring is what keeps this honest: values the goal never named
    cannot discharge the goal's own clause."""
    entry = _submit_entry(args={"search_query": "wireless headphones"}, filled=1)

    uncovered = _uncovered_goal_actions(_GOAL, [entry])

    assert any("enter" in u for u in uncovered), uncovered


def test_a_single_field_login_still_works_the_old_way() -> None:
    """The verbs `submit_form` already covered must keep being covered."""
    goal = "Log in with username 'ada' and password 'secret'"
    entry = {
        "tool": "submit_form_sign_in",
        "action": "submit_form",
        "status": "success",
        "success": True,
        "args": {"username": "ada", "password": "secret"},
        "result": {"success": True, "details": "Filled 2 field(s) and submitted the form."},
    }

    assert _uncovered_goal_actions(goal, [entry]) == []
