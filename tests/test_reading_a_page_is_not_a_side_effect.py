"""Reading a web page is a read, and must classify as one.

MEASURED. `_READ_ONLY_ACTIONS` lists nine read actions and `web_read` -- the
action behind `read_web_page`, the single most-used tool in the system -- is not
among them:

    extract_content    -> READ_ONLY
    static_data_query  -> READ_ONLY
    navigate           -> READ_ONLY
    api_call           -> READ_ONLY
    web_read           -> UNKNOWN      <-

Every sibling read is classified; this one falls through to UNKNOWN.

That is not cosmetic. `ActionExecutor.authorize` branches on
`effect is not SideEffect.READ_ONLY`: a non-read consults the approval store and
CONSUMES an approval token, then goes to `mutation_policy.evaluate`. So every
ordinary page read was treated as potentially consequential -- spending approvals
granted for something else and standing eligible for a human gate.

Live symptom: R04 (a packaging question) and OB04 (a text-counter task) both
returned `status=pending_human` with an EMPTY answer, on runs whose only real work
was reading pages. An empty answer is the worst outcome a run has, and here it was
produced by a classification gap rather than by anything on the page.

The fix is one entry in a table of nine, which is exactly why it went unnoticed:
nothing was wrong with the gate, the policy, or the goal -- the most common read
action simply was not on the list of reads.
"""
from __future__ import annotations

import pytest

from hydra_aci.side_effects import SideEffect, classify_tool_operation


@pytest.mark.parametrize(
    "action",
    [
        "web_read",
        "extract_content",
        "static_data_query",
        "semantic_extract",
        "navigate",
        "scroll",
        "hover",
        "screenshot",
    ],
)
def test_every_read_action_classifies_as_read_only(action):
    assert classify_tool_operation({"action": action}) is SideEffect.READ_ONLY, action


@pytest.mark.parametrize(
    "action",
    [
        "browser_mutation",
        "remote_mutation",
    ],
)
def test_a_mutating_action_is_still_not_read_only(action):
    """The gate must keep working -- this widens the READ list, it does not
    weaken the mutation classification."""
    assert classify_tool_operation({"action": action}) is not SideEffect.READ_ONLY


def test_an_unknown_action_is_still_unknown():
    """A tool the classifier does not recognise must stay UNKNOWN rather than be
    assumed safe. Widening the read list must not become a default-allow."""
    assert classify_tool_operation({"action": "frobnicate"}) is SideEffect.UNKNOWN


def test_a_trusted_side_effect_label_still_wins():
    """A catalog that declares its own effect keeps it -- a declared financial
    action is financial even if its action name looks like a read."""
    meta = {
        "action": "web_read",
        "_trusted_side_effect": True,
        "side_effect": "financial",
    }
    assert classify_tool_operation(meta) is not SideEffect.READ_ONLY
