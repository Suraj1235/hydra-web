"""Focusing keeps the answer-bearing lines; it must not STARVE the composer.

`_focus_text_on_goal` scores a page's lines by goal-token overlap and keeps the
top twenty, in reading order, so a fact deep in a long source survives a bound
that a head-cut would lose. MEASURED 2026-09-02 on etsy, served from the public
archive after every live route refused: a 129,278-char page, a 12,000-char
window, and synthesis received **1,295 chars** -- "the model reported the
evidence does not answer the goal". The goal was "Give the page's title and the
names of the first three items listed on it": generic words overlap almost
nothing, twenty near-random lines were kept, and the first three items -- the
page's LEAD -- never reached the composer.

Twenty lines is a line cap masquerading as a character budget. After focusing,
the window is now padded with the page's lead, in reading order, up to the
limit: the deep fact still arrives, and so does what the page opens with.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import _focus_text_on_goal

LEAD = "\n".join([
    "Ceramic mugs - Etsy",
    "Handmade Stoneware Mug, 12oz - $28.00",
    "Speckled Ceramic Coffee Cup - $24.50",
    "Minimalist Pottery Mug Set of 2 - $46.00",
])
CHROME = "\n".join(f"Category {i} nav chrome row with nothing the goal names" for i in range(400))
DEEP = "Python 3.14.6 is the latest release"
PAGE = LEAD + "\n" + CHROME + "\n" + DEEP + "\n" + CHROME


def test_a_generic_goal_still_receives_the_pages_lead():
    goal = "Give the page's title and the names of the first three items listed on it."
    out = _focus_text_on_goal(PAGE, goal, limit=12000)
    assert "Handmade Stoneware Mug" in out and "Speckled Ceramic Coffee Cup" in out, out[:300]
    assert len(out) <= 12000
    assert len(out) > 6000, f"the window was starved: {len(out)} chars of a 12000 budget on a {len(PAGE)}-char page"


def test_the_deep_fact_the_goal_names_is_still_kept():
    out = _focus_text_on_goal(PAGE, "what is the latest Python version?", limit=12000)
    assert DEEP in out
    # and the padding did not push it out: the window is bounded
    assert len(out) <= 12000


def test_a_short_page_is_returned_whole():
    short = LEAD + "\n" + DEEP
    assert _focus_text_on_goal(short, "what is the latest Python version?", limit=12000) == short


def test_the_lead_pads_in_reading_order_after_the_focused_lines_are_placed():
    out = _focus_text_on_goal(PAGE, "what is the latest Python version?", limit=12000)
    assert out.index("Ceramic mugs - Etsy") < out.index("Handmade Stoneware Mug") < out.index(DEEP)


def test_a_tiny_limit_is_still_honoured():
    out = _focus_text_on_goal(PAGE, "what is the latest Python version?", limit=120)
    assert len(out) <= 120 and out
