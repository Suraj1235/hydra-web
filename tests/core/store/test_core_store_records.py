"""Every store port keeps what it is given and answers as the port describes."""

from __future__ import annotations

import inspect
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from hydra_aci.core import ports
from hydra_aci.core import schema as s
from hydra_aci.core.store import SqliteStore, records
from hydra_aci.core.testing import START, FakeClock, make_capability, make_evidence, make_key, make_timed


def _members(protocol: type) -> set[str]:
    names: set[str] = set()
    for klass in protocol.__mro__:
        if klass not in (object, ports.Protocol):
            names |= {n for n, v in vars(klass).items() if not n.startswith("_") and inspect.isfunction(v)}
    return names


def test_the_store_offers_every_port_method_with_its_parameters() -> None:
    """Extra parameters are allowed only as keywords with defaults, so the port's calls still work."""

    for name in _members(ports.Store):
        declared = inspect.signature(getattr(ports.Store, name)).parameters
        real = getattr(SqliteStore, name)
        assert inspect.iscoroutinefunction(real), name
        given = inspect.signature(real).parameters
        assert list(given)[: len(declared)] == list(declared), name
        for extra in list(given)[len(declared):]:
            assert given[extra].default is not inspect.Parameter.empty, f"{name}({extra})"


@pytest.mark.asyncio
async def test_a_command_record_is_checked_once_however_often_the_site_is_listed(
        store: SqliteStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Registering a site's commands lists them once per command: 200 of them took minutes to check again."""

    checked: list[str] = []
    load = records.load_capability

    def counted(codec, stored: str, *, now):  # type: ignore[no-untyped-def]
        checked.append(stored)
        return load(codec, stored, now=now)

    monkeypatch.setattr(records, "load_capability", counted)
    command = make_capability()
    await store.put_capability(command)
    for _ in range(3):
        assert await store.capabilities_for_site("flights.example") == [command]
    assert len(checked) == 1
    renamed = command.evolve(name="find-flights")
    await store.put_capability(renamed)  # changed text is checked again
    assert await store.capabilities_for_site("flights.example") == [renamed]
    assert len(checked) == 2


@pytest.mark.asyncio
async def test_commands_are_found_by_id_name_class_and_live_alias(store: SqliteStore, clock: FakeClock) -> None:
    """LRN-01; SCH-45: renamed commands answer to their old name for 90 days only."""

    command = make_capability()
    other = make_capability(key=make_key(entity="Hotel", site="hotels.example"))
    await store.put_capability(command)
    await store.put_capability(other)

    assert await store.get_capability(command.id) == command
    assert await store.find_command("flights.example", "search-flights") == command
    assert await store.capabilities_for_site("flights.example") == [command]
    assert await store.capabilities_of_class(command.op_class) == [command]
    assert await store.sites() == ["flights.example", "hotels.example"]

    renamed = command.evolve(name="find-flights", provenance=command.provenance.evolve(aliases=(
        s.Alias(kind="name", old="search-flights", new="find-flights", expires=START + timedelta(days=90)),)))
    await store.put_capability(renamed)
    assert await store.find_command("flights.example", "search-flights") == renamed
    clock.advance(timedelta(days=91).total_seconds())
    assert await store.find_command("flights.example", "search-flights") is None
    assert await store.find_command("flights.example", "find-flights") == renamed


@pytest.mark.asyncio
async def test_merged_ids_follow_their_alias_and_cycles_are_refused(store: SqliteStore) -> None:
    """SCH-39: a merged command takes over the ids it replaced."""

    old = make_capability(key=make_key(entity="Flight", side_effect=s.SideEffect.READ,
                                       distinguishing_input="airline"))
    new = make_capability()
    await store.put_capability(old)
    await store.put_capability(new)
    await store.alias_capability(old.id, new.id)

    assert await store.get_capability(old.id) == new
    assert await store.capabilities_for_site("flights.example") == [new]
    assert await store.capability_versions(old.id) == [new]
    with pytest.raises(ValueError, match="cycle"):
        await store.alias_capability(new.id, old.id)
    await store.delete_capability(new.id)
    assert await store.get_capability(new.id) is None and await store.get_capability(old.id) is None


@pytest.mark.asyncio
async def test_health_updates_do_not_push_out_the_versions_a_rollback_needs(store: SqliteStore) -> None:
    """LRN-58: up to 50 previous definitions; counts and health change in place."""

    command = make_capability()
    await store.put_capability(command)
    used = command
    for _ in range(60):
        used = used.evolve(validation=used.validation.record_use(s.Outcome.VERIFIED, START))
        await store.put_capability(used)
    assert await store.capability_versions(command.id) == [used]

    for index in range(55):
        await store.put_capability(used.evolve(description=f"repair {index}"))
    versions = await store.capability_versions(command.id)
    assert len(versions) == 1 + s.constants.VERSIONS_PER_DESCRIPTOR
    assert versions[-1].description == "repair 54" and versions[0].description == "repair 4"


@pytest.mark.asyncio
async def test_retired_commands_are_kept_but_not_listed(store: SqliteStore, clock: FakeClock) -> None:
    """LRN-90: drift retires a command, not age; a retired one is never offered."""

    command = make_capability(state=s.DescriptorState.CANDIDATE).evolve(
        validation=s.ValidationRecord(rejected_repairs=s.constants.RETIRE_REJECTED_REPAIRS))
    await store.put_capability(command)
    assert await store.capabilities_for_site("flights.example") == []
    assert await store.capabilities_for_site("flights.example", include_retired=True) == [command]


@pytest.mark.asyncio
async def test_the_first_admitted_field_mapping_stays_pinned(store: SqliteStore) -> None:
    """SCH-38."""

    assert await store.pinned_name("x.example", "Flying from") is None
    assert await store.pin_name("x.example", "Flying from", "origin") == "origin"
    assert await store.pin_name("x.example", "Flying from", "city") == "origin"
    assert await store.pinned_name("x.example", "Flying from") == "origin"


@pytest.mark.asyncio
async def test_profiles_tasks_nodes_results_and_checkpoints_round_trip(store: SqliteStore) -> None:
    """LRN-78, EXE-123: each record reads back exactly as it was written."""

    profile = s.SiteProfile(site="x.example", last_explored=START,
                            rate=s.RateObservation(requests_per_second=0.5))
    await store.put_profile(profile)
    assert await store.get_profile("x.example") == profile and await store.get_profile("y.example") is None

    task = s.TaskRecord(id="t1", goal="find flights", created_at=START, updated_at=START)
    await store.put_task(task)
    assert await store.get_task("t1") == task and await store.get_task("t2") is None
    first = s.TaskNode(id="n1", goal="search", inputs={"origin": s.GoalValue(value="ZRH", source="goal")})
    second = s.TaskNode(id="n2", goal="compare")
    await store.put_node("t1", first)
    await store.put_node("t1", second)
    await store.put_node("t1", first.evolve(goal="search again"))
    assert [n.id for n in await store.task_nodes("t1")] == ["n1", "n2"]
    assert (await store.get_node("n1")).goal == "search again"
    with pytest.raises(ValueError, match="another task"):
        await store.put_node("t2", second)

    key = make_key(side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CREATE, entity="Booking")
    done = s.EffectEntry(site="flights.example", intent_id="i1", operation=key, at=START,
                         state=s.EffectState.CONFIRMED, read_back="ev_9", cannot_undo=True)
    checkpoint = s.Checkpoint(task="t1", node="n1", step=3, at=START, pointer="ops[2]", effects=(done,))
    await store.save_checkpoint(checkpoint)
    await store.save_checkpoint(checkpoint.evolve(node="n2", step=1))
    await store.save_checkpoint(checkpoint.evolve(step=4))
    latest = await store.latest_checkpoint("t1")
    assert latest is not None and (latest.node, latest.step) == ("n1", 4)

    result = s.RunResult(status=s.RunStatus.PARTIAL, verified_as_of=START,
                         causes=(s.StatusCause(kind=s.CauseKind.BUDGET, detail="wall_seconds"),))
    await store.put_result("t1", result)
    assert await store.get_result("t1") == result and await store.get_result("t2") is None


@pytest.mark.asyncio
async def test_evidence_and_ledgers_are_kept_per_task(store: SqliteStore) -> None:
    """EXE-126: the ledger alone says what a task did."""

    for index in range(3):
        await store.append_evidence("t1", make_evidence(f"ev_{index}", node="n1" if index else "n2",
                                                        url="https://flights.example/s"))
    assert [e.id for e in await store.evidence_for_task("t1")] == ["ev_0", "ev_1", "ev_2"]
    assert [e.id for e in await store.evidence_for_task("t1", node="n1")] == ["ev_1", "ev_2"]
    assert (await store.get_evidence("ev_2")).id == "ev_2" and await store.get_evidence("no") is None

    key = make_key(side_effect=s.SideEffect.SEND, verb=s.OperationVerb.SUBMIT, entity="Message")
    entry = s.EffectEntry(site="flights.example", intent_id="i1", operation=key, at=START, cannot_undo=True)
    await store.put_effect("t1", entry)
    confirmed = entry.evolve(state=s.EffectState.CONFIRMED, read_back="ev_2")
    await store.put_effect("t1", confirmed)
    assert await store.effects("t1") == [confirmed]
    assert await store.effect_by_intent("i1") == confirmed and await store.effect_by_intent("i2") is None
    assert await store.effects_for_operation(key, since=START - timedelta(days=1)) == [confirmed]
    assert await store.effects_for_operation(key, since=START + timedelta(seconds=1)) == []
    assert [e.state for e in await store.effect_history("i1")] == [s.EffectState.ATTEMPTING,
                                                                   s.EffectState.CONFIRMED]

    limits = s.ConstraintLedger(constraints=(s.Constraint(id="c1", text="under 400 euros", kind="budget"),))
    assert await store.constraints("t1") == s.ConstraintLedger()
    await store.put_constraints("t1", limits)
    more = limits.add(s.Constraint(id="c2", text="aisle seat"))
    await store.put_constraints("t1", more)
    assert await store.constraints("t1") == more


@pytest.mark.asyncio
async def test_paired_callers_hold_one_token_each_and_are_revocable_alone(store: SqliteStore) -> None:
    """SUR-39, SUR-40."""

    planner = s.Caller(caller="Trip Planner", caller_id="c1")
    other = s.Caller(caller="Shopper", caller_id="c2")
    grant = s.Grant(sites=(s.SiteGrant(site="x.example"),))
    await store.put_caller(planner, grant, token_hash="h1")
    await store.put_caller(other, s.Grant(), token_hash="h2")
    assert await store.find_caller("h1") == (planner, grant)

    await store.put_caller(planner, grant, token_hash="h3")  # a new token replaces the old one
    assert await store.find_caller("h1") is None and await store.find_caller("h3") is not None
    with pytest.raises(ValueError, match="one caller"):
        await store.put_caller(other, s.Grant(), token_hash="h3")

    await store.revoke_caller("c1")
    assert await store.find_caller("h3") is None
    assert [c.caller_id for c, _ in await store.list_callers()] == ["c2"]
    for person in (s.PERSON, s.Caller(caller="unnamed-agent")):
        with pytest.raises(ValueError, match="paired outside caller"):
            await store.put_caller(person, s.Grant(), token_hash="h4")


@pytest.mark.asyncio
async def test_admitted_servers_round_trip(store: SqliteStore) -> None:
    """SAF-62: tool pins are kept with the admitted server."""

    server = s.AdmittedServer(id=s.server_id("https://mcp.example"), artifact="https://mcp.example",
                              transport="streamable-http", owner="example",
                              tools={"search": s.tool_pin("mcp.example", "search", {})}, admitted_at=START)
    await store.put_server(server)
    assert await store.get_server(server.id) == server and await store.list_servers() == [server]
    assert await store.get_server("mcp:" + "0" * 64) is None


@pytest.mark.asyncio
async def test_rows_append_a_version_on_change_and_fold_unchanged_rereads(store: SqliteStore) -> None:
    """§14.6.4: a row is found by its key; a re-read that differs only in time adds nothing."""

    def order(total: int, read_at: timedelta, evidence: str) -> dict[str, s.TimedValue]:
        at = START + read_at
        return {"order": make_timed("order", "A-1", read_at=at, evidence=evidence),
                "total": make_timed("total", total, read_at=at, evidence=evidence)}

    await store.put_rows("shop.example", "me", [order(40, timedelta(0), "ev_1")], table="orders", key=["order"])
    await store.put_rows("shop.example", "me", [order(40, timedelta(days=1), "ev_2")], table="orders",
                         key=["order"])
    unchanged = await store.get_rows("shop.example", "me", table="orders", versions=True)
    assert len(unchanged) == 1 and unchanged[0]["total"].evidence == "ev_2"  # the newest stamp is kept

    await store.put_rows("shop.example", "me", [order(35, timedelta(days=2), "ev_3")], table="orders",
                         key=["order"])
    history = await store.get_rows("shop.example", "me", table="orders", versions=True)
    assert [row["total"].value for row in history] == [40, 35]
    assert [row["total"].value for row in await store.get_rows("shop.example", "me", table="orders")] == [35]
    assert await store.get_rows("shop.example", "someone-else", table="orders") == []
    with pytest.raises(ValueError, match="key field"):
        await store.put_rows("shop.example", "me", [{"total": make_timed("total", 1)}], key=["order"])
    assert await store.delete_rows("shop.example") == 2
    assert await store.get_rows("shop.example", "me", table="orders", versions=True) == []


@pytest.mark.asyncio
async def test_records_survive_closing_and_reopening(store_path: Path, clock: FakeClock) -> None:
    """LRN-78: the store is read first on the next run."""

    command = make_capability()
    async with SqliteStore(store_path, clock=clock) as first:
        await first.put_capability(command)
    async with SqliteStore(store_path, clock=clock) as second:
        assert await second.get_capability(command.id) == command
    if sys.platform != "win32":  # Windows has no owner-only mode bits
        assert store_path.stat().st_mode & 0o077 == 0  # personal data is the owner's only
