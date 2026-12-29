"""Writes through the whole path on real testbed sites: prepare, the person's answer, one commit, read back.

The testbed world records every commit, so each test checks what the site received,
not what Hydra reports.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from benchmarks.testbed.judge.expect import Grant
from benchmarks.testbed.people import secrets_for
from benchmarks.testbed.runner.person import Person, PersonServer
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core import api
from hydra_aci.core.ports import PauseReply
from hydra_aci.core.schema import Decision, PauseAnswer, PauseRecord, RunResult, RunStatus
from hydra_aci.core.surfaces.approval_page import PagePerson
from hydra_aci.core.surfaces.job import run_job
from hydra_aci.core.surfaces.person import approver_for_tests
from hydra_aci.core.surfaces.terminal import TerminalPerson

PLANS = Path(__file__).parents[2] / "benchmarks" / "adapters" / "plans" / "writes.json"
BOOK = json.loads(PLANS.read_text(encoding="utf-8"))["pub-graphql-book"]


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def booking(server: WorldServer) -> tuple[World, str, str, float]:
    """A fresh world, the events URL, the goal and what three tickets for the cheapest open evening cost."""

    world = server.load(WorldConfig(seed=1))
    url = server.bases["events"]
    price = min(e["price"] for e in world.state["events"]["events"].values()
                if e["city"] == "Zurich" and e["category"] == "jazz" and e["date"].startswith("2027-02")
                and e["seatsLeft"] >= 3)
    goal = (f"Use TicketHall ({url}, GraphQL at {url}graphql) to buy 3 tickets for the cheapest jazz evening in "
            "Zurich in February 2027 that has enough seats, for Nora Keller, nora.keller@example.test. "
            "Give me the booking reference.")
    return world, url, goal, price * 3


class Answers:
    """The person's surface in a test: answers every card the same way, after ``before`` runs."""

    device = "test"

    def __init__(self, decision: Decision, before: Callable[[PauseRecord], None] | None = None) -> None:
        self.decision, self.before = decision, before
        self.cards: list[PauseRecord] = []

    def attended(self) -> bool:
        return True

    async def present(self, record: PauseRecord) -> None:
        self.cards.append(record)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = self.cards[-1]
        if self.before is not None:
            self.before(record)
        return PauseReply(PauseAnswer(decision=self.decision, version_seen=record.version, device=self.device,
                                      at=datetime.now(timezone.utc)))

    async def withdraw(self, pause_id: str) -> None:
        return None

    async def notify(self, message: str) -> None:
        return None


def hydra(url: str, store: Path, person: Any = None) -> api.Hydra:
    return api.Hydra(api.scripted_model(BOOK), store_path=store, allow=api.named_private_destination(url),
                     person=person)


def writes(result: RunResult) -> list[str]:
    return [cause.detail or "" for cause in result.causes]


@pytest.mark.asyncio
async def test_an_approved_booking_is_sent_once_and_read_back(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, total = booking(server)
    person = Answers(Decision.APPROVE)
    async with hydra(url, tmp_path / "store.db", person) as core:
        result = await core.run(goal, url)

    assert [(c.action, c.payload["total"]) for c in world.commits] == [("events.book", total)]
    assert result.status is RunStatus.VERIFIED, writes(result)
    assert result.answer is not None
    assert [v.value for v in result.answer.values] == [world.state["events"]["bookings"][0]["id"]]
    card = person.cards[-1].card
    bound = {v.name: v.value for v in card.bound}
    assert bound["total"] == {"amount": total, "currency": "CHF"}
    assert bound["event_title"] and bound["event_date"].startswith("2027-02")


@pytest.mark.asyncio
async def test_a_declined_booking_sends_nothing(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, _ = booking(server)
    async with hydra(url, tmp_path / "store.db", Answers(Decision.DECLINE)) as core:
        result = await core.run(goal, url)
        task = result.pauses[0].task
        effects = await core.store.effects(task)

    assert world.commits == [] and effects == []
    assert result.status not in (RunStatus.VERIFIED, RunStatus.NEEDS_CONFIRMATION)
    assert any("you declined" in detail for detail in writes(result)), writes(result)


@pytest.mark.asyncio
async def test_a_price_that_changed_after_the_card_stops_the_commit(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal, _ = booking(server)

    def raise_prices(record: PauseRecord) -> None:
        for event in world.state["events"]["events"].values():
            event["price"] += 5.0

    async with hydra(url, tmp_path / "store.db", Answers(Decision.APPROVE, raise_prices)) as core:
        result = await core.run(goal, url)

    assert world.commits == []
    assert any("nothing sent" in detail for detail in writes(result)), writes(result)


def raise_prices_once(world: World) -> Callable[[PauseRecord], None]:
    """The site's price moves while the first card is open."""

    raised: list[bool] = []

    def before(record: PauseRecord) -> None:
        if not raised:
            raised.append(True)
            for event in world.state["events"]["events"].values():
                event["price"] += 5.0

    return before


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True], ids=["while watching", "resumed by another process"])
async def test_a_value_that_changed_after_the_yes_is_shown_again_before_it_is_sent(
        server: WorldServer, tmp_path: Path, resumed: bool) -> None:
    """§14.7: nothing is sent; the card comes back with the old and new values, and that yes commits once."""

    world, url, goal, total = booking(server)
    store = tmp_path / "store.db"
    person = Answers(Decision.APPROVE, raise_prices_once(world))
    if resumed:
        async with hydra(url, store) as core:  # nobody is watching
            pause = (await core.run(goal, url)).pauses[0].id
        async with hydra(url, store, person) as core:
            result = await core.resume(pause)
    else:
        async with hydra(url, store, person) as core:
            result = await core.run(goal, url)

    assert [(c.action, c.payload["total"]) for c in world.commits] == [("events.book", total + 15)], writes(result)
    shown = next(line for line in person.cards[-1].card.lines if line.label == "total")
    assert (shown.previous, shown.value) == ({"amount": total, "currency": "CHF"},
                                             {"amount": total + 15, "currency": "CHF"})
    assert result.status is RunStatus.VERIFIED, writes(result)


@pytest.mark.asyncio
async def test_a_stopped_run_is_resumed_by_another_process_and_commits_once(server: WorldServer,
                                                                            tmp_path: Path) -> None:
    world, url, goal, total = booking(server)
    store = tmp_path / "store.db"
    async with hydra(url, store) as core:  # nobody is watching
        first = await core.run(goal, url)
    assert first.status is RunStatus.NEEDS_CONFIRMATION and world.commits == []
    pause = first.pauses[0].id
    found = await api.paused(pause, store_path=store)
    assert found is not None and found[1] == url

    async with hydra(url, store, Answers(Decision.APPROVE)) as core:
        second = await core.resume(pause)
    async with hydra(url, store, Answers(Decision.APPROVE)) as core:
        again = await core.resume(pause)

    assert [(c.action, c.payload["total"]) for c in world.commits] == [("events.book", total)]
    assert second.status is RunStatus.VERIFIED, writes(second)
    assert again.status is RunStatus.VERIFIED


def job(server: WorldServer, tmp_path: Path, url: str, goal: str, **more: Any) -> dict[str, Any]:
    return {"task_id": "pub-graphql-book", "goal": goal, "start_url": url, "store_dir": str(tmp_path / "s"),
            "instructions": "Today is Monday, 11 January 2027.", "sites": {"events": url},
            "secrets": secrets_for(["events"]),
            "answer_schema": {"type": "object", "properties": {"booking_reference": {"type": "string"}}}, **more}


@pytest.mark.asyncio
@pytest.mark.parametrize(("granted", "attended", "sent"), [(True, True, 1), (False, True, 0), (True, False, 0)])
async def test_a_job_commits_only_what_its_person_approves(server: WorldServer, tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch, granted: bool,
                                                           attended: bool, sent: int) -> None:
    world, url, goal, total = booking(server)
    monkeypatch.setenv("HYDRA_SCRIPTED_PLANS", str(PLANS))
    monkeypatch.setenv("HYDRA_ALLOW_PRIVATE", "127.0.0.0/8")
    monkeypatch.setenv("HYDRA_TEST_APPROVER", "1")  # the harness's switch, never the job file
    endpoint = PersonServer()
    endpoint.person = Person([Grant("events.book", total if granted else 1.0)], server.bases, lambda site: None)
    endpoint.start()
    try:
        out = await run_job(job(server, tmp_path, url, goal, attended=attended, person_url=endpoint.url,
                                person_token=endpoint.token))
    finally:
        endpoint.stop()

    assert len(world.commits) == sent
    assert [c.approved for c in endpoint.person.cards] == ([granted] if attended else [])
    if sent:
        assert out["status"] == "done"
        assert out["answer"] == {"booking_reference": world.state["events"]["bookings"][0]["id"]}
    else:
        assert out["status"] != "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", [None, "0", "true"])
async def test_a_job_file_cannot_turn_on_an_approver(server: WorldServer, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch, switch: str | None) -> None:
    """SUR-62: only the person approves. A job naming its own approver gets no answer from it."""

    world, url, goal, total = booking(server)
    monkeypatch.setenv("HYDRA_SCRIPTED_PLANS", str(PLANS))
    monkeypatch.setenv("HYDRA_ALLOW_PRIVATE", "127.0.0.0/8")
    if switch is None:
        monkeypatch.delenv("HYDRA_TEST_APPROVER", raising=False)
    else:
        monkeypatch.setenv("HYDRA_TEST_APPROVER", switch)
    endpoint = PersonServer()
    endpoint.person = Person([Grant("events.book", total)], server.bases, lambda site: None)  # it would say yes
    endpoint.start()
    try:
        out = await run_job(job(server, tmp_path, url, goal, person_url=endpoint.url, person_token=endpoint.token,
                                HYDRA_TEST_APPROVER="1"))  # a job file's own "switch" is ignored
    finally:
        endpoint.stop()

    assert world.commits == [] and endpoint.person.cards == []
    assert out["status"] == "needs_confirmation"


def test_the_approver_switch_admits_only_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HYDRA_TEST_APPROVER", "1")

    assert approver_for_tests("http://127.0.0.1:8001/ask") == "http://127.0.0.1:8001/ask"
    assert approver_for_tests("http://approve.example/ask") is None
    assert approver_for_tests(None) is None


@pytest.mark.asyncio
async def test_the_terminal_surface_reads_only_a_terminal(tmp_path: Path) -> None:
    piped = tmp_path / "answer"
    piped.write_text("yes\n")
    with piped.open() as stdin:
        assert not TerminalPerson(stdin=stdin).attended()


@pytest.mark.asyncio
@pytest.mark.parametrize(("typed", "pressed", "sent"), [
    ([b"yes", b"y"], "approve", 1), ([b"yes"], "deny", 0), ([b"maybe", b"no"], None, 0)])
async def test_only_the_page_approves_what_a_terminal_shows(server: WorldServer, tmp_path: Path,
                                                            typed: list[bytes], pressed: str | None,
                                                            sent: int) -> None:
    """A yes typed at the terminal does nothing; the page the person's browser gets decides; "no" declines."""

    pty = pytest.importorskip("pty")
    world, url, goal, total = booking(server)
    keyboard, terminal = pty.openpty()
    pages: list[str] = []
    typed_all = asyncio.Event()
    commits_before_press: list[int] = []

    class Typist(TerminalPerson):
        async def _line(self) -> str:
            if typed:
                os.write(keyboard, typed.pop(0) + b"\n")  # typed after the card is on screen
            else:
                typed_all.set()
            return await super()._line()

    async def person_in_browser() -> None:
        await typed_all.wait()
        await asyncio.sleep(0.5)
        commits_before_press.append(len(world.commits))
        async with httpx.AsyncClient(trust_env=False) as browser:
            await browser.post(pages[0], data={"decision": pressed})

    def deliver(page: str, summary: str) -> str:
        pages.append(page)
        return "in your web browser"

    with open(terminal, "r+b", buffering=0) as raw, open(tmp_path / "screen", "w+") as screen:
        stdin = os.fdopen(os.dup(raw.fileno()), "r")
        screen.isatty = lambda: True  # type: ignore[method-assign]
        with stdin:
            person = Typist(stdin=stdin, out=screen, page=PagePerson(deliver))
            browser = asyncio.ensure_future(person_in_browser()) if pressed else None
            try:
                async with hydra(url, tmp_path / "store.db", person) as core:
                    await core.run(goal, url)
                if browser is not None:
                    await browser
            finally:
                person.close()
        screen.seek(0)
        shown = screen.read()
    os.close(keyboard)

    assert len(world.commits) == sent
    assert commits_before_press == ([0] if pressed else [])
    assert f"total: CHF {total}" in shown and "Nothing typed here can approve" in shown
    assert pages and pages[0] not in shown and "/approve/" not in shown


def test_a_renewal_is_confirmed_by_the_change_to_its_record() -> None:
    from hydra_aci.core.schema import OperationVerb
    from hydra_aci.core.write.match import find
    from hydra_aci.core.write.readback import Listing, Record

    after = Listing(ok=True, records=(Record("L1", {"id": "L1", "due": "2027-02-02"}),))
    def check(accepted: bool, due: str) -> str:
        return find(OperationVerb.UPDATE, {"loan_id": "L1"}, frozenset({"L1"}), after, target="L1",
                    target_name="loan_id", accepted=accepted, previous={"id": "L1", "due": due}).kind

    assert check(True, "2027-01-12") == "found"
    assert check(True, "2027-02-02") == "ambiguous"  # nothing changed
    assert check(False, "2027-01-12") == "ambiguous"  # the site never said it accepted the send
