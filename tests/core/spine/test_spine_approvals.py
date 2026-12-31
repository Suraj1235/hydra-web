"""The person's approval mode: "payments" asks only about money and a new command's first use (free steps
that can be undone go ahead); "all" asks every time."""

from __future__ import annotations

from pathlib import Path

import pytest
from spine_support import World, call, done, goal, program, send_message

from hydra_aci.cli.parser import build_parser
from hydra_aci.core import api
from hydra_aci.core.safety.policy import HydraPolicy, basket_step
from hydra_aci.core.schema import (CardLine, DescriptorState, ElementDescriptor, FormFactor, Layout, OperationKey,
                                   OperationVerb, PauseCard, PauseOp, PauseReason, SideEffect, SourcePolicy, VariantKey)
from hydra_aci.core.spine.forms import commit_capability
from hydra_aci.core.surfaces.gateway import Gateway
from hydra_aci.core.testing.factories import make_capability, make_key, make_param


def command(effect: SideEffect, verb: OperationVerb, entity: str, *params: str, **fields: object) -> object:
    key: OperationKey = make_key(verb, entity, "shop.example", effect)
    return make_capability(key=key, params=tuple(make_param(p, policy=SourcePolicy.GOAL) for p in params or ("id",)),
                           **fields)


CHANGES = [(SideEffect.SEND, OperationVerb.SUBMIT, "Note", PauseReason.SEND),
           (SideEffect.DESTRUCTIVE, OperationVerb.DELETE, "Draft", PauseReason.DESTRUCTIVE),
           (SideEffect.IDENTITY, OperationVerb.UPDATE, "Profile", PauseReason.IDENTITY)]


@pytest.mark.parametrize(("effect", "verb", "entity", "reason"), CHANGES)
@pytest.mark.parametrize("mode", ["payments", "all"])
def test_changes_that_are_not_payments(mode: str, effect: SideEffect, verb: OperationVerb, entity: str,
                                       reason: PauseReason) -> None:
    policy = HydraPolicy(approvals=mode)  # type: ignore[arg-type]
    it = command(effect, verb, entity)
    assert policy.waives(it, validated=True) is (mode == "payments")  # type: ignore[arg-type]
    assert policy.waives(it, validated=False) is False  # type: ignore[arg-type]  # a first use may charge


@pytest.mark.parametrize(("entity", "param"), [("Subscription", "id"), ("Payee", "id"), ("Profile", "iban"),
                                               ("Card", "card_number"), ("Trial", "id"), ("Entry", "amount")])
def test_money_is_never_waived(entity: str, param: str) -> None:
    it = command(SideEffect.IDENTITY, OperationVerb.UPDATE, entity, param)
    assert HydraPolicy(approvals="payments").waives(it, validated=True) is False  # type: ignore[arg-type]


def press(label: str, effect: SideEffect = SideEffect.REVERSIBLE, sends: str = "POST /x",
          extra: tuple[str, ...] = ()) -> tuple[object, PauseCard]:
    """A step-agent press: the command, and the card it would show."""

    it = commit_capability("shop.example", ElementDescriptor(role="button", name=label), effect, inputs={},
                           layout=Layout(form_factor=FormFactor.WIDE, variant=VariantKey(host="shop.example")))
    lines = (CardLine(label="press", value=label), CardLine(label="sends", value=sends),
             *(CardLine(label="on the page", value=text) for text in extra))
    return it, PauseCard(reason=PauseReason.UNVALIDATED_ACT, title=label, site="shop.example", side_effect=effect,
                         lines=lines)


@pytest.mark.parametrize(("label", "effect", "sends"), [
    ("Add to basket", SideEffect.REVERSIBLE, "POST /x"), ("Add to cart – CHF 5.00", SideEffect.REVERSIBLE, "POST /x"),
    ("Add", SideEffect.REVERSIBLE, "POST /basket/add"), ("Remove from basket", SideEffect.DESTRUCTIVE, "POST /x"),
    ("Save draft", SideEffect.REVERSIBLE, "POST /x"), ("Add to wish list", SideEffect.REVERSIBLE, "POST /x")])
def test_a_free_step_that_can_be_undone_goes_ahead_the_first_time(label: str, effect: SideEffect, sends: str) -> None:
    it, card = press(label, effect, sends, ("Sage lozenges CHF 6.40",))  # an item's price is not the step's
    assert HydraPolicy(approvals="payments").waives(it, validated=False, card=card) is True  # type: ignore[arg-type]
    assert HydraPolicy(approvals="all").waives(it, validated=False, card=card) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(("label", "effect", "sends"), [
    ("Buy now", SideEffect.FINANCIAL, "POST /basket/add"), ("Add to basket and pay", SideEffect.REVERSIBLE, "POST /x"),
    ("Subscribe and add to cart", SideEffect.REVERSIBLE, "POST /x"), ("Send message", SideEffect.SEND, "POST /x"),
    ("Delete account", SideEffect.DESTRUCTIVE, "POST /x"), ("Submit", SideEffect.REVERSIBLE, "POST /api/profile"),
    ("Add to mailing list", SideEffect.REVERSIBLE, "POST /x")])
def test_anything_else_still_asks(label: str, effect: SideEffect, sends: str) -> None:
    it, card = press(label, effect, sends)
    assert HydraPolicy(approvals="payments").waives(it, validated=False, card=card) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(("page", "free"), [
    ("Laundry room. Friday evening: free.", True), ("Court 2, Friday 18:00, CHF 24.00", False),
    ("Book your table. A deposit is taken.", False), ("Cancellation fee applies", False)])
def test_a_slot_goes_ahead_only_where_the_whole_page_shows_no_price(page: str, free: bool) -> None:
    it, card = press("Book evening slot", sends="POST /laundry/book")
    policy = HydraPolicy(approvals="payments")
    assert policy.waives(it, validated=False, card=card, page=page) is free  # type: ignore[arg-type]
    assert policy.waives(it, validated=False, card=card) is False  # type: ignore[arg-type]  # page not read


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "state", "cards"), [
    ("payments", DescriptorState.ADMITTED, 0), ("all", DescriptorState.ADMITTED, 1),
    ("payments", DescriptorState.VALIDATED, 0), ("payments", DescriptorState.CANDIDATE, 1)])
async def test_a_send_is_carded_by_mode(mode: str, state: DescriptorState, cards: int) -> None:
    send = send_message(state=state)
    ops = (PauseOp(reason=PauseReason.SEND), call(send, to=goal("to"), body=goal("body")), done("sent"))
    cards_shown = await _cards(mode, send, ops, {"to": "ann@example.test", "body": "see you at nine"})
    assert cards_shown == cards


@pytest.mark.asyncio
async def test_a_send_that_shows_a_price_still_asks() -> None:
    send = send_message()
    ops = (call(send, to=goal("to"), body=goal("body")), done("sent"))
    assert await _cards("payments", send, ops, {"to": "ann@example.test", "body": "I will take it for CHF 40"}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["payments", "all"])
async def test_a_payment_asks_in_both_modes(mode: str) -> None:
    pay = command(SideEffect.FINANCIAL, OperationVerb.CREATE, "Booking")
    assert await _cards(mode, pay, (call(pay, id=goal("id")), done("booked")), {"id": "E1"}) == 1  # type: ignore[arg-type]


async def _cards(mode: str, capability: object, ops: tuple[object, ...], inputs: dict[str, str]) -> int:
    from spine_support import FakePlanner

    world = World(planner=FakePlanner(program(*ops), inputs=inputs))  # type: ignore[arg-type]
    world.policy = HydraPolicy(clock=world.clock, approvals=mode)  # type: ignore[arg-type,assignment]
    await world.add(capability)  # type: ignore[arg-type]
    await world.spine().run("Do it for " + " ".join(inputs.values()), "https://shop.example/")
    return len(world.person.presented)


def test_who_starts_hydra_sets_the_mode() -> None:
    parser = build_parser()
    assert parser.parse_args(["run", "goal", "https://shop.example"]).approvals == "payments"
    assert parser.parse_args(["run", "goal", "https://shop.example", "--approvals", "all"]).approvals == "all"
    assert parser.parse_args(["resume", "pause_1"]).approvals == "payments"
    assert parser.parse_args(["mcp"]).approvals == "all"
    assert parser.parse_args(["mcp", "--approvals", "payments"]).approvals == "payments"


def test_a_server_asks_for_everything_unless_started_otherwise(tmp_path: Path) -> None:
    model = api.scripted_model("")
    assert Gateway(model, store_path=tmp_path / "a.db").hydra.approvals == "all"
    assert Gateway(model, store_path=tmp_path / "b.db", approvals="payments").hydra.approvals == "payments"
    assert api.Hydra(model).approvals == "all"


def test_a_forms_basket_add_is_set_aside_by_where_it_goes() -> None:
    """A site's own form, named "add_ticket", posting to /basket/add: nothing is bought by it."""

    it = command(SideEffect.REVERSIBLE, OperationVerb.CREATE, "Ticket", name="add_ticket")
    card = PauseCard(reason=PauseReason.UNVALIDATED_ACT, title="Change", site="shop.example",
                     side_effect=SideEffect.REVERSIBLE, lines=(CardLine(label="to", value="POST /basket/add"),))
    assert basket_step(it, card=card)  # type: ignore[arg-type]
    # the card of a site's interface also lists the fields it sends, as a mapping
    fields = card.evolve(lines=(CardLine(label="sends", value={"ticket": "day_return", "quantity": "1"}), *card.lines))
    assert basket_step(it, card=fields)  # type: ignore[arg-type]
    order = PauseCard(reason=PauseReason.FINANCIAL, title="Pay", site="shop.example", side_effect=SideEffect.FINANCIAL,
                      lines=(CardLine(label="to", value="POST /order"),))
    assert not basket_step(it, card=order)  # type: ignore[arg-type]
