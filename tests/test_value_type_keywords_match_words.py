"""A keyword buried inside a longer word is not that keyword.

LIVE (2026-08-03), capability axis R08 -- a weight conversion:

    goal   "... Look up the exact pound-to-kilogram CONVERSION and tell me what
            it weighs in kilograms and whether I'm under the limit."
    goal_value_types(goal) -> ['version']

"conversion" contains "version", and `goal_value_types` matched with plain
substring containment: `any(k in g for k in kws)`. So a baggage-weight question
was classified as seeking a software VERSION.

That is not cosmetic. The value type drives two things:
  * destination ranking, whose version markers are "version/release/changelog/
    download" -- so a conversion goal is steered toward download pages;
  * `retain_value_lines`, which force-keeps a line matching the goal's type when
    a long page is cut down -- so it preserves version-shaped lines and can drop
    the conversion factor the answer actually needs.

The same containment bug hits ordinary English throughout the table:
    "update"   contains "date"   -> classified as a date goal
    "discount" contains "count"  -> classified as a count goal
    "account"  contains "count"  -> classified as a count goal

This is the third instance of one defect class in this codebase: "compare" not
matching "comparison" broke destination alternates, "order" matching inside
"author order" made a PDF read financial, and now "version" matching inside
"conversion". Keyword tables must match WORDS.
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import goal_value_types


@pytest.mark.parametrize(
    "goal,not_type",
    [
        ("look up the pound-to-kilogram conversion for my suitcase", "version"),
        ("how do I update my billing address", "date"),
        ("what discount does the annual plan get", "count"),
        ("how do I close my account", "count"),
    ],
)
def test_a_keyword_inside_a_longer_word_does_not_classify(goal, not_type):
    assert not_type not in goal_value_types(goal), (
        f"{goal!r} was classified as seeking a {not_type} because a keyword is a "
        "substring of an ordinary word"
    )


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("what is the latest stable version of python", "version"),
        ("what year was python first released", "date"),
        ("how many questions are tagged python", "count"),
        ("what is the price of the annual plan", "price"),
        ("find the cheapest fare to Delhi", "price"),
    ],
)
def test_a_real_keyword_still_classifies(goal, expected):
    assert expected in goal_value_types(goal), (
        f"{goal!r} genuinely seeks a {expected} and was not classified"
    )


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("which laptop is cheaper", "price"),
        ("compare the prices", "price"),
        ("what versions are available", "version"),
    ],
)
def test_an_inflected_keyword_still_classifies(goal, expected):
    """Goals say "cheaper", "prices", "versions" -- a trailing boundary alone
    would have broken every one of them."""
    assert expected in goal_value_types(goal)


def test_the_inflection_allowance_does_not_reopen_the_hole():
    assert "price" not in goal_value_types("leave us some feedback")


def test_currency_symbols_still_match():
    """Symbols have no word boundary -- they must keep matching literally."""
    assert "price" in goal_value_types("is it under $50")
    assert "price" in goal_value_types("how many € does it cost")


def test_the_conversion_goal_is_not_a_version_goal():
    goal = (
        "My airline allows 23 kg of checked baggage and my suitcase weighs 41.6 "
        "pounds. Look up the exact pound-to-kilogram conversion and tell me what "
        "it weighs in kilograms and whether I'm under the limit."
    )
    assert "version" not in goal_value_types(goal)
