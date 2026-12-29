"""A virtual clock that drives concurrent tasks, and account helpers for kernel tests."""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from collections.abc import Awaitable
from datetime import datetime, timedelta
from typing import Any

from hydra_aci.core import schema as s
from hydra_aci.core.testing import START


class VirtualClock:
    """Time jumps to the next sleeper only once every driven task is asleep on it.

    Real work (the store's thread) takes real time without moving the clock; a
    task blocked on something else lets the clock jump after 30 ms of quiet.
    """

    def __init__(self, start: datetime = START) -> None:
        self.start = start
        self.elapsed = 0.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        return self.elapsed

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self.elapsed + seconds, next(self._order), future))
        await future

    def _asleep(self) -> int:
        while self._sleepers and self._sleepers[0][2].done():
            heapq.heappop(self._sleepers)
        return sum(not f.done() for _, _, f in self._sleepers)

    def _jump(self) -> None:
        wake = self._sleepers[0][0]
        self.elapsed = max(self.elapsed, wake)
        while self._sleepers and self._sleepers[0][0] <= wake:
            future = heapq.heappop(self._sleepers)[2]
            if not future.done():
                future.set_result(None)

    async def run(self, *aws: Awaitable[Any], background: tuple[asyncio.Task[Any], ...] = (),
                  limit_s: float = 10_000_000, quiet_s: float = 0.03) -> list[Any]:
        """Drive the awaitables to completion, moving virtual time as they sleep.

        ``background`` tasks (upkeep) must be asleep too before time moves, so
        no time passes while they are working.
        """

        tasks = [asyncio.ensure_future(a) for a in aws]
        quiet_since = time.monotonic()
        seen = -1
        while not all(t.done() for t in tasks):
            await asyncio.sleep(0.001)
            asleep = self._asleep()
            pending = sum(not t.done() for t in (*tasks, *background))
            if asleep != seen:
                seen, quiet_since = asleep, time.monotonic()
            if self._sleepers and (asleep >= pending or time.monotonic() - quiet_since > quiet_s):
                self._jump()
                quiet_since = time.monotonic()
            if self.elapsed > limit_s:
                for task in tasks:
                    task.cancel()
                raise AssertionError(f"tasks still running after {limit_s} virtual seconds")
        return [t.result() for t in tasks]


def account(site: str = "shop.example", account_id: str = "me",
            identity: s.IdentityMode = s.IdentityMode.PERSON_SESSION) -> s.AccountRef:
    return s.AccountRef(site=site, identity=identity, account_id=account_id)


def effect(intent: str, site: str = "shop.example", state: s.EffectState = s.EffectState.ATTEMPTING,
           at: datetime = START) -> s.EffectEntry:
    key = s.OperationKey(site=site, side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CREATE, entity="Order")
    read_back = "ev_read" if state in (s.EffectState.CONFIRMED, s.EffectState.MISMATCH) else None
    return s.EffectEntry(site=site, intent_id=intent, operation=key, at=at, state=state, read_back=read_back,
                         cannot_undo=True)
