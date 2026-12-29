"""Browser-context pool accounting (§13.8.5, §13.8.6).

The page layer opens and closes browsers; this decides who may hold one, how
many exist and when each must go. Contexts are leased to one node at a time.
The person's cookies are shared only within one account of one site; each
agent-identity task gets its own context (or the site's persistent agent
profile). An idle context is closed after 60 s and the reaper runs every 30 s,
so none outlives its lease by more than 90 s. Browser processes of a run that
died are killed by their recorded PID and start time.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from ..ports import Clock
from ..schema import ContextState, IdentityMode, IllegalTransition, KernelUnit, constants, next_state
from ..store import Database
from . import defects
from .epochs import PageEpochs
from .errors import KernelRefused, SlotWaitTimeout
from .process import process_token, terminate
from .slots import Priority
from .waits import Wakeup, granted_or_undone, pause

logger = logging.getLogger("hydra_aci.core.kernel")

_MIB: Final = 1024 * 1024
_CLOSE_NOW: Final = -1.0  # released_at of a context that must close and never be reused
_FINISHED_TASKS: Final = ("done", "partial", "failed", "cancelled")
_FINISHED_NODES: Final = ("done", "partial", "unsure", "blocked", "failed")


@dataclass(frozen=True)
class ContextRecord:
    id: str
    profile_key: str
    identity: IdentityMode
    site: str
    state: ContextState
    task_id: str | None
    node_id: str | None
    priority: int
    pid: int | None
    pid_token: str | None


@dataclass(frozen=True)
class ContextLease:
    """One grant of a context; only its holder can release it."""

    id: str
    reused: bool  # False: open a browser context for this id, then call opened()
    profile_key: str
    token: str


Closer = Callable[[ContextRecord], Awaitable[None]]


def _record(row: sqlite3.Row) -> ContextRecord:
    return ContextRecord(id=row["id"], profile_key=row["profile_key"], identity=IdentityMode(row["identity"]),
                         site=row["site"], state=ContextState(row["state"]), task_id=row["task_id"],
                         node_id=row["node_id"], priority=row["priority"], pid=row["pid"], pid_token=row["pid_token"])


def profile_key(identity: IdentityMode, site: str, account_id: str | None, task_id: str, *,
                agent_profile: bool = False) -> str:
    """Which cookies a context holds: contexts with one key may be handed on; others never."""

    if identity is IdentityMode.PERSON_SESSION:
        return f"person|{site}|{account_id or ''}"
    return f"agent-profile|{site}" if agent_profile else f"agent|{task_id}|{site}"


def free_memory_bytes() -> int | None:
    """Memory this process could still use, within a cgroup limit when there is one."""

    try:
        if sys.platform.startswith("linux"):
            fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
            free = int(fields["MemAvailable"].split()[0]) * 1024
            limit_file, used_file = Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory.current")
            if limit_file.exists():
                limit = limit_file.read_text().strip()
                if limit != "max":
                    free = min(free, max(0, int(limit) - int(used_file.read_text())))
            return free
        if sys.platform == "darwin":
            out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5, check=True).stdout
            lines = out.splitlines()
            page = int(lines[0].split("page size of")[1].split()[0])
            pages = {k.strip(): int(v.strip().rstrip(".")) for k, v in (line.split(":", 1) for line in lines[1:])}
            return page * (pages["Pages free"] + pages["Pages inactive"])
        if sys.platform == "win32":  # pragma: no cover - exercised on Windows
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong) for name in
                    ("total", "available", "page_total", "page_free", "virtual_total", "virtual_free", "extended")]

            status = Status()
            status.length = ctypes.sizeof(status)
            return int(status.available) if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return None


def context_capacity(device: Literal["desktop", "home_node", "phone"] = "desktop", *,
                     free_bytes: int | None = None, charging: bool = False, wifi: bool = False,
                     battery: float | None = None) -> int:
    """Table 78: desktop 4 with 8 GB free (else one per 600 MB free), home node 6, phone 1 + 1."""

    if device == "home_node":
        return constants.BROWSER_CONTEXTS_HOME_NODE
    if device == "phone":
        background = (charging or wifi) and battery is not None and battery > constants.PHONE_BACKGROUND_MIN_BATTERY
        return constants.BROWSER_CONTEXTS_PHONE_FOREGROUND + (
            constants.BROWSER_CONTEXTS_PHONE_BACKGROUND if background else 0)
    free = free_memory_bytes() if free_bytes is None else free_bytes
    if free is None:
        return 1
    if free >= constants.BROWSER_CONTEXTS_DESKTOP_MIN_FREE_GB * 1024 * _MIB:
        return constants.BROWSER_CONTEXTS_DESKTOP
    return max(1, min(constants.BROWSER_CONTEXTS_DESKTOP, free // (constants.BROWSER_MB_PER_CONTEXT * _MIB)))


class ContextPool:
    """Leases, states (§13.8.2) and reaping of browser contexts."""

    def __init__(self, db: Database, clock: Clock, *, capacity: int, epochs: PageEpochs,
                 closer: Closer | None = None, poll_s: float = 0.5) -> None:
        if capacity < 1:
            raise ValueError("the pool holds at least one context")
        self.db = db
        self.clock = clock
        self.capacity = capacity
        self.epochs = epochs
        self.closer = closer
        self.poll_s = poll_s
        self.stale_s = max(30.0, 5 * poll_s)
        self._wake = Wakeup()
        self._closing: set[str] = set()
        self._ended: set[str] = set()  # leases the kernel ended: the holder's late release is expected

    def _now(self) -> float:
        return self.clock.now().timestamp()

    def notify(self) -> None:
        self._wake.notify()

    # -- transitions ------------------------------------------------------------

    def _move(self, conn: sqlite3.Connection, context_id: str, event: str,
              caller: str) -> sqlite3.Row | IllegalTransition:
        """Apply one table transition; return the row before it, or the logged refusal."""

        row: sqlite3.Row | None = conn.execute("SELECT * FROM contexts WHERE id = ?", (context_id,)).fetchone()
        state = str(row["state"]) if row is not None else ContextState.CLOSED.value
        try:
            after = next_state(KernelUnit.CONTEXT, state, event)
        except IllegalTransition as error:
            defects.record(conn, unit="context", unit_id=context_id, state=state, event=event, target=None,
                           caller=caller, owner=self.db.instance_id, at=self.clock.now())
            return error
        assert row is not None  # nothing but "closed" has no row, and no event leaves it
        conn.execute("UPDATE contexts SET state = ? WHERE id = ?", (after, context_id))
        return row

    async def _apply(self, context_id: str, event: str, caller: str) -> sqlite3.Row:
        result = await self.db.write(lambda c: self._move(c, context_id, event, caller))
        if isinstance(result, IllegalTransition):
            raise result
        return result

    # -- leasing ----------------------------------------------------------------

    def _lease_job(self, conn: sqlite3.Connection, task_id: str, node_id: str, identity: IdentityMode, site: str,
                   key: str, priority: Priority) -> tuple[str, str | ContextLease | ContextRecord | None]:
        now, me = self._now(), self.db.instance_id
        token = uuid.uuid4().hex
        holder = f"{node_id}|{key}"
        task = conn.execute("SELECT state FROM unit_states WHERE unit = 'task' AND id = ?", (task_id,)).fetchone()
        if task is not None and task[0] in _FINISHED_TASKS:
            return "refused", str(task[0])
        rows = conn.execute("SELECT * FROM contexts WHERE profile_key = ?", (key,)).fetchall()
        for row in rows:
            if row["state"] == ContextState.IDLE and row["owner"] == me and row["released_at"] >= 0:
                state = next_state(KernelUnit.CONTEXT, row["state"], "lease")
                conn.execute("UPDATE contexts SET state = ?, task_id = ?, node_id = ?, lease = ?, priority = ?, "
                             "yield_requested = 0, released_at = NULL WHERE id = ?",
                             (state, task_id, node_id, token, int(priority), row["id"]))
                conn.execute("DELETE FROM slot_waiters WHERE kind = 'context' AND holder = ?", (holder,))
                return "granted", ContextLease(str(row["id"]), True, key, token)
        conn.execute("DELETE FROM slot_waiters WHERE kind = 'context' AND seen_at < ?", (now - self.stale_s,))
        for row in rows:
            if row["state"] == ContextState.LOST and row["owner"] == me:  # a crash: clear it now
                return "evict", self._claim(conn, row)
        if rows and not key.startswith("agent|"):  # one profile, one open context, one node
            conn.execute("DELETE FROM slot_waiters WHERE kind = 'context' AND holder = ?", (holder,))
            return "busy", None
        conn.execute(
            "INSERT INTO slot_waiters (kind, key, holder, priority, seen_at, owner) VALUES ('context', 'device', ?, ?, "
            "?, ?) ON CONFLICT (kind, key, holder) DO UPDATE SET priority = excluded.priority, "
            "seen_at = excluded.seen_at, owner = excluded.owner", (holder, int(priority), now, me))
        head = conn.execute("SELECT holder FROM slot_waiters WHERE kind = 'context' ORDER BY priority, seq "
                            "LIMIT 1").fetchone()[0]
        if head != holder:
            return "busy", None
        if conn.execute("SELECT count(*) FROM contexts").fetchone()[0] < self.capacity:
            context_id = f"ctx_{uuid.uuid4().hex}"
            conn.execute(
                "INSERT INTO contexts (id, profile_key, identity, site, state, task_id, node_id, lease, priority, "
                "yield_requested, owner, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (context_id, key, identity.value, site, ContextState.REQUESTED.value, task_id, node_id, token,
                 int(priority), me, now))
            conn.execute("DELETE FROM slot_waiters WHERE kind = 'context' AND holder = ?", (holder,))
            return "granted", ContextLease(context_id, False, key, token)
        victim = conn.execute("SELECT * FROM contexts WHERE owner = ? AND state IN ('lost', 'idle') "
                              "ORDER BY state = 'lost' DESC, released_at LIMIT 1", (me,)).fetchone()
        if victim is not None:
            return "evict", self._claim(conn, victim)
        if priority < Priority.BACKGROUND:
            conn.execute("UPDATE contexts SET yield_requested = 1 WHERE id = (SELECT id FROM contexts WHERE "
                         "priority = ? AND state != 'closed' AND yield_requested = 0 LIMIT 1)",
                         (int(Priority.BACKGROUND),))
        return "full", None

    def _claim(self, conn: sqlite3.Connection, row: sqlite3.Row) -> ContextRecord:
        """Mark an idle or lost context closed so no one else closes or takes it."""

        conn.execute("UPDATE contexts SET state = ? WHERE id = ?",
                     (next_state(KernelUnit.CONTEXT, row["state"], "close"), row["id"]))
        if row["lease"] is not None:
            self._ended.add(row["id"])
        return _record(row)

    async def _leave(self, holder: str) -> None:
        await self.db.write(lambda c: c.execute("DELETE FROM slot_waiters WHERE kind = 'context' AND holder = ?",
                                                (holder,)))
        self.notify()

    async def lease(self, task_id: str, node_id: str, *, identity: IdentityMode, site: str,
                    account_id: str | None = None, priority: Priority = Priority.ATTENDED,
                    agent_profile: bool = False, wait_s: float | None = None) -> ContextLease:
        """Wait for a context for this node; reuse an idle one of the same profile."""

        key = profile_key(identity, site, account_id, task_id, agent_profile=agent_profile)
        deadline = None if wait_s is None else self.clock.monotonic() + wait_s
        async def undo(result: tuple[str, str | ContextLease | ContextRecord | None]) -> None:
            _, value = result
            if isinstance(value, ContextLease):  # release() discards one that was never opened
                await self.release(value)
            elif isinstance(value, ContextRecord):
                await self._destroy(value)

        try:
            while True:
                wake = self._wake.current()
                action, value = await granted_or_undone(self.db.write(
                    lambda c: self._lease_job(c, task_id, node_id, identity, site, key, priority)), undo)
                if isinstance(value, ContextLease):
                    return value
                if action == "refused":
                    await self._leave(f"{node_id}|{key}")
                    raise KernelRefused(f"task {task_id} is {value}; it gets no browser")
                if isinstance(value, ContextRecord):
                    await self._destroy(value)
                    continue
                if deadline is not None and self.clock.monotonic() >= deadline:
                    await self._leave(f"{node_id}|{key}")
                    raise SlotWaitTimeout(f"no browser context for {site} within {wait_s}s")
                await pause(self.clock, wake, self.poll_s)
        except asyncio.CancelledError:
            await self._leave(f"{node_id}|{key}")
            raise

    async def opened(self, context_id: str, *, pid: int | None = None) -> None:
        """The browser is up; record its process so a later run can end it if this one dies."""

        caller = defects.caller_name()
        token = process_token(pid) if pid else None

        def job(conn: sqlite3.Connection) -> IllegalTransition | None:
            result = self._move(conn, context_id, "open", caller)
            if isinstance(result, IllegalTransition):  # cancelled meanwhile: keep the pid for the reaper
                conn.execute("UPDATE contexts SET pid = ?, pid_token = ? WHERE id = ? AND state = 'lost'",
                             (pid, token, context_id))
                return result
            conn.execute("UPDATE contexts SET pid = ?, pid_token = ? WHERE id = ?", (pid, token, context_id))
            return None

        error = await self.db.write(job)
        if error is not None:
            raise error

    async def navigating(self, context_id: str) -> None:
        await self._apply(context_id, "navigate", defects.caller_name())

    async def settled(self, context_id: str, *, url: str, landmark: str | None = None) -> int:
        """A navigation finished: back to live, on a new page epoch."""

        await self._apply(context_id, "settle", defects.caller_name())
        return self.epochs.loaded(context_id, url=url, landmark=landmark)

    async def release(self, lease: ContextLease) -> None:
        """Back to the pool. The page layer drops its tabs, downloads and page state.

        Only the current holder may release: a stale or second release would
        hand another node's browser to a third. A no-op for a lease the kernel
        already ended (its task finished), so a cancelled step's cleanup does
        not fail.
        """

        caller, context_id = defects.caller_name(), lease.id
        if context_id in self._ended:
            self._ended.discard(context_id)
            return

        def job(conn: sqlite3.Connection) -> Exception | ContextRecord | None:
            row = conn.execute("SELECT * FROM contexts WHERE id = ?", (context_id,)).fetchone()
            state = None if row is None else row["state"]
            if row is not None and row["lease"] != lease.token:
                defects.record(conn, unit="context", unit_id=context_id, state=str(state), event="release",
                               target="not the holder", caller=caller, owner=self.db.instance_id,
                               at=self.clock.now())
                return KernelRefused(f"context {context_id} is no longer this lease's")
            if state in (ContextState.LOST, ContextState.REQUESTED):  # crashed or never opened: close it
                if state == ContextState.REQUESTED:
                    self._move(conn, context_id, "crash", caller)
                self._move(conn, context_id, "close", caller)
                return _record(row)
            if state == ContextState.NAVIGATING:
                self._move(conn, context_id, "settle", caller)
            result = self._move(conn, context_id, "release", caller)
            if isinstance(result, IllegalTransition):
                return result
            conn.execute("UPDATE contexts SET released_at = ?, task_id = NULL, node_id = NULL, lease = NULL, "
                         "yield_requested = 0 WHERE id = ?", (self._now(), context_id))
            return None

        result = await self.db.write(job)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, ContextRecord):
            await self._destroy(result)
        self.notify()

    async def crashed(self, context_id: str) -> None:
        """The browser died: the node's step fails "context lost"; the task keeps its leases."""

        await self._apply(context_id, "crash", defects.caller_name())
        self.epochs.forget(context_id)

    async def close(self, context_id: str) -> None:
        """Close a lost or idle context."""

        row = await self._apply(context_id, "close", defects.caller_name())
        if row["lease"] is not None:
            self._ended.add(context_id)
        await self._destroy(_record(row))

    async def get(self, context_id: str) -> ContextRecord | None:
        def job(conn: sqlite3.Connection) -> ContextRecord | None:
            row = conn.execute("SELECT * FROM contexts WHERE id = ?", (context_id,)).fetchone()
            return None if row is None else _record(row)

        return await self.db.read(job)

    async def should_yield(self, context_id: str) -> bool:
        """True once other work waits for this background context."""

        def job(conn: sqlite3.Connection) -> bool:
            row = conn.execute("SELECT yield_requested FROM contexts WHERE id = ?", (context_id,)).fetchone()
            return row is None or bool(row[0])

        return await self.db.read(job)

    # -- ending -----------------------------------------------------------------

    async def _destroy(self, record: ContextRecord) -> None:
        """Close a context already marked closed; its row (and its slot) goes last."""

        if record.id in self._closing:
            return
        self._closing.add(record.id)
        try:
            if self.closer is not None:
                try:
                    await self.closer(record)
                except Exception:
                    logger.exception("closing context %s failed; ending its process", record.id)
                    if record.pid:
                        await terminate(record.pid, record.pid_token, self.clock)
            self.epochs.forget(record.id)
            await self.db.write(lambda c: c.execute("DELETE FROM contexts WHERE id = ?", (record.id,)))
        finally:
            self._closing.discard(record.id)
        self.notify()

    def end_task_in(self, conn: sqlite3.Connection, task_id: str, caller: str) -> None:
        """A finished task's contexts are never handed on; the reaper closes them."""

        for row in conn.execute("SELECT id, state FROM contexts WHERE task_id = ?", (task_id,)).fetchall():
            self._end_lease(conn, row["id"], row["state"], caller)

    def _end_lease(self, conn: sqlite3.Connection, context_id: str, state: str, caller: str) -> None:
        if state == ContextState.REQUESTED:
            self._move(conn, context_id, "crash", caller)
            return
        if state == ContextState.NAVIGATING:
            self._move(conn, context_id, "settle", caller)
        if state in (ContextState.LIVE, ContextState.NAVIGATING):
            self._move(conn, context_id, "release", caller)
            conn.execute("UPDATE contexts SET released_at = ?, task_id = NULL, node_id = NULL WHERE id = ?",
                         (_CLOSE_NOW, context_id))
            self._ended.add(context_id)

    def _holder_finished_at(self, conn: sqlite3.Connection, task_id: str | None, node_id: str | None) -> float | None:
        ends = []
        for unit, unit_id, finished in (("task", task_id, _FINISHED_TASKS), ("node", node_id, _FINISHED_NODES)):
            row = conn.execute("SELECT state, updated_at FROM unit_states WHERE unit = ? AND id = ?",
                               (unit, unit_id)).fetchone()
            if row is not None and row[0] in finished:
                ends.append(float(row[1]))
        return min(ends) if ends else None

    def drop_dead_in(self, conn: sqlite3.Connection, dead: set[str]) -> list[ContextRecord]:
        """Forget contexts of dead processes; return them so their browsers can be killed."""

        found = []
        for row in conn.execute("SELECT * FROM contexts").fetchall():
            if row["owner"] in dead:
                found.append(_record(row))
                conn.execute("DELETE FROM contexts WHERE id = ?", (row["id"],))
        return found

    async def next_deadline(self) -> float | None:
        """When (epoch seconds) a context of this process next stops holding a live lease."""

        def job(conn: sqlite3.Connection) -> float | None:
            due = []
            for row in conn.execute("SELECT * FROM contexts WHERE owner = ?", (self.db.instance_id,)):
                if row["state"] == ContextState.IDLE:
                    due.append(row["released_at"])
                elif row["state"] in (ContextState.LOST, ContextState.CLOSED):
                    due.append(0.0)
                elif (ended := self._holder_finished_at(conn, row["task_id"], row["node_id"])) is not None:
                    due.append(ended)
            return min(due) + constants.REAPER_UNLEASED_CLOSE_S if due else None

        return await self.db.read(job)

    async def reap(self) -> list[str]:
        """Close what holds no live lease (§13.8.5); return the ids ended."""

        caller = "ContextPool.reap"

        def job(conn: sqlite3.Connection) -> tuple[list[ContextRecord], list[ContextRecord]]:
            now, me = self._now(), self.db.instance_id
            owners = {r[0] for r in conn.execute("SELECT DISTINCT owner FROM contexts")}
            orphans = self.drop_dead_in(conn, {o for o in owners if not self.db.alive(o)})
            closing = []
            for row in conn.execute("SELECT * FROM contexts WHERE owner = ?", (me,)).fetchall():
                if row["state"] in (ContextState.LIVE, ContextState.NAVIGATING, ContextState.REQUESTED):
                    ended = self._holder_finished_at(conn, row["task_id"], row["node_id"])
                    # The page layer usually releases it itself; after 60 s it holds no live lease.
                    if ended is not None and ended <= now - constants.REAPER_UNLEASED_CLOSE_S:
                        self._end_lease(conn, row["id"], row["state"], caller)
                fresh = conn.execute("SELECT * FROM contexts WHERE id = ?", (row["id"],)).fetchone()
                state = fresh["state"]
                idle = state == ContextState.IDLE and fresh["released_at"] <= now - constants.REAPER_UNLEASED_CLOSE_S
                if idle or state == ContextState.LOST:
                    if fresh["lease"] is not None:  # its holder's cleanup is still to come
                        self._ended.add(fresh["id"])
                    self._move(conn, fresh["id"], "close", caller)
                    closing.append(_record(fresh))
                elif state == ContextState.CLOSED and fresh["id"] not in self._closing:
                    closing.append(_record(fresh))
            return orphans, closing

        orphans, closing = await self.db.write(job)
        for record in orphans:
            if record.pid:
                await terminate(record.pid, record.pid_token, self.clock)
            self.epochs.forget(record.id)
        await asyncio.gather(*(self._destroy(record) for record in closing))  # one slow close delays no other
        if orphans:
            self.notify()
        return [r.id for r in (*orphans, *closing)]
