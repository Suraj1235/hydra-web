"""The effect ledger's write side: ledgered before the send, settled by read-back (§14.11.2).

The store enforces the state machine (an ``attempting`` intent is never written
``attempting`` again) and the kernel's ``begin_commit`` joins the lease, the
task state and the write-ahead in one transaction. Both are used when present.
"""

from __future__ import annotations

from typing import Protocol

from ..ports import Clock, LedgerStore, LeaseTable
from ..schema import (AccountRef, CapabilityCall, EffectEntry, EffectState, LiteralValue, LeaseState, SourcePolicy,
                      VarRef, Capability)
from .errors import AlreadySent, WriteRefused
from .inverse import Undo

__all__ = ["CommitRecorder", "EffectLedger", "UNSETTLED"]

UNSETTLED = (EffectState.ATTEMPTING, EffectState.UNCONFIRMED)


class CommitRecorder(Protocol):
    """:meth:`hydra_aci.core.kernel.SqliteKernel.begin_commit`."""

    async def begin_commit(self, account: AccountRef, task_id: str, entry: EffectEntry, *,
                           fence: int | None = None) -> None: ...


class EffectLedger:
    def __init__(self, store: LedgerStore, *, clock: Clock, leases: LeaseTable,
                 recorder: CommitRecorder | None = None) -> None:
        self.store, self.clock, self.leases, self.recorder = store, clock, leases, recorder

    def entry(self, capability: Capability, intent: str, undo: Undo, *, record_id: str | None = None,
              state: EffectState = EffectState.ATTEMPTING, read_back: str | None = None) -> EffectEntry:
        inverse = None
        if undo.capability is not None and undo.id_param is not None:
            value = (LiteralValue(value=record_id, policy=SourcePolicy.PAGE_OPTION) if record_id
                     else VarRef(name="record", path=("id",)))
            inverse = CapabilityCall(name="undo", capability=undo.capability.id, args={undo.id_param: value})
        return EffectEntry(site=capability.site, intent_id=intent, operation=capability.op_key, at=self.clock.now(),
                           state=state, read_back=read_back, inverse=inverse, cannot_undo=inverse is None)

    async def begin(self, account: AccountRef, task_id: str, entry: EffectEntry, *, fence: int | None) -> None:
        """Write ahead. Raises, and then nothing may be sent."""

        prior = await self.store.effect_by_intent(entry.intent_id)
        if prior is not None and prior.state is not EffectState.FAILED:
            raise AlreadySent(prior)
        if self.recorder is not None:
            await self.recorder.begin_commit(account, task_id, entry, fence=fence)
            return
        holder = await self.leases.holder(account)
        if holder is None or holder.task != task_id or holder.state is not LeaseState.HELD:
            raise WriteRefused("the task does not hold the account's write lease")
        await self.store.put_effect(task_id, entry)

    async def settle(self, task_id: str, entry: EffectEntry, state: EffectState, *,
                     read_back: str | None = None) -> EffectEntry:
        settled = entry.evolve(state=state, read_back=read_back or entry.read_back)  # ``at`` stays the send's time
        await self.store.put_effect(task_id, settled)
        return settled
