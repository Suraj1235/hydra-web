"""The person's approval mode: "payments" asks only about money and a command's first use; "all" asks every time."""

from __future__ import annotations

from pathlib import Path

import pytest
from spine_support import World, call, done, goal, program, send_message

from hydra_aci.cli.parser import build_parser
from hydra_aci.core import api
from hydra_aci.core.safety.policy import HydraPolicy
from hydra_aci.core.schema import (DescriptorState, OperationKey, OperationVerb, PauseOp, PauseReason, SideEffect,
                                   SourcePolicy)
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
