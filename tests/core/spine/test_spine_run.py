"""A whole run end to end against the fakes: tree, parallel reads, one plan, one write."""

from __future__ import annotations

import asyncio

import pytest
from spine_support import (FakePauseChannel, FakePlanner, World, book_flight, call, done, goal, money, passed,
                           program, row, search_flights, search_hotels, var)

from hydra_aci.core.ports import EventType
from hydra_aci.core.schema import (Budget, Caller, CauseKind, Decision, EffectState, FreshnessClass, NodeStatus,
                                   RunStatus, SourcePolicy, TaskState, WriteState)

pytestmark = pytest.mark.asyncio

GOAL = "Cheapest flight ZRH to LHR and a hotel in London, then book the flight"


def trip_world(**kwargs: object) -> tuple[World, list[str]]:
    flights, hotels, book = search_flights(), search_hotels(), book_flight()
    plan = program(
        call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
        call(hotels, "r2", city=goal("city")),
        call(book, "r3", flight_id=var("r1", 0, "id")),
        done("{r1[0].price} flight and {r2[0].price} hotel, booked {r3.reference}"),
    )
    world = World(
        planner=FakePlanner(plan, inputs={"origin": "ZRH", "destination": "LHR", "city": "London"}),
        results={flights.id: [passed("ev_f", row("ev_f", id="LX318", price=money(189)))],
                 hotels.id: [passed("ev_h", row("ev_h", name="Hotel Ada", price=money(95)))]},
        **kwargs,  # type: ignore[arg-type]
    )
    return world, [flights.id, hotels.id, book.id]


async def seed(world: World) -> None:
    await world.add(search_flights(), search_hotels(), book_flight())


async def test_a_multi_step_task_runs_one_plan_and_returns_a_verified_result() -> None:
    """SPN-01/09: the store first, one plan, parallel reads, one write behind the person, evidence out."""

    world, ids = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)

    result = await world.spine().run(GOAL)

    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.answer is not None
    assert result.answer.text == "CHF 189 flight and CHF 95 hotel, booked ABC123"
    assert {v.evidence for v in result.answer.values} >= {"ev_f", "ev_h"}
    assert result.cost.model_calls == 1 and result.cost.bound == 3 + 2  # n + 2 + e + r
    assert len(world.planner.calls) == 1 and world.calls("repair") == world.calls("choose") == 0
    assert len(world.writer.commits) == 1
    assert sorted(world.executed()[:2]) == sorted(ids[:2])


async def test_the_task_tree_holds_one_child_per_site_with_typed_hand_offs() -> None:
    """SPN-02/03: children per site; values reach the parent with their evidence ids."""

    world, _ = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)

    result = await world.spine().run(GOAL)

    nodes = {n.goal: n for n in result.tree.nodes}
    root = next(n for n in result.tree.nodes if n.id == result.tree.root)
    assert len(root.children) == 2
    assert all(n.status is NodeStatus.DONE for n in result.tree.nodes)
    child = await world.store.get_node(nodes["read from hotels.example"].id)
    assert child is not None
    price = child.outputs["r2.price"]
    assert price.evidence == "ev_h" and child.evidence == ("ev_h",)  # type: ignore[union-attr]


async def test_the_write_waits_for_the_person_and_is_confirmed_in_the_ledger() -> None:
    """SPN-10/SPN-96: the card shows the page-derived value; the lease and ledger close the write."""

    world, ids = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)

    result = await world.spine().run(GOAL)

    card = world.person.presented[0].card
    assert card.reason.value == "financial" and card.capability == ids[2]
    assert [(line.label, line.value, line.source) for line in card.lines] == [
        ("flight_id", "LX318", SourcePolicy.PAGE_OPTION), ("model calls", "1 used, at most 5", None)]
    prepared, approval = world.writer.commits[0]
    assert approval.intent.intent_id == prepared.intent_id
    effects = await world.store.effects(next(iter(world.store.tasks)))
    assert [e.state for e in effects] == [EffectState.CONFIRMED]
    assert world.leases.held == {}
    assert result.pauses[0].id == world.person.presented[0].id


async def test_a_decline_writes_nothing_and_says_so() -> None:
    """BUILD decision 8: a declined commit never leaves; the run is partial, not verified."""

    world, _ = trip_world(person=FakePauseChannel([Decision.DECLINE]))
    await seed(world)

    result = await world.spine().run(GOAL)

    assert result.status is RunStatus.PARTIAL
    assert world.writer.commits == []
    assert CauseKind.DECLINED in {c.kind for c in result.causes}


async def test_the_first_line_is_the_loop_reason_and_the_plan_line_states_the_bound() -> None:
    """SPN-20/76: the person sees why first, then the plan and its call bound."""

    world, _ = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)

    await world.spine().run(GOAL)

    assert world.sink.lines()[0] == "running your saved routine for this site"
    plan_line = next(e for e in world.sink.events if e.type is EventType.PLAN)
    assert plan_line.line == "plan: 3 steps, at most 5 model calls"


async def test_a_verified_run_teaches_from_done_nodes_only() -> None:
    """LRN-01/39: the learner gets the verified path after the result is built."""

    world, _ = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)

    await world.spine().run(GOAL)

    trace = world.learner.traces[0]
    assert trace.nodes and all(n.status is NodeStatus.DONE for n in trace.nodes)
    assert {e.id for e in trace.evidence} >= {"ev_f", "ev_h"}


async def test_independent_reads_run_longest_freshness_window_first() -> None:
    """SPN-12: the short-lived price is read after the long-lived schedule."""

    schedule, fare = search_hotels(), search_flights()
    from hydra_aci.core.schema import FieldClass, OutputSchema

    fare = fare.evolve(output=OutputSchema(schema_={"type": "array"},
                                           classes=(FieldClass(path="$.price", freshness=FreshnessClass.PRICE),)))
    schedule = schedule.evolve(output=OutputSchema(
        schema_={"type": "array"}, classes=(FieldClass(path="$.time", freshness=FreshnessClass.SCHEDULE),)))
    plan = program(call(fare, "r1", origin=goal("origin"), destination=goal("destination")),
                   call(schedule, "r2", city=goal("city")), done("{r1[0].price} {r2[0].time}"))
    world = World(planner=FakePlanner(plan, inputs={"origin": "ZRH", "destination": "LHR", "city": "London"}),
                  results={fare.id: [passed("ev_f", row("ev_f", price=money(1)))],
                           schedule.id: [passed("ev_h", row("ev_h", time="09:00",
                                                            cls=FreshnessClass.SCHEDULE))]})
    await world.add(fare, schedule)

    result = await world.spine().run("fare and schedule")

    assert world.executed() == [schedule.id, fare.id]
    assert result.status is RunStatus.VERIFIED


async def test_a_slow_child_ends_partial_and_the_gap_is_named() -> None:
    """SPN-05: the join waits for the budget, then reports what never arrived."""

    flights, hotels = search_flights(), search_hotels()
    plan = program(call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
                   call(hotels, "r2", city=goal("city")), done("{r1[0].price}"))
    world = World(planner=FakePlanner(plan, inputs={"origin": "ZRH", "destination": "LHR", "city": "London"}),
                  results={flights.id: [passed("ev_f", row("ev_f", price=money(189)))]})
    await world.add(flights, hotels)
    original = world.executor.run

    async def stuck_hotels(capability, args, context):  # type: ignore[no-untyped-def]
        if capability.id == hotels.id:
            await asyncio.Event().wait()
        return await original(capability, args, context)

    world.executor.run = stuck_hotels  # type: ignore[method-assign]
    from hydra_aci.core.ports import RunOptions

    result = await world.spine().run("flight and hotel", options=RunOptions(budget=Budget(wall_seconds=0.2)))

    assert result.status is RunStatus.PARTIAL
    assert any("hotels.example) did not finish in time" in c.detail for c in result.causes)
    assert result.answer is not None and result.answer.text == "CHF 189"


async def test_an_outside_callers_write_pauses_and_the_run_does_not_block() -> None:
    """SAF: a caller never answers; the tool call returns needs_confirmation with the pause."""

    world, _ = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)
    from hydra_aci.core.ports import RunOptions

    caller = Caller(caller="Trip Planner", caller_id="caller_1")
    result = await world.spine().run(GOAL, options=RunOptions(asked_by=caller))

    assert result.status is RunStatus.NEEDS_CONFIRMATION
    assert world.writer.commits == [] and world.person.decisions == [Decision.APPROVE]
    assert result.pauses[0].card.asked_by.caller == "Trip Planner"
    task = next(iter(world.store.tasks.values()))
    assert await world.kernel.state_of("task", task.id) == TaskState.SUSPENDED  # type: ignore[arg-type]


async def test_a_read_only_run_refuses_the_write_instead_of_pausing() -> None:
    """BUILD: callers with a read-only grant get a refusal, not a pause."""

    world, _ = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)
    from hydra_aci.core.ports import RunOptions

    result = await world.spine().run(GOAL, options=RunOptions(read_only=True))

    assert world.person.presented == [] and world.writer.commits == []
    assert any("read-only" in c.detail for c in result.causes)
    assert result.status is RunStatus.PARTIAL


async def test_an_unconfirmed_commit_is_read_back_never_resent() -> None:
    """SPN-68: a commit that raised may have landed; only the read-back decides."""

    world, _ = trip_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)
    world.writer.crash = True
    world.writer.confirm_state = WriteState.UNCONFIRMED

    result = await world.spine().run(GOAL)

    assert result.status is RunStatus.UNSURE
    assert len(world.writer.commits) == 1 and len(world.writer.confirms) == 1
    effects = await world.store.effects(next(iter(world.store.tasks)))
    assert [e.state for e in effects] == [EffectState.UNCONFIRMED]


async def test_a_read_during_another_tasks_write_is_marked() -> None:
    """SPN-97: reads go on during a lease, and the answer says a write was in progress."""

    flights = search_flights()
    world = World(planner=FakePlanner(program(call(flights, "r1", origin=goal("origin"),
                                                   destination=goal("destination")), done("{r1[0].price}")),
                                      inputs={"origin": "ZRH", "destination": "LHR"}),
                  results={flights.id: [passed("ev_f", row("ev_f", price=money(1)))]})
    await world.add(flights)
    from hydra_aci.core.schema import AccountRef, IdentityMode

    other = AccountRef(site="flights.example", identity=IdentityMode.AGENT, account_id="default")
    await world.leases.try_acquire(other, "task_other", attended=True)

    result = await world.spine().run("price")

    assert result.answer is not None and "a write by another task was in progress" in result.answer.text


async def test_the_spine_imports_no_other_core_package() -> None:
    """BUILD: modules meet through ports and schema; the old loop and challenge code stay out."""

    import subprocess
    import sys

    probe = ("import sys, hydra_aci.core.spine as s; "
             "bad = [m for m in sys.modules if m.startswith(('hydra_aci.core.', 'hydra_aci.heads', "
             "'hydra_aci.challenges', 'hydra_aci.orchestrator'))"
             " and not m.startswith(('hydra_aci.core.spine', 'hydra_aci.core.schema', 'hydra_aci.core.ports'))]; "
             "print(bad)")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]", out
