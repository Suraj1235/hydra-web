"""Kernel state tables, account leases and the task record (§13.8).

Why as data: "any other transition is rejected and logged". One table, used by
the kernel and by tests, means a step cannot run against a closed browser or a
cancelled task. ``waiting`` may end partial, blocked or failed on timeout, and
cancel is allowed from every non-terminal state (our reading of Table 35's gaps;
a cancelled node, which has no cancelled state, ends partial).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any, Final

from .base import Id, NonEmpty, SchemaModel, ShortText, Timestamp
from .callers import PERSON, Caller
from .enums import IdentityMode, NodeStatus
from .identity import SiteKey


class TaskState(StrEnum):
    CREATED = "created"
    PLANNED = "planned"
    RUNNING = "running"
    WAITING = "waiting"
    SUSPENDED = "suspended"
    DONE = "done"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ContextState(StrEnum):
    REQUESTED = "requested"
    LIVE = "live"
    NAVIGATING = "navigating"
    IDLE = "idle"
    LOST = "lost"
    CLOSED = "closed"


class LeaseState(StrEnum):
    FREE = "free"
    HELD = "held"
    EXPIRING = "expiring"


class KernelUnit(StrEnum):
    TASK = "task"
    NODE = "node"
    CONTEXT = "context"
    LEASE = "lease"


def _table(rows: Iterable[tuple[Any, str, Any]]) -> Mapping[tuple[str, str], frozenset[str]]:
    out: dict[tuple[str, str], set[str]] = {}
    for sources, event, targets in rows:
        for source in sources if isinstance(sources, tuple) else (sources,):
            out.setdefault((str(source), event), set()).update(
                str(t) for t in (targets if isinstance(targets, tuple) else (targets,)))
    return {key: frozenset(value) for key, value in out.items()}


_T, _N, _C, _L = TaskState, NodeStatus, ContextState, LeaseState
_TASK_OPEN = (_T.CREATED, _T.PLANNED, _T.RUNNING, _T.WAITING, _T.SUSPENDED)
_NODE_OPEN = (_N.PENDING, _N.READY, _N.RUNNING, _N.WAITING, _N.PAUSED)

TRANSITIONS: Final[Mapping[KernelUnit, Mapping[tuple[str, str], frozenset[str]]]] = {
    KernelUnit.TASK: _table([
        (_T.CREATED, "plan", _T.PLANNED), (_T.PLANNED, "start", _T.RUNNING), (_T.RUNNING, "wait", _T.WAITING),
        ((_T.WAITING, _T.SUSPENDED), "resume", _T.RUNNING), ((_T.RUNNING, _T.WAITING), "suspend", _T.SUSPENDED),
        (_T.RUNNING, "finish", (_T.DONE, _T.PARTIAL, _T.FAILED)), (_T.WAITING, "timeout", (_T.PARTIAL, _T.FAILED)),
        (_TASK_OPEN, "cancel", _T.CANCELLED),
    ]),
    KernelUnit.NODE: _table([
        (_N.PENDING, "ready", _N.READY), (_N.READY, "run", _N.RUNNING), (_N.RUNNING, "wait", _N.WAITING),
        (_N.RUNNING, "pause", _N.PAUSED), ((_N.WAITING, _N.PAUSED), "resume", _N.RUNNING),
        (_N.RUNNING, "finish", (_N.DONE, _N.PARTIAL, _N.UNSURE, _N.BLOCKED, _N.FAILED)),
        (_N.WAITING, "timeout", (_N.PARTIAL, _N.BLOCKED, _N.FAILED)), (_NODE_OPEN, "cancel", _N.PARTIAL),
    ]),
    KernelUnit.CONTEXT: _table([
        (_C.REQUESTED, "open", _C.LIVE), (_C.LIVE, "navigate", _C.NAVIGATING), (_C.NAVIGATING, "settle", _C.LIVE),
        (_C.LIVE, "release", _C.IDLE), (_C.IDLE, "lease", _C.LIVE),
        ((_C.REQUESTED, _C.LIVE, _C.NAVIGATING, _C.IDLE, _C.LOST), "crash", _C.LOST),
        ((_C.LOST, _C.IDLE), "close", _C.CLOSED),
    ]),
    KernelUnit.LEASE: _table([
        (_L.FREE, "acquire", _L.HELD), (_L.HELD, "renew", _L.HELD), (_L.HELD, "miss_renewal", _L.EXPIRING),
        ((_L.HELD, _L.EXPIRING), "release", _L.FREE), (_L.EXPIRING, "expire", _L.FREE),
    ]),
}


class IllegalTransition(RuntimeError):
    """Rejected and logged as a defect; the unit stays where it was."""

    def __init__(self, unit: KernelUnit, state: str, event: str, to: str | None = None) -> None:
        self.unit, self.state, self.event, self.to = unit, state, event, to
        target = f" -> {to}" if to else ""
        super().__init__(f"illegal {unit} transition: {event}{target} from {state}")


def next_state(unit: KernelUnit, state: str, event: str, to: str | None = None) -> str:
    """The state after ``event``; ``to`` picks among several targets (e.g. finish)."""

    targets = TRANSITIONS[unit].get((str(state), event))
    if targets is None:
        raise IllegalTransition(unit, str(state), event, to)
    if to is None:
        if len(targets) != 1:
            raise IllegalTransition(unit, str(state), event, "unspecified target")
        return next(iter(targets))
    if str(to) not in targets:
        raise IllegalTransition(unit, str(state), event, str(to))
    return str(to)


class AccountRef(SchemaModel):
    """One sign-in of the person's on one site."""

    site: SiteKey
    identity: IdentityMode
    account_id: NonEmpty

    @property
    def order_key(self) -> tuple[str, str, str]:
        """Leases are taken by site then account, so no two tasks deadlock."""

        return (self.site, self.account_id, self.identity.value)


class AccountLease(SchemaModel):
    """One writer per account, held by the task from first prepare to confirm."""

    account: AccountRef
    task: Id
    state: LeaseState = LeaseState.HELD
    attended: bool = True
    suspended: bool = False
    acquired_at: Timestamp
    renewed_at: Timestamp
    expires_at: Timestamp


class TaskRecord(SchemaModel):
    """A task as the kernel persists it (our definition)."""

    id: Id
    goal: ShortText
    root: Id | None = None
    state: TaskState = TaskState.CREATED
    asked_by: Caller = PERSON
    attended: bool = True
    created_at: Timestamp
    updated_at: Timestamp
