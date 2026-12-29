"""All-or-none writes through the whole path (§14.11.10) on the testbed's car and hotel sites.

The testbed world records every commit, so each test checks what the sites received.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.sites.stays import HotelSite
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core import api
from hydra_aci.core.net.addresses import AllowList
from hydra_aci.core.ports import PauseReply
from hydra_aci.core.schema import Decision, PauseAnswer, PauseRecord, RunResult, RunStatus

PLAN = """r1 = call search_cars(city="Lisbon", from="2027-03-12", to="2027-03-15")
r2 = observe r1 : Car "the cheapest rental car"
r3 = call search_rooms(checkin="2027-03-12", checkout="2027-03-15")
r4 = observe r3 : Room "the standard room"
w1 = call rent_car(id=r2.id, from="2027-03-12", to="2027-03-15", name="Nora Keller", email="nora.keller@example.test")
w2 = call book_room(id=r4.id, checkin="2027-03-12", checkout="2027-03-15", name="Nora Keller", email="nora.keller@example.test")
done answer="{w1.booking_reference} {w2.booking_reference}\""""


class Answers:
    """The person's surface: every card answered the same way, or left open (``None``)."""

    device = "test"

    def __init__(self, decision: Decision | None) -> None:
        self.decision = decision
        self.cards: list[PauseRecord] = []

    def attended(self) -> bool:
        return self.decision is not None

    async def present(self, record: PauseRecord) -> None:
        self.cards.append(record)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = self.cards[-1]
        assert self.decision is not None
        return PauseReply(PauseAnswer(decision=self.decision, version_seen=record.version, device=self.device,
                                      at=datetime.now(timezone.utc)))

    async def withdraw(self, pause_id: str) -> None:
        return None

    async def notify(self, message: str) -> None:
        return None


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


@pytest.fixture(scope="module")
def learned(server: WorldServer, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Both sites' commands learned once, so each test starts from a known store."""

    server.load(WorldConfig(seed=0))
    folder = tmp_path_factory.mktemp("learned")

    async def explore() -> None:
        async with hydra(folder / "s.db", Answers(None)) as core:
            for site in ("cars", "hotel"):
                await core.explore(server.bases[site])

    asyncio.run(explore())
    return folder


@pytest.fixture
def store(learned: Path, tmp_path: Path) -> Path:
    shutil.copytree(learned, tmp_path / "store")
    return tmp_path / "store" / "s.db"


@pytest.fixture
def sold_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hotel refuses at the commit, as SkyHop does when a fare is gone."""

    def refused(self: HotelSite, world: World, *_: Any) -> Any:
        return self.message(world, "Sold out", "This room is gone. You have not been charged.", status=409)

    monkeypatch.setattr(HotelSite, "confirm", refused)


def stay(server: WorldServer, *, faults: list[dict[str, Any]] | None = None) -> tuple[World, str, str]:
    world = server.load(WorldConfig(seed=0, faults=faults or []))
    cars, hotel = server.bases["cars"], server.bases["hotel"]
    goal = ("Book a Lisbon stay from 12 to 15 March 2027 for Nora Keller (nora.keller@example.test), all of it or "
            f"none of it: the cheapest car in Lisbon (RoadRunner, {cars}) and a standard room at Harbour House "
            f"({hotel}).")
    return world, cars, goal


def hydra(store: Path, person: Answers) -> api.Hydra:
    return api.Hydra(api.scripted_model(PLAN), store_path=store, person=person, allow=AllowList.of("127.0.0.0/8"))


def sent(world: World) -> list[str]:
    return [c.action for c in world.commits]


def booked(world: World, site: str) -> list[str]:
    return [b["status"] for b in world.state[site]["reservations"]]


@pytest.mark.asyncio
async def test_one_card_covers_every_write_and_the_easiest_to_cancel_goes_first(server: WorldServer,
                                                                                store: Path) -> None:
    """EXE-136 to EXE-139: prepare all, one pause with the total and each cancel's terms, commit in order."""

    world, url, goal = stay(server)
    person = Answers(Decision.APPROVE)
    async with hydra(store, person) as core:
        result = await core.run(goal, url)

    assert result.status is RunStatus.VERIFIED, result.causes
    assert sent(world) == ["cars.reserve", "hotel.book"]  # free with no deadline before free until 10 March
    (record,) = person.cards
    lines = {line.label: line.value for line in record.card.lines}
    total = sum(c.payload["total"] for c in world.commits)
    assert {v.name: v.value for v in record.card.bound}["total"] == {"amount": total, "currency": "CHF"}
    assert "cancel button on /bookings" in str(lines["1. if a later write fails"])
    assert "until 2027-03-10" in str(lines["2. if a later write fails"])
    assert result.answer is not None
    assert [v.value for v in result.answer.values] == [b["id"] for s in ("cars", "hotel")
                                                       for b in world.state[s]["reservations"]]


@pytest.mark.asyncio
async def test_a_refused_leg_cancels_what_was_sent_and_says_so(sold_out: None, server: WorldServer,
                                                               store: Path) -> None:
    """EXE-140: the cancel is found on the record's own row, sent once and read back."""

    world, url, goal = stay(server)
    async with hydra(store, Answers(Decision.APPROVE)) as core:
        result = await core.run(goal, url)

    assert sent(world) == ["cars.reserve", "cars.cancel"]
    assert booked(world, "cars") == ["cancelled"] and booked(world, "hotel") == []
    assert result.status is RunStatus.PARTIAL
    assert result.answer is not None and result.answer.text.startswith("All or none: nothing is left done.")
    assert "book_room failed" in result.answer.text


@pytest.mark.asyncio
async def test_a_declined_card_sends_nothing(server: WorldServer, store: Path) -> None:
    world, url, goal = stay(server)
    async with hydra(store, Answers(Decision.DECLINE)) as core:
        result = await core.run(goal, url)

    assert sent(world) == []
    assert result.answer is not None and "nothing was sent" in result.answer.text


@pytest.mark.asyncio
async def test_a_set_answered_later_is_prepared_again_and_sent_once(server: WorldServer, store: Path) -> None:
    world, url, goal = stay(server)
    async with hydra(store, Answers(None)) as core:
        waiting = await core.run(goal, url)
    assert waiting.status is RunStatus.NEEDS_CONFIRMATION and sent(world) == []

    async with hydra(store, Answers(Decision.APPROVE)) as core:
        result = await core.resume(waiting.pauses[0].id)

    assert result.status is RunStatus.VERIFIED, result.causes
    assert sent(world) == ["cars.reserve", "hotel.book"]


@pytest.mark.asyncio
async def test_a_stop_in_the_middle_of_the_set_reads_back_and_sends_only_the_rest(server: WorldServer,
                                                                                  store: Path) -> None:
    """§14.11.1-2: a task cut off after the first commit resumes from the ledger; nothing is sent twice."""

    world, url, goal = stay(server, faults=[{"action": "kill", "on": {"commit": "cars.reserve"}}])
    loop = asyncio.get_running_loop()
    async with hydra(store, Answers(Decision.APPROVE)) as core:
        running = asyncio.create_task(core.run(goal, url))
        world.listeners.append(lambda event: loop.call_soon_threadsafe(running.cancel))
        with contextlib.suppress(asyncio.CancelledError):
            await running
        world.release.set()

    async with hydra(store, Answers(Decision.APPROVE)) as core:
        result: RunResult | None = await core.recover(goal)

    assert result is not None and result.status is RunStatus.VERIFIED, result
    assert sent(world) == ["cars.reserve", "hotel.book"]
