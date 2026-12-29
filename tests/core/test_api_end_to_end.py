"""The whole path on a real HTTP site: discover, plan once, execute, answer with evidence.

The testbed's library publishes OpenAPI. Its world records every commit, so these
tests also prove that a plan asking for a write sends nothing without the person.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core import api
from hydra_aci.core.ports import RunOptions
from hydra_aci.core.schema import DescriptorState, RunStatus
from hydra_aci.core.store.sqlite import SqliteStore
from hydra_aci.core.surfaces.answer import typed_answer
from hydra_aci.core.surfaces.job import run_job
from hydra_aci.core.testing import FakeModelProvider


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def library(server: WorldServer) -> tuple[World, str]:
    return server.load(WorldConfig(seed=3)), server.bases["library"]


async def run(server: WorldServer, tmp_path: Path, plan: str, goal: str):  # type: ignore[no-untyped-def]
    world, url = library(server)
    async with api.Hydra(api.scripted_model(plan), store_path=tmp_path / "store.db",
                         allow=api.named_private_destination(url)) as hydra:
        result = await hydra.run(goal.format(url=url), url)
        evidence = [await hydra.store.get_evidence(v.evidence) for v in result.answer.values] if result.answer else []
    return world, result, evidence


@pytest.mark.asyncio
async def test_a_read_goal_is_verified_and_every_value_cites_the_response(server: WorldServer, tmp_path: Path) -> None:
    world, result, evidence = await run(
        server, tmp_path, 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available} copies available"',
        "How many copies of Dune are available right now at the city library ({url})?")

    assert result.status is RunStatus.VERIFIED
    assert result.answer is not None
    assert [v.value for v in result.answer.values] == [world.state["library"]["books"]["dune"]["available"]]
    assert evidence[0] is not None and evidence[0].source.url is not None
    assert evidence[0].source.url.endswith("/api/books/dune")
    assert result.cost.model_calls == 1


@pytest.mark.asyncio
async def test_a_plan_path_can_use_the_list_name_the_site_uses(server: WorldServer, tmp_path: Path) -> None:
    world, result, _ = await run(
        server, tmp_path, 'r1 = call searchBooks(q="Dune")\ndone answer="{r1.books[0].available}"',
        "How many copies of Dune are available right now at the city library ({url})?")

    assert result.status is RunStatus.VERIFIED
    assert result.answer is not None
    assert [v.value for v in result.answer.values] == [world.state["library"]["books"]["dune"]["available"]]


@pytest.mark.asyncio
async def test_a_planned_write_is_never_sent_without_the_person(server: WorldServer, tmp_path: Path) -> None:
    world, result, _ = await run(server, tmp_path, 'call placeHold(book_id="dune")',
                                 "Place a hold on Dune at the city library ({url}).")

    assert world.commits == []
    assert result.status is not RunStatus.VERIFIED


@pytest.mark.asyncio
async def test_the_same_goal_again_runs_its_routine_without_the_model(server: WorldServer, tmp_path: Path) -> None:
    plan = 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available} copies available"'
    goal = "How many copies of Dune are available right now at the city library ({url})?"
    _, first, _ = await run(server, tmp_path, plan, goal)
    world, url = library(server)
    world.state["library"]["books"]["dune"]["available"] += 1  # the answer must be read again, not remembered

    async with api.Hydra(api.scripted_model("not a plan"), store_path=tmp_path / "store.db",
                         allow=api.named_private_destination(url)) as hydra:
        second = await hydra.run(goal.format(url=url), url)

    assert first.cost.model_calls == 1 and second.cost.model_calls == 0
    assert second.status is RunStatus.VERIFIED, second.causes
    assert second.answer is not None
    assert [v.value for v in second.answer.values] == [world.state["library"]["books"]["dune"]["available"]]


@pytest.mark.asyncio
async def test_a_secret_typed_in_a_goal_reaches_neither_the_model_nor_the_store(server: WorldServer,
                                                                              tmp_path: Path) -> None:
    """SAF-94: moved to the vault before the store or the model sees it."""

    _, url = library(server)
    plan = 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available} copies"'
    model = FakeModelProvider(plans=[plan, plan])
    # An 8-digit PIN: four digits turn up by chance in the random digests the model is sent.
    goal = (f"Sign in with password: s3cr3t!xy (PIN 90421735) and tell me how many copies of Dune are "
            f"available at the city library ({url})?")

    async with api.Hydra(model, store_path=tmp_path / "store.db",
                         allow=api.named_private_destination(url)) as hydra:
        await hydra.run(goal, url)

    sent = repr(model.calls)
    stored = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert model.calls and "secret:goal_" in sent
    for secret in ("s3cr3t!xy", "90421735"):
        assert secret not in sent
        assert secret.encode() not in stored


@pytest.mark.asyncio
async def test_the_kernel_renews_leases_while_hydra_is_open(server: WorldServer, tmp_path: Path) -> None:
    """EVL-62/64: without upkeep a long write lease expires and the reaper never runs."""

    _, url = library(server)
    async with api.Hydra(api.scripted_model(""), store_path=tmp_path / "s.db",
                         allow=api.named_private_destination(url)) as hydra:
        assert hydra._upkeep is not None
        stop, task = hydra._upkeep
        assert not stop.is_set() and not task.done()
    assert task.done() and task.exception() is None


@pytest.mark.asyncio
async def test_a_planned_answer_older_than_the_task_allows_is_read_again(server: WorldServer, tmp_path: Path) -> None:
    """EVL-60: the answer renames values; the return pass must still find how each was read."""

    _, url = library(server)
    plan = 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available} copies"'
    goal = f"How many copies of Dune are available right now at the city library ({url})?"
    async with api.Hydra(api.scripted_model(plan), store_path=tmp_path / "s.db",
                         allow=api.named_private_destination(url)) as hydra:
        result = await hydra.run(goal, url, RunOptions(max_age_s=0.000001))

    assert result.cost.re_reads >= 1
    assert result.answer is not None and result.answer.values[0].name == "r1.available"


def test_only_the_typed_loopback_address_is_opened() -> None:
    assert api.named_private_destination("http://127.0.0.1:8080/x").endpoints == {("127.0.0.1", 8080)}
    assert api.named_private_destination("http://localhost/").endpoints == {("localhost", 80)}
    assert api.named_private_destination("https://example.com/") == api.AllowList()
    assert api.named_private_destination("http://internal.corp/") == api.AllowList()  # a name is never opened


@pytest.mark.asyncio
async def test_a_job_answers_in_the_callers_schema(server: WorldServer, tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    world, url = library(server)
    plans = tmp_path / "plans.json"
    plans.write_text('{"t1": "r1 = call getBook(book_id=\\"dune\\")\\ndone answer=\\"{r1.available}\\""}')
    monkeypatch.setenv("HYDRA_SCRIPTED_PLANS", str(plans))
    monkeypatch.setenv("HYDRA_ALLOW_PRIVATE", "127.0.0.0/8")

    out = await run_job({
        "task_id": "t1", "goal": f"How many copies of Dune are available right now at the library ({url})?",
        "instructions": "Today is Monday, 11 January 2027.", "start_url": url, "store_dir": str(tmp_path / "s"),
        "answer_schema": {"type": "object", "properties": {"available": {"type": "number"}}}})

    assert out["status"] == "done"
    assert out["answer"] == {"available": world.state["library"]["books"]["dune"]["available"]}
    assert out["self_reported"]["model_calls"] == 1


def test_an_answer_field_without_a_matching_value_is_left_out() -> None:
    from hydra_aci.core.testing.factories import make_timed

    values = [make_timed("books[0].title", "Dune"), make_timed("books[0].available", 2)]
    schema = {"properties": {"title": {"type": "string"}, "available": {"type": "number"},
                             "due_date": {"type": "string"}}}

    assert typed_answer(values, schema) == {"title": "Dune", "available": 2}


def test_list_answers_keep_one_record_per_row_in_order() -> None:
    from hydra_aci.core.testing.factories import make_timed

    values = [make_timed("flights[0].flight_number", "SH1"), make_timed("flights[0].price", 90),
              make_timed("flights[1].flight_number", "SH2"), make_timed("flights[1].price", 120)]
    schema = {"properties": {"flights": {"type": "array", "items": {"type": "object", "properties": {
        "flight_number": {"type": "string"}, "price_chf": {"type": "number"}}}}}}

    assert typed_answer(values, schema) == {"flights": [{"flight_number": "SH1", "price_chf": 90},
                                                        {"flight_number": "SH2", "price_chf": 120}]}
    titles = [make_timed("books[0].title", "A"), make_timed("books[1].title", "B")]
    assert typed_answer(titles, {"properties": {"titles": {"type": "array", "items": {"type": "string"}}}}) == {
        "titles": ["A", "B"]}
    hours = [make_timed("r1.free_hours", [9, 10])]
    assert typed_answer(hours, {"properties": {"free_hours": {"type": "array", "items": {"type": "number"}}}}) == {
        "free_hours": [9, 10]}
    read = [make_timed("items.entries[0].item", "book the room"), make_timed("items.entries[1].item", "send it")]
    assert typed_answer(read, {"properties": {"actions": {"type": "array", "items": {"type": "string"}}}}) == {
        "actions": ["book the room", "send it"]}


@pytest.mark.asyncio
async def test_an_unattended_job_never_signs_in(server: WorldServer, tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    from benchmarks.testbed.people import secrets_for

    world, url = library(server)
    plans = tmp_path / "plans.json"
    plans.write_text('{"t": "r1 = call listLoans()\\ndone answer=\\"{r1}\\""}')
    monkeypatch.setenv("HYDRA_SCRIPTED_PLANS", str(plans))
    monkeypatch.setenv("HYDRA_ALLOW_PRIVATE", "127.0.0.0/8")

    out = await run_job({"task_id": "t", "goal": f"List my current loans at the library ({url}).", "start_url": url,
                         "instructions": "Today is Monday, 11 January 2027.", "store_dir": str(tmp_path / "s"),
                         "sites": {"library": url}, "secrets": secrets_for(["library"]), "attended": False,
                         "answer_schema": {"type": "object", "properties": {"loans": {"type": "array"}}}})

    assert out["status"] == "needs_auth"
    assert not world.sessions.get("library")  # nobody signed in


@pytest.mark.asyncio
async def test_a_second_run_reuses_the_validated_command_without_discovery(server: WorldServer, tmp_path: Path) -> None:
    _, url = library(server)
    plan = 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available}"'
    goal = f"How many copies of Dune are available right now at the city library ({url})?"
    results = []
    for _ in range(2):
        async with api.Hydra(api.scripted_model(plan), store_path=tmp_path / "s.db",
                             allow=api.named_private_destination(url)) as hydra:
            results.append((await hydra.run(goal, url), hydra.timings.requests))
    book = await _command(tmp_path / "s.db", "getBook")

    assert [r.status for r, _ in results] == [RunStatus.VERIFIED, RunStatus.VERIFIED]
    assert results[1][1] < results[0][1]  # the warm run sends only what the answer needs
    assert book.validation.state is DescriptorState.VALIDATED


async def _command(path: Path, name: str):  # type: ignore[no-untyped-def]
    store = SqliteStore(path)
    try:
        for site in await store.sites():
            for command in await store.capabilities_for_site(site):
                if command.name == name:
                    return command
        raise AssertionError(f"no command {name}")
    finally:
        await store.close()


def test_a_unit_in_the_schema_name_need_not_be_in_the_field_name() -> None:
    from hydra_aci.core.testing.factories import make_timed

    values = [make_timed("r1.balance_due", 54), make_timed("r1.due_date", "2027-01-20")]
    schema = {"properties": {"balance_chf": {"type": "number"}, "due_date": {"type": "string"}}}

    assert typed_answer(values, schema) == {"balance_chf": 54, "due_date": "2027-01-20"}


def test_a_things_name_answers_the_one_text_field() -> None:
    from hydra_aci.core.testing.factories import make_timed

    values = [make_timed("r1.items[0].name", "Cast Iron Skillet"), make_timed("r1.items[0].rating", 4.6)]

    assert typed_answer(values, {"properties": {"product": {"type": "string"}}}) == {"product": "Cast Iron Skillet"}
