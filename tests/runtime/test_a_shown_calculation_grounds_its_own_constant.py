"""Showing your work must not itself be a fabrication.

MEASURED on R08 in all three baseline passes -- "My suitcase weighs 41.6 pounds.
The airline limit is 23 kg. How many kilograms is my suitcase, and am I under the
limit?" (expected: ~18.87 kg plus an under-the-limit verdict):

    status=budget_exhausted  steps=2
    answer: "The content does not provide an exact pound-to-kilogram conversion
             factor.\\n\\nYour suitcase weighs 41.6 pounds.\\nThe airline limit is
             23 kg.\\nAccording to coolconversion.com, \\"23 kilograms equals 50.71
             pounds.\\" ..."

Both inputs were in hand. The run declined to convert, and the reason is a real
catch-22 in the anti-fabrication rule rather than a shy model:

  * `_answer_grounded_in_evidence` rejects any >=2-digit number absent from the
    retrieved evidence, unless `_derives_from` shows it follows arithmetically
    from two numbers that ARE grounded;
  * 18.87 = 41.6 x 0.45359237, and 0.45359237 is a universal constant that
    appears on no page;
  * so OMITTING the factor leaves 18.87 underivable from any grounded pair, and
    SHOWING it -- which the synthesis prompt explicitly demands ("show the
    numbers you used, e.g. '41.6 x 0.45359237 = 18.87 kg'") -- introduces a
    second ungrounded number that fails the same check.

Either way the answer is discarded, so the run falls back to dumping the page.
A unit conversion, a percentage, a duration in minutes and a per-unit price are
all in this class: the constant is never on the page.

The fix keeps the anti-fabrication guarantee by VERIFYING rather than trusting.
An explicit calculation written in the answer -- `A op B = C` -- is parsed and
CHECKED. If the arithmetic actually holds and at least one term is grounded in
the retrieved evidence, the expression's own terms are accepted, because a
correct identity anchored to real data is evidence of a computation rather than
of a recollection. An invented figure still has no such identity: a wrong sum is
rejected exactly as before, and an expression with no grounded term anchors to
nothing and is refused.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.orchestrator import _answer_grounded_in_evidence

GOAL = (
    "My suitcase weighs 41.6 pounds. The airline limit is 23 kg. "
    "How many kilograms is my suitcase, and am I under the limit?"
)
PAGE = [{
    "tool": "read_web_page",
    "success": True,
    "args": {"url": "https://coolconversion.com/weight/lb-to-kg"},
    "content": "23 kilograms equals 50.71 pounds. Pounds to kilograms converter.",
}]


def test_the_live_answer_is_accepted():
    answer = (
        "Your suitcase weighs 41.6 pounds, which is 41.6 x 0.45359237 = 18.87 kg. "
        "The limit is 23 kg, so you are under it."
    )
    assert _answer_grounded_in_evidence(answer, PAGE, GOAL), (
        "an answer that showed its work was rejected as a fabrication"
    )


def test_omitting_the_working_still_fails():
    """The rule is 'show your work', not 'numbers are free now'. A bare derived
    figure with no identity behind it is indistinguishable from a recollection."""
    assert not _answer_grounded_in_evidence(
        "Your suitcase is 18.87 kg, so you are under the limit.", PAGE, GOAL
    )


def test_wrong_arithmetic_is_rejected():
    """The identity is CHECKED, not taken on trust -- this is what keeps the
    anti-fabrication guarantee intact."""
    assert not _answer_grounded_in_evidence(
        "Your suitcase weighs 41.6 x 0.45359237 = 31.42 kg, so you are over.",
        PAGE,
        GOAL,
    )


def test_an_expression_anchored_to_nothing_is_rejected():
    """Both terms invented. A self-consistent identity between two numbers that
    appear nowhere is still a fabrication."""
    assert not _answer_grounded_in_evidence(
        "The fee is 88.5 x 2 = 177.0 dollars.", PAGE, GOAL
    )


@pytest.mark.parametrize(
    "answer",
    [
        "Total is 41.6 + 23 = 64.6 units.",
        "The difference is 41.6 - 23 = 18.6.",
        "Per unit that is 41.6 / 23 = 1.81.",
    ],
)
def test_it_works_for_every_operation(answer):
    assert _answer_grounded_in_evidence(answer, PAGE, GOAL)


def test_a_grounded_answer_is_unaffected():
    assert _answer_grounded_in_evidence(
        "The page says 23 kilograms equals 50.71 pounds.", PAGE, GOAL
    )


def test_a_plain_fabrication_is_still_rejected():
    assert not _answer_grounded_in_evidence(
        "The latest version is 3.14.6 and it shipped in 2026.", PAGE, GOAL
    )


def test_an_answer_with_no_numbers_is_unaffected():
    assert _answer_grounded_in_evidence(
        "The page explains how to convert pounds to kilograms.", PAGE, GOAL
    )
