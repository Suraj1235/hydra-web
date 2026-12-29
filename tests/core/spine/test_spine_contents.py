"""A note holds what the goal asks of it, sums are added in code, and code takes the extreme row."""

from __future__ import annotations

import pytest
from spine_support import FakeDecider, FakePlanner, World, call, done, lit, money, passed, program, row, var

from hydra_aci.core.completion import unmet
from hydra_aci.core.contents import asked_contents, checked, missing, one_total, with_total
from hydra_aci.core.extreme import asked_extreme, rank, ranked_rows
from hydra_aci.core.schema import (LiteralValue, ObserveKind, ObserveOp, OperationVerb, RunStatus, SideEffect,
                                   SourcePolicy)
from hydra_aci.core.testing.factories import make_capability, make_key, make_param, make_timed


def _command(verb: OperationVerb, entity: str, *params: str, effect: SideEffect = SideEffect.READ):  # type: ignore[no-untyped-def]
    return make_capability(key=make_key(verb=verb, entity=entity, side_effect=effect),
                           params=tuple(make_param(p) for p in params))


WATER = _command(OperationVerb.LIST, "WaterBill")
GAS = _command(OperationVerb.LIST, "GasBill")
NOTE = _command(OperationVerb.CREATE, "Note", "title", "body", effect=SideEffect.REVERSIBLE)
TIDES = _command(OperationVerb.LIST, "Tide")


def composed(text: str) -> LiteralValue:
    return LiteralValue(value=text, policy=SourcePolicy.MODEL_CHOICE)


def _rows(evidence: str, *amounts: float):  # type: ignore[no-untyped-def]
    return passed(evidence, *(row(evidence, month=f"2026-0{i + 1}", amount=a) for i, a in enumerate(amounts)))


def _sum(source: str, bind: str) -> ObserveOp:
    return ObserveOp(question=ObserveKind(expect="total", of=var(source)), bind=bind)


async def _noted(goal_text: str, body: str, *ops, results=None):  # type: ignore[no-untyped-def]
    reads = (call(WATER, "r1"), call(GAS, "r2"), *ops)
    plan = program(*reads, call(NOTE, "n", title=lit("Home"), body=composed(body)), done("saved"))
    world = World(planner=FakePlanner(plan), completion=unmet, compose=checked,
                  results=results or {WATER.id: [_rows("ev_w", 40.5, 20)], GAS.id: [_rows("ev_g", 30, 9)]})
    await world.add(WATER, GAS, NOTE)
    result = await world.spine().run(goal_text)
    return result, [p.args["body"].value for p, _ in world.writer.commits]


GOAL = "Add up my water bills and my gas bills, then save a note titled 'Home' with that total."


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["Utilities: {t1} {t2}", "Utilities: {t1} + {t2}", "Water {t1}, gas {t2}."])
async def test_two_totals_where_one_was_asked_are_added_before_sending(body: str) -> None:
    result, sent = await _noted(GOAL, body, _sum("r1", "t1"), _sum("r2", "t2"))

    assert len(sent) == 1 and "99.5" in sent[0]
    assert sent[0] in ("Utilities: 99.5", "Water 60.5, gas 39. Combined total: 99.5")
    assert result.status is RunStatus.VERIFIED, result.causes


@pytest.mark.asyncio
async def test_a_note_missing_an_asked_item_is_not_done() -> None:
    result, sent = await _noted("Save a note titled 'Home' that lists every water bill's amount.", "Water: 40.5")

    assert sent == ["Water: 40.5"] and result.status is RunStatus.PARTIAL
    assert any("could not be confirmed to hold each amount" in cause.detail for cause in result.causes), result.causes


def test_what_a_goal_asks_a_text_to_hold() -> None:
    parcels = asked_contents("Send a message to the depot listing each parcel number with its weight.")
    keys = asked_contents("Write a memo (http://depot.example/memo) with all two locker codes and the total fee.")
    lines = asked_contents("Create a document titled 'Kit' with these lines: rope, lamp.")

    assert parcels["message"].fields == [frozenset({"parcel", "number"}), frozenset({"weight"})]
    assert keys["note"].references == 2 and keys["note"].total
    assert lines["note"].lines == ["rope", "lamp"]
    assert asked_contents("Send a message asking the depot for my parcel.") == {}
    assert asked_contents("Read my messages and tell me the total.") == {}


def test_an_amount_with_a_currency_is_added_and_replaces_its_terms() -> None:
    fees = [{"total": make_timed("total", "CHF 160.00")}, {"total": make_timed("total", money(63))}]
    total, parts = one_total([], [], fees, [])

    assert total is not None and str(total) == "CHF 223.00"
    assert with_total("Fees: CHF 160.00 + CHF 63.00.", total, parts, []) == "Fees: CHF 223.00."
    assert one_total([], [], fees[:1], [[*fees, *fees], [*fees]])[0] is None  # which figures: not told


def test_each_record_and_each_reference_must_be_in_the_text() -> None:
    orders = [{"order_number": make_timed("order_number", "AB-101"), "total": make_timed("total", "CHF 4.50")},
              {"order_number": make_timed("order_number", "AB-102"), "total": make_timed("total", "CHF 9.00")}]
    asked = asked_contents("Save a note that lists each order number with its total.")["note"]

    assert missing(asked, "AB-101: CHF 4.50; AB-102: 9", None, orders, []) == []
    assert missing(asked, "AB-101: CHF 4.50; AB-102", None, orders, []) == ["each total"]
    both = asked_contents("Save a note with both order reference numbers and the two booking codes.")["note"]
    assert missing(both, "AB-101 only", None, orders, [])


HIGH_WATER = "A harbour charts the lowest tide per day. On which day in May is the lowest tide highest?"
DAYS = (("2027-05-01", 10), ("2027-05-02", 12), ("2027-05-03", 19))


async def _tide(question: str, *observes: ObserveOp, goal_text: str = HIGH_WATER, pick: str | None = "r1"):  # type: ignore[no-untyped-def]
    plan = program(call(TIDES, "r1"), *observes, done("{r3.date}"))
    decider = FakeDecider(choices=[pick, pick])
    days = passed("ev_t", *(row("ev_t", date=d, height_cm=h, calm=True) for d, h in DAYS))
    world = World(planner=FakePlanner(plan), decider=decider, completion=unmet, rank=ranked_rows, results={TIDES.id: [days]})
    await world.add(TIDES)
    return await world.spine().run(goal_text), decider


@pytest.mark.asyncio
async def test_the_highest_row_is_computed_and_never_asked_of_a_model() -> None:
    shape = ObserveOp(question=ObserveKind(expect="{days: [{date, height_cm}]}", of=var("r1")), bind="r2")
    highest = ObserveOp(question=ObserveKind(expect="max_day", of=var("r2"),
                                             question="the day with the highest height_cm"), bind="r3")
    result, decider = await _tide("", shape, highest)

    assert result.answer is not None and result.answer.text == "2027-05-03"
    assert result.status is RunStatus.VERIFIED, result.causes
    assert decider.asked == []


@pytest.mark.asyncio
async def test_a_row_a_model_takes_under_an_unreadable_condition_is_not_done() -> None:
    near = ObserveOp(question=ObserveKind(expect="day", of=var("r1"),
                                          question="the highest tide between the two markets"), bind="r3")
    result, decider = await _tide("", near, pick="r1")

    assert decider.asked and result.status is RunStatus.PARTIAL
    assert any("could not be confirmed to be the highest" in cause.detail for cause in result.causes), result.causes


@pytest.mark.parametrize(("text", "row_wanted"), [
    ("the earliest departure", 1), ("the latest arrival", 1), ("the cheapest nonstop", 1),
    ("the cheapest sailing", 2), ("the most expensive sailing", 1),
])
def test_the_extreme_over_sailings(text: str, row_wanted: int) -> None:
    sailings = [{k: make_timed(k, v) for k, v in zip(("depart", "arrive", "price", "stops"), values)}
                for values in (("07:00", "09:00", 100, 1), ("06:00", "10:00", 120, 0), ("08:00", "09:30", 90, 1))]
    extreme = asked_extreme("sailing", text, None)

    assert extreme is not None
    assert rank(extreme, text, text, sailings).rows == (row_wanted,)


def test_a_bound_or_an_ordinal_is_not_an_extreme() -> None:
    for text in ("at least 2 seats", "a maximum of CHF 50", "the second cheapest", "a 30 min walk"):
        assert asked_extreme("row", text, None) is None, text
