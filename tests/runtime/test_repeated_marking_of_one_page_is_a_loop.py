"""Escalating off the read path traded a read loop for a marking loop.

MEASURED live on C24 immediately after 71df2e9, which moved visual marking from
step 19 to step 6 and got the run through login, cart and the checkout fields:

    submit_form_login, click_add_to_cart, click_shopping_cart_link,
    recompile_page, recompile_page,
    mark_visual_elements, click_marked_element,      <- step 6, the fix working
    input_first_name, input_last_name, input_zippostal_code,
    recompile_page, query_semantic_data,
    mark_visual_elements, click_marked_element,
    mark_visual_elements, click_marked_element,
    recompile_page,
    mark_visual_elements, click_marked_element,
    mark_visual_elements, click_marked_element,
    mark_visual_elements                             <- still max_steps_reached

Five mark/click pairs at the end. `visual_mark` is not in
`_REPEATED_READ_GUARD_ACTIONS`, and 71df2e9's bound covers only the GUARD's own
steer -- the driver then chose marking repeatedly by itself, unguarded.

THE PAGE IS THE MISSING PART OF THE SIGNATURE. `mark_visual_elements` takes no
arguments, so every call looks identical to a (tool, args) guard, which cannot
tell a legitimate re-mark after a real navigation from a stuck one. Marking a
page you have already marked, and which has not changed since, produces the same
boxes -- that is the loop. Marking a page you have just navigated to is
progress.

So the signature becomes (tool, page): counted per url, reset by navigation.
This is the (tool, target, page-signature) triple, with the url standing in for
the page.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import HydraOrchestrator

URL_A = "https://www.saucedemo.com/checkout-step-one.html"
URL_B = "https://www.saucedemo.com/checkout-step-two.html"


def _orch():
    return HydraOrchestrator.__new__(HydraOrchestrator)


def test_the_helper_exists():
    assert hasattr(HydraOrchestrator, "_marking_is_stuck"), (
        "repeated visual marking of one unchanged page is unguarded"
    )


def test_the_first_two_marks_of_a_page_are_allowed():
    """Mark-then-click is the working pair; a second attempt is legitimate."""
    seen: dict = {}
    assert _orch()._marking_is_stuck(seen, URL_A) is False
    assert _orch()._marking_is_stuck(seen, URL_A) is False


def test_the_third_mark_of_the_same_page_is_stuck():
    """THE REGRESSION -- five pairs on one page burned C24's budget."""
    seen: dict = {}
    _orch()._marking_is_stuck(seen, URL_A)
    _orch()._marking_is_stuck(seen, URL_A)
    assert _orch()._marking_is_stuck(seen, URL_A) is True


def test_navigating_to_a_new_page_restores_the_allowance():
    """Marking a page you have just reached is progress, not repetition."""
    seen: dict = {}
    for _ in range(3):
        _orch()._marking_is_stuck(seen, URL_A)
    assert _orch()._marking_is_stuck(seen, URL_B) is False
    assert _orch()._marking_is_stuck(seen, URL_B) is False


def test_returning_to_a_page_already_exhausted_stays_stuck():
    """C24 went back and forth; the count must belong to the page, not be reset
    by leaving and returning."""
    seen: dict = {}
    for _ in range(3):
        _orch()._marking_is_stuck(seen, URL_A)
    _orch()._marking_is_stuck(seen, URL_B)
    assert _orch()._marking_is_stuck(seen, URL_A) is True


def test_an_unknown_page_is_never_reported_stuck():
    """With no url the page cannot be identified, and guessing would block a
    legitimate mark. Absence of evidence is not evidence of a loop."""
    seen: dict = {}
    for _ in range(5):
        assert _orch()._marking_is_stuck(seen, "") is False
        assert _orch()._marking_is_stuck(seen, None) is False


def test_it_is_wired_into_the_loop():
    import inspect

    src = inspect.getsource(HydraOrchestrator._agent_loop)
    assert "_marking_is_stuck" in src, (
        "the loop never asks whether marking has stopped making progress"
    )
