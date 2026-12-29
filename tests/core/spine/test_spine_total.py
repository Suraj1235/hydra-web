"""A total the goal asks for is added up in code, with a record that says how."""

from __future__ import annotations

import pytest
from spine_support import FakePlanner, World, call, done, passed

from hydra_aci.core.schema import ObserveKind, ObserveOp, OperationVerb, PlanProgram, RunStatus, VarRef
from hydra_aci.core.spine.aggregate import column, number, total
from hydra_aci.core.testing.factories import make_capability, make_key, make_timed

BILLS = make_capability(key=make_key(verb=OperationVerb.LIST, entity="Bill"), params=())
ROWS = [{"month": make_timed("month", "2026-01", evidence="ev_bills"), "amount": make_timed("amount", 49.5, evidence="ev_bills")},
        {"month": make_timed("month", "2026-02", evidence="ev_bills"), "amount": make_timed("amount", 54, evidence="ev_bills")}]


def test_amounts_and_units_add_up_and_the_column_is_the_named_one() -> None:
    usage = [{"month": make_timed("month", "Jan"), "usage": make_timed("usage", "12.4 GB")},
             {"month": make_timed("month", "Feb"), "usage": make_timed("usage", "3 GB")}]

    assert number({"amount": 3, "currency": "CHF"}) == 3 and number("late") is None
    assert column(usage, {"usage", "gb"}) == "usage"
    assert total(usage, "usage")[0] == 15.4
    assert total(ROWS, "amount")[0] == 103.5


@pytest.mark.asyncio
async def test_the_answer_cites_the_computation() -> None:
    plan = PlanProgram(ops=(call(BILLS, "r1"),
                            ObserveOp(question=ObserveKind(expect="total", of=VarRef(name="r1")), bind="t"),
                            done("total {t}")))
    world = World(planner=FakePlanner(plan), results={BILLS.id: [passed("ev_bills", *ROWS)]})
    await world.add(BILLS)

    result = await world.spine().run("What did my bills add up to in total?")

    assert result.status is RunStatus.VERIFIED
    assert result.answer is not None and [v.value for v in result.answer.values] == [103.5]
    record = await world.store.get_evidence(result.answer.values[0].evidence)
    assert record is not None and record.action.verb == "compute"
    assert result.answer.values[0].derived_from == ("ev_bills",)
