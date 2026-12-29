"""The kernel (§13.8): the one place task, node, context and lease states change.

Why persisted and table-driven: every change goes through ``schema.kernel``'s
tables inside one write transaction, so two processes agree, a restart finds
where things stood, and an event the table does not allow is logged as a defect
and leaves the unit where it was. A finished task takes its open nodes, leases
(except one covering a commit in flight) and browser contexts with it; a task
waiting on the person keeps them for an hour, yielding its leases to anyone at
the screen. The kernel also holds each node's one budget meter (saved, so a restart keeps
the remaining budget), its stall counts and the task's scratch folder, and is
the last gate before a commit leaves (:meth:`SqliteKernel.begin_commit`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ..ports import Clock, Event, EventSink, EventType
from ..schema import (AccountRef, Budget, ContextState, EffectEntry, EffectState, IllegalTransition, KernelUnit,
                      LeaseState, NodeStatus, TaskNode, TaskRecord, TaskState, constants, next_state)
from ..store import SqliteStore
from . import defects
from .budgets import NodeBudget
from .epochs import PageEpochs
from .errors import KernelRefused
from .leases import SqliteLeases, account_key, in_flight
from .pool import Closer, ContextPool, ContextRecord, context_capacity
from .process import terminate
from .rates import RateConfig, SqliteRateLimiter
from .slots import SlotPool
from .stall import StallCounter
from .waits import pause

logger = logging.getLogger("hydra_aci.core.kernel")

TERMINAL_TASKS = frozenset({TaskState.DONE, TaskState.PARTIAL, TaskState.FAILED, TaskState.CANCELLED})
_ACTING: Final = (TaskState.RUNNING, TaskState.WAITING)  # a waiting task's other nodes may still act
_ROOT: Final = ""  # the task meter's node id in the meters table


@dataclass(frozen=True)
class RecoveryReport:
    suspended: tuple[str, ...] = ()
    leases_kept: tuple[AccountRef, ...] = ()  # a commit is in flight: reconcile, then they free
    leases_released: int = 0
    processes_killed: int = 0


@dataclass(frozen=True)
class ReapReport:
    leases_freed: int = 0
    contexts_closed: tuple[str, ...] = ()


class SqliteKernel:
    """:class:`~hydra_aci.core.ports.Kernel` plus the resources every task shares."""

    def __init__(self, store: SqliteStore, *, clock: Clock | None = None, events: EventSink | None = None,
                 rates: RateConfig | None = None, contexts: int | None = None, closer: Closer | None = None,
                 poll_s: float = 1.0) -> None:
        self.store = store
        self.db = store.db
        self.clock: Clock = clock if clock is not None else store.clock
        self.events = events
        self.epochs = PageEpochs()
        self.leases = SqliteLeases(self.db, self.clock, events=events, poll_s=poll_s)
        self.rates = SqliteRateLimiter(self.db, self.clock, config=rates, events=events)
        self.slots = SlotPool(self.db, self.clock, poll_s=min(poll_s, 0.5))
        self.contexts = ContextPool(self.db, self.clock,
                                    capacity=context_capacity() if contexts is None else contexts,
                                    epochs=self.epochs, closer=closer, poll_s=min(poll_s, 0.5))
        self._task_meters: dict[str, NodeBudget] = {}
        self._node_meters: dict[str, tuple[str, NodeBudget]] = {}
        self._stalls: dict[str, tuple[str, StallCounter]] = {}
        self.scratch_root = self.db.path.with_name(self.db.path.name + ".scratch")

    # -- reading states -------------------------------------------------------

    @staticmethod
    def _stored_task_state(conn: sqlite3.Connection, task_id: str) -> str | None:
        row = conn.execute("SELECT state FROM unit_states WHERE unit = 'task' AND id = ?", (task_id,)).fetchone()
        if row is None:
            row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return None if row is None else str(row[0])

    def _task_state(self, conn: sqlite3.Connection, task_id: str) -> str:
        return self._stored_task_state(conn, task_id) or TaskState.CREATED.value

    def _stored_node(self, conn: sqlite3.Connection, node_id: str) -> tuple[str | None, str | None]:
        """``(state, owning task)``, or ``(None, None)`` for an unknown node."""

        row = conn.execute("SELECT state, task_id FROM unit_states WHERE unit = 'node' AND id = ?",
                           (node_id,)).fetchone()
        if row is not None:
            return str(row[0]), str(row[1])
        row = conn.execute("SELECT record, task_id FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if row is None:
            return None, None
        return self.store.codec.decode(TaskNode, "node", row[0]).status.value, str(row[1])

    def _set(self, conn: sqlite3.Connection, unit: str, unit_id: str, task_id: str, state: str) -> None:
        conn.execute("INSERT OR REPLACE INTO unit_states (unit, id, task_id, state, owner, updated_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)",
                     (unit, unit_id, task_id, state, self.db.instance_id, self.clock.now().timestamp()))

    def _reject(self, conn: sqlite3.Connection, unit: str, unit_id: str, state: str, event: str,
                target: str | None, caller: str) -> None:
        defects.record(conn, unit=unit, unit_id=unit_id, state=state, event=event, target=target, caller=caller,
                       owner=self.db.instance_id, at=self.clock.now())

    # -- transitions ------------------------------------------------------------

    def _task_step(self, conn: sqlite3.Connection, task_id: str, event: str, to: str | None,
                   caller: str) -> TaskState | Exception:
        current = self._task_state(conn, task_id)
        try:
            after = TaskState(next_state(KernelUnit.TASK, current, event, to))
        except IllegalTransition as error:
            self._reject(conn, "task", task_id, current, event, to, caller)
            return error
        self._set(conn, "task", task_id, task_id, after.value)
        row = conn.execute("SELECT record FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is not None:
            record = self.store.codec.decode(TaskRecord, "task", row[0]).evolve(state=after,
                                                                                updated_at=self.clock.now())
            conn.execute("UPDATE tasks SET record = ?, state = ? WHERE id = ?",
                         (self.store.codec.encode("task", record), after.value, task_id))
        if after in TERMINAL_TASKS:
            self._finish_task(conn, task_id, caller)
        elif after is TaskState.SUSPENDED:
            self.leases.suspend_in(conn, task_id)
        elif current == TaskState.SUSPENDED and after is TaskState.RUNNING:
            self.leases.unsuspend_in(conn, task_id)
        return after

    def _finish_task(self, conn: sqlite3.Connection, task_id: str, caller: str) -> None:
        nodes = {r[0] for r in conn.execute("SELECT id FROM nodes WHERE task_id = ?", (task_id,))}
        nodes |= {r[0] for r in conn.execute("SELECT id FROM unit_states WHERE unit = 'node' AND task_id = ?",
                                              (task_id,))}
        for node_id in sorted(nodes):
            state, _ = self._stored_node(conn, node_id)
            if state is not None and not NodeStatus(state).terminal:
                self._node_step(conn, task_id, node_id, "cancel", None, caller)
        self.leases.release_task_in(conn, task_id)
        self.contexts.end_task_in(conn, task_id, caller)

    def _node_step(self, conn: sqlite3.Connection, task_id: str, node_id: str, event: str, to: str | None,
                   caller: str) -> NodeStatus | Exception:
        stored, owner = self._stored_node(conn, node_id)
        current = stored or NodeStatus.PENDING.value
        if owner is not None and owner != task_id:
            self._reject(conn, "node", node_id, current, event, f"of task {task_id}", caller)
            return KernelRefused(f"node {node_id} belongs to task {owner}")
        task_state = self._task_state(conn, task_id)
        if task_state in TERMINAL_TASKS and event != "cancel":
            self._reject(conn, "node", node_id, current, event, f"task {task_state}", caller)
            return IllegalTransition(KernelUnit.NODE, current, event, f"task is {task_state}")
        try:
            after = NodeStatus(next_state(KernelUnit.NODE, current, event, to))
        except IllegalTransition as error:
            self._reject(conn, "node", node_id, current, event, to, caller)
            return error
        self._set(conn, "node", node_id, task_id, after.value)
        row = conn.execute("SELECT record FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if row is not None:
            record = self.store.codec.decode(TaskNode, "node", row[0]).evolve(status=after)
            conn.execute("UPDATE nodes SET record = ? WHERE id = ?", (self.store.codec.encode("node", record), node_id))
        return after

    async def _rejected(self, task_id: str, node_id: str | None, error: Exception) -> None:
        if self.events is not None:
            await self.events.emit(Event(EventType.REJECTED, self.clock.now(), task=task_id, node=node_id,
                                         line=str(error)))

    async def apply_task(self, task_id: str, event: str, *, to: TaskState | None = None) -> TaskState:
        caller = defects.caller_name()
        result = await self.db.write(lambda c: self._task_step(c, task_id, event, to, caller))
        if isinstance(result, Exception):
            await self._rejected(task_id, None, result)
            raise result
        self._meter_task(task_id, result)
        self.leases.notify()
        self.contexts.notify()
        if result in TERMINAL_TASKS:
            self._stalls = {n: e for n, e in self._stalls.items() if e[0] != task_id}
            await asyncio.to_thread(shutil.rmtree, self._scratch_path(task_id), ignore_errors=True)
        return result

    async def apply_node(self, task_id: str, node_id: str, event: str, *,
                         to: NodeStatus | None = None) -> NodeStatus:
        caller = defects.caller_name()
        result = await self.db.write(lambda c: self._node_step(c, task_id, node_id, event, to, caller))
        if isinstance(result, Exception):
            await self._rejected(task_id, node_id, result)
            raise result
        self._meter_node(node_id, result)
        if result.terminal:
            self._stalls.pop(node_id, None)
        return result

    async def state_of(self, unit: KernelUnit, unit_id: str) -> str | None:
        """The unit's state; a lease's id is ``account_key(account)`` and an unheld one is free."""

        if unit is KernelUnit.LEASE:  # expiry is applied as it is read
            return await self.leases.state(unit_id)

        def job(conn: sqlite3.Connection) -> str | None:
            if unit is KernelUnit.TASK:
                return self._stored_task_state(conn, unit_id)
            if unit is KernelUnit.NODE:
                return self._stored_node(conn, unit_id)[0]
            row = conn.execute("SELECT state FROM contexts WHERE id = ?", (unit_id,)).fetchone()
            return None if row is None else str(row[0])

        return await self.db.read(job)

    async def assert_may_act(self, task_id: str, node_id: str, *, context_id: str | None = None) -> None:
        """Refuse a step of a task not running, a node not running or a browser not live (§13.8.1)."""

        caller = defects.caller_name()

        def job(conn: sqlite3.Connection) -> KernelRefused | None:
            task_state = self._task_state(conn, task_id)
            stored, owner = self._stored_node(conn, node_id)
            node_state = stored or NodeStatus.PENDING.value
            unit, unit_id, state, problem = "node", node_id, node_state, None
            if task_state not in _ACTING:
                unit, unit_id, state, problem = "task", task_id, task_state, f"task is {task_state}"
            elif owner not in (None, task_id):
                problem = f"node belongs to task {owner}"
            elif node_state != NodeStatus.RUNNING:
                problem = f"node is {node_state}"
            elif context_id is not None:
                row = conn.execute("SELECT state, node_id FROM contexts WHERE id = ?", (context_id,)).fetchone()
                found = ContextState.CLOSED.value if row is None else str(row["state"])
                if row is None or row["state"] != ContextState.LIVE or row["node_id"] != node_id:
                    unit, unit_id, state = "context", context_id, found
                    problem = f"browser context is {found} or leased to another node"
            if problem is None:
                return None
            self._reject(conn, unit, unit_id, state, "act", None, caller)
            return KernelRefused(problem)

        error = await self.db.write(job)
        if error is not None:
            await self._rejected(task_id, node_id, error)
            raise error

    async def begin_commit(self, account: AccountRef, task_id: str, entry: EffectEntry, *,
                           fence: int | None = None) -> None:
        """The last gate before a commit leaves: ledger it ``attempting`` only while the task may send it.

        Checked and written in one transaction, so no other task can take the
        account in between, and from then on the lease stays until the commit is
        read back. Refused (and logged) when the task is not running, does not
        hold the account's write lease (lost, lapsed or suspended), has an earlier
        commit not yet read back (EXE-139), or ``fence`` (``leases.fence`` taken
        at the duplicate check) moved. A refusal to re-send an unread commit
        raises :class:`~hydra_aci.core.store.StoreConflict`.
        """

        if entry.state is not EffectState.ATTEMPTING or entry.site != account.site:
            raise ValueError("a commit starts as attempting, on the leased account's site")
        write = self.store.effect_writer(task_id, entry)
        key = account_key(account)
        caller = defects.caller_name()

        def job(conn: sqlite3.Connection) -> KernelRefused | None:
            unit, unit_id, found = "task", task_id, self._task_state(conn, task_id)
            problem = None if found in _ACTING else f"task is {found}"
            if problem is None:
                unit, unit_id = "lease", key
                found, problem = self.leases.claim_commit_in(conn, account, task_id, fence)
            if problem is None and conn.execute(
                    "SELECT 1 FROM effects WHERE task_id = ? AND state = 'attempting' AND intent_id != ?",
                    (task_id, entry.intent_id)).fetchone():
                problem = "an earlier commit of this task is not read back yet"
            if problem is not None:
                self._reject(conn, unit, unit_id, found, "commit", None, caller)
                return KernelRefused(problem)
            write(conn)
            return None

        error = await self.db.write(job)
        if error is not None:
            await self._rejected(task_id, None, error)
            raise error

    async def rejections(self, limit: int = 100) -> list[defects.Defect]:
        return await self.db.read(lambda c: defects.recent(c, limit))

    # -- budgets ----------------------------------------------------------------

    def _stored_meter(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        def job(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT record FROM meters WHERE task_id = ? AND node_id = ?",
                               (task_id, node_id)).fetchone()
            return None if row is None else json.loads(row[0])

        return self.db.read_sync(job)

    def _track(self, meter: NodeBudget, task_id: str, node_id: str) -> None:
        """Save the meter whenever it changes, and stop its clock if its unit is already waiting."""

        def save(changed: NodeBudget) -> None:
            record = json.dumps(changed.saved())
            self.db.write_later(lambda c: c.execute(
                "INSERT OR REPLACE INTO meters (task_id, node_id, record) VALUES (?, ?, ?)",
                (task_id, node_id, record)))

        meter.on_change = save
        task_state, node_state = self.db.read_sync(lambda c: (
            self._stored_task_state(c, task_id), self._stored_node(c, node_id)[0] if node_id else None))
        if task_state in (TaskState.WAITING, TaskState.SUSPENDED):
            meter.hold("task")
        if node_state in (NodeStatus.WAITING, NodeStatus.PAUSED):
            meter.hold("node")

    def task_meter(self, task_id: str, budget: Budget | None = None, *, nodes: int = 1) -> NodeBudget:
        """The root meter: node wall time times the number of nodes (§13.6); it grows when the plan names more."""

        wall = constants.NODE_WALL_S * max(1, nodes)
        meter = self._task_meters.get(task_id)
        if meter is None:
            used = self._stored_meter(task_id, _ROOT)
            if budget is None:
                budget = Budget.model_validate(used["budget"]) if used else Budget(wall_seconds=wall)
            meter = NodeBudget(task_id, budget, self.clock, used=used)
            self._track(meter, task_id, _ROOT)
            self._task_meters[task_id] = meter
        if nodes > 1 and wall > meter.budget.wall_seconds:
            meter.budget = meter.budget.evolve(wall_seconds=wall)
        return meter

    def node_meter(self, task_id: str, node_id: str, budget: Budget | None = None) -> NodeBudget:
        """The node's one meter and deadline, carved from the task's when it has one.

        After a restart it resumes from what was saved.
        """

        entry = self._node_meters.get(node_id)
        if entry is None:
            used = self._stored_meter(task_id, node_id)
            if budget is None and used:
                budget = Budget.model_validate(used["budget"])
            parent = self._task_meters.get(task_id)
            if parent is None and self._stored_meter(task_id, _ROOT) is not None:
                parent = self.task_meter(task_id)
            meter = (parent.carve(node_id, budget, used=used) if parent is not None
                     else NodeBudget(node_id, budget or Budget(), self.clock, used=used))
            self._track(meter, task_id, node_id)
            entry = self._node_meters[node_id] = (task_id, meter)
        return entry[1]

    def _meter_task(self, task_id: str, state: TaskState) -> None:
        meters = [m for t, m in self._node_meters.values() if t == task_id]
        if task_id in self._task_meters:
            meters.append(self._task_meters[task_id])
        for meter in meters:
            if state in (TaskState.WAITING, TaskState.SUSPENDED):
                meter.hold("task")
            elif state is TaskState.RUNNING:
                meter.unhold("task")
            elif state in TERMINAL_TASKS:
                meter.close()
            if meter.on_change is not None:
                meter.on_change(meter)
        if state in TERMINAL_TASKS:
            self._task_meters.pop(task_id, None)
            self._node_meters = {n: e for n, e in self._node_meters.items() if e[0] != task_id}

    def _meter_node(self, node_id: str, status: NodeStatus) -> None:
        entry = self._node_meters.get(node_id)
        if entry is None:
            return
        meter = entry[1]
        if status in (NodeStatus.WAITING, NodeStatus.PAUSED):
            meter.hold("node")
        elif status is NodeStatus.RUNNING:
            meter.unhold("node")
        elif status.terminal:
            meter.close()
            del self._node_meters[node_id]
        if meter.on_change is not None:
            meter.on_change(meter)

    # -- stall counts and scratch ------------------------------------------------

    def stall(self, task_id: str, node_id: str) -> StallCounter:
        """The node's stall counts (§13.3.2), dropped when the node or task ends."""

        return self._stalls.setdefault(node_id, (task_id, StallCounter()))[1]

    def _scratch_path(self, task_id: str) -> Path:
        # Hashed: a task id may hold path characters.
        return self.scratch_root / hashlib.sha256(task_id.encode()).hexdigest()[:32]

    def scratch_dir(self, task_id: str) -> Path:
        """The task's own folder for downloads, uploads and temporary files (§13.8.6, SPN-128).

        Owner-only and removed when the task ends.
        """

        state = self.db.read_sync(lambda c: self._stored_task_state(c, task_id))
        if state in TERMINAL_TASKS:
            raise KernelRefused(f"task {task_id} is {state}; it keeps no files")
        self.scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._scratch_path(task_id)
        path.mkdir(mode=0o700, exist_ok=True)
        return path

    async def _sweep_scratch(self) -> None:
        """Remove folders of finished tasks that a process died before removing."""

        if not self.scratch_root.exists():
            return

        def finished(conn: sqlite3.Connection) -> list[str]:
            marks = ", ".join("?" * len(TERMINAL_TASKS))
            return [r[0] for r in conn.execute(
                f"SELECT id FROM unit_states WHERE unit = 'task' AND state IN ({marks})", tuple(TERMINAL_TASKS))]

        for task_id in await self.db.read(finished):
            await asyncio.to_thread(shutil.rmtree, self._scratch_path(task_id), ignore_errors=True)

    # -- upkeep -----------------------------------------------------------------

    async def reap(self) -> ReapReport:
        freed = await self.leases.reap()
        await self.slots.reap()
        closed = await self.contexts.reap()
        return ReapReport(leases_freed=freed, contexts_closed=tuple(closed))

    async def recover(self) -> RecoveryReport:
        """After a restart (§13.8.5): suspend what a dead process was running.

        Its leases are released except those with a commit in flight, which wait
        for reconciliation, and its browser processes are killed. Work of
        processes that are still alive is left alone.
        """

        caller = "SqliteKernel.recover"

        def job(conn: sqlite3.Connection) -> tuple[list[str], list[AccountRef], int, list[ContextRecord]]:
            owners = {r[0] for r in conn.execute(
                "SELECT owner FROM unit_states WHERE unit = 'task' AND state IN ('running', 'waiting') "
                "UNION SELECT owner FROM leases UNION SELECT owner FROM lease_waiters "
                "UNION SELECT owner FROM slots UNION SELECT owner FROM slot_waiters "
                "UNION SELECT owner FROM contexts")}
            dead = {owner for owner in owners if not self.db.alive(owner)}
            suspended: list[str] = []
            kept: list[AccountRef] = []
            released = 0
            if not dead:
                return suspended, kept, released, []
            running = conn.execute("SELECT id, owner FROM unit_states WHERE unit = 'task' AND "
                                   "state IN ('running', 'waiting')").fetchall()
            for task_id, owner in running:
                if owner not in dead:
                    continue
                self._task_step(conn, task_id, "suspend", None, caller)
                for (node_id,) in conn.execute("SELECT id FROM unit_states WHERE unit = 'node' AND task_id = ? "
                                               "AND state = 'running'", (task_id,)).fetchall():
                    self._node_step(conn, task_id, node_id, "pause", None, caller)
                suspended.append(task_id)
            for row in conn.execute("SELECT * FROM leases").fetchall():
                if row["owner"] not in dead:
                    continue
                if in_flight(conn, row["task_id"], row["site"]):
                    if row["state"] == LeaseState.HELD:
                        conn.execute("UPDATE leases SET state = ?, expires_at = ? WHERE account = ?",
                                     (next_state(KernelUnit.LEASE, row["state"], "miss_renewal"),
                                      self.clock.now().timestamp(), row["account"]))
                    kept.append(AccountRef(site=row["site"], identity=row["identity"], account_id=row["account_id"]))
                else:
                    next_state(KernelUnit.LEASE, row["state"], "release")
                    conn.execute("DELETE FROM leases WHERE account = ?", (row["account"],))
                    self.leases.record_loss_in(conn, row)  # resume() tells the task to take it again
                    released += 1
            marks = ", ".join("?" * len(dead))
            for table in ("lease_waiters", "slots", "slot_waiters"):
                conn.execute(f"DELETE FROM {table} WHERE owner IN ({marks})", tuple(dead))
            orphans = self.contexts.drop_dead_in(conn, dead)
            return suspended, kept, released, orphans

        suspended, kept, released, orphans = await self.db.write(job)
        await self._sweep_scratch()
        killed = 0
        for record in orphans:
            if record.pid and await terminate(record.pid, record.pid_token, self.clock):
                killed += 1
        for account in kept:
            logger.warning("lease on %s kept: a commit is in flight; reconcile it", account_key(account))
        self.leases.notify()
        return RecoveryReport(suspended=tuple(suspended), leases_kept=tuple(kept), leases_released=released,
                              processes_killed=killed)

    async def maintain(self, stop: asyncio.Event) -> None:
        """Renew running tasks' leases each minute and reap until ``stop`` is set.

        Reaps at least every 30 s, and again the moment a context's lease has
        been gone 60 s, so a slow pass cannot push a browser past 90 s.
        """

        renewed = self.clock.monotonic()
        tick = renewed + constants.REAPER_INTERVAL_S
        while not stop.is_set():
            try:
                wait = tick - self.clock.monotonic()
                due = await self.contexts.next_deadline()
                if due is not None:
                    wait = min(wait, due - self.clock.now().timestamp())
                await pause(self.clock, stop, max(1.0, wait))
                if stop.is_set():
                    return
                if self.clock.monotonic() - renewed >= constants.LEASE_RENEW_S - 1:
                    await self.leases.heartbeat()
                    renewed = self.clock.monotonic()
                await self.reap()
            except Exception:  # upkeep must not die with one bad pass
                logger.exception("kernel upkeep failed")
                await pause(self.clock, stop, constants.REAPER_INTERVAL_S)
            if self.clock.monotonic() >= tick:
                tick = self.clock.monotonic() + constants.REAPER_INTERVAL_S


if TYPE_CHECKING:
    from .. import ports

    def _conforms(kernel: SqliteKernel) -> tuple[ports.Kernel, ports.LeaseTable, ports.RateLimiter]:
        return kernel, kernel.leases, kernel.rates
