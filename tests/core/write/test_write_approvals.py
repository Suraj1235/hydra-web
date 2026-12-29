"""The writer in the person's approval mode: what it sends without a card."""

from __future__ import annotations

import pytest
from write_support import World, order_args

from hydra_aci.core.safety import HydraPolicy
from hydra_aci.core.schema import OperationVerb, PauseReason, SideEffect
from hydra_aci.core.testing.factories import make_capability, make_key, make_param


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "reason", "sent"), [("payments", None, 1), ("all", PauseReason.SEND, 0)])
async def test_a_send_goes_without_a_card_only_in_payments_mode(world: World, mode: str, reason: PauseReason | None,
                                                                sent: int) -> None:
    send = make_capability(
        key=make_key(OperationVerb.SUBMIT, "Note", world.server.site, SideEffect.SEND), name="post-note",
        params=(make_param("product_id"), make_param("quantity", "integer")),
        binding=world.caps["create"].binding)
    await world.store.put_capability(send)
    await world.task(goal="post a note about one mug")
    writer = world.writer(quoter=False, readback=False, policy=HydraPolicy(clock=world.clock, approvals=mode))
    context = world.context()
    prepared = await writer.prepare(send, order_args(), context)

    assert writer.needs_pause(prepared, context) is reason
    await writer.commit_unprompted(prepared, context)
    assert world.shop.commits() == sent
