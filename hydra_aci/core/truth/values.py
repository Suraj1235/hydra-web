"""Timed values as they leave: re-read once if due, then stamped fresh or stale (§15.8, §17.4.6).

The re-reading itself is the executor's one pass
(:meth:`hydra_aci.core.execute.HydraExecutor.reread`), which knows how each
value was read; here its result is stamped and held to the caller's maximum age.
A value bound into a write is never refreshed this way: its card revalidates it.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from ..ports import Clock, ExecutionContext
from ..schema import FreshnessClass, TimedValue

__all__ = ["AtReturn", "RereadPass", "RereadReport", "at_return"]

logger = logging.getLogger("hydra_aci.core.truth")


class RereadReport(Protocol):
    @property
    def values(self) -> tuple[TimedValue, ...]: ...

    @property
    def changed(self) -> tuple[tuple[TimedValue, TimedValue], ...]: ...


class RereadPass(Protocol):
    async def reread(self, values: Sequence[TimedValue], context: ExecutionContext, *,
                     write_bound: Collection[str] = ()) -> RereadReport: ...


@dataclass(frozen=True)
class AtReturn:
    values: tuple[TimedValue, ...]
    changed: tuple[tuple[TimedValue, TimedValue], ...] = ()  # (as first read, as read now)
    too_old: tuple[str, ...] = ()  # older than the caller's maximum age


async def at_return(values: Sequence[TimedValue], *, clock: Clock, rereader: RereadPass | None = None,
                    context: ExecutionContext | None = None, max_age_s: float | None = None,
                    site_windows: Mapping[FreshnessClass, float] | None = None) -> AtReturn:
    current = tuple(values)
    changed: tuple[tuple[TimedValue, TimedValue], ...] = ()
    if rereader is not None and context is not None:
        try:
            report = await rereader.reread(current, context)
        except Exception as error:  # unreadable: the old values stand, marked stale below
            logger.warning("the re-read pass failed: %s", error)
        else:
            current, changed = report.values, report.changed
    now = clock.now()
    stamped = tuple(v.at_return(now, site_windows) for v in current)
    too_old = () if max_age_s is None else tuple(
        v.name or v.evidence for v in stamped if now - v.read_at > timedelta(seconds=max_age_s))
    return AtReturn(stamped, changed, too_old)
