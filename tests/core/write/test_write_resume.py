"""Crashes, restarts, checkpoints and resume with reconciliation (§14.11)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from write_support import World, order_args

from hydra_aci.core.ports import BoundArg
from hydra_aci.core.schema import (Decision, EffectState, FreshnessClass, SourcePolicy, TimedValue, WriteState)
from hydra_aci.core.write import AlreadySent, HttpSender, Prepared


class CrashAfterSend(HttpSender):
    """The process dies after the request leaves and before anything is recorded."""

    async def send(self, prepared: Any, context: Any) -> Any:
        await super().send(prepared, context)
        raise asyncio.CancelledError


class CrashBeforeSend(HttpSender):
    async def send(self, prepared: Any, context: Any) -> Any:
        raise asyncio.CancelledError


async def crash(world: World, sender_type: type[HttpSender]) -> Prepared:
    await world.task()
    writer = world.writer(sender=sender_type(world.egress, clock=world.clock, ids=world.ids))
    context = world.context()
    prepared = await writer.prepare(world.caps["create"], order_args(), context)
    world.channel.decisions.append(Decision.APPROVE)
    approval, _ = await writer.ask_person(prepared, context)
    assert approval is not None
    with pytest.raises(asyncio.CancelledError):
        await writer.commit(prepared, approval, context)
    entry = await world.store.effect_by_intent(prepared.intent_id)
    assert entry is not None and entry.state is EffectState.ATTEMPTING
    again = await world.writer().commit(prepared, approval, context)
    assert again.state is not WriteState.CONFIRMED or "already" in again.detail
    return prepared


@pytest.mark.asyncio
async def test_a_crash_between_send_and_record_is_settled_by_read_back_without_a_second_send(world: World) -> None:
    """§14.11.2: the ledger is written before the send; a restart reads back, never re-sends."""

    prepared = await crash(world, CrashAfterSend)
    restarted = world.writer()
    with pytest.raises(AlreadySent):
        await restarted.prepare(world.caps["create"], order_args(), world.context())
    (settled,) = await restarted.reconcile("task_1", world.context())
    assert settled.state is EffectState.CONFIRMED and settled.read_back
    assert settled.inverse is not None and settled.inverse.args["order_id"].value == world.shop.orders[0]["id"]
    assert (await restarted.confirm(prepared, world.context())).state is WriteState.CONFIRMED
    assert world.shop.commits() == 1 and len(world.shop.orders) == 1


@pytest.mark.asyncio
async def test_a_crash_before_the_send_leaves_the_write_unconfirmed_then_failed(world: World) -> None:
    """A crash after the ledger write but before sending reads back as not there."""

    await crash(world, CrashBeforeSend)
    writer = world.writer(late_commit_s=60)
    (entry,) = await writer.reconcile("task_1", world.context())
    assert entry.state is EffectState.UNCONFIRMED
    world.clock.advance(61)
    (entry,) = await writer.reconcile("task_1", world.context())
    assert entry.state is EffectState.FAILED and world.shop.commits() == 0


@pytest.mark.asyncio
async def test_checkpoints_never_hold_a_half_committed_write_and_resume_skips_done_writes(world: World) -> None:
    """EXE-123 to EXE-128: resume reconciles, keeps limits, re-reads what the next steps use."""

    from hydra_aci.core.schema import Constraint
    from hydra_aci.core.write import add_constraints

    await crash(world, CrashAfterSend)
    limit = Constraint(id="limit_1", text="under CHF 100", kind="budget", field="total", op="at_most", value=100)
    await add_constraints(world.store, "task_1", [limit])
    writer = world.writer()
    journal = world.journal(writer)
    now = world.clock.now()
    price = TimedValue(name="price", value=18.0, class_=FreshnessClass.PRICE, read_at=now, evidence="ev_price")
    stock = TimedValue(name="stock", value=5, class_=FreshnessClass.LIVE_INVENTORY, read_at=now, evidence="ev_stock")
    saved = await journal.checkpoint("task_1", "node_1", 3, world.context(), pointer="ops[2]",
                                     bindings={"price": price, "stock": stock})
    assert [e.state for e in saved.effects] == [EffectState.CONFIRMED]
    assert saved.constraints.constraints == (limit,)

    class Reread:
        async def reread(self, name: str, value: TimedValue, context: Any) -> TimedValue | None:
            return value.revalidated(world.clock.now()) if name == "price" else value.evolve(value=0)

    resumed = await journal.resume("task_1", world.context(), reread=Reread())
    assert resumed.checkpoint is not None and resumed.checkpoint.pointer == "ops[2]"
    assert set(resumed.bindings) == {"price"} and set(resumed.contradicted) == {"stock"}
    assert resumed.constraints.constraints == (limit,) and len(resumed.done) == 1 and not resumed.unsettled
    unread = await journal.resume("task_1", world.context())
    assert set(unread.unchecked) == {"price", "stock"}
    assert world.shop.commits() == 1


@pytest.mark.asyncio
async def test_a_message_resumed_after_a_crash_is_never_sent_twice(world: World) -> None:
    """EXE-126: a resumed task never sends the same message twice."""

    from hydra_aci.core.schema import (BodyTemplate, HttpBinding, Method, OperationVerb, SideEffect)
    from hydra_aci.core.testing import make_capability, make_key, make_param

    site, base = world.server.site, world.server.base
    send = make_capability(
        key=make_key(OperationVerb.SUBMIT, "Message", site, SideEffect.SEND), name="send-message",
        params=(make_param("to"), make_param("body")),
        binding=HttpBinding(method=Method.POST, url=f"{base}/api/messages",
                            body=BodyTemplate(template={"to": "{to}", "body": "{body}"})))
    await world.store.put_capability(send)
    await world.task(goal="message bob@example.com: see you at 6")
    args = {"to": BoundArg("bob@example.com", SourcePolicy.GOAL), "body": BoundArg("see you at 6", SourcePolicy.GOAL)}
    writer = world.writer(readback=False, quoter=False,
                          sender=CrashAfterSend(world.egress, clock=world.clock, ids=world.ids))
    context = world.context()
    prepared = await writer.prepare(send, args, context)
    world.channel.decisions.append(Decision.APPROVE)
    approval, _ = await writer.ask_person(prepared, context)
    assert approval is not None
    with pytest.raises(asyncio.CancelledError):
        await writer.commit(prepared, approval, context)
    restarted = world.writer(readback=False, quoter=False)
    with pytest.raises(AlreadySent):
        await restarted.prepare(send, args, context)
    (entry,) = await restarted.reconcile("task_1", context)
    assert entry.state is EffectState.UNCONFIRMED
    assert world.shop.commits("/api/messages") == 1


@pytest.mark.asyncio
async def test_an_unconfirmed_write_of_an_earlier_task_is_shown_on_the_next_card(world: World) -> None:
    """EXE-87, EXE-95: the next run's duplicate check finds the earlier send."""

    await world.task()
    world.shop.faults["place"] = "late_commit"
    writer = world.writer()
    context = world.context()
    prepared = await writer.prepare(world.caps["create"], order_args(), context)
    world.channel.decisions.append(Decision.APPROVE)
    approval, _ = await writer.ask_person(prepared, context)
    assert approval is not None
    assert (await writer.commit(prepared, approval, context)).state is WriteState.UNCONFIRMED
    await world.task("task_2")
    later = await world.writer().prepare(world.caps["create"], order_args(), world.context("task_2"))
    checks = [line.value for line in later.card.lines if line.label == "check"]
    assert any("unconfirmed" in str(c) for c in checks), checks
    world.shop.release_late()
    again = await world.writer().prepare(world.caps["create"], order_args(), world.context("task_2"))
    checks = [str(line.value) for line in again.card.lines if line.label == "check"]
    assert any("already" in c for c in checks), checks
    assert (await world.store.effect_by_intent(prepared.intent_id)).state is EffectState.CONFIRMED
    assert world.shop.commits() == 1
