"""Device slots shared by every task and process (§13.8.4).

Model calls (4 at once per model address, or the provider's limit if lower) and
parallel reads (3 per site). Work the person waits for runs first, unattended
work next, background exploration last; a background holder is asked to yield
as soon as anything else waits.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import uuid
from collections.abc import AsyncIterator
from enum import IntEnum

from ..ports import Clock
from ..schema import constants
from ..store import Database
from .errors import SlotWaitTimeout
from .waits import Wakeup, granted_or_undone, pause


class Priority(IntEnum):
    ATTENDED = 0
    UNATTENDED = 1
    BACKGROUND = 2


class SlotPool:
    def __init__(self, db: Database, clock: Clock, *, poll_s: float = 0.5) -> None:
        self.db = db
        self.clock = clock
        self.poll_s = poll_s
        self.stale_s = max(30.0, 5 * poll_s)
        self._wake = Wakeup()

    def _take(self, conn: sqlite3.Connection, kind: str, key: str, capacity: int, holder: str,
              priority: Priority) -> str | None:
        now = self.clock.now().timestamp()
        conn.execute("DELETE FROM slot_waiters WHERE seen_at < ?", (now - self.stale_s,))
        conn.execute(
            "INSERT INTO slot_waiters (kind, key, holder, priority, seen_at, owner) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (kind, key, holder) DO UPDATE SET priority = excluded.priority, seen_at = excluded.seen_at, "
            "owner = excluded.owner", (kind, key, holder, int(priority), now, self.db.instance_id))
        used = conn.execute("SELECT count(*) FROM slots WHERE kind = ? AND key = ?", (kind, key)).fetchone()[0]
        if used >= capacity:  # free what a dead process held before asking anyone to yield
            for (owner,) in conn.execute("SELECT DISTINCT owner FROM slots WHERE kind = ? AND key = ?",
                                         (kind, key)).fetchall():
                if not self.db.alive(owner):
                    conn.execute("DELETE FROM slots WHERE owner = ?", (owner,))
            used = conn.execute("SELECT count(*) FROM slots WHERE kind = ? AND key = ?", (kind, key)).fetchone()[0]
        head = conn.execute("SELECT holder FROM slot_waiters WHERE kind = ? AND key = ? ORDER BY priority, seq LIMIT 1",
                            (kind, key)).fetchone()[0]
        if used >= capacity:
            if priority < Priority.BACKGROUND:
                conn.execute(
                    "UPDATE slots SET yield_requested = 1 WHERE id = (SELECT id FROM slots WHERE kind = ? AND "
                    "key = ? AND priority = ? AND yield_requested = 0 LIMIT 1)", (kind, key, int(Priority.BACKGROUND)))
            return None
        if head != holder:
            return None
        slot = f"slot_{uuid.uuid4().hex}"
        conn.execute("INSERT INTO slots (id, kind, key, holder, priority, yield_requested, owner) "
                     "VALUES (?, ?, ?, ?, ?, 0, ?)", (slot, kind, key, holder, int(priority), self.db.instance_id))
        conn.execute("DELETE FROM slot_waiters WHERE kind = ? AND key = ? AND holder = ?", (kind, key, holder))
        return slot

    async def _leave(self, kind: str, key: str, holder: str) -> None:
        await self.db.write(lambda c: c.execute("DELETE FROM slot_waiters WHERE kind = ? AND key = ? AND holder = ?",
                                                (kind, key, holder)))
        self._wake.notify()

    async def acquire(self, kind: str, key: str, capacity: int, holder: str, *,
                      priority: Priority = Priority.ATTENDED, wait_s: float | None = None) -> str:
        """Wait for one of ``capacity`` slots; return its id."""

        if capacity < 1:
            raise ValueError("a slot pool needs a capacity of at least 1")
        deadline = None if wait_s is None else self.clock.monotonic() + wait_s
        try:
            while True:
                wake = self._wake.current()

                async def undo(granted: str | None) -> None:
                    if granted is not None:
                        await self.release(granted)

                slot = await granted_or_undone(
                    self.db.write(lambda c: self._take(c, kind, key, capacity, holder, priority)), undo)
                if slot is not None:
                    return slot
                if deadline is not None and self.clock.monotonic() >= deadline:
                    await self._leave(kind, key, holder)
                    raise SlotWaitTimeout(f"no {kind} slot for {key} within {wait_s}s")
                await pause(self.clock, wake, self.poll_s)
        except asyncio.CancelledError:
            await self._leave(kind, key, holder)
            raise

    async def release(self, slot: str) -> None:
        await self.db.write(lambda c: c.execute("DELETE FROM slots WHERE id = ?", (slot,)))
        self._wake.notify()

    async def should_yield(self, slot: str) -> bool:
        """True once higher-priority work waits for this background slot."""

        def job(conn: sqlite3.Connection) -> bool:
            row = conn.execute("SELECT yield_requested FROM slots WHERE id = ?", (slot,)).fetchone()
            return row is None or bool(row[0])

        return await self.db.read(job)

    @contextlib.asynccontextmanager
    async def slot(self, kind: str, key: str, capacity: int, holder: str, *,
                   priority: Priority = Priority.ATTENDED) -> AsyncIterator[str]:
        held = await self.acquire(kind, key, capacity, holder, priority=priority)
        try:
            yield held
        finally:
            await self.release(held)

    def model_call(self, address: str, holder: str, *, provider_limit: int | None = None,
                   priority: Priority = Priority.ATTENDED) -> contextlib.AbstractAsyncContextManager[str]:
        capacity = constants.MODEL_CALLS_AT_ONCE_PER_ADDRESS
        if provider_limit is not None:
            capacity = max(1, min(capacity, provider_limit))
        return self.slot("model", address, capacity, holder, priority=priority)

    def read(self, site: str, holder: str, *,
             priority: Priority = Priority.ATTENDED) -> contextlib.AbstractAsyncContextManager[str]:
        return self.slot("read", site, constants.PARALLEL_READS_PER_SITE, holder, priority=priority)

    async def reap(self) -> None:
        def job(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM slot_waiters WHERE seen_at < ?",
                         (self.clock.now().timestamp() - self.stale_s,))
            for (owner,) in conn.execute("SELECT DISTINCT owner FROM slots").fetchall():
                if not self.db.alive(owner):
                    conn.execute("DELETE FROM slots WHERE owner = ?", (owner,))

        await self.db.write(job)
        self._wake.notify()
