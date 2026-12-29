"""Replay, re-plan and recovery: nothing done is done again, nothing new is replayed from the old."""

from __future__ import annotations

import pytest
from spine_support import (Checked, FakeDecider, FakePauseChannel, FakePlanner, World, book_flight, call, done, goal,
                           money, passed, program, row, search_flights, search_hotels, snapshot, element, unsure, var)

from hydra_aci.core.ports import ChooseReply
from hydra_aci.core.schema import (Decision, DescriptorState, EffectState, HumanOp, HumanStep, Loop, PauseAnswer,
                                   PauseOp, PauseReason, RunStatus, SideEffect, ValidationRecord, Verb,
                                   ElementDescriptor)
from hydra_aci.core.testing import FakeModelProvider

pytestmark = pytest.mark.asyncio

INPUTS = {"origin": "ZRH", "destination": "LHR", "city": "London"}


def flights_call(flights):  # type: ignore[no-untyped-def]
    return call(flights, "r1", origin=goal("origin"), destination=goal("destination"))


async def answer_in_store(world: World, pause_id: str, decision: Decision, **values: str) -> None:
    record = await world.store.get_pause(pause_id)
    assert record is not None
    answer = PauseAnswer(decision=decision, version_seen=record.version, values=values, device="phone",
                         at=world.clock.now())
    assert await world.store.update_pause(record.record(answer, world.clock.now()), expected_version=record.version)


async def test_a_replayed_parallel_group_reuses_its_children() -> None:
    """Resume replays reads from the journal; the tree does not grow a second set of nodes."""

    flights, hotels, book = search_flights(), search_hotels(), book_flight()
    plan = program(flights_call(flights), call(hotels, "r2", city=goal("city")),
                   call(book, "r3", flight_id=var("r1", 0, "id")), done("{r3.reference}"))
    world = World(planner=FakePlanner(plan, inputs=INPUTS), person=FakePauseChannel(attended=False),
                  results={flights.id: [passed("ev_f", row("ev_f", id="LX318"))],
                           hotels.id: [passed("ev_h", row("ev_h", name="Ada"))]})
    await world.add(flights, hotels, book)
    spine = world.spine()
    first = await spine.run("book")
    await answer_in_store(world, first.pauses[0].id, Decision.APPROVE)

    second = await spine.resume(first.pauses[0].id)

    assert second.status is RunStatus.VERIFIED, second.causes
    assert sorted(n.goal for n in second.tree.nodes)[1:] == ["read from flights.example", "read from hotels.example"]
    assert len(second.tree.nodes) == 3


async def test_every_unsure_read_gets_its_own_verdict() -> None:
    """Two unsure reads in one group are both checked before anything relies on them."""

    flights, hotels = search_flights(), search_hotels()
    plan = program(flights_call(flights), call(hotels, "r2", city=goal("city")), done("{r1[0].price} {r2[0].price}"))
    world = World(planner=FakePlanner(plan, inputs=INPUTS),
                  model=FakeModelProvider(choices=[ChooseReply(choice="done"), ChooseReply(choice="not_done")]),
                  results={flights.id: [unsure("ev_f", row("ev_f", price=money(1)))],
                           hotels.id: [unsure("ev_h", row("ev_h", price=money(2)))]})
    await world.add(flights, hotels)

    result = await world.spine().run("prices")

    assert world.calls("choose") == 2
    assert result.status is not RunStatus.VERIFIED
    assert result.answer is not None and "(not available)" in result.answer.text


async def test_a_second_program_is_never_answered_from_the_first_ones_journal() -> None:
    """After a repair loop gives up, the new plan's operations run; keys do not collide."""

    flights, hotels = search_flights(), search_hotels()
    first = program(flights_call(flights), done("{r1[0].price}"))
    second = program(call(hotels, "r1", city=goal("city")), done("{r1[0].price}"))

    class OneExplore:
        async def explore(self, site, goal_text, *, url=None, budget):  # type: ignore[no-untyped-def]
            from hydra_aci.core.spine import Exploration

            return Exploration(capabilities=(hotels,))

    from spine_support import failed

    world = World(planner=FakePlanner(first, second, inputs=INPUTS), explorer=OneExplore(),
                  model=FakeModelProvider(repairs=["scroll", "scroll"]), snap=snapshot(element("h", "button", "Go")),
                  results={flights.id: [failed("ev_1"), failed("ev_2"), failed("ev_3")],
                           "step": [passed("ev_s"), passed("ev_t")],
                           hotels.id: [passed("ev_h", row("ev_h", price=money(95)))]},
                  person=FakePauseChannel(attended=False))
    await world.add(flights)

    result = await world.spine().run("a price", "https://flights.example/")

    assert world.executed()[-1] == hotels.id
    assert result.answer is not None and result.answer.text == "CHF 95"


async def test_a_crash_mid_send_without_a_pause_is_recovered_by_reading_back() -> None:
    """A goal-approved write interrupted after sending is confirmed, never sent again."""

    flights = search_flights()
    book = book_flight(SideEffect.REVERSIBLE, validation=ValidationRecord(state=DescriptorState.ADMITTED))
    plan = program(flights_call(flights), call(book, "r2", flight_id=var("r1", 0, "id")), done("{r2.reference}"))
    world = World(planner=FakePlanner(plan, inputs=INPUTS),
                  results={flights.id: [passed("ev_f", row("ev_f", id="LX318"))]})
    await world.add(flights, book)
    original = world.writer.commit

    async def send_then_die(prepared, approval, context):  # type: ignore[no-untyped-def]
        await original(prepared, approval, context)
        raise KeyboardInterrupt

    world.writer.commit = send_then_die  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await world.spine().run("book it")
    task = next(iter(world.store.tasks))
    await world.kernel.apply_task(task, "suspend")  # kernel recovery after the stop

    result = await world.spine().recover(task)

    assert len(world.writer.commits) == 1 and len(world.writer.confirms) == 1
    assert result.status is RunStatus.VERIFIED, result.causes
    effects = await world.store.effects(task)
    assert [e.state for e in effects] == [EffectState.CONFIRMED]


async def test_a_stuck_run_takes_the_persons_words_on_resume_and_plans_again() -> None:
    """Suspend, not retry: the answer is new information, and the loop is not restarted first."""

    flights = search_flights()
    plan = program(flights_call(flights), done("{r1[0].price}"))
    world = World(planner=FakePlanner(Checked(None), Checked(None), plan, inputs=INPUTS),
                  decider=FakeDecider(Loop.RESEARCH, "researching"), person=FakePauseChannel(attended=False),
                  results={flights.id: [passed("ev_f", row("ev_f", price=money(5)))]})
    await world.add(flights)
    spine = world.spine()
    first = await spine.run("nothing matches this goal")
    assert first.status is RunStatus.NEEDS_CLARIFICATION
    assert first.pauses[0].card.title == "Hydra is stuck"
    plans_before = len(world.planner.calls)
    world.planner.programs = [plan]
    await answer_in_store(world, first.pauses[0].id, Decision.VALUE, text="use flights.example")

    second = await spine.resume(first.pauses[0].id)

    assert len(world.planner.calls) == plans_before + 1
    assert "use flights.example" in world.planner.calls[-1]["goal"]
    assert second.status is RunStatus.VERIFIED, second.causes


async def test_a_plans_question_goes_to_the_person_and_the_plan_uses_the_answer() -> None:
    """A value nobody gave is asked for, never guessed; resume plans once with it."""

    flights = search_flights()
    ask = Checked(program(PauseOp(reason=PauseReason.CLARIFICATION)), question="Which date?")
    plan = program(flights_call(flights), done("{r1[0].price}"))
    world = World(planner=FakePlanner(ask, plan, inputs=INPUTS), person=FakePauseChannel(attended=False),
                  results={flights.id: [passed("ev_f", row("ev_f", price=money(5)))]})
    await world.add(flights)
    spine = world.spine()
    first = await spine.run("flight please")
    assert first.pauses[0].card.question == "Which date?" and len(world.planner.calls) == 1
    await answer_in_store(world, first.pauses[0].id, Decision.VALUE, date="20 January")

    second = await spine.resume(first.pauses[0].id)

    assert len(world.planner.calls) == 2 and "20 January" in world.planner.calls[1]["goal"]
    assert second.status is RunStatus.VERIFIED, second.causes
    assert second.cost.model_calls == 2


async def test_paging_the_same_button_is_progress_not_a_stall() -> None:
    """A date picker pressed again and again changes the page each time."""

    button = ElementDescriptor(role="button", name="Next month")
    step = HumanOp(step=HumanStep(verb=Verb.CLICK, target=button))
    pages = [snapshot(element("n", "button", "Next month"), text=f"month {m}") for m in range(5)]
    world = World(planner=FakePlanner(program(step, step, step, step, done("ok")), inputs={}), snap=pages[0],
                  results={"step": [passed(f"ev_{i}") for i in range(4)]})
    original = world.executor.run_step
    seen = []

    async def turn(human, expect, args, context):  # type: ignore[no-untyped-def]
        seen.append(human.verb)
        context.page.snapshot_value = pages[len(seen)]
        return await original(human, expect, args, context)

    world.executor.run_step = turn  # type: ignore[method-assign]

    result = await world.spine().run("page forward", "https://shop.example/")

    assert len(seen) == 4
    assert not [e for e in world.sink.events if e.data.get("decision") == "loop"]
    assert result.status is RunStatus.VERIFIED, result.causes
