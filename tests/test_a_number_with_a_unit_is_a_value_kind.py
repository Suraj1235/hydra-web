"""A quantity -- a number next to a unit -- is one kind, not a dozen.

AUDITED rather than discovered by an axis. `time` and `percent` were both added
this session only because two live axes happened to trip on them, which is
discovery by accident. Probing the value-kind table directly showed the class is
wide open:

    duration     ('how long does the flight take, in hours and minutes')  -> []
    distance     ('how far is it from the station in km')                 -> []
    temperature  ('what is the temperature in Berlin right now')          -> []
    filesize     ('how big is the download in MB')                        -> []
    speed        ('what is the top speed in mph')                         -> []
    weight       ('how much does the parcel weigh in kg')                 -> ['price']

Every one of those loses line retention, the read reserve, the empty-answer check
and destination ranking -- the same four mechanisms that made a clock-time
question return the empty string and a market-share question return a table.

The weight case is worse than a gap: "how much" is a PRICE keyword, so a question
about mass was told to go looking for currency.

Adding one table row per unit family would be the same mistake at larger scale,
and the next unit -- luminance, bandwidth, torque -- would fail identically. They
are all ONE shape: a number adjacent to a unit token. So there is one `quantity`
kind, whose unit vocabulary is data, and adding a unit is a one-word change that
needs no new mechanism.

Deliberately NOT covered: ordinals, ids, coordinates and postal addresses. They
are real value kinds and they are not this shape, so bolting them onto a
number-plus-unit pattern would be exactly the over-reach this file exists to
avoid. Recorded as known gaps instead.
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import (
    VALUE_PATTERNS,
    goal_value_types,
    retain_value_lines,
)


@pytest.mark.parametrize(
    "goal",
    [
        "how long does the flight take, in hours and minutes",
        "how far is it from the station in km",
        "what is the temperature in Berlin right now",
        "how big is the download in MB",
        "what is the top speed in mph",
        "how much does the parcel weigh in kg",
        "how many litres does the tank hold",
    ],
)
def test_a_goal_naming_a_unit_seeks_a_quantity(goal):
    assert "quantity" in goal_value_types(goal), goal


@pytest.mark.parametrize(
    "text,hit",
    [
        ("The flight takes 2 hours 45 minutes", True),
        ("Distance: 12.4 km", True),
        ("It is 23°C in Berlin", True),
        ("Download size 1.2 GB", True),
        ("Top speed 155 mph", True),
        ("The parcel weighs 18.87 kg", True),
        ("Version 3.14.6", False),
        ("Chrome 68.22 %", False),
        ("Released 2010-04-16", False),
        ("a crowd of 1,438,069 people", False),
    ],
)
def test_a_quantity_is_recognised_in_text(text, hit):
    assert bool(VALUE_PATTERNS["quantity"].search(text)) is hit, text


def test_the_quantity_line_survives_a_page_of_prose():
    """The point of a kind: the answer line shares no word with the question."""
    goal = "how far is the summit from the trailhead in km"
    lines = ["Notes about the route and its history."] * 30 + ["Distance: 12.4 km"]
    kept = retain_value_lines(lines, goal)
    assert any("12.4 km" in line for _, line in kept), kept


def test_a_mass_question_is_no_longer_only_a_price_question():
    """MEASURED: "how much does the parcel weigh in kg" classified as ['price']
    and nothing else, because "how much" is a price keyword. A question about
    mass was sent looking for currency."""
    kinds = goal_value_types("how much does the parcel weigh in kg")
    assert "quantity" in kinds, kinds


def test_a_unit_word_inside_another_word_does_not_count():
    """`km` inside `kmart`, `mi` inside `mile` vs `middle`, `lb` inside `lbs`. The
    substring trap that cost live failures for compare/comparison, order/author
    order, version/conversion and time/times."""
    for goal in (
        "what does the kmart storefront look like",
        "summarise the middle section",
        "what is the min and max of the range",
    ):
        assert "quantity" not in goal_value_types(goal), goal


def test_a_goal_naming_no_unit_is_unaffected():
    assert "quantity" not in goal_value_types("what is the refund policy")
    assert "quantity" not in goal_value_types("who founded the company")


def test_the_existing_kinds_still_win_their_own_goals():
    """A quantity kind must not swallow the kinds that already worked."""
    assert "version" in goal_value_types("what is the latest stable version")
    assert "price" in goal_value_types("what is the price of the annual plan")
    assert "date" in goal_value_types("what year was it founded")
    assert "count" in goal_value_types("how many questions are tagged python")
