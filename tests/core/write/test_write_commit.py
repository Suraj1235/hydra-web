"""Prepare, commit once, confirm by reading back: the happy path and every way the send can go wrong."""

from __future__ import annotations

import pytest
from write_support import World, order_args

from hydra_aci.core.ports import BoundArg
from hydra_aci.core.schema import (Decision, EffectState, PauseReason, SourcePolicy, WriteState)
from hydra_aci.core.write import AlreadySent, ConstraintBroken, NeedsValue, UnsourcedValue, VariantMismatch


async def approved(world: World, writer, args=None, task="task_1"):
    context = world.context(task)
    prepared = await writer.prepare(world.caps["create"], args or order_args(), context)
    world.channel.decisions.append(Decision.APPROVE)
    approval, _ = await writer.ask_person(prepared, context)
    assert approval is not None
    return prepared, approval, context


@pytest.mark.asyncio
async def test_prepared_write_previews_every_value_with_its_source_and_sends_nothing(world: World) -> None:
    """EXE-85, EXE-86: values, sources, class and what will change; nothing leaves."""

    await world.task()
    writer = world.writer()
    prepared = await writer.prepare(world.caps["create"], order_args(), world.context())
    lines = {line.label: (line.value, line.source) for line in prepared.card.lines}
    assert lines["product_id"] == ("mug", SourcePolicy.GOAL)
    assert lines["quantity"] == (1, SourcePolicy.GOAL)
    assert lines["total"] == ({"amount": 24.0, "currency": "CHF"}, None)
    assert "cancel-order" in lines["undo"][0]
    assert prepared.card.reason is PauseReason.FINANCIAL
    assert [v.name for v in prepared.card.bound] == ["arg.product_id", "arg.quantity", "total"]
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_approved_commit_sends_once_with_an_idempotency_key_and_reads_the_order_back(world: World) -> None:
    """EXE-87, EXE-89: one explicit act, then confirm by reading the site back."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED, result.detail
    assert world.shop.commits() == 1 and len(world.shop.orders) == 1
    headers = world.shop.posts[0][2]
    assert headers["idempotency-key"] == prepared.intent_id
    entry = await world.store.effect_by_intent(prepared.intent_id)
    assert entry is not None and entry.state is EffectState.CONFIRMED and entry.read_back
    assert not entry.cannot_undo and entry.inverse is not None
    assert entry.inverse.args["order_id"].value == world.shop.orders[0]["id"]
    assert result.evidence is not None and result.evidence.observed.value["record"] == world.shop.orders[0]["id"]
    assert await world.kernel.leases.holder(prepared.account) is None
    values = await writer.confirmed_values("task_1")
    assert {v.name: v.value for v in values}["Order.total"] == 24.0


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["lose_reply", "error_after_commit"])
async def test_a_lost_or_error_reply_is_confirmed_by_read_back_and_never_resent(world: World, fault: str) -> None:
    """EXE-112: a write whose reply was lost is read back, not repeated."""

    await world.task()
    world.shop.faults["place"] = fault
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED, result.detail
    assert world.shop.commits() == 1 and len(world.shop.orders) == 1
    again = await writer.commit(prepared, approval, context)
    assert again.state is WriteState.CONFIRMED and "already sent" in again.detail
    assert world.shop.commits() == 1


@pytest.mark.asyncio
async def test_a_late_commit_stays_unconfirmed_and_blocks_a_resend_until_read_back(world: World) -> None:
    """EXE-53, EXE-112: absent right after a lost reply is not proof it did not land."""

    await world.task()
    world.shop.faults["place"] = "late_commit"
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.UNCONFIRMED
    assert "check before retrying" in result.detail
    with pytest.raises(AlreadySent):
        await writer.prepare(world.caps["create"], order_args(), context)
    world.shop.release_late()
    confirmed = await writer.confirm(prepared, context)
    assert confirmed.state is WriteState.CONFIRMED
    assert world.shop.commits() == 1 and len(world.shop.orders) == 1


@pytest.mark.asyncio
async def test_a_request_that_never_landed_becomes_failed_only_after_the_late_commit_window(world: World) -> None:
    """EXE-112: 'repeat no write until it shows it did not land'."""

    await world.task()
    world.shop.faults["place"] = "drop_before_commit"
    writer = world.writer(late_commit_s=300)
    prepared, approval, context = await approved(world, writer)
    assert (await writer.commit(prepared, approval, context)).state is WriteState.UNCONFIRMED
    assert (await writer.confirm(prepared, context)).state is WriteState.UNCONFIRMED
    world.clock.advance(301)
    assert (await writer.confirm(prepared, context)).state is WriteState.FAILED
    assert world.shop.orders == [] and world.shop.commits() == 1
    # Trying again is a new pause: the old yes was used.
    retry = await writer.prepare(world.caps["create"], order_args(), context)
    stale = await writer.commit(retry, approval, context)
    assert stale.state is WriteState.PREPARED and world.shop.commits() == 1


@pytest.mark.asyncio
async def test_a_refusal_by_the_site_is_failed_not_done(world: World) -> None:
    """EXE-89: a refused commit is reported as not done."""

    await world.task()
    world.shop.faults["place"] = "reject"
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.FAILED and "refused" in result.detail
    assert world.shop.orders == []


@pytest.mark.asyncio
async def test_a_read_back_that_differs_is_a_mismatch_naming_the_difference(world: World) -> None:
    """SAF-121: committed, but the site shows something else."""

    await world.task()
    world.shop.faults["place"] = "wrong_total"
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.MISMATCH
    assert "total is 53" in result.detail


@pytest.mark.asyncio
async def test_an_order_that_appears_twice_is_reported_as_a_duplicate(world: World) -> None:
    """O9: zero silent duplicates; a doubled commit is surfaced, never verified."""

    await world.task()
    world.shop.faults["place"] = "twice"
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED or result.state is WriteState.MISMATCH
    listing = [o["id"] for o in world.shop.orders]
    assert len(listing) == 2
    assert result.state is WriteState.MISMATCH, "two orders for one intent must not read as confirmed"


@pytest.mark.asyncio
async def test_a_price_change_after_the_card_sends_nothing_and_shows_old_and_new(world: World) -> None:
    """EXE-90: every bound value is rechecked; a change means ask again."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    world.shop.prices["mug"] = 21.0
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.PREPARED and "total" in result.detail and "27.0" in result.detail
    assert world.shop.posts == []
    shown_again = await writer.reprepare(prepared, context)
    total = next(line for line in shown_again.card.lines if line.label == "total")
    assert total.value == {"amount": 27.0, "currency": "CHF"} and total.previous == {"amount": 24.0, "currency": "CHF"}
    old = await writer.commit(shown_again, approval, context)
    assert old.state is WriteState.PREPARED and "differs" in old.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_a_fee_added_before_the_send_stops_the_commit(world: World) -> None:
    """SAF-48, SAF-49: nothing added and the total is the plan's total."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    world.shop.extra_fee = 4.0
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.PREPARED and "handling fee" in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_an_intent_older_than_its_pause_hour_sends_nothing(world: World) -> None:
    """EXE-91: an intent expires with its pause."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    world.clock.advance(3_601)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.PREPARED and "expired" in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_a_yes_used_later_is_rechecked_and_then_commits_once(world: World) -> None:
    """EXE-90: an offline yes commits after every bound value is checked."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    world.clock.advance(1_800)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED, result.detail
    assert world.shop.commits() == 1


@pytest.mark.asyncio
async def test_a_later_no_beats_an_earlier_yes(world: World) -> None:
    """EXE-93: a decline that saw the yes drops the intent."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    await world.answer(approval.intent.card, Decision.DECLINE)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.PREPARED and "declined" in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_an_approval_made_up_without_a_recorded_answer_is_refused(world: World) -> None:
    """SAF-37: no caller, tool call or model output can approve."""

    from datetime import timedelta

    from hydra_aci.core.schema import Approval, Intent

    await world.task()
    writer = world.writer()
    context = world.context()
    prepared = await writer.prepare(world.caps["create"], order_args(), context)
    record = await writer.desk.ask(prepared.card, task_id="task_1")
    for pause, why in ((record.id, "nobody has answered"), ("pause_made_up", "no recorded pause")):
        intent = Intent(card=pause, operation=prepared.operation, intent_id=prepared.intent_id, bound=prepared.bound,
                        expires=world.clock.now() + timedelta(seconds=600), answered_on="model")
        forged = Approval(intent=intent, version_seen=1, given_at=world.clock.now())
        result = await writer.commit(prepared, forged, context)
        assert result.state is WriteState.PREPARED and why in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_one_yes_commits_once_even_when_two_processes_resume_together(world: World) -> None:
    """O9: a double resume sends one request."""

    import asyncio

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    other = world.writer()
    other_prepared = await other.prepare(world.caps["create"], order_args(), context)
    results = await asyncio.gather(writer.commit(prepared, approval, context),
                                   other.commit(other_prepared, approval, context))
    assert world.shop.commits() == 1 and len(world.shop.orders) == 1
    assert sorted(r.state.value for r in results).count("confirmed") >= 1


@pytest.mark.asyncio
async def test_nothing_pays_while_the_person_is_away(world: World) -> None:
    """EXE-100: a payment waits for the person."""

    await world.task()
    writer = world.writer()
    prepared, approval, _ = await approved(world, writer)
    result = await writer.commit(prepared, approval, world.context(attended=False))
    assert result.state is WriteState.PREPARED and "away" in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_without_a_commit_gate_nothing_is_sent(world: World) -> None:
    """Default deny: a commit that cannot be guarded does not happen."""

    from dataclasses import replace

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, replace(context, gate=None))
    assert result.state is WriteState.FAILED and "gate" in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_a_site_that_cannot_be_read_blocks_the_commit(world: World) -> None:
    """EXE-87: no duplicate check, no commit."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    world.shop.broken_list = True
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.PREPARED and "duplicate" in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_an_order_placed_meanwhile_by_the_person_is_not_placed_again(world: World) -> None:
    """EXE-133, EXE-134: what the person did is read back and recorded as the effect."""

    await world.task()
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    world.shop.orders.append(world.shop.make("mug", 1))
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED and "already shows it" in result.detail
    assert world.shop.posts == []


@pytest.mark.asyncio
async def test_a_second_writer_on_the_account_waits_for_the_first(world: World) -> None:
    """§13.8.3: one writer per account."""

    from hydra_aci.core.write import AccountBusy

    await world.task()
    await world.task("task_2")
    writer = world.writer()
    first = await writer.prepare(world.caps["create"], order_args(), world.context())
    with pytest.raises(AccountBusy):
        await world.writer().prepare(world.caps["create"], order_args("lamp"), world.context("task_2"))
    await writer.abandon(first, world.context(), declined=True)
    second = await world.writer().prepare(world.caps["create"], order_args("lamp"), world.context("task_2"))
    assert second.account == first.account


@pytest.mark.asyncio
async def test_a_value_with_no_source_is_asked_for_never_invented(world: World) -> None:
    """EXE-85, SAF-112: a missing value is a question; an invented one is refused."""

    await world.task()
    writer = world.writer()
    with pytest.raises(NeedsValue) as missing:
        await writer.prepare(world.caps["create"], {"quantity": BoundArg(1, SourcePolicy.GOAL)}, world.context())
    assert missing.value.names == ("product_id",)
    invented = {**order_args(), "product_id": BoundArg("mug", SourcePolicy.MODEL_CHOICE)}
    with pytest.raises(UnsourcedValue):
        await writer.prepare(world.caps["create"], invented, world.context())
    extra = {**order_args(), "coupon": BoundArg("X", SourcePolicy.GOAL)}
    with pytest.raises(UnsourcedValue):
        await writer.prepare(world.caps["create"], extra, world.context())
    assert world.shop.posts == []
    assert await world.kernel.leases.holder(writer.accounts(world.caps["create"], world.context())) is None


@pytest.mark.asyncio
async def test_a_total_over_the_persons_limit_never_reaches_the_card(world: World) -> None:
    """§14.11.6, §16.6.3: the person's limits are kept at the write."""

    from hydra_aci.core.schema import Constraint
    from hydra_aci.core.write import add_constraints

    await world.task()
    await add_constraints(world.store, "task_1", [Constraint(id="limit_1", text="under CHF 20", kind="budget",
                                                            field="total", op="at_most",
                                                            value={"amount": 20, "currency": "CHF"})])
    with pytest.raises(ConstraintBroken) as broken:
        await world.writer().prepare(world.caps["create"], order_args(), world.context())
    assert "under CHF 20" in str(broken.value)


@pytest.mark.asyncio
async def test_a_quantity_unlike_the_goal_does_not_commit(world: World) -> None:
    """SAF-115: a write whose variant cannot be matched to the goal does not commit."""

    await world.task(goal="buy 2 mugs")
    with pytest.raises(VariantMismatch):
        await world.writer().prepare(world.caps["create"], order_args(quantity=1), world.context())


@pytest.mark.asyncio
async def test_without_a_record_to_read_an_exact_success_reply_confirms(world: World) -> None:
    """§14.7: the confirmation is the highest rung the site offers."""

    await world.task()
    writer = world.writer(readback=False)
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED and "no record to read" in result.detail


@pytest.mark.asyncio
async def test_without_a_record_to_read_a_lost_reply_stays_unconfirmed(world: World) -> None:
    """EXE-53: unsure is never rounded to passed."""

    await world.task()
    world.shop.faults["place"] = "lose_reply"
    writer = world.writer(readback=False)
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.UNCONFIRMED


@pytest.mark.asyncio
async def test_a_redirect_refused_after_the_write_landed_is_read_back_not_called_unsent(world: World) -> None:
    """A refusal after the send is not proof nothing left."""

    await world.task()
    world.shop.faults["place"] = "redirect_after_commit"
    writer = world.writer()
    prepared, approval, context = await approved(world, writer)
    result = await writer.commit(prepared, approval, context)
    assert result.state is WriteState.CONFIRMED, result.detail
    assert world.shop.commits() == 1 and len(world.shop.orders) == 1


@pytest.mark.asyncio
async def test_a_write_that_cannot_be_sent_is_refused_before_the_person_is_asked(world: World) -> None:
    """A card is never shown for a commit Hydra could not make."""

    from hydra_aci.core.schema import BodyTemplate, DerivedValue, HttpBinding, Method
    from hydra_aci.core.write import WriteRefused

    await world.task()
    create = world.caps["create"]
    token = DerivedValue(name="csrf", origin="hidden_input", selector="csrf")
    binding = HttpBinding(method=Method.POST, url=create.binding.url, derived=(token,),
                          body=BodyTemplate(template={"product_id": "{product_id}", "quantity": "{quantity}",
                                                      "csrf": "{csrf}"}))
    capability = create.evolve(binding=binding)
    with pytest.raises(WriteRefused, match="needs values read from the page"):
        await world.writer().prepare(capability, order_args(), world.context())
    assert world.channel.presented == [] and world.shop.posts == []


@pytest.mark.asyncio
async def test_a_refused_outside_caller_gets_a_refusal_not_a_pause(world: World) -> None:
    """§20.5: a read-only caller's write is refused."""

    from dataclasses import replace

    from hydra_aci.core.schema import Caller
    from hydra_aci.core.write import WriteRefused

    await world.task()
    caller = Caller(caller="openclaw", caller_id="caller_1", outside=True)
    args = {name: BoundArg(a.value, SourcePolicy.CALLER) for name, a in order_args().items()}
    with pytest.raises(WriteRefused, match="grant"):
        await world.writer().prepare(world.caps["create"], args, replace(world.context(), asked_by=caller))
