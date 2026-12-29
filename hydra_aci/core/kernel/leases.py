"""Account write leases (§13.8.3): one writer per account, across every process.

The rules, all applied inside one write transaction:

* queue: attended tasks first, then first come; an unattended task passed over
  three times heads the unattended queue;
* a suspended holder with no commit in flight gives up every lease it holds to
  an attended task; so does a transaction still collecting its set;
* a task takes leases only in (site, account) order, so no two can deadlock;
* a lease lasts 10 minutes (renewed each minute while running; 1 hour while
  suspended). A lapsed lease whose holder has a commit in flight stays
  ``expiring``, unavailable to others, until the commit is read back;
* every grant raises the account's fence, so a holder can tell before a commit
  whether anyone held the account since its duplicate check.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from ..ports import Clock, Event, EventSink, EventType
from ..schema import (AccountLease, AccountRef, IdentityMode, IllegalTransition, KernelUnit, LeaseState,
                      canonical_json, constants, next_state)
from ..store import Database
from . import defects
from .errors import CommitInFlight, KernelRefused, LeaseOrderViolation, LeaseWaitTimeout
from .waits import Wakeup, granted_or_undone, pause

logger = logging.getLogger("hydra_aci.core.kernel")

_DONE_TASKS = ("done", "partial", "failed", "cancelled")


def account_key(account: AccountRef) -> str:
    """The lease's id in the store and in :meth:`SqliteKernel.state_of`."""

    return canonical_json(list(account.order_key)).decode()


def _instant(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _account(row: sqlite3.Row) -> AccountRef:
    return AccountRef(site=row["site"], account_id=row["account_id"], identity=IdentityMode(row["identity"]))


def _lease(row: sqlite3.Row) -> AccountLease:
    return AccountLease(account=_account(row), task=row["task_id"], state=LeaseState(row["state"]),
                        attended=bool(row["attended"]), suspended=bool(row["suspended"]),
                        acquired_at=_instant(row["acquired_at"]), renewed_at=_instant(row["renewed_at"]),
                        expires_at=_instant(row["expires_at"]))


def in_flight(conn: sqlite3.Connection, task_id: str, site: str | None = None) -> bool:
    """A commit this task sent and has not read back (``attempting``)."""

    row = conn.execute("SELECT 1 FROM effects WHERE task_id = ? AND state = 'attempting' "
                       "AND (? IS NULL OR site = ?) LIMIT 1", (task_id, site, site)).fetchone()
    return row is not None


@dataclass
class _Attempt:
    lease: AccountLease | None = None
    holder: AccountLease | None = None
    lost: bool = False  # something a transaction already held was given up
    granted: bool = False  # newly granted by this call
    yielded: str | None = None
    error: Exception | None = None


class SqliteLeases:
    """:class:`~hydra_aci.core.ports.LeaseTable`, with waiting, transactions and reaping."""

    def __init__(self, db: Database, clock: Clock, *, events: EventSink | None = None, poll_s: float = 1.0) -> None:
        self.db = db
        self.clock = clock
        self.events = events
        self.poll_s = poll_s
        self.stale_s = max(30.0, 5 * poll_s)  # a waiter that stopped asking loses its place
        self._wake = Wakeup()

    def _now(self) -> float:
        return self.clock.now().timestamp()

    def notify(self) -> None:
        self._wake.notify()

    # -- inside one write transaction -----------------------------------------

    @staticmethod
    def _row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = conn.execute("SELECT * FROM leases WHERE account = ?", (key,)).fetchone()
        return row

    @staticmethod
    def _free(conn: sqlite3.Connection, row: sqlite3.Row, event: str) -> None:
        next_state(KernelUnit.LEASE, row["state"], event)
        conn.execute("DELETE FROM leases WHERE account = ?", (row["account"],))

    def _current(self, conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        """The lease as it stands now: lapse and expiry applied."""

        row = self._row(conn, key)
        if row is None:
            return None
        if row["state"] == LeaseState.HELD and row["expires_at"] <= self._now():
            state = next_state(KernelUnit.LEASE, row["state"], "miss_renewal")
            conn.execute("UPDATE leases SET state = ?, collecting = 0 WHERE account = ?", (state, key))
            row = self._row(conn, key)
            assert row is not None
        if row["state"] == LeaseState.EXPIRING and not in_flight(conn, row["task_id"], row["site"]):
            self._free(conn, row, "expire")
            self.record_loss_in(conn, row)  # resume() reports it: take it again and recheck
            return None
        return row

    def _extend(self, conn: sqlite3.Connection, key: str, *, suspended: bool, collecting: bool) -> None:
        now = self._now()
        hold = constants.LEASE_SUSPENDED_HOLD_S if suspended else constants.LEASE_TTL_S
        conn.execute("UPDATE leases SET renewed_at = ?, expires_at = ?, suspended = ?, collecting = ?, owner = ? "
                     "WHERE account = ?", (now, now + hold, int(suspended), int(collecting), self.db.instance_id, key))

    def _yields_to_person(self, conn: sqlite3.Connection, row: sqlite3.Row, *, collecting_asker: bool) -> bool:
        if row["state"] != LeaseState.HELD or in_flight(conn, row["task_id"]):
            return False
        if row["suspended"]:
            return True
        # Two attended transactions never take from each other: the fixed order settles them.
        return bool(row["collecting"]) and not (row["attended"] and collecting_asker)

    @staticmethod
    def record_loss_in(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        """Remember that a task lost this lease, so :meth:`resume` tells it."""

        conn.execute("INSERT OR REPLACE INTO lease_yields (task_id, account, record) VALUES (?, ?, ?)",
                     (row["task_id"], row["account"], _account(row).to_json().decode()))

    def _yield_all(self, conn: sqlite3.Connection, task_id: str) -> None:
        """All or nothing: a transaction is never left holding half its set."""

        for row in conn.execute("SELECT * FROM leases WHERE task_id = ? AND state = 'held'", (task_id,)).fetchall():
            self._free(conn, row, "release")
            self.record_loss_in(conn, row)

    def _sweep_task(self, conn: sqlite3.Connection, task_id: str) -> None:
        for (key,) in conn.execute("SELECT account FROM leases WHERE task_id = ?", (task_id,)).fetchall():
            self._current(conn, key)

    def _grant(self, conn: sqlite3.Connection, account: AccountRef, key: str, task_id: str, *, attended: bool,
               collecting: bool) -> AccountLease:
        """``free -> held`` with the next fence number for the account."""

        now = self._now()
        previous = conn.execute("SELECT fence FROM fences WHERE account = ?", (key,)).fetchone()
        fence = (previous[0] if previous else 0) + 1
        conn.execute("INSERT OR REPLACE INTO fences (account, fence) VALUES (?, ?)", (key, fence))
        state = next_state(KernelUnit.LEASE, LeaseState.FREE, "acquire")
        conn.execute(
            "INSERT INTO leases (account, site, account_id, identity, task_id, state, attended, suspended, "
            "collecting, fence, acquired_at, renewed_at, expires_at, owner) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
            (key, account.site, account.account_id, account.identity.value, task_id, state, int(attended),
             int(collecting), fence, now, now, now + constants.LEASE_TTL_S, self.db.instance_id))
        conn.execute("DELETE FROM lease_waiters WHERE account = ? AND task_id = ?", (key, task_id))
        granted = self._row(conn, key)
        assert granted is not None
        return _lease(granted)

    def _attempt(self, conn: sqlite3.Connection, account: AccountRef, task_id: str, *, attended: bool,
                 collecting: bool, require: Sequence[AccountRef], caller: str) -> _Attempt:
        now = self._now()
        key = account_key(account)
        task = conn.execute("SELECT state FROM unit_states WHERE unit = 'task' AND id = ?", (task_id,)).fetchone()
        if task is not None and task[0] in _DONE_TASKS:  # reading back needs no lease; writing is over
            defects.record(conn, unit="lease", unit_id=key, state="free", event="acquire", target=f"task {task[0]}",
                           caller=caller, owner=self.db.instance_id, at=self.clock.now())
            return _Attempt(error=KernelRefused(f"task {task_id} is {task[0]}; it writes nothing more"))
        for held in require:
            row = self._current(conn, account_key(held))
            if row is None or row["task_id"] != task_id or row["state"] != LeaseState.HELD:
                return _Attempt(lost=True)
        row = self._current(conn, key)
        if row is not None and row["task_id"] == task_id:
            if row["state"] == LeaseState.HELD:
                self._extend(conn, key, suspended=False, collecting=collecting or bool(row["collecting"]))
                conn.execute("DELETE FROM lease_waiters WHERE account = ? AND task_id = ?", (key, task_id))
                fresh = self._row(conn, key)
                assert fresh is not None
                return _Attempt(lease=_lease(fresh))
            # Kept for a commit in flight: its holder takes it straight back to reconcile,
            # never through the queue (another task must not write until then).
            self._free(conn, row, "release")
            return _Attempt(lease=self._grant(conn, account, key, task_id, attended=attended, collecting=collecting),
                            granted=True)
        else:
            later = [r for r in conn.execute(
                "SELECT site, account_id, identity FROM leases WHERE task_id = ? AND state = 'held'", (task_id,))
                if (r[0], r[1], r[2]) > account.order_key]
            if later:
                defects.record(conn, unit="lease", unit_id=key, state="free", event="acquire",
                               target="out of order", caller=caller, owner=self.db.instance_id,
                               at=self.clock.now())
                return _Attempt(error=LeaseOrderViolation(
                    f"task {task_id} holds {later[0][0]} and asked for {account.site}: take leases by site, "
                    "then account, before the first prepare"))
        conn.execute(
            "INSERT INTO lease_waiters (account, task_id, attended, collecting, passed_over, since, seen_at, owner) "
            "VALUES (?, ?, ?, ?, 0, ?, ?, ?) ON CONFLICT (account, task_id) DO UPDATE SET "
            "attended = excluded.attended, collecting = excluded.collecting, seen_at = excluded.seen_at, "
            "owner = excluded.owner",
            (key, task_id, int(attended), int(collecting), now, now, self.db.instance_id))
        yielded = None
        if row is not None:
            if attended and self._yields_to_person(conn, row, collecting_asker=collecting):
                yielded = str(row["task_id"])
                self._yield_all(conn, yielded)
                row = self._current(conn, key)
            if row is not None:
                return _Attempt(holder=_lease(row), yielded=yielded)
        conn.execute("DELETE FROM lease_waiters WHERE account = ? AND seen_at < ?", (key, now - self.stale_s))
        head = conn.execute(
            "SELECT seq, task_id FROM lease_waiters WHERE account = ? "
            "ORDER BY attended DESC, (passed_over >= ?) DESC, seq LIMIT 1",
            (key, constants.LEASE_PASSED_OVER_LIMIT)).fetchone()
        if head["task_id"] != task_id:
            return _Attempt(yielded=yielded)
        lease = self._grant(conn, account, key, task_id, attended=attended, collecting=collecting)
        # Everyone who asked earlier and is still waiting has been passed over.
        conn.execute("UPDATE lease_waiters SET passed_over = passed_over + 1 WHERE account = ? AND seq < ?",
                     (key, head["seq"]))
        return _Attempt(lease=lease, yielded=yielded, granted=True)

    def claim_commit_in(self, conn: sqlite3.Connection, account: AccountRef, task_id: str,
                        fence: int | None) -> tuple[str, str | None]:
        """For a commit about to leave: ``(lease state, why not)``; renews the lease when it may."""

        key = account_key(account)
        row = self._current(conn, key)
        state = LeaseState.FREE.value if row is None else str(row["state"])
        if row is None or row["task_id"] != task_id or row["state"] != LeaseState.HELD or row["suspended"]:
            return state, "the task does not hold the account's write lease"
        if fence is not None and self._fence(conn, key) != fence:
            return state, "the account was granted again since the duplicate check"
        next_state(KernelUnit.LEASE, state, "renew")
        self._extend(conn, key, suspended=False, collecting=False)
        return state, None

    @staticmethod
    def _fence(conn: sqlite3.Connection, key: str) -> int:
        row = conn.execute("SELECT fence FROM fences WHERE account = ?", (key,)).fetchone()
        return int(row[0]) if row else 0

    def suspend_in(self, conn: sqlite3.Connection, task_id: str) -> None:
        self._sweep_task(conn, task_id)  # a lapsed lease is not revived by the hour's hold
        conn.execute("UPDATE leases SET suspended = 1, expires_at = ? WHERE task_id = ? AND state = 'held'",
                     (self._now() + constants.LEASE_SUSPENDED_HOLD_S, task_id))

    def unsuspend_in(self, conn: sqlite3.Connection, task_id: str) -> None:
        self._sweep_task(conn, task_id)  # an hour passed: the lease is gone, not resumed
        now = self._now()
        conn.execute("UPDATE leases SET suspended = 0, renewed_at = ?, expires_at = ? "
                     "WHERE task_id = ? AND state = 'held' AND suspended = 1",
                     (now, now + constants.LEASE_TTL_S, task_id))

    def release_task_in(self, conn: sqlite3.Connection, task_id: str) -> list[AccountRef]:
        """Give up everything a task holds except leases covering a commit in flight."""

        kept = []
        for row in conn.execute("SELECT * FROM leases WHERE task_id = ?", (task_id,)).fetchall():
            if in_flight(conn, task_id, row["site"]):
                kept.append(_account(row))
            else:
                self._free(conn, row, "release")
        conn.execute("DELETE FROM lease_waiters WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM lease_yields WHERE task_id = ?", (task_id,))
        return kept

    # -- the port -------------------------------------------------------------

    async def _ask(self, account: AccountRef, task_id: str, *, attended: bool, collecting: bool,
                   require: Sequence[AccountRef], caller: str) -> _Attempt:
        async def undo(result: _Attempt) -> None:
            if result.granted:  # the cancelled caller never learns of it
                await self._drop([account], task_id)

        attempt = await granted_or_undone(self.db.write(lambda c: self._attempt(
            c, account, task_id, attended=attended, collecting=collecting, require=require, caller=caller)), undo)
        if attempt.error is not None:
            raise attempt.error
        if attempt.yielded:
            logger.info("task %s yielded its leases to attended task %s", attempt.yielded, task_id)
            self.notify()
        return attempt

    async def try_acquire(self, account: AccountRef, task_id: str, *, attended: bool) -> AccountLease | None:
        """The lease, or None while another task holds it or is ahead in the queue."""

        attempt = await self._ask(account, task_id, attended=attended, collecting=False, require=(),
                                  caller=defects.caller_name())
        return attempt.lease

    async def renew(self, account: AccountRef, task_id: str) -> AccountLease:
        key, caller = account_key(account), defects.caller_name()

        def job(conn: sqlite3.Connection) -> AccountLease | IllegalTransition:
            row = self._current(conn, key)
            if row is None or row["task_id"] != task_id or row["state"] != LeaseState.HELD:
                state = str(row["state"]) if row is not None else LeaseState.FREE.value
                defects.record(conn, unit="lease", unit_id=key, state=state, event="renew", target=None,
                               caller=caller, owner=self.db.instance_id, at=self.clock.now())
                return IllegalTransition(KernelUnit.LEASE, state, "renew")
            next_state(KernelUnit.LEASE, row["state"], "renew")
            self._extend(conn, key, suspended=bool(row["suspended"]), collecting=bool(row["collecting"]))
            fresh = self._row(conn, key)
            assert fresh is not None
            return _lease(fresh)

        result = await self.db.write(job)
        if isinstance(result, IllegalTransition):
            raise result
        return result

    async def release(self, account: AccountRef, task_id: str) -> None:
        key, caller = account_key(account), defects.caller_name()

        def job(conn: sqlite3.Connection) -> Exception | None:
            row = self._current(conn, key)
            state = str(row["state"]) if row is not None else LeaseState.FREE.value
            error: Exception
            if row is None or row["task_id"] != task_id:
                target, error = None, IllegalTransition(KernelUnit.LEASE, state, "release")
            elif in_flight(conn, task_id, row["site"]):
                target = "commit in flight"
                error = CommitInFlight(f"the account on {account.site} stays leased until the commit is read back")
            else:
                self._free(conn, row, "release")
                return None
            defects.record(conn, unit="lease", unit_id=key, state=state, event="release", target=target,
                           caller=caller, owner=self.db.instance_id, at=self.clock.now())
            return error

        error = await self.db.write(job)
        if error is not None:
            raise error
        self.notify()

    async def state(self, key: str) -> str:
        """``free``, ``held`` or ``expiring`` for the lease with id ``account_key(account)``."""

        def job(conn: sqlite3.Connection) -> str:
            row = self._current(conn, key)
            return LeaseState.FREE.value if row is None else str(row["state"])

        return await self.db.write(job)

    async def holder(self, account: AccountRef) -> AccountLease | None:
        key = account_key(account)

        def job(conn: sqlite3.Connection) -> AccountLease | None:
            row = self._current(conn, key)
            return None if row is None else _lease(row)

        return await self.db.write(job)

    async def suspend(self, task_id: str) -> None:
        """The task waits for the person: its leases may now yield, and last an hour."""

        await self.db.write(lambda c: self.suspend_in(c, task_id))
        self.notify()

    # -- beyond the port ------------------------------------------------------

    async def resume(self, task_id: str) -> list[AccountRef]:
        """Un-suspend; return the accounts it lost while away (yielded or expired).

        Take each again (in order) and repeat the duplicate and foreign-item
        checks before any commit: another task may have written in between.
        """

        def job(conn: sqlite3.Connection) -> list[AccountRef]:
            self.unsuspend_in(conn, task_id)
            lost = [AccountRef.model_validate_json(r[0]) for r in
                    conn.execute("SELECT record FROM lease_yields WHERE task_id = ?", (task_id,))]
            conn.execute("DELETE FROM lease_yields WHERE task_id = ?", (task_id,))
            return sorted(lost, key=lambda a: a.order_key)

        return await self.db.write(job)

    async def release_task(self, task_id: str) -> list[AccountRef]:
        """Release all of a task's leases; return those kept for a commit in flight."""

        kept = await self.db.write(lambda c: self.release_task_in(c, task_id))
        self.notify()
        return kept

    async def fence(self, account: AccountRef) -> int:
        """The number of the latest grant on this account (compare before a commit)."""

        key = account_key(account)
        return await self.db.read(lambda c: self._fence(c, key))

    async def write_in_progress(self, account: AccountRef, reader_task_id: str) -> AccountLease | None:
        """Another task's write lease on this account: mark the reader's rows (SPN-97)."""

        held = await self.holder(account)
        return held if held is not None and held.task != reader_task_id else None

    async def _abandon(self, account: AccountRef, task_id: str) -> None:
        key = account_key(account)
        await self.db.write(lambda c: c.execute("DELETE FROM lease_waiters WHERE account = ? AND task_id = ?",
                                                (key, task_id)))
        self.notify()

    def _cap(self, attended: bool, wait_cap_s: float | None) -> float:
        if wait_cap_s is not None:
            return wait_cap_s
        return constants.LEASE_WAIT_ATTENDED_S if attended else constants.LEASE_WAIT_UNATTENDED_S

    async def _wait_for(self, account: AccountRef, task_id: str, *, attended: bool, deadline: float,
                        collecting: bool, require: Sequence[AccountRef], caller: str) -> AccountLease | None:
        """Block until granted; None if something required was yielded; raise at the deadline."""

        announced = False
        try:
            while True:
                wake = self._wake.current()
                attempt = await self._ask(account, task_id, attended=attended, collecting=collecting,
                                          require=require, caller=caller)
                if attempt.lost:
                    await self._abandon(account, task_id)
                    return None
                if attempt.lease is not None:
                    return attempt.lease
                remaining = deadline - self.clock.monotonic()
                if remaining <= 0:
                    holder = await self.holder(account)
                    await self._abandon(account, task_id)
                    raise LeaseWaitTimeout(account, holder)
                if not announced and self.events is not None:
                    holding = attempt.holder
                    line = (f"waiting for the account on {account.site}, held by task {holding.task} since "
                            f"{holding.acquired_at:%H:%M} UTC" if holding else
                            f"waiting for the account on {account.site}, behind another task")
                    await self.events.emit(Event(EventType.WAIT, self.clock.now(), task=task_id, line=line,
                                                 data={"site": account.site,
                                                       "holder": holding.task if holding else None}))
                    announced = True
                await pause(self.clock, wake, min(self.poll_s, remaining))
        except asyncio.CancelledError:
            await self._abandon(account, task_id)
            raise

    async def acquire(self, account: AccountRef, task_id: str, *, attended: bool,
                      wait_cap_s: float | None = None) -> AccountLease:
        """Wait for one lease, up to 30 min attended or 6 h unattended."""

        deadline = self.clock.monotonic() + self._cap(attended, wait_cap_s)
        lease = await self._wait_for(account, task_id, attended=attended, deadline=deadline, collecting=False,
                                     require=(), caller=defects.caller_name())
        assert lease is not None  # nothing was required, so nothing can be lost
        return lease

    async def acquire_all(self, accounts: Sequence[AccountRef], task_id: str, *, attended: bool,
                          wait_cap_s: float | None = None) -> list[AccountLease]:
        """A transaction's whole set, taken one at a time in (site, account) order.

        Until all are held the set yields to an attended task and is then retaken
        from the start. The wait cap covers the whole set; past it, everything is
        released and the error names the account being waited for.
        """

        caller = defects.caller_name()
        ordered = sorted({account_key(a): a for a in accounts}.values(), key=lambda a: a.order_key)
        deadline = self.clock.monotonic() + self._cap(attended, wait_cap_s)
        while True:
            held: list[AccountRef] = []
            try:
                for account in ordered:
                    lease = await self._wait_for(account, task_id, attended=attended, deadline=deadline,
                                                 collecting=True, require=tuple(held), caller=caller)
                    if lease is None:
                        break
                    held.append(account)
                else:
                    sealed = await self.db.write(lambda c: self._seal(c, ordered, task_id))
                    if sealed is not None:
                        return sealed
            except BaseException:
                await self._drop(held, task_id)
                raise
            await self._drop(held, task_id)

    def _seal(self, conn: sqlite3.Connection, accounts: Sequence[AccountRef], task_id: str) -> list[AccountLease] | None:
        rows = [self._current(conn, account_key(a)) for a in accounts]
        if any(r is None or r["task_id"] != task_id or r["state"] != LeaseState.HELD for r in rows):
            return None
        conn.execute("UPDATE leases SET collecting = 0 WHERE task_id = ?", (task_id,))
        return [_lease(r) for r in rows if r is not None]

    async def _drop(self, accounts: Sequence[AccountRef], task_id: str) -> None:
        def job(conn: sqlite3.Connection) -> None:
            for account in accounts:
                row = self._current(conn, account_key(account))
                if row is not None and row["task_id"] == task_id and not in_flight(conn, task_id, row["site"]):
                    self._free(conn, row, "release")

        await self.db.write(job)
        self.notify()

    async def heartbeat(self) -> int:
        """Renew this process's leases whose task is running; return how many."""

        def job(conn: sqlite3.Connection) -> int:
            renewed = 0
            for row in conn.execute("SELECT * FROM leases WHERE owner = ? AND state = 'held' AND suspended = 0",
                                    (self.db.instance_id,)).fetchall():
                task = conn.execute("SELECT state FROM unit_states WHERE unit = 'task' AND id = ?",
                                    (row["task_id"],)).fetchone()
                if (task is not None and task[0] in (*_DONE_TASKS, "suspended")) or row["expires_at"] <= self._now():
                    continue
                next_state(KernelUnit.LEASE, row["state"], "renew")
                self._extend(conn, row["account"], suspended=False, collecting=bool(row["collecting"]))
                renewed += 1
            return renewed

        return await self.db.write(job)

    async def reap(self) -> int:
        """Apply expiry to every lease and forget waiters that stopped asking; return leases freed."""

        def job(conn: sqlite3.Connection) -> int:
            conn.execute("DELETE FROM lease_waiters WHERE seen_at < ?", (self._now() - self.stale_s,))
            keys = [r[0] for r in conn.execute("SELECT account FROM leases")]
            return sum(self._current(conn, key) is None for key in keys)

        freed = await self.db.write(job)
        if freed:
            self.notify()
        return freed
