"""The write protocol with the real executor doing the read-back."""

from __future__ import annotations

import pytest
from write_support import World, order_args

from hydra_aci.core.execute import HydraExecutor
from hydra_aci.core.safety import EffectClassifier, HydraPolicy
from hydra_aci.core.schema import Decision, WriteState
from hydra_aci.core.write import CapabilityReadBack


@pytest.mark.asyncio
async def test_the_executors_list_command_confirms_the_order(world: World) -> None:
    """§14.7: confirm through the highest rung, here the site's own order list."""

    await world.task()
    executor = HydraExecutor(egress=world.egress, safety=HydraPolicy(clock=world.clock),
                             classifier=EffectClassifier(), clock=world.clock, ids=world.ids, evidence=world.store,
                             store=world.store, ledger=world.store, gate=world.gate)
    writer = world.writer(readback=False)
    writer.readback = CapabilityReadBack(world.store, executor)
    context = world.context()
    prepared = await writer.prepare(world.caps["create"], order_args(), context)
    assert prepared.baseline is not None and prepared.baseline.ok
    world.channel.decisions.append(Decision.APPROVE)
    approval, _ = await writer.ask_person(prepared, context)
    assert approval is not None
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED, result.detail
    assert result.evidence is not None and result.evidence.observed.value["record"] == world.shop.orders[0]["id"]
