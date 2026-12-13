"""If all else fails, state the values you already have.

MEASURED on R12 -- "What share of the worldwide browser market does Chrome have,
and what share does Safari have? Give the percentages to one decimal place." --
with every stage instrumented:

    SYNTH -> None                       <- synthesis declined
    FALLBACK -> None (x3)               <- no better source found
    empty checks: [('completed', 1, True)]
    answer: "Browsers Percentage Market Share | Browser Market Share Worldwide -
             July 2026 | Chrome 68.22 % | Safari 16.47 % | Edge 5.37 % | ..."

Every part of the run worked except the last one. The page was found, fetched
and retained; `Chrome 68.22 %` and `Safari 16.47 %` are both sitting in the
answer. The run simply handed back the page instead of the two numbers, and the
harness rejected it as a dump -- correctly, because a reader asking for two
percentages did not ask for a market-share table.

Synthesis declining is a legitimate outcome (it is the anti-fabrication design:
better silence than invention). What is NOT legitimate is falling all the way
back to raw page text when the typed values the goal asked for are already
identified. `retain_value_lines` knows exactly which lines carry a percentage --
that is what it is for, and it learned percentages in the commit before this one.

So the last resort is no longer the whole page: it is the lines of that page
carrying the kinds of value the goal sought, in reading order. Deterministic, no
model call, no fabrication surface -- every character is copied verbatim from
evidence the run actually retrieved.

Bounded: only for a value-seeking goal, only when the answer is dump-shaped, and
only when retention actually finds something. A prose answer, a short stated
answer, and a page with no typed values are all untouched.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime import orchestrator as orch

GOAL = (
    "What share of the worldwide browser market does Chrome have, and what "
    "share does Safari have? Give the percentages to one decimal place."
)
DUMP = (
    "Browsers Percentage Market Share\n"
    "Browser Market Share Worldwide - July 2026\n"
    "Chrome 68.22 %\n"
    "Safari 16.47 %\n"
    "Edge 5.37 %\n"
    "# Browser Market Share Worldwide\n"
    "-  [Save Chart Image (.png) ](https://gs.statcounter.com/x)\n"
    "-  [Download Data ](https://gs.statcounter.com/dl)\n"
    "-  [Embed Chart ](https://gs.statcounter.com/embed)\n"
)


def test_the_dump_is_reduced_to_its_percentages():
    out = orch._compress_dump_to_values(DUMP, GOAL)
    assert out is not None
    assert "68.22" in out and "16.47" in out
    assert len(out) < len(DUMP), "nothing was compressed"


def test_the_navigation_chrome_is_dropped():
    out = orch._compress_dump_to_values(DUMP, GOAL)
    assert "Save Chart Image" not in out
    assert "Embed Chart" not in out


def test_every_character_comes_from_the_evidence():
    """No model call, so no fabrication surface: each retained line must appear
    verbatim in the source text."""
    out = orch._compress_dump_to_values(DUMP, GOAL)
    for line in out.splitlines():
        assert line.strip() in DUMP, line


def test_reading_order_is_preserved():
    out = orch._compress_dump_to_values(DUMP, GOAL)
    assert out.index("68.22") < out.index("16.47")


# -- the bounds --------------------------------------------------------------


def test_a_goal_seeking_no_typed_value_is_left_alone():
    assert orch._compress_dump_to_values(DUMP, "what is the refund policy") is None


def test_a_page_with_no_values_of_that_kind_is_left_alone():
    prose = "\n".join(
        [f"Paragraph {i} about how the survey was conducted." for i in range(20)]
    )
    assert orch._compress_dump_to_values(prose, GOAL) is None


@pytest.mark.parametrize(
    "answer",
    [
        "Chrome has 68.22% and Safari has 16.47% of the market.",
        "",
        "   ",
    ],
)
def test_a_stated_or_empty_answer_is_not_a_dump(answer):
    """This is the LAST resort. A composed sentence must never be run through it,
    and an empty answer has nothing to compress."""
    assert not orch._is_dump_answer(answer)


def test_the_live_dump_is_recognised_as_one():
    assert orch._is_dump_answer(DUMP)
