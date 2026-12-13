"""A value produced BY the page is not a value written ON the page.

INVESTIGATED, not guessed. `_goal_requires_browser_action` (hydra_aci/sdk.py) is
the ONE gate that decides browser vs browserless at mount time -- consulted from
five call sites in the orchestrator -- and its vocabulary has exactly two
categories:

  MUTATION  submit, fill, sign up, log in, buy, checkout, reserve, pay, upvote,
            post, review, reply, edit, delete, publish, upload, subscribe
  TRAVERSAL navigate, click, scroll, sort, proceed, go back, open the

Neither covers PRODUCE: use, generate, calculate, compute, convert, encode,
decode, hash. Run against R10's goal -- "use an online SHA-256 generator to hash
`hydra-aci` and give the digest" -- it returns False.

Why that single False decides everything: a browserless mount is built from
`_structured_tools` + the universal read tool, and `input_*` / `click_*` tool
names are minted in exactly one place, `head4_schema.compile_schema()`, whose
required input is a Head-2 axtree that only exists after
`AXTreeCompiler.compile_tree(page)` runs against a live Playwright page. So on a
browserless mount there is NO tool that can type or click. MEASURED: 9 of 10 R10
runs never launched a browser, and the one that did returned a form field's
PLACEHOLDER text -- "Optionally paste an expected hash to compare against."

The reactive escalation cannot rescue it either. `_url_needing_a_browser` fires
on three read-FAILURE signals (unrenderable, duplicate shells, a missing value
kind); none of them means "this page reads fine but the answer must be computed".
That seam was already extended for this axis and measured to move nothing.

The class is large and ordinary: every unit/currency/timezone converter, hash,
checksum, password and QR generator, calculator, formatter, linter and validator
site. In each the answer is a FUNCTION OF AN INPUT THE GOAL SUPPLIES, computed by
a page-side control -- not text already sitting on a page.

Deliberately still a classifier, not a blanket policy. Mounting a browser for
every goal would reintroduce the cost this architecture exists to avoid:
browser mounts are the last-resort tier, concurrent launches are capped at 2
because they exhaust process creation on this box, and this project's history
includes browser-resource-leak mount hangs. The existing policy comment says it
exactly: err toward read, because a missed action degrades to an honest "could
not act" while a misclassified read silently launches a browser.
"""
from __future__ import annotations

import pytest

from hydra_aci.sdk import _goal_requires_browser_action


@pytest.mark.parametrize(
    "goal",
    [
        "Use an online SHA-256 hash generator to hash the text `hydra-aci` and "
        "give me the full hex digest it produces.",
        "convert 41.6 pounds to kilograms using an online converter",
        "generate a strong password on a password generator site",
        "calculate the monthly payment with an online mortgage calculator",
        "compute the CRC32 checksum of this string using a web tool",
        "encode this text as base64 with an online encoder",
        "decode this base64 string using a web decoder",
    ],
)
def test_a_produce_goal_needs_the_browser(goal):
    assert _goal_requires_browser_action(goal), goal


@pytest.mark.parametrize(
    "goal",
    [
        "submit the contact form with my details",
        "log in and read my latest invoice",
        "click through to the pricing page",
        "add the widget to the cart and check out",
    ],
)
def test_the_existing_categories_still_fire(goal):
    """MUTATION and TRAVERSAL must be untouched."""
    assert _goal_requires_browser_action(goal), goal


@pytest.mark.parametrize(
    "goal",
    [
        "what is the latest stable version of Python",
        "how many questions are tagged python on Stack Overflow",
        "what is India's total population according to the World Bank",
        "what share of the browser market does Chrome have",
        "summarise the refund policy on this page",
        "what was the first version of Flask ever released",
        # These NAME a computed quantity but ask what a page STATES about it --
        # the value is already written down, so reading is correct and a browser
        # would be pure cost.
        "what is the conversion rate between USD and EUR today",
        "what is the current UTC time",
    ],
)
def test_a_read_goal_still_stays_browserless(goal):
    """The policy this classifier documents: err toward read. A misclassified
    read silently launches a browser for the ~9 in 10 goals that are satisfiable
    by reading, which is the cost the whole structured-first ladder exists to
    avoid."""
    assert not _goal_requires_browser_action(goal), goal


def test_the_substring_trap_is_avoided():
    """`use` inside `used`/`user`/`because`, `hash` inside `hashtag`. The trap
    that cost live failures for compare/comparison, order/author order,
    version/conversion and time/times."""
    for goal in (
        "what browser is used by most people",
        "how many users does the site have",
        "list the trending hashtags",
        "which licence is this because it matters",
    ):
        assert not _goal_requires_browser_action(goal), goal


def test_an_empty_goal_is_not_an_action():
    assert not _goal_requires_browser_action(None)
    assert not _goal_requires_browser_action("")
