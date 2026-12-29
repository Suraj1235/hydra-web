"""The one store of rows (§14.6.4): gone rows, concurrent writes, deletions and atomic command updates."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.store import SqliteStore, StoreBusy, StoreConflict, retention
from hydra_aci.core.testing import START, FakeClock, make_capability, make_timed

SHOP = "shop.example"


def _order(number: str, total: int, days: int = 0) -> dict[str, s.TimedValue]:
    at = START + timedelta(days=days)
    return {"order": make_timed("order", number, read_at=at, evidence=f"ev_{number}_{days}"),
            "total": make_timed("total", total, read_at=at, evidence=f"ev_{number}_{days}")}


@pytest.mark.asyncio
async def test_a_row_the_site_no_longer_shows_is_marked_gone_not_deleted(store: SqliteStore,
                                                                         clock: FakeClock) -> None:
    """§14.6.4: the read that last saw it stays; it comes back if the site shows it again."""

    async def listing(*orders: dict[str, s.TimedValue]) -> None:
        await store.put_rows(SHOP, "me", list(orders), table="orders", key=["order"], complete=True)

    await listing(_order("A-1", 10), _order("B-2", 20))
    await listing(_order("B-2", 20, days=1))
    assert [r["order"].value for r in await store.get_rows(SHOP, "me", table="orders")] == ["B-2"]
    gone = [r for r in await store.row_records(SHOP, "me", table="orders", include_gone=True) if r.gone_at]
    [first] = gone
    assert first.values["order"].value == "A-1" and first.last_read_at == START
    assert first.gone_at == START + timedelta(days=1)

    # A partial read (a filtered page) marks nothing.
    await store.put_rows(SHOP, "me", [_order("A-1", 10, days=2)], table="orders", key=["order"])
    assert sorted(r["order"].value for r in await store.get_rows(SHOP, "me", table="orders")) == ["A-1", "B-2"]
    await listing()  # an empty listing read before the last sighting (at clock time) marks nothing
    assert len(await store.get_rows(SHOP, "me", table="orders")) == 2
    clock.advance(timedelta(days=3).total_seconds())
    await listing()  # an empty complete listing: everything is gone, history stays
    assert await store.get_rows(SHOP, "me", table="orders") == []
    assert len(await store.get_rows(SHOP, "me", table="orders", versions=True)) == 2
    with pytest.raises(ValueError, match="key"):
        await store.put_rows(SHOP, "me", [_order("A-1", 1)], table="orders", complete=True)


@pytest.mark.asyncio
async def test_rows_read_during_another_tasks_write_say_so(store: SqliteStore) -> None:
    """SPN-97, EXE-80."""

    await store.put_rows(SHOP, "me", [_order("A-1", 10)], table="orders", key=["order"],
                         write_in_progress="task-buying")
    [row] = await store.row_records(SHOP, "me", table="orders")
    assert row.write_in_progress == "task-buying"
    await store.put_rows(SHOP, "me", [_order("A-1", 10, days=1)], table="orders", key=["order"])
    [row] = await store.row_records(SHOP, "me", table="orders")
    assert row.write_in_progress is None  # the latest read did not overlap a write


@pytest.mark.asyncio
async def test_deleting_a_sites_rows_is_remembered_for_other_devices(store: SqliteStore,
                                                                     clock: FakeClock) -> None:
    """§14.6.4: the deletion, never the rows, is kept."""

    await store.put_rows(SHOP, "me", [_order("A-1", 10)], table="orders", key=["order"])
    clock.advance(5)
    assert await store.delete_rows(SHOP) == 1
    assert await store.row_deletions() == [(SHOP, START + timedelta(seconds=5))]
    assert await store.get_rows(SHOP, "me", table="orders", versions=True, include_gone=True) == []


@pytest.mark.asyncio
async def test_row_retention_follows_the_persons_choice(store_path: Path, clock: FakeClock) -> None:
    """§14.6.4: 24 months by default, as long as the person chooses."""

    async with SqliteStore(store_path, clock=clock, row_retention=timedelta(days=1)) as store:
        await store.put_rows(SHOP, None, [_order("A-1", 10)], key=["order"])
        clock.advance(timedelta(days=2).total_seconds())
        report = await store.prune(force=True)
        assert report is not None and report.rows == 1 and await store.get_rows(SHOP) == []


@pytest.mark.asyncio
async def test_concurrent_health_updates_of_one_command_all_count(store_path: Path, clock: FakeClock) -> None:
    """LRN-61: read, change and write happen in one transaction, across stores."""

    command = make_capability()
    async with SqliteStore(store_path, clock=clock) as one, SqliteStore(store_path, clock=clock) as two:
        await one.put_capability(command)

        def fail(current: s.Capability) -> s.Capability:
            return current.evolve(validation=current.validation.record_use(s.Outcome.FAILED, START))

        results = await asyncio.gather(*(store.update_capability(command.id, fail) for store in (one, two, one)))
        assert all(results)
        final = await one.get_capability(command.id)
        assert final is not None and final.validation.consecutive_failures == 3 and final.validation.demoted
        assert await one.update_capability("cap_" + "0" * 32, fail) is None
        other = make_capability(key=s.OperationKey(site="x.example", side_effect=s.SideEffect.READ,
                                                   verb=s.OperationVerb.GET, entity="Other"))
        with pytest.raises(StoreConflict, match="identity"):
            await one.update_capability(command.id, lambda _: other)


@pytest.mark.asyncio
async def test_a_result_is_stored_even_when_pruning_cannot_run(store: SqliteStore,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    def busy(*args: object, **kwargs: object) -> None:
        raise StoreBusy("held")

    monkeypatch.setattr(retention, "due", busy)
    result = s.RunResult(status=s.RunStatus.VERIFIED, verified_as_of=START)
    await store.put_result("t", result)
    assert await store.get_result("t") == result


@pytest.mark.asyncio
async def test_deleted_rows_leave_no_trace_in_the_files(store_path: Path, clock: FakeClock) -> None:
    """§14.6.4: the person deletes a site's rows and they are gone from disk, plain store included."""

    async with SqliteStore(store_path, clock=clock) as store:
        await store.put_rows(SHOP, "me", [{"order": make_timed("order", "ORDER-DISTINCT-77812")}], key=["order"])
        assert b"ORDER-DISTINCT-77812" in _disk(store_path)
        await store.delete_rows(SHOP)
        assert b"ORDER-DISTINCT-77812" not in _disk(store_path)


def _disk(path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in (path, Path(f"{path}-wal")) if p.exists())
