"""Watches (task 16) with a fake clock: the schedule, gaps, what changed, and that nothing is written."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig
from hydra_aci.cli.commands import main
from hydra_aci.core import api, watch
from hydra_aci.core.safety.gate import ExpectedRequest, ReadRequest
from hydra_aci.core.store.sqlite import SqliteStore
from hydra_aci.core.surfaces.callers import pair
from hydra_aci.core.surfaces.gateway import Gateway, Refused
from hydra_aci.core.surfaces.mcp_server import CoreTools
from hydra_aci.core.testing.state import FakeClock

PLAN = 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available} copies available"'


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def test_intervals_and_the_gate() -> None:
    assert [watch.parse_every(t) for t in ("90s", "15m", "1h", "2d")] == [90, 900, 3600, 172800]
    for bad in ("5s", "often", "1w"):
        with pytest.raises(ValueError):
            watch.parse_every(bad)
    gate = watch.ReadOnlyGate()
    with pytest.raises(ValueError, match="never writes"):
        gate.expect("i1", [ExpectedRequest(method="POST", url_pattern="https://example.com/pay")])
    gate.expect("i2", [ReadRequest(method="POST", url_pattern="https://example.com/search")])


def test_only_changes_are_reported_and_a_partial_read_loses_nothing() -> None:
    old = {"a": [[1, "u"]], "b": [[2, "u"]], "list": [["x", "u"], ["y", "u"]]}
    new = {"a": [[1, "v"]], "b": [[3, "u"]], "list": [["y", "u"], ["z", "u"]], "c": [[4, "u"]]}
    changes, _ = watch.compare(old, new, complete=True)
    assert changes == {"added": [{"name": "list", "value": "z", "source": "u"},
                                 {"name": "c", "value": 4, "source": "u"}],
                       "changed": [{"name": "b", "was": 2, "value": 3, "source": "u"}],
                       "gone": [{"name": "list", "value": "x", "source": "u"}]}
    changes, kept = watch.compare(old, {"a": [[1, "u"]]}, complete=False)
    assert not any(changes.values()) and kept == old


@pytest.mark.asyncio
async def test_the_schedule_survives_a_restart_and_reports_missed_runs(tmp_path: Path) -> None:
    clock, path, seen = FakeClock(), tmp_path / "core.db", []

    async def read(_: Any) -> dict[str, Any]:
        seen.append(clock.monotonic())
        return {"status": "complete", "detail": "", "complete": True, "model_calls": 0,
                "values": {"price": [[len(seen), "https://example.com/"]]}}

    async with SqliteStore(path) as store:
        kept = await watch.add(store, clock.now(), "price", "example.com", "1h")
        first = await watch.run_watch(store, kept["id"], model=api.scripted_model(""), clock=clock, read=read)
        assert first and first["first"] and first["changes"] is None and first["gap"] is None
    clock.advance(3600 * 3 + 600)  # the machine was off; the runs at 1h and 2h never happened
    async with SqliteStore(path) as store:
        second = await watch.run_watch(store, kept["id"], model=api.scripted_model(""), clock=clock, read=read)
        assert second and second["gap"]["missed_runs"] == 2
        assert second["changes"]["changed"][0] == {"name": "price", "was": 1, "value": 2,
                                                   "source": "https://example.com/"}
        [listed] = await watch.listing(store)
        assert listed["runs"] == 2 and (await store.get_routine("watch:" + kept["id"]))["next_due"].startswith(
            "2027-01-12T17:00")  # the schedule keeps its hour

        class Stop(Exception):
            pass

        async def sleep(seconds: float) -> None:
            if len(seen) == 4:
                raise Stop
            clock.advance(seconds)

        with pytest.raises(Stop):
            await watch.run_due(store, model=api.scripted_model(""), clock=clock, report=lambda run: None,
                                read=read, sleep=sleep)
        assert seen[2:] == [3600 * 4, 3600 * 5]
        assert await watch.remove(store, kept["id"]) and not await watch.listing(store)
        assert not await store.list_records("watchrun:")


@pytest.mark.asyncio
async def test_a_goal_replays_with_no_model_call_and_a_collection_reports_a_new_price(
        server: WorldServer, tmp_path: Path) -> None:
    world, clock = server.load(WorldConfig(seed=3)), FakeClock()
    async with SqliteStore(tmp_path / "core.db") as store:
        library, rooms = server.bases["library"], server.bases["rooms"]
        goal = await watch.add(store, clock.now(), "How many copies of Dune are available?", library, "1h")
        goods = await watch.add(store, clock.now(), "rooms with name, price and capacity", rooms, "1h", collection=True)
        model = api.scripted_model(PLAN)
        first = await watch.run_watch(store, goal["id"], model=model, clock=clock)
        assert first and first["status"] == "verified" and first["model_calls"] == 1, first
        await watch.run_watch(store, goods["id"], model=model, clock=clock)
        next(iter(world.state["rooms"]["rooms"].values()))["rate"] = 4321
        world.state["library"]["books"]["dune"]["available"] = 77
        clock.advance(3600)
        again = await watch.run_watch(store, goal["id"], model=api.scripted_model(""), clock=clock)
        assert again and again["model_calls"] == 0 and again["status"] == "verified", again
        [changed] = again["changes"]["changed"]
        assert changed["value"] == 77 and changed["source"].startswith(library)
        found = await watch.run_watch(store, goods["id"], model=api.scripted_model(""), clock=clock)
        assert found and found["model_calls"] == 0 and [c["value"] for c in found["changes"]["changed"]] == [4321]


@pytest.mark.asyncio
async def test_a_rerun_that_would_write_stops_and_sends_nothing(server: WorldServer, tmp_path: Path) -> None:
    import json

    plans = Path(__file__).parents[2] / "benchmarks/adapters/plans/writes.json"
    world, url, clock = server.load(WorldConfig(seed=3)), server.bases["events"], FakeClock()
    before = json.dumps(world.state["events"], sort_keys=True, default=str)
    model = api.scripted_model(json.loads(plans.read_text(encoding="utf-8"))["pub-graphql-book"])
    async with SqliteStore(tmp_path / "core.db") as store:
        kept = await watch.add(store, clock.now(), f"Use TicketHall ({url}, GraphQL at {url}graphql) to buy 3 tickets for the cheapest jazz evening in "
                               "Zurich in February 2027 that has enough seats, for Nora Keller, nora.keller@example.test.", url, "1h")
        run = await watch.run_watch(store, kept["id"], model=model, clock=clock)
        assert run and run["status"] == "needs_confirmation" and "needs you" in run["detail"], run
    assert json.dumps(world.state["events"], sort_keys=True, default=str) == before


@pytest.mark.asyncio
async def test_a_caller_sees_and_removes_only_its_own_watches(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    async with SqliteStore(path) as store:
        mine = await watch.add(store, FakeClock().now(), "mine", "example.org", "1h")
        caller, _ = await pair(store, "agent", ["https://example.com"])
    gateway = Gateway(api.scripted_model(""), store_path=path)
    await gateway.open()
    try:
        tools = CoreTools(gateway)
        added = (await tools.call(caller, "hydra_watch_add", {
            "what": "titles", "target": "https://example.com/", "every": "1h"})).structured_content
        listed = (await tools.call(caller, "hydra_watch_list", {})).structured_content
        assert [w["id"] for w in listed["watches"]] == [added["id"]]
        with pytest.raises(Refused):
            await tools.call(caller, "hydra_watch_remove", {"id": mine["id"]})
        with pytest.raises(Refused):
            await tools.call(caller, "hydra_watch_add", {
                "what": "x", "target": "https://example.org/", "every": "1h"})
        await tools.call(caller, "hydra_watch_remove", {"id": added["id"]})
    finally:
        await gateway.close()


def test_the_command_line_runs_a_watch_once(server: WorldServer, tmp_path: Path,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    server.load(WorldConfig(seed=3))
    args = ["watch", "rooms with name, price and capacity", server.bases["rooms"], "--every", "1h", "--once", "--collect",
            "--store", str(tmp_path / "core.db")]
    assert main(args) == 0 and "first result" in capsys.readouterr().out
    assert main(args) == 0 and "nothing changed" in capsys.readouterr().out
