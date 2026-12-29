"""A search that comes back with nothing at all is asked again in the singular."""

from __future__ import annotations

import pytest
from spine_support import FakePlanner, World, call, done, lit, passed

from hydra_aci.core.schema import OperationVerb, PlanProgram, RunStatus
from hydra_aci.core.testing.factories import make_capability, make_key, make_param, make_timed


@pytest.mark.asyncio
async def test_an_empty_results_page_without_a_list_is_still_nothing_found() -> None:
    seeds = make_capability(key=make_key(verb=OperationVerb.SEARCH, entity="Seed"), params=(make_param("q"),))
    plan = PlanProgram(ops=(call(seeds, "r1", q=lit("Radish Packets")), done("{r1.items[0].name}")))
    found = passed("ev_b", {"name": make_timed("items[0].name", "Radish Packet", evidence="ev_b")})
    world = World(planner=FakePlanner(plan), results={seeds.id: [passed("ev_a"), found]})
    await world.add(seeds)

    result = await world.spine().run("Find the Radish Packets")

    assert result.status is RunStatus.VERIFIED and result.answer is not None
    assert result.answer.text == "Radish Packet"
    assert world.executor.calls[-1][1]["q"].value == "Radish Packet"
