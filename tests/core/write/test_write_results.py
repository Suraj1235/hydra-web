"""From a commit to the result a caller reads (SAF-128: assert what the caller sees)."""

from __future__ import annotations

import pytest
from write_support import World, order_args

from hydra_aci.core.schema import Decision, NodeStatus, RunStatus, TaskNode
from hydra_aci.core.truth import ResultBuilder, RunRecord, person_summary


async def run_order(world: World, *, readback: bool = True):
    await world.task()
    writer = world.writer(readback=readback)
    context = world.context()
    prepared = await writer.prepare(world.caps["create"], order_args(), context)
    world.channel.decisions.append(Decision.APPROVE)
    approval, _ = await writer.ask_person(prepared, context)
    assert approval is not None
    commit = await writer.commit(prepared, approval, context)
    record = RunRecord(effects=await world.store.effects("task_1"),
                       write_values=await writer.confirmed_values("task_1"),
                       nodes=[TaskNode(id="node_1", goal="buy one mug", status=NodeStatus.DONE)])
    result = await ResultBuilder(world.store, clock=world.clock).build(record)
    return commit, result


@pytest.mark.asyncio
async def test_a_confirmed_write_is_verified_and_reports_what_the_site_showed(world: World) -> None:
    """SAF-119, SAF-130: the read-back is a typed value of the result, with its record."""

    _, result = await run_order(world)
    assert result.status is RunStatus.VERIFIED, result.causes
    values = {v.name: v for v in result.answer.values}
    order = world.shop.orders[0]
    assert values["Order.id"].value == order["id"] and values["Order.total"].value == 24.0
    record = await world.store.get_evidence(values["Order.total"].evidence)
    assert record is not None and record.action.verb == "confirm"
    evidence = {record.id: record}
    assert person_summary(result, evidence).startswith("done")


@pytest.mark.asyncio
async def test_a_write_that_cannot_be_read_back_leaves_the_run_unsure(world: World) -> None:
    """SAF-122: an unevaluable condition makes the run unsure, never verified."""

    world.shop.faults["place"] = "lose_reply"
    commit, result = await run_order(world, readback=False)
    assert commit.state.value == "unconfirmed"
    assert result.status is RunStatus.UNSURE
    assert person_summary(result, {}).startswith("not finished")
