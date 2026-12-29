"""Waiting for a resource: woken at once by this process, else by polling for another's release.

A grant runs on the store's thread and completes even when its awaiter is
cancelled, so :func:`granted_or_undone` gives back anything granted to a caller
that will never learn of it; otherwise a cancelled step would keep a lease or a
slot for as long as the process lives.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from ..ports import Clock

T = TypeVar("T")


async def granted_or_undone(grant: Awaitable[T], undo: Callable[[T], Awaitable[None]]) -> T:
    """Await a grant; if cancelled meanwhile, finish it, undo it, then re-raise."""

    task = asyncio.ensure_future(grant)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.cancelled():
            try:
                result = await task
            except Exception:  # it granted nothing
                pass
            else:
                await undo(result)
        raise


class Wakeup:
    def __init__(self) -> None:
        self._event = asyncio.Event()

    def current(self) -> asyncio.Event:
        """Take this *before* checking, so a release in between is not missed."""

        return self._event

    def notify(self) -> None:
        event, self._event = self._event, asyncio.Event()
        event.set()


async def pause(clock: Clock, wake: asyncio.Event, seconds: float) -> None:
    """Sleep ``seconds`` on ``clock``, or return as soon as ``wake`` is set."""

    if wake.is_set():
        await asyncio.sleep(0)
        return
    sleeper = asyncio.ensure_future(clock.sleep(seconds))
    waker = asyncio.ensure_future(wake.wait())
    try:
        await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        sleeper.cancel()
        waker.cancel()
