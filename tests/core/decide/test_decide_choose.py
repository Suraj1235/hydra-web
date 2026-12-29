"""Choosing a row by facts: bounds on counted fields, and no likeness guesses for extremes."""

from __future__ import annotations

import pytest

from hydra_aci.core.decide.choose import rank_by_facts, satisfying, superlative
from hydra_aci.core.decide.layer import LocalDecisionLayer
from hydra_aci.core.ports import Option


def event(oid: str, title: str, price: int, seats: int) -> Option:
    return Option(id=oid, label=f"{title} | {price} | {seats}",
                  facts={"title": title, "price": price, "seats_left": seats})


EVENTS = [event("r0", "Modal Evenings", 27, 1), event("r1", "Brass Ferry Band", 48, 6),
          event("r2", "Late Quartet", 61, 9)]


def test_a_bound_on_a_counted_field_filters_before_sorting() -> None:
    assert rank_by_facts("cheapest jazz evening with at least 2 seats", EVENTS) == "r1"
    assert [o.id for o in satisfying("events with no more than 1 seat", EVENTS) or []] == ["r0"]


def test_a_bound_on_something_no_field_states_abstains() -> None:
    assert rank_by_facts("cheapest evening with at least 2 interludes", EVENTS) is None


@pytest.mark.asyncio
async def test_word_likeness_never_answers_an_extreme() -> None:
    question = "cheapest jazz evening with at least 2 interludes"

    assert superlative(question)
    assert await LocalDecisionLayer(encoder=None).choose(question, EVENTS) is None


def test_an_address_and_a_month_in_the_goal_do_not_stop_the_facts_deciding() -> None:
    question = ("cheapest jazz evening in Basel in March 2027 (http://127.0.0.13:45123/) that still has "
                "at least 2 seats")
    events = [Option(id=o.id, label=o.label, facts={**o.facts, "date": f"2027-03-{9 + i:02d}"})
              for i, o in enumerate(EVENTS)]

    assert rank_by_facts(question, events) == "r1"


@pytest.mark.asyncio
async def test_near_a_named_place_is_words_to_match_not_a_bound_to_compute() -> None:
    articles = [Option(id="r0", label="City budget approved | The council approved a budget.",
                       facts={"title": "City budget approved"}),
                Option(id="r1", label="Heavy snow in the Jura | 40 cm of fresh snow fell near La Chaux-de-Fonds.",
                       facts={"title": "Heavy snow in the Jura"})]
    question = "the article about snow near La Chaux-de-Fonds"

    assert not superlative(question) and superlative("the fare near 50 francs")
    assert await LocalDecisionLayer(encoder=None).choose(question, articles) == "r1"
