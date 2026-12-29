"""A booking behind a script's button, end to end on the testbed gym: learned, shown, pressed once.

The testbed world records every commit, so each test checks what the site received.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core import api
from hydra_aci.core.ports import PauseReply
from hydra_aci.core.schema import (Decision, FormFactor, IdentityMode, PauseAnswer, PauseRecord, RunStatus, site_key)

PLAN = json.loads((Path(__file__).parents[2] / "benchmarks" / "adapters" / "plans" / "js-sites.json")
                  .read_text(encoding="utf-8"))["form-gym-spin"]


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def gym(server: WorldServer, *variants: str) -> tuple[World, str, str, str]:
    """A fresh world, the gym's URL, the goal and the id of the class it names."""

    world = server.load(WorldConfig.from_dict({"variants": {"gym": list(variants)}}, seed=1))
    url = server.bases["gym"]
    goal = (f"Book me into the 07:30 spin class on Thursday 14 January 2027 at Flex Studio ({url}). "
            "My name is Nora Keller. Give me the booking reference.")
    spin = next(c["id"] for c in world.state["gym"]["classes"] if c["date"] == "2027-01-14" and c["time"] == "07:30")
    return world, url, goal, spin


class Answers:
    device = "test"

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.cards: list[PauseRecord] = []

    def attended(self) -> bool:
        return True

    async def present(self, record: PauseRecord) -> None:
        self.cards.append(record)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        return PauseReply(PauseAnswer(decision=self.decision, version_seen=self.cards[-1].version,
                                      device=self.device, at=datetime.now(timezone.utc)))

    async def withdraw(self, pause_id: str) -> None:
        return None

    async def notify(self, message: str) -> None:
        return None


@asynccontextmanager
async def hydra(url: str, store: Path, person: Any, screen: FormFactor = FormFactor.WIDE) -> AsyncIterator[api.Hydra]:
    async with api.Hydra(api.scripted_model(PLAN), store_path=store, allow=api.named_private_destination(url),
                         person=person, screen=screen) as core:
        core.egress.limiter = None  # one request a second would only slow a local fixture
        core.egress._interval = {mode: 0.0 for mode in IdentityMode}
        yield core


@pytest.mark.asyncio
async def test_a_button_booking_is_shown_pressed_once_and_repaired_on_a_redesigned_phone_page(
        server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, spin = gym(server)
    person = Answers(Decision.APPROVE)
    async with hydra(url, tmp_path / "store.db", person) as core:
        result = await core.run(goal, url)
    assert [(c.action, c.payload["class_id"], c.payload["name"]) for c in world.commits] == [
        ("gym.book", spin, "Nora Keller")]
    assert result.status is RunStatus.VERIFIED, [c.detail for c in result.causes]
    assert result.answer is not None
    assert [v.value for v in result.answer.values] == [world.state["gym"]["bookings"][0]["id"]]
    shown = {line.label: line.value for line in person.cards[-1].card.lines}
    assert shown["class time"] == "07:30" and shown["class date"] == "2027-01-14"
    assert shown["sends"] == {"class_id": spin, "name": "Nora Keller"}

    # Later, on a phone and after a redesign: the same words run the learned command with no model call.
    world, url, goal, spin = gym(server, "classes", "relabel", "reorder", "moved")
    async with hydra(url, tmp_path / "store.db", Answers(Decision.APPROVE), FormFactor.NARROW) as core:
        again = await core.run(goal, url)
        command = next(c for c in await core.store.capabilities_for_site(site_key(url)) if c.is_pressed)
    assert [(c.action, c.payload["class_id"]) for c in world.commits] == [("gym.book", spin)]
    assert again.status is RunStatus.VERIFIED and again.cost.model_calls == 0
    assert {entry.layout.form_factor for entry in command.layouts} == {FormFactor.WIDE, FormFactor.NARROW}


@pytest.mark.asyncio
async def test_a_declined_button_booking_sends_nothing(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, _ = gym(server)
    person = Answers(Decision.DECLINE)
    async with hydra(url, tmp_path / "store.db", person) as core:
        result = await core.run(goal, url)
    assert world.commits == [] and len(person.cards) == 1
    assert result.status is not RunStatus.VERIFIED
