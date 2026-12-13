"""Submitting a purchase form must be gated exactly like clicking the button.

Z4 of Wave Zero. MEASURED before writing this:

    submit_form  target='Place Order'  -> unknown     gated=False
    click        target='Place Order'  -> financial   gated=True
    click        target='Pay Now'      -> financial   gated=True
    submit_form  target='Pay Now'      -> unknown     gated=False

`classify_tool_operation` (side_effects.py:518-553) applies
`_FINANCIAL_CLICK_TERMS`/`_DESTRUCTIVE_CLICK_TERMS` only to `click`/`id_click`
(:539-544). `submit_form` is not in that branch and not in `_READ_ONLY_ACTIONS`,
so the path that actually SUBMITS a checkout form never reaches the gated tier
(`_DEFAULT_GATED_EFFECTS = {FINANCIAL, DESTRUCTIVE}`, :556) while a click on the
very same label does.

That is an asymmetry in a stated safety property, not a benchmark concern: the
product default gates FINANCIAL, and a form submit walks straight past it.

BLAST RADIUS MEASURED BEFORE THE EDIT. The term lists are multi-word and
specific ("place order", "pay now", "complete purchase", "delete account"), not
bare words like "pay" or "delete", so extending them to `submit_form` newly
gates only genuine purchase/deletion submits:

    newly gated : Place Order · Pay Now · Buy now · Complete purchase ·
                  Confirm order · Delete account
    unchanged   : Search · Sign in · Log in · Send · Subscribe · Submit ·
                  Continue · Apply filters · Save · Update preferences ·
                  Contact us · Finish

Board classes are unaffected: C24's finalize control is "Finish" and C17a's is
"Send" -- neither matches a term. Those two are asserted below, because gating
an ordinary form would be a far worse regression than the hole being closed.
"""

from __future__ import annotations

import pytest

from hydra_aci.side_effects import (
    _DEFAULT_GATED_EFFECTS,
    SideEffect,
    classify_tool_operation,
)

PURCHASE_LABELS = ["Place Order", "Pay Now", "Buy now", "Complete purchase", "Confirm order"]
DESTRUCTIVE_LABELS = ["Delete account", "Close account", "Deactivate account"]
# Every one of these is an ordinary form a run must submit without a human.
BENIGN_LABELS = [
    "Search", "Sign in", "Log in", "Send", "Subscribe", "Submit", "Continue",
    "Apply filters", "Save", "Update preferences", "Contact us", "Finish",
]


def _effect(action: str, label: str) -> SideEffect:
    return classify_tool_operation(
        {"action": action, "target_name": label, "role": "button"}
    )


@pytest.mark.parametrize("label", PURCHASE_LABELS)
def test_submitting_a_purchase_form_is_financial(label: str) -> None:
    """THE DEFECT: this is the path that actually commits the order."""
    assert _effect("submit_form", label) is SideEffect.FINANCIAL, label


@pytest.mark.parametrize("label", DESTRUCTIVE_LABELS)
def test_submitting_a_deletion_form_is_destructive(label: str) -> None:
    assert _effect("submit_form", label) is SideEffect.DESTRUCTIVE, label


@pytest.mark.parametrize("label", PURCHASE_LABELS + DESTRUCTIVE_LABELS)
def test_submitting_reaches_the_same_gate_as_clicking(label: str) -> None:
    """The asymmetry is the bug: the two paths must agree."""
    assert _effect("submit_form", label) is _effect("click", label), label
    assert _effect("submit_form", label) in _DEFAULT_GATED_EFFECTS


@pytest.mark.parametrize("label", BENIGN_LABELS)
def test_an_ordinary_form_submit_is_never_gated(label: str) -> None:
    """THE BOUND, and it matters more than the fix. Gating a search or a login
    would require a human for every ordinary form -- a far worse regression
    than the hole. 'Finish' is C24's real finalize control and 'Send' is
    C17a's; both must stay ungated."""
    assert _effect("submit_form", label) not in _DEFAULT_GATED_EFFECTS, label


@pytest.mark.parametrize("label", BENIGN_LABELS)
def test_clicking_an_ordinary_control_is_still_never_gated(label: str) -> None:
    """Pre-existing click behaviour must not move."""
    assert _effect("click", label) not in _DEFAULT_GATED_EFFECTS, label


def test_a_submit_with_no_label_is_not_escalated() -> None:
    """No label is not evidence of a purchase. It must not become gated by
    accident -- most compiled form controls carry no target_name."""
    assert classify_tool_operation({"action": "submit_form"}) not in _DEFAULT_GATED_EFFECTS
