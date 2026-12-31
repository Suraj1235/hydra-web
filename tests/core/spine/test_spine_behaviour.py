"""Probe, research, build, observe points, branches, fan-outs and the pixel rung."""

from __future__ import annotations

from typing import Any

import pytest
from spine_support import (FakeDecider, FakePauseChannel, FakePlanner, World, book_flight, call, done, element,
                           flight_details, goal, lit, money, passed, program, row, search_flights, search_hotels,
                           send_message, snapshot, var)

from hydra_aci.core.ports import ChooseReply, EventType
from hydra_aci.core.spine import Look
from hydra_aci.core.schema import (Decision, ForEachOp, IfOp, Loop, NodeStatus, ObserveKind, ObserveOp, Predicate,
                                   RunStatus, Verb, VarRef)
from hydra_aci.core.testing import FakeModelProvider, make_capability, make_key, make_param

pytestmark = pytest.mark.asyncio

INPUTS = {"origin": "ZRH", "destination": "LHR", "city": "London"}


def inputs(_: str) -> dict[str, Any]:
    return dict(INPUTS)


async def test_a_probe_reads_once_without_any_model_call() -> None:
    """SPN-17: a known command and inputs from the goal: zero calls."""

    flights = search_flights()
    world = World(decider=FakeDecider(Loop.PROBE, "reading one value with a saved command"), inputs=inputs,
                  results={flights.id: [passed("ev_f", row("ev_f", price=money(189)))]})
    await world.add(flights)

    result = await world.spine().run("search flight price")

    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.cost.model_calls == 0 and world.planner.calls == []
    assert result.answer is not None and result.answer.values[0].name == "search-flights.price"


async def test_two_empty_reads_send_a_probe_to_explore() -> None:
    """Table 25: abandoned after two empty reads."""

    flights, fares = search_flights(), make_capability(key=make_key(entity="Fare"),
                                                       params=(make_param("origin"), make_param("destination")))
    world = World(decider=FakeDecider(Loop.PROBE, "reading one value"), inputs=inputs,
                  person=FakePauseChannel(attended=False),
                  results={flights.id: [passed("ev_1")], fares.id: [passed("ev_2")]})
    await world.add(flights, fares)

    await world.spine().run("search flight fares")

    switches = [(e.data["left"], e.data["to"]) for e in world.sink.events if e.data.get("decision") == "loop"]
    assert switches[0] == ("probe", "explore")


async def test_research_answers_when_two_sources_agree() -> None:
    """Table 25: agreement across sources."""

    one, two = search_hotels(), make_capability(key=make_key(entity="Hotel", site="rooms.example"),
                                                params=(make_param("city"),))
    world = World(decider=FakeDecider(Loop.RESEARCH, "researching"), inputs=inputs,
                  results={one.id: [passed("ev_1", row("ev_1", price=money(95)))],
                           two.id: [passed("ev_2", row("ev_2", price=money(95)))]})
    await world.add(one, two)

    result = await world.spine().run("search hotel price")

    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.answer is not None and "95" in result.answer.text


async def test_research_suspends_when_three_sources_disagree() -> None:
    """Table 25: never averaged, never picked silently."""

    sites = ("a.example", "b.example", "c.example")
    commands = [make_capability(key=make_key(entity="Hotel", site=s), params=(make_param("city"),)) for s in sites]
    world = World(decider=FakeDecider(Loop.RESEARCH, "researching"), inputs=inputs,
                  person=FakePauseChannel(attended=False),
                  results={c.id: [passed(f"ev_{i}", row(f"ev_{i}", price=money(90 + i)))]
                           for i, c in enumerate(commands)})
    await world.add(*commands)

    result = await world.spine().run("search hotel price")

    assert result.status is RunStatus.NEEDS_CLARIFICATION
    assert "three sources disagree" in (result.pauses[0].card.question or "")


async def test_a_build_prepares_and_never_commits() -> None:
    """SPN-26: a build node ends in a dry run."""

    flights, book = search_flights(), book_flight()
    plan = program(call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
                   call(book, "r2", flight_id=var("r1", 0, "id")), done("{r2.reference}"))
    world = World(planner=FakePlanner(plan, inputs=INPUTS), decider=FakeDecider(Loop.BUILD, "building"),
                  results={flights.id: [passed("ev_f", row("ev_f", id="LX318"))]})
    await world.add(flights, book)

    result = await world.spine().run("make a command that books")

    assert len(world.writer.prepared) == 1 and world.writer.commits == []
    assert world.person.presented == []
    assert result.status is RunStatus.PARTIAL


async def test_an_observe_is_answered_locally_and_the_model_asked_only_when_unsure() -> None:
    """SPN-14: the decision layer picks; the model is not called."""

    flights, details = search_flights(), flight_details()
    plan = program(
        call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
        ObserveOp(question=ObserveKind(expect="Offer", of=VarRef(name="r1")), bind="best"),
        call(details, "r2", flight_id=var("best", "id")), done("{r2.seats}"))

    def world_with(decider: FakeDecider, model: FakeModelProvider) -> World:
        return World(planner=FakePlanner(plan, inputs=INPUTS), decider=decider, model=model,
                     results={flights.id: [passed("ev_f", row("ev_f", id="A1"), row("ev_f", id="B2"))],
                              details.id: [passed("ev_d", values=row("ev_d", seats=4))]})

    local = world_with(FakeDecider(choices=["r1"]), FakeModelProvider())
    await local.add(flights, details)
    result = await local.spine().run("seats")
    assert result.status is RunStatus.VERIFIED, result.causes
    assert local.model.calls == [] and local.executor.calls[1][1]["flight_id"].value == "B2"

    unsure_world = world_with(FakeDecider(), FakeModelProvider(choices=[ChooseReply(choice="r0")]))
    await unsure_world.add(flights, details)
    await unsure_world.spine().run("seats")
    assert unsure_world.calls("choose") == 1
    assert unsure_world.executor.calls[1][1]["flight_id"].value == "A1"
    assert any(e.type is EventType.DEFERRAL for e in unsure_world.sink.events)


async def test_a_choice_resting_on_a_value_not_found_is_never_made() -> None:
    """A reading that found nothing leaves the choice that needs it unmade: nothing is booked on a guess."""

    flights, details, book = search_flights(), flight_details(), book_flight()
    plan = program(
        call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
        call(details, "r2", flight_id=lit("A1")),
        ObserveOp(question=ObserveKind(expect="Time", of=VarRef(name="r2")), bind="end"),
        ObserveOp(question=ObserveKind(expect="Offer", of=VarRef(name="r1"), also=(VarRef(name="end"),)),
                  bind="best"),
        call(book, "r3", flight_id=var("best", "id")), done("{r3.reference}"))
    world = World(planner=FakePlanner(plan, inputs=INPUTS), decider=FakeDecider(choices=["r1"]),
                  results={flights.id: [passed("ev_f", row("ev_f", id="A1"), row("ev_f", id="B2"))],
                           details.id: [passed("ev_d", values={})]})
    await world.add(flights, details, book)

    result = await world.spine().run("Book the first flight after my appointment")

    assert world.writer.prepared == [] and world.writer.commits == []
    assert result.status is not RunStatus.VERIFIED


async def test_a_branch_follows_the_typed_values_and_is_not_guessed_before_a_write() -> None:
    """A condition the values cannot settle asks the person before any write."""

    flights, book = search_flights(), book_flight()
    cheap = Predicate(op="lt", left=var("r1", 0, "price"), right=lit(200))

    def plan_for(condition: Predicate) -> Any:
        return program(call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
                       IfOp(cond=condition, then=(call(book, "r2", flight_id=var("r1", 0, "id")),)),
                       done("{r1[0].price}"))

    over = World(planner=FakePlanner(plan_for(cheap), inputs=INPUTS),
                 results={flights.id: [passed("ev_f", row("ev_f", id="X", price=money(250)))]})
    await over.add(flights, book)
    result = await over.spine().run("book if under 200")
    assert over.writer.prepared == [] and result.status is RunStatus.PARTIAL, result.causes
    assert [c.detail for c in result.causes] == [
        f"{book.name} was not done: the condition 'price is less than 200' did not hold (price was CHF 250)"]

    euros = World(planner=FakePlanner(plan_for(Predicate(op="lt", left=var("r1", 0, "price"), right=lit(
        {"amount": 200, "currency": "EUR"}))), inputs=INPUTS), person=FakePauseChannel([Decision.DECLINE]),
        results={flights.id: [passed("ev_f", row("ev_f", id="X", price=money(150)))]})
    await euros.add(flights, book)
    declined = await euros.spine().run("book if under EUR 200")
    assert euros.person.presented[0].card.title == "Should Hydra continue?"
    assert euros.writer.prepared == []
    assert declined.status is RunStatus.PARTIAL
    assert any(f"{book.name} was not done: you chose to skip it" in c.detail for c in declined.causes), declined.causes


async def test_a_branch_that_writes_something_else_instead_leaves_nothing_undone() -> None:
    """Either branch writes: the one taken is the goal's own alternative."""

    flights, book, send = search_flights(), book_flight(), send_message()
    plan = program(call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
                   IfOp(cond=Predicate(op="lt", left=var("r1", 0, "price"), right=lit(200)),
                        then=(call(book, "r2", flight_id=var("r1", 0, "id")),),
                        otherwise=(call(send, "r3", to=goal("city"), body=lit("too dear")),)),
                   done("{r1[0].price}"))
    world = World(planner=FakePlanner(plan, inputs=INPUTS), person=FakePauseChannel([Decision.APPROVE]),
                  results={flights.id: [passed("ev_f", row("ev_f", id="X", price=money(250)))]})
    await world.add(flights, book, send)

    result = await world.spine().run("book if under 200, else write to London")

    assert len(world.writer.commits) == 1
    assert result.status is RunStatus.VERIFIED, result.causes


@pytest.mark.parametrize(("prices", "bookings", "status"), [
    ((150, 250), 1, RunStatus.VERIFIED),  # the dearer one was never meant to be booked
    ((250, 260), 0, RunStatus.PARTIAL),  # nothing was booked at all
])
async def test_a_write_in_a_loop_is_left_out_only_when_no_item_got_it(prices: tuple[int, int], bookings: int,
                                                                       status: RunStatus) -> None:
    flights, book = search_flights(), book_flight()
    body = IfOp(cond=Predicate(op="lt", left=var("item", "price"), right=lit(200)),
                then=(call(book, "r2", flight_id=var("item", "id")),))
    plan = program(call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
                   ForEachOp(over=VarRef(name="r1"), item="item", max=2, body=(body,)), done("{r1[0].price}"))
    rows = [row("ev_f", id=f"X{i}", price=money(p)) for i, p in enumerate(prices)]
    world = World(planner=FakePlanner(plan, inputs=INPUTS), person=FakePauseChannel([Decision.APPROVE] * 2),
                  results={flights.id: [passed("ev_f", *rows)]})
    await world.add(flights, book)

    result = await world.spine().run("book every one under 200")

    assert len(world.writer.commits) == bookings and result.status is status, result.causes
    assert len([c for c in result.causes if "was not done" in c.detail]) == (0 if bookings else 1)


async def test_a_loop_over_results_reads_each_item_in_its_own_child() -> None:
    """SPN-02: one child per list item, within the loop's bound."""

    flights, details = search_flights(), flight_details()
    plan = program(call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
                   ForEachOp(over=VarRef(name="r1"), item="item", max=2,
                             body=(call(details, "r2", flight_id=var("item", "id")),)),
                   done("{r2.seats}"))
    world = World(planner=FakePlanner(plan, inputs=INPUTS),
                  results={flights.id: [passed("ev_f", row("ev_f", id="A1"), row("ev_f", id="B2"),
                                               row("ev_f", id="C3"))],
                           details.id: [passed("ev_a", values=row("ev_a", seats=1)),
                                        passed("ev_b", values=row("ev_b", seats=2))]})
    await world.add(flights, details)

    result = await world.spine().run("seats of the first two")

    items = [n for n in result.tree.nodes if n.goal.startswith("item ")]
    assert [n.status for n in items] == [NodeStatus.DONE, NodeStatus.DONE]
    assert result.status is RunStatus.VERIFIED, result.causes


async def test_an_image_reading_model_points_at_the_control_as_the_last_rung() -> None:
    """LRN-28: shortlist, widened list, then pixels, then back to the page structure."""

    class Points:
        async def look(self, page: Any) -> Look:
            return Look(b"crop", (0, 0, 100, 100))

        async def element_at(self, page: Any, point: tuple[int, int]) -> Any:
            return page.snapshot_value.elements[0]

    first = snapshot(element("x", "link", "Zimmer"), url="https://hotel.example/", text="Zimmer")
    model = FakeModelProvider(choices=[ChooseReply(choice=None), ChooseReply(choice=None),
                                       ChooseReply(choice=None, point=(10, 10)), ChooseReply(choice="done")],
                              supports_images=True)
    world = World(model=model, decider=FakeDecider(Loop.EXPLORE, "exploring"), snap=first, inputs=lambda _: {},
                  points=Points(), results={"step": [passed("ev_s")]})

    result = await world.spine().run("room options", "https://hotel.example/")

    assert world.executed() == ["step"]
    human = [k for k, _, _ in world.executor.calls]
    assert human == ["step"] and world.browser is not None
    pixel = [r for kind, r in model.calls if kind == "choose"][2]
    assert pixel.image is not None and [o.id for o in pixel.options] == ["done"]  # no box: only "nothing to press"
    assert result.cost.model_calls == 4
    _ = Verb
