"""A number under an "in thousands" header is not that number.

MEASURED on R03 -- "India's total population for the most recent year, exact
figure, and say which year" -- STABLE-FAIL across every board pass:

    Most Recent Year
    Most Recent Value
    2025
    1,463,865.52

1,463,865.52 is India's population expressed in THOUSANDS: 1.4638 billion. The
expected answer is in the 1.3-1.7 billion range. Reported bare, that figure is
wrong by a factor of 1000 -- and it is wrong CONFIDENTLY, which is worse than
returning nothing, because a reader has no way to see the omission.

A grep of the whole package confirmed there is no scale handling anywhere: every
thousand/million/billion hit is LLM token pricing or a comment about text length,
and every scale/unit hit is float tolerance or a physical unit like km/kg. The
scale header is boilerplate on virtually every financial statement, national
statistics site and investor-relations page -- "in thousands", "US$ millions",
"(000s)", "figures in crore" -- so the class is large and the failure mode is
silent.

ATTACHED, NOT MULTIPLIED, and that is the important design point. Rewriting
1,463,865.52 to 1,463,865,520 in place would break
`_answer_grounded_in_evidence`, which grounds an answer by digit-substring
matching against the retrieved evidence: the rewritten number is no longer a
substring of the page's text, so a now-CORRECT answer would be rejected as a
fabrication. Carrying the scale with the value lets the composer state
"1,463,865.52 thousand = 1.46 billion" and keeps both operands grounded, which is
exactly what the shown-calculation allowance already accepts.

Anchored to header-shaped text -- a parenthetical or a short caption line -- not
to bare prose. "Millions of users visited" must not turn an unrelated nearby
number into a scaled one.
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import scale_near_value

WORLDBANK = [
    "Population, total",
    "(in thousands)",
    "Most Recent Year",
    "Most Recent Value",
    "2025",
    "1,463,865.52",
]


def test_the_live_shape_finds_its_scale():
    assert scale_near_value(WORLDBANK, 5) == "thousands"


def test_the_scale_is_found_from_a_caption_above_the_value():
    lines = ["Revenue (US$ millions)", "383,285"]
    assert scale_near_value(lines, 1) == "millions"


@pytest.mark.parametrize(
    "header,expected",
    [
        ("(in thousands)", "thousands"),
        ("in millions", "millions"),
        ("US$ mn", "millions"),
        ("figures in billions", "billions"),
        ("(000s)", "thousands"),
        ("amounts in crore", "crore"),
        ("in lakhs", "lakhs"),
    ],
)
def test_the_common_header_forms_are_recognised(header, expected):
    assert scale_near_value([header, "123,456"], 1) == expected


def test_an_unscaled_table_reports_no_scale():
    assert scale_near_value(["Population, total", "2025", "1438069596"], 2) is None


def test_bare_prose_is_not_a_scale_header():
    """"Millions of users visited last year" must not scale an unrelated number.
    A scale lives in a caption or a parenthetical, not in a sentence."""
    lines = [
        "Millions of users visited the site last year, according to the report.",
        "1,234",
    ]
    assert scale_near_value(lines, 1) is None


def test_a_distant_header_does_not_reach():
    """A header twenty rows up belongs to a different block."""
    lines = ["(in thousands)"] + [f"unrelated line {i}" for i in range(20)] + ["4,321"]
    assert scale_near_value(lines, len(lines) - 1) is None


def test_the_nearest_header_wins():
    lines = ["(in billions)", "Segment A", "(in thousands)", "12,345"]
    assert scale_near_value(lines, 3) == "thousands"


def test_an_out_of_range_index_is_safe():
    assert scale_near_value(WORLDBANK, 99) is None
    assert scale_near_value([], 0) is None
