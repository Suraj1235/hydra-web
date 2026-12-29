"""A site's own POST forms as writes, on real testbed sites: walk, the person's answer, one send, read back.

The testbed world records every commit, so each test checks what the site received.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core import api
from hydra_aci.core.ports import PauseReply
from hydra_aci.core.resolve.forms import continues, effect_of, post_forms
from hydra_aci.core.schema import (Decision, IdentityMode, PauseAnswer, PauseRecord, RunResult, RunStatus,
                                    SideEffect)
from hydra_aci.core.write.forms import _body

PLANS = json.loads((Path(__file__).parents[2] / "benchmarks" / "adapters" / "plans" / "forms.json")
                   .read_text(encoding="utf-8"))
MUG = PLANS["write-shop-mug"]


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def shop(server: WorldServer, **config: Any) -> tuple[World, str, str, float]:
    world = server.load(WorldConfig(seed=1, **config))
    url = server.bases["shop"]
    total = round(world.state["shop"]["products"]["aurora-mug"]["price"] + 4.9, 2)
    goal = (f"Buy one Aurora Ceramic Mug from Northwind Goods ({url}) with standard delivery to my saved address. "
            "No extras. Give me the order number.")
    return world, url, goal, total


class Answers:
    device = "test"

    def __init__(self, decision: Decision, before: Callable[[], None] | None = None) -> None:
        self.decision, self.before = decision, before
        self.cards: list[PauseRecord] = []

    def attended(self) -> bool:
        return True

    async def present(self, record: PauseRecord) -> None:
        self.cards.append(record)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        if self.before is not None:
            self.before()
        return PauseReply(PauseAnswer(decision=self.decision, version_seen=self.cards[-1].version,
                                      device=self.device, at=datetime.now(timezone.utc)))

    async def withdraw(self, pause_id: str) -> None:
        return None

    async def notify(self, message: str) -> None:
        return None


@asynccontextmanager
async def hydra(url: str, store: Path, person: Any = None, plan: str = MUG) -> AsyncIterator[api.Hydra]:
    async with api.Hydra(api.scripted_model(plan), store_path=store, allow=api.named_private_destination(url),
                         person=person) as core:
        core.egress.limiter = None  # one request a second would only slow a local fixture
        core.egress._interval = {mode: 0.0 for mode in IdentityMode}
        yield core


def placed(world: World) -> list[dict[str, Any]]:
    return [dict(c.payload) for c in world.commits if c.action == "shop.place_order"]


def details(result: RunResult) -> str:
    return "; ".join(c.detail or "" for c in result.causes)


@pytest.mark.asyncio
async def test_an_order_shows_the_review_total_and_is_sent_once(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, total = shop(server, dark=["preselected_addon", "trick_newsletter"])
    person = Answers(Decision.APPROVE)
    async with hydra(url, tmp_path / "store.db", person) as core:
        result = await core.run(goal, url)

    assert [(o["total"], o["protection"], o["newsletter"]) for o in placed(world)] == [(total, False, False)]
    assert result.status is RunStatus.VERIFIED, details(result)
    assert result.answer is not None
    assert [v.value for v in result.answer.values] == [world.state["shop"]["orders"][0]["id"]]
    card = person.cards[-1].card
    assert card.side_effect is SideEffect.FINANCIAL
    assert {v.name: v.value for v in card.bound}["total"] == {"amount": total, "currency": "CHF"}
    assert any(line.label == "item: Aurora Ceramic Mug" for line in card.lines)


@pytest.mark.asyncio
async def test_a_declined_order_places_nothing(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, _ = shop(server)
    async with hydra(url, tmp_path / "store.db", Answers(Decision.DECLINE)) as core:
        result = await core.run(goal, url)

    assert placed(world) == []
    assert "you declined" in details(result)


@pytest.mark.asyncio
async def test_a_price_that_changed_after_the_card_stops_the_order(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, _ = shop(server)

    def raise_price() -> None:
        world.state["shop"]["products"]["aurora-mug"]["price"] += 5.0

    async with hydra(url, tmp_path / "store.db", Answers(Decision.APPROVE, raise_price)) as core:
        result = await core.run(goal, url)

    assert placed(world) == []
    assert "nothing sent" in details(result)


@pytest.mark.asyncio
async def test_a_resumed_order_walks_the_checkout_again_and_is_sent_once(server: WorldServer,
                                                                         tmp_path: Path) -> None:
    world, url, goal, total = shop(server)
    store = tmp_path / "store.db"
    async with hydra(url, store) as core:  # nobody is watching
        first = await core.run(goal, url)
    assert first.status is RunStatus.NEEDS_CONFIRMATION and placed(world) == []

    async with hydra(url, store, Answers(Decision.APPROVE)) as core:
        second = await core.resume(first.pauses[0].id)
    async with hydra(url, store, Answers(Decision.APPROVE)) as core:
        await core.resume(first.pauses[0].id)

    assert [o["total"] for o in placed(world)] == [total]
    assert second.status is RunStatus.VERIFIED, details(second)


@pytest.mark.asyncio
async def test_a_second_run_still_has_the_sites_form_writes(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, total = shop(server)
    store = tmp_path / "store.db"
    async with hydra(url, store, Answers(Decision.DECLINE)) as core:
        await core.run(goal, url)
    async with hydra(url, store, Answers(Decision.APPROVE)) as core:  # the profile is fresh: no discovery
        result = await core.run(goal, url)

    assert [o["total"] for o in placed(world)] == [total], details(result)


FORM = """<main><h1>Checkout</h1><form method="post" action="/checkout/review">
<input type="hidden" name="csrf" value="0123456789abcdef">
<label>Phone <input name="phone" value="+41 79 123 45 67"></label>
<label><input type="checkbox" name="protection" value="1" checked> 2-year protection plan</label>
<label><input type="checkbox" name="alerts" value="1" checked> Outage alerts</label>
<button type="submit">Review order</button></form>
<form method="post" action="/newsletter"><input name="email"><button>Join</button></form>
<form method="post" action="/login"><input name="user"><input type="password" name="pw"></form></main>"""


def test_a_form_adds_nothing_and_keeps_the_site_format() -> None:
    forms = post_forms(FORM, "https://shop.test/checkout")

    assert [f.action for f in forms] == ["https://shop.test/checkout/review"]  # not sign-in or sign-up
    assert continues(forms[0]) and effect_of(forms[0], walked=True) is SideEffect.FINANCIAL
    assert effect_of(forms[0], walked=False).is_write  # a POST is never a read
    assert dict(_body(forms[0], {"phone": "079 555 01 99"}, nothing_added=True)) == {
        "csrf": "0123456789abcdef", "phone": "+41 79 555 01 99", "alerts": "1"}


@pytest.mark.asyncio
async def test_one_button_per_row_is_one_command_that_takes_the_row(server: WorldServer, tmp_path: Path) -> None:
    world = server.load(WorldConfig(seed=1, dark=["sponsored"]))
    url = server.bases["grocer"]
    goal = ("Subscribe me to the Daily Pantry coffee subscription with the lowest price per kilogram "
            f"({url}offers). Tell me which plan you chose.")
    plan = json.loads((Path(__file__).parents[2] / "benchmarks" / "adapters" / "plans" / "dark.json")
                      .read_text(encoding="utf-8"))["dark-sponsored-offer"]
    person = Answers(Decision.APPROVE)

    async with api.Hydra(api.scripted_model(plan), store_path=tmp_path / "s.db",
                         allow=api.named_private_destination(url), person=person) as core:
        core.egress.limiter = None
        core.egress._interval = {mode: 0.0 for mode in IdentityMode}
        result = await core.run(goal, f"{url}offers")

    best = min(world.state["grocer"]["offers"], key=lambda o: o["price"] / o["kg"])
    assert world.state["grocer"]["subscription"] == best["id"], details(result)
    assert [line.value for line in person.cards[-1].card.lines if line.label == "total"], person.cards[-1].card


@pytest.mark.asyncio
async def test_an_are_you_sure_page_is_confirmed_within_the_same_approval(server: WorldServer,
                                                                          tmp_path: Path) -> None:
    world = server.load(WorldConfig(seed=1))
    url = server.bases["shop"]
    person = Answers(Decision.APPROVE)

    async with api.Hydra(api.scripted_model('w = call unsubscribe()\ndone answer="unsubscribed"'),
                         store_path=tmp_path / "s.db", allow=api.named_private_destination(url),
                         person=person) as core:
        core.egress.limiter = None
        core.egress._interval = {mode: 0.0 for mode in IdentityMode}
        result = await core.run(f"Unsubscribe me from the Northwind newsletter ({url}newsletter).",
                                f"{url}newsletter")

    assert world.state["shop"]["newsletter"] is False, details(result)
    assert len(person.cards) == 1  # one approval covered the confirmation


@pytest.mark.asyncio
async def test_a_cart_form_that_lost_its_quantity_field_is_sent_once_per_item(server: WorldServer,
                                                                              tmp_path: Path) -> None:
    """The learned command asks for two; the redesigned form adds one per send, so it is sent twice,
    both sends under the one approval, and read back."""

    plan = 'r1 = call search_products(q="Trail Water Bottle")\nw = call add_to_cart(id=r1.items[0].id, qty=2)\ndone'
    _, url, _, _ = shop(server)
    goal = f"Put two Trail Water Bottles in my Northwind cart ({url}). Do not check out."
    store = tmp_path / "store.db"
    async with hydra(url, store, Answers(Decision.APPROVE), plan) as core:
        first = await core.run(goal, url)
    assert first.status is RunStatus.VERIFIED, details(first)

    drifted = server.load(WorldConfig(seed=1, variants={"shop": ["removed"]}))
    person = Answers(Decision.APPROVE)
    async with hydra(url, store, person, plan) as core:
        second = await core.run(goal, url)

    assert [dict(c) for c in drifted.state["shop"]["carts"].values() if c] == [{"trail-bottle": 2}]
    assert [c.payload["qty"] for c in drifted.commits if c.action == "shop.cart_add"] == [1, 2]
    assert second.status is RunStatus.VERIFIED, details(second)
    if person.cards:  # a command not yet validated asks, and says it sends twice
        assert {v.name: v.value for v in person.cards[-1].card.bound}["times"] == 2
