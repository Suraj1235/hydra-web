"""A plan that writes inside a loop does it once when one thing was asked, and the answer says what was done."""

from __future__ import annotations

import pytest
from spine_support import (FakePauseChannel, FakePlanner, World, book_flight, call, done, goal, money, passed,
                           program, row, search_flights, var)

from hydra_aci.core.schema import Decision, ForEachOp, ObserveKind, ObserveOp, RunStatus

pytestmark = pytest.mark.asyncio

GOAL = "Book the cheapest flight from ZRH to LHR and give me the booking reference"


async def test_one_asked_write_in_a_loop_is_sent_once_for_the_cheapest_row() -> None:
    flights, book = search_flights(), book_flight()
    plan = program(
        call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
        ForEachOp(item="item", over=var("r1"), body=(call(book, "r2", flight_id=var("item", "id")),), max=10),
        done("booking_reference=none"),
    )
    world = World(planner=FakePlanner(plan, inputs={"origin": "ZRH", "destination": "LHR"}),
                  results={flights.id: [passed("ev_f", row("ev_f", id="LX318", price=money(189).get("amount")),
                                               row("ev_f", id="BA713", price=149),
                                               row("ev_f", id="U2812", price=200))]},
                  person=FakePauseChannel([Decision.APPROVE]))
    await world.add(flights, book)

    result = await world.spine().run(GOAL)

    assert [p.args["flight_id"].value for p, _ in world.writer.commits] == ["BA713"]
    assert result.answer is not None and result.answer.text == "booking_reference=ABC123"
    assert result.status is RunStatus.VERIFIED, result.causes


async def test_observing_the_list_by_its_own_name_picks_no_row() -> None:
    flights = search_flights()
    plan = program(
        call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
        ObserveOp(question=ObserveKind(expect="Flights", of=var("r1")), bind="r2"),
        ForEachOp(item="item", over=var("r2"), max=10,
                  body=(ObserveOp(question=ObserveKind(expect="string", of=var("item", "id")), bind="seen"),)),
        done("{r2[1].id}"),
    )
    world = World(planner=FakePlanner(plan, inputs={"origin": "ZRH", "destination": "LHR"}),
                  results={flights.id: [passed("ev_f", row("ev_f", id="LX318"), row("ev_f", id="BA713"))]})
    await world.add(flights)

    result = await world.spine().run("Show me flights from ZRH to LHR")

    assert result.answer is not None and result.answer.text == "BA713"
