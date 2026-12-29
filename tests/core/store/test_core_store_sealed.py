"""Payloads sealed at rest (§14.6.4, §19.5): nothing readable on disk, no store opened with the wrong key."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.store import RecordCipher, SqliteStore, StoreKeyError
from hydra_aci.core.testing import START, FakeClock, make_capability, make_evidence, make_timed

KEY = bytes(range(32))
OTHER = bytes(32)


def _disk(path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in (path, Path(f"{path}-wal")) if p.exists())


@pytest.mark.asyncio
async def test_a_copied_store_file_yields_no_record_values(store_path: Path, clock: FakeClock) -> None:
    """EXE-83, PLT-16: rows, goals, evidence and account ids are unreadable without the key."""

    async with SqliteStore(store_path, clock=clock, key=KEY) as store:
        await store.put_task(s.TaskRecord(id="t", goal="pay the dentist in Zurich", created_at=START,
                                          updated_at=START))
        await store.append_evidence("t", make_evidence(value="balance-9137"))
        await store.put_capability(make_capability(description="look up distinctive-description"))
        await store.put_rows("bank.example", "ada@mail.example",
                             [{"ref": make_timed("ref", "INV-5521")}], table="bills", key=["ref"])
        assert (await store.get_rows("bank.example", "ada@mail.example", table="bills"))[0]["ref"].value \
            == "INV-5521"

    raw = _disk(store_path)
    for secret in (b"dentist", b"balance-9137", b"distinctive-description", b"INV-5521", b"ada@mail.example"):
        assert secret not in raw, secret


@pytest.mark.asyncio
async def test_a_store_opens_only_with_the_key_it_was_written_with(tmp_path: Path, clock: FakeClock) -> None:
    sealed, plain = tmp_path / "sealed.db", tmp_path / "plain.db"
    async with SqliteStore(sealed, clock=clock, key=KEY):
        pass
    async with SqliteStore(plain, clock=clock):
        pass
    for path, key, problem in ((sealed, None, "is encrypted"), (sealed, OTHER, "not the store's key"),
                               (plain, KEY, "not encrypted")):
        with pytest.raises(StoreKeyError, match=problem):
            SqliteStore(path, clock=clock, key=key)
    async with SqliteStore(sealed, clock=clock, key=KEY) as store:
        assert await store.sites() == []
    with pytest.raises(ValueError, match="32 bytes"):
        SqliteStore(tmp_path / "x.db", key=b"short")
    assert KEY.hex() not in repr(RecordCipher(KEY))


@pytest.mark.asyncio
async def test_an_altered_or_moved_record_does_not_open(store_path: Path, clock: FakeClock) -> None:
    """A payload is authenticated and bound to its kind."""

    async with SqliteStore(store_path, clock=clock, key=KEY) as store:
        await store.put_task(s.TaskRecord(id="t", goal="g", created_at=START, updated_at=START))
        await store.put_node("t", s.TaskNode(id="n", goal="h"))
    conn = sqlite3.connect(store_path)
    with conn:
        conn.execute("UPDATE tasks SET record = (SELECT record FROM nodes)")  # a swap between tables
        conn.execute("UPDATE nodes SET record = 'enc1:' || substr(record, 6, 20)")
    conn.close()
    async with SqliteStore(store_path, clock=clock, key=KEY) as store:
        with pytest.raises(StoreKeyError, match="does not open"):
            await store.get_task("t")
        with pytest.raises(StoreKeyError):
            await store.get_node("n")
