"""Checkpoints after verified steps, and resume with reconciliation (§14.11).

Why: after a crash or a change of device the ledgers alone say what was done.
A checkpoint never holds a half-committed write; a resume reads back every
unsettled commit (never re-sends), keeps the person's limits, and re-reads the
site values the remaining steps depend on before anything acts on them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from ..ports import CheckpointStore, Clock, ExecutionContext, LedgerStore, PauseStore
from ..schema import (Checkpoint, ConstraintLedger, EffectEntry, EffectState, PauseRecord, PauseState, PlanProgram,
                      SiteSession, TimedValue, TypedValue, canonical_json, jsonable)
from .ledger import UNSETTLED
from .writer import HydraWriter

__all__ = ["Rereader", "Resumption", "TaskJournal"]


class Rereader(Protocol):
    async def reread(self, name: str, value: TimedValue, context: ExecutionContext) -> TimedValue | None:
        """The same value read from the site again; None when it is gone."""
        ...


@dataclass(frozen=True)
class Resumption:
    checkpoint: Checkpoint | None
    effects: tuple[EffectEntry, ...]
    constraints: ConstraintLedger
    bindings: Mapping[str, TypedValue] = field(default_factory=dict)  # still good to use
    contradicted: Mapping[str, tuple[TimedValue, TimedValue | None]] = field(default_factory=dict)
    unchecked: tuple[str, ...] = ()  # site values nobody re-read
    open_pauses: tuple[PauseRecord, ...] = ()
    expired_pauses: tuple[PauseRecord, ...] = ()  # ask again; their answers no longer count

    @property
    def done(self) -> frozenset[str]:
        """Intents a new plan must never send again."""

        return frozenset(e.intent_id for e in self.effects if e.state is not EffectState.FAILED)

    @property
    def unsettled(self) -> tuple[EffectEntry, ...]:
        return tuple(e for e in self.effects if e.state in UNSETTLED)


class TaskJournal:
    def __init__(self, checkpoints: CheckpointStore, ledger: LedgerStore, pauses: PauseStore, writer: HydraWriter,
                 *, clock: Clock) -> None:
        self.checkpoints, self.ledger, self.pauses, self.writer, self.clock = checkpoints, ledger, pauses, writer, clock

    async def checkpoint(self, task_id: str, node_id: str, step: int, context: ExecutionContext, *,
                         plan: PlanProgram | None = None, pointer: str = "",
                         bindings: Mapping[str, TypedValue] | None = None, open_questions: Sequence[str] = (),
                         sessions: Sequence[SiteSession] = ()) -> Checkpoint:
        """Settle any commit in flight by reading it back, then save (no half-committed write)."""

        effects = tuple([await self.writer._reconcile(task_id, e, context) if e.state is EffectState.ATTEMPTING else e
                         for e in await self.ledger.effects(task_id)])
        record = Checkpoint(task=task_id, node=node_id, step=step, at=self.clock.now(), plan=plan, pointer=pointer,
                            bindings=dict(bindings or {}), effects=effects,
                            constraints=await self.ledger.constraints(task_id),
                            open_questions=tuple(open_questions), sessions=tuple(sessions))
        await self.checkpoints.save_checkpoint(record)
        return record

    async def resume(self, task_id: str, context: ExecutionContext, *,
                     reread: Rereader | None = None) -> Resumption:
        latest = await self.checkpoints.latest_checkpoint(task_id)
        effects = tuple(await self.writer.reconcile(task_id, context))
        limits = await self.ledger.constraints(task_id)
        if latest is not None:  # never dropped, wherever they were recorded
            known = {c.id for c in limits.constraints}
            limits = limits.add(*[c for c in latest.constraints.constraints if c.id not in known])
        kept: dict[str, TypedValue] = {}
        contradicted: dict[str, tuple[TimedValue, TimedValue | None]] = {}
        unchecked: list[str] = []
        for name, value in (latest.bindings if latest is not None else {}).items():
            if not isinstance(value, TimedValue):
                kept[name] = value  # the person's own words do not change
                continue
            if reread is None:
                kept[name] = value
                unchecked.append(name)
                continue
            try:
                now = await reread.reread(name, value, context)
            except Exception:  # unreadable is not unchanged
                now = None
            if now is None or canonical_json(jsonable(now.value)) != canonical_json(jsonable(value.value)):
                contradicted[name] = (value, now)
            else:
                kept[name] = now
        open_pauses: list[PauseRecord] = []
        expired: list[PauseRecord] = []
        for record in await self.pauses.open_pauses(task_id):
            state = record.resolve(self.clock.now()).state
            (expired if state is PauseState.EXPIRED else open_pauses).append(record)
        return Resumption(latest, effects, limits, kept, contradicted, tuple(unchecked), tuple(open_pauses),
                          tuple(expired))
