"""All-or-none writes across two sites, with undo (§14.11.10)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from write_support import ShopServer, World, commands, order_args

from hydra_aci.core.schema import Capability, Decision, EffectState
from hydra_aci.core.write import HydraWriter, Part, PreparedTransaction, Transaction


@pytest.fixture
def other_site() -> Iterator[ShopServer]:
    server = ShopServer()
    try:
        yield server
    finally:
        server.close()


async def two_sites(world: World, other: ShopServer, *, other_can_cancel: bool = True) -> dict[str, Capability]:
    caps = commands(other)
    for name, capability in caps.items():
        if name == "cancel" and not other_can_cancel:
            continue
        await world.store.put_capability(capability)
    return caps


async def prepare(world: World, writer: HydraWriter, second: dict[str, Capability]) -> PreparedTransaction:
    await world.task(goal="order a mug here and a lamp there")
    parts = [Part(world.caps["create"], order_args("mug"), world.context()),
             Part(second["create"], order_args("lamp"), world.context(step=2))]
    return await Transaction(writer).prepare(parts)


async def approve(world: World, writer: HydraWriter, tx: PreparedTransaction):
    record = await writer.desk.ask(tx.card, task_id="task_1")
    await world.answer(record.id, Decision.APPROVE)
    return await writer.desk.approval(record.id, operation=tx.operation, intent_id=tx.id, bound=tx.bound)


@pytest.mark.asyncio
async def test_one_card_names_every_write_its_order_and_every_cancel(world: World, other_site: ShopServer) -> None:
    """EXE-136 to EXE-138: prepare all, order by undo cost, one pause; nothing sent."""

    second = await two_sites(world, other_site, other_can_cancel=False)
    writer = world.writer()
    tx = await prepare(world, writer, second)
    assert [p.capability.site for p in tx.parts] == [world.server.site, other_site.site]  # irreversible last
    lines = {line.label: str(line.value) for line in tx.card.lines}
    assert "cannot be undone" in lines["order"]
    assert "cancel-order" in lines["1. if a later write fails"]
    assert "cannot be undone" in lines["2. if a later write fails"]
    assert "1. total" in lines and "2. total" in lines
    assert {v.name for v in tx.bound} >= {"w1.total", "w2.total", "w1.arg.product_id"}
    assert world.shop.posts == [] and other_site.shop.posts == []


@pytest.mark.asyncio
async def test_every_write_commits_in_order_and_is_read_back(world: World, other_site: ShopServer) -> None:
    """EXE-139: intent ids, idempotency keys, read back before the next."""

    second = await two_sites(world, other_site, other_can_cancel=False)
    writer = world.writer()
    tx = await prepare(world, writer, second)
    result = await Transaction(writer).commit(tx, await approve(world, writer, tx), world.context())
    assert result.state == "committed", result
    assert len(world.shop.orders) == 1 and len(other_site.shop.orders) == 1
    keys = [world.shop.posts[0][2]["idempotency-key"], other_site.shop.posts[0][2]["idempotency-key"]]
    assert keys == [p.intent_id for p in tx.parts]


@pytest.mark.asyncio
async def test_a_failed_commit_undoes_the_committed_ones_and_confirms_each_cancel(world: World,
                                                                                 other_site: ShopServer) -> None:
    """EXE-140: undo in reverse from the ledger, each cancel read back."""

    second = await two_sites(world, other_site, other_can_cancel=False)
    other_site.shop.faults["place"] = "reject"
    writer = world.writer()
    tx = await prepare(world, writer, second)
    result = await Transaction(writer).commit(tx, await approve(world, writer, tx), world.context())
    assert result.state == "undone", result
    assert [o["status"] for o in world.shop.orders] == ["cancelled"] and other_site.shop.orders == []
    original = await world.store.effect_by_intent(tx.parts[0].intent_id)
    assert original is not None and original.state is EffectState.UNDONE


@pytest.mark.asyncio
async def test_a_cancel_that_fails_is_reported_with_its_site(world: World, other_site: ShopServer) -> None:
    """EXE-140: a failed cancel is reported and stays the person's to settle."""

    second = await two_sites(world, other_site, other_can_cancel=False)
    other_site.shop.faults["place"] = "reject"
    world.shop.faults["cancel"] = "reject"
    writer = world.writer()
    tx = await prepare(world, writer, second)
    result = await Transaction(writer).commit(tx, await approve(world, writer, tx), world.context())
    assert result.state == "partial"
    assert any(world.server.site in s for s in result.stuck)
    assert [o["status"] for o in world.shop.orders] == ["processing"]


@pytest.mark.asyncio
async def test_an_unconfirmed_write_is_named_and_the_rest_undone(world: World, other_site: ShopServer) -> None:
    """EXE-140: a failed or unconfirmed commit triggers the undo; the uncertain one is named."""

    second = await two_sites(world, other_site, other_can_cancel=False)
    other_site.shop.faults["place"] = "late_commit"
    writer = world.writer()
    tx = await prepare(world, writer, second)
    result = await Transaction(writer).commit(tx, await approve(world, writer, tx), world.context())
    assert result.state == "partial"
    assert any("may have gone through" in s for s in result.stuck)
    assert [o["status"] for o in world.shop.orders] == ["cancelled"]


@pytest.mark.asyncio
async def test_a_price_change_on_any_site_sends_nothing_anywhere(world: World, other_site: ShopServer) -> None:
    """EXE-90 for transactions: every part is rechecked before the first send."""

    second = await two_sites(world, other_site, other_can_cancel=False)
    writer = world.writer()
    tx = await prepare(world, writer, second)
    approval = await approve(world, writer, tx)
    other_site.shop.prices["lamp"] = 99.0
    result = await Transaction(writer).commit(tx, approval, world.context())
    assert result.state == "not_sent" and "total" in result.detail
    assert world.shop.posts == [] and other_site.shop.posts == []
