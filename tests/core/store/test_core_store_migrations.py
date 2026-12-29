"""Opening a store written by another version (§11.9): migrate, demote, quarantine or refuse."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from hydra_aci.core.store import SqliteStore, StoreError, StoreVersionError
from hydra_aci.core.store.migrations import APPLICATION_ID, LAYOUT_VERSION
from hydra_aci.core.testing import FakeClock, make_capability, make_key
from hydra_aci.core import schema as s


def _raw(path: Path, statement: str, args: tuple[object, ...] = ()) -> None:
    conn = sqlite3.connect(path)
    with conn:
        conn.execute(statement, args)
    conn.close()


def _insert(path: Path, capability_id: str, schema_version: str, record: dict[str, object]) -> None:
    _raw(path, "INSERT INTO capabilities (id, site, op_class, schema_version, definition, record, written_at) "
               "VALUES (?, 'flights.example', 'x', ?, 'd', ?, 'then')",
         (capability_id, schema_version, json.dumps(record)))


@pytest.mark.asyncio
async def test_a_new_store_is_stamped_with_its_layout(store_path: Path, clock: FakeClock) -> None:
    async with SqliteStore(store_path, clock=clock):
        pass
    conn = sqlite3.connect(store_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == LAYOUT_VERSION
    assert conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


@pytest.mark.asyncio
async def test_a_newer_layout_or_schema_major_is_refused_untouched(store_path: Path, clock: FakeClock) -> None:
    """SCH-32: a newer Hydra wrote it; guessing could destroy it."""

    async with SqliteStore(store_path, clock=clock):
        pass
    _raw(store_path, f"PRAGMA user_version = {LAYOUT_VERSION + 1}")
    before = store_path.read_bytes()
    with pytest.raises(StoreVersionError, match="newer"):
        SqliteStore(store_path, clock=clock)
    assert store_path.read_bytes() == before

    _raw(store_path, f"PRAGMA user_version = {LAYOUT_VERSION}")
    _insert(store_path, "cap_" + "0" * 32, "4.0.0", {"schema_version": "4.0.0"})
    with pytest.raises(StoreVersionError, match="4.0.0"):
        SqliteStore(store_path, clock=clock)


@pytest.mark.asyncio
async def test_a_file_that_is_not_a_hydra_store_is_not_touched(tmp_path: Path, clock: FakeClock) -> None:
    other = tmp_path / "archive.db"
    _raw(other, "CREATE TABLE content (url TEXT)")
    with pytest.raises(StoreError, match="not a Hydra core store"):
        SqliteStore(other, clock=clock)
    conn = sqlite3.connect(other)
    assert [r[0] for r in conn.execute("SELECT name FROM sqlite_master")] == ["content"]
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    conn.close()


@pytest.mark.asyncio
async def test_old_records_migrate_on_open_and_gain_no_trust(store_path: Path, clock: FakeClock) -> None:
    """SCH-31: a first-Hydra descriptor comes back Learned or lower, unvalidated."""

    async with SqliteStore(store_path, clock=clock):
        pass
    legacy = {
        "schema_version": "1", "name": "search_flights", "origin": "https://flights.example",
        "side_effect": "read_only", "source": "openapi", "trust": "verified", "confidence": 0.9,
        "capability_id": "old-1", "input_schema": {"type": "object", "properties": {"origin": {"type": "string"}}},
    }
    _insert(store_path, "old-1", "1", legacy)
    async with SqliteStore(store_path, clock=clock) as store:
        [command] = await store.capabilities_for_site("flights.example")
        assert command.name == "search_flights" and command.validation.state is s.DescriptorState.CANDIDATE
        assert command.trust in (s.Trust.LEARNED, s.Trust.UNTRUSTED)
        assert command.provenance.migrated_from == "old-1"


@pytest.mark.asyncio
async def test_a_record_that_cannot_keep_its_validation_loses_it(store_path: Path, clock: FakeClock) -> None:
    """SCH-31: missing what validation now requires, it is kept, Learned and unvalidated."""

    command = make_capability()
    async with SqliteStore(store_path, clock=clock) as store:
        await store.put_capability(command)
    data = command.to_dict()
    data["trust"], data["steps"] = "published", []  # claims validation without any steps
    _raw(store_path, "UPDATE capabilities SET record = ?", (json.dumps(data),))
    async with SqliteStore(store_path, clock=clock) as store:
        loaded = await store.get_capability(command.id)
        assert loaded is not None and loaded.trust is s.Trust.LEARNED
        assert loaded.validation.state is s.DescriptorState.CANDIDATE
        assert not loaded.may_use(s.Use.SERVE)


@pytest.mark.asyncio
async def test_an_unreadable_record_is_quarantined_redacted(store_path: Path, clock: FakeClock) -> None:
    async with SqliteStore(store_path, clock=clock):
        pass
    _insert(store_path, "cap_bad", "2.9.0", {"schema_version": "2.9.0", "password": "hunter2",
                                             "note": "what a future field holds"})
    async with SqliteStore(store_path, clock=clock) as store:
        assert await store.get_capability("cap_bad") is None
        assert [(k, i) for k, i, _ in await store.quarantined()] == [("capability", "cap_bad")]
    conn = sqlite3.connect(store_path)
    [kept] = [r[0] for r in conn.execute("SELECT record FROM quarantine")]
    conn.close()
    assert "what a future field holds" in kept and "hunter2" not in kept


@pytest.mark.asyncio
async def test_two_records_for_one_operation_are_not_silently_overwritten(
        store_path: Path, clock: FakeClock) -> None:
    command = make_capability(key=make_key())
    async with SqliteStore(store_path, clock=clock) as store:
        await store.put_capability(command)
    _insert(store_path, "duplicate", "2.0.0", command.to_dict() | {"schema_version": "2.0.0"})
    async with SqliteStore(store_path, clock=clock) as store:
        assert await store.get_capability(command.id) == command
        [(_, record_id, reason)] = await store.quarantined()
        assert record_id == "duplicate" and "operation key" in reason
