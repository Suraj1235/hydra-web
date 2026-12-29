"""Shared site and account rate buckets (§13.8.4), GCRA in the store.

Why in the store: every task in every process on this device draws from one
bucket, so two runs cannot together do what one may not. The generic cell rate
algorithm keeps one number per bucket (the theoretical arrival time), so a
reservation is one atomic read and write, and callers are served in the order
they asked. A rate limit halves the rate for 10 minutes and blocks until the
site's time; a caller already asleep checks again when it wakes.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from ..ports import Clock, Event, EventSink, EventType
from ..schema import IdentityMode, constants
from ..store import Database
from .errors import RateWaitTooLong

logger = logging.getLogger("hydra_aci.core.kernel")

_DAY = 86_400.0
_CLOCK_SKEW_MAX_S = 3600.0  # a theoretical time further ahead than this is a clock jump
_SLACK_S = 1e-3


@dataclass(frozen=True)
class RateConfig:
    """Table 78's rates; the per-account rate is ours (the doc names the bucket, not its rate)."""

    agent_per_s: float = constants.AGENT_REQUESTS_PER_S
    agent_burst: int = 1
    person_per_s: float = constants.PERSON_REQUESTS_PER_S
    person_burst: int = constants.PERSON_BURST
    person_pages_per_s: float = constants.PERSON_PAGE_LOADS_PER_S
    person_page_burst: int = 2
    account_per_s: float = 0.2
    account_burst: int = 3


@dataclass(frozen=True)
class _Spec:
    key: str
    per_s: float
    burst: int


RateLimitAction = Literal["wait", "suspend", "queue", "give_up"]


def rate_limit_action(retry_s: float, *, attended: bool, strikes: int) -> RateLimitAction:
    """What a node does after a rate limit (§13.8.4)."""

    if strikes > constants.RATE_RETRY_TRIES:
        return "give_up"  # partial, with the reason; the person may reschedule
    silent = constants.RATE_SILENT_WAIT_ATTENDED_S if attended else constants.RATE_SILENT_WAIT_UNATTENDED_S
    if retry_s <= silent:
        return "wait"
    return "suspend" if attended else "queue"


class SqliteRateLimiter:
    """:class:`~hydra_aci.core.ports.RateLimiter` shared through the store."""

    def __init__(self, db: Database, clock: Clock, *, config: RateConfig | None = None,
                 events: EventSink | None = None) -> None:
        self.db = db
        self.clock = clock
        self.config = config or RateConfig()
        self.events = events

    def _now(self) -> float:
        return self.clock.now().timestamp()

    def _specs(self, site: str, identity: IdentityMode, page_load: bool) -> list[_Spec]:
        cfg = self.config
        key = f"req|{site}|{identity.value}"
        if identity is IdentityMode.AGENT:
            return [_Spec(key, cfg.agent_per_s, cfg.agent_burst)]
        specs = [_Spec(key, cfg.person_per_s, cfg.person_burst)]
        if page_load:
            specs.append(_Spec(f"page|{site}|{identity.value}", cfg.person_pages_per_s, cfg.person_page_burst))
        return specs

    def _reserve(self, conn: sqlite3.Connection, specs: Sequence[_Spec], site: str, max_wait: float | None) -> float:
        now = self._now()
        send = now
        slots: list[tuple[str, float, float]] = []
        for spec in specs:
            row = conn.execute("SELECT tat, slowed_until, blocked_until, observed_rps FROM buckets WHERE key = ?",
                               (spec.key,)).fetchone()
            tat, slowed, blocked, observed = tuple(row) if row else (now, 0.0, 0.0, None)
            per_s = min(spec.per_s, observed) if observed else spec.per_s
            burst = spec.burst
            if slowed > now:
                per_s, burst = per_s / 2, 1
            period = 1.0 / per_s
            tolerance = (burst - 1) * period
            tat = min(max(tat, now), max(now, blocked) + tolerance + _CLOCK_SKEW_MAX_S)
            send = max(send, tat - tolerance, blocked)
            slots.append((spec.key, tat, period))
        if max_wait is not None and send - now > max_wait + _SLACK_S:
            raise RateWaitTooLong(site, send - now)  # rolls back: no slot is taken
        for key, tat, period in slots:
            conn.execute(
                "INSERT INTO buckets (key, tat, slowed_until, blocked_until, strikes, limited_at) "
                "VALUES (?, ?, 0, 0, 0, 0) ON CONFLICT (key) DO UPDATE SET tat = excluded.tat",
                (key, max(tat, send) + period))
        return max(0.0, send - now)

    async def _take(self, specs: list[_Spec], site: str, max_wait_s: float | None) -> float:
        waited = 0.0
        keys = [spec.key for spec in specs]
        marks = ", ".join("?" * len(keys))
        while True:
            left = None if max_wait_s is None else max_wait_s - waited
            wait = await self.db.write(lambda c: self._reserve(c, specs, site, left))
            if wait > _SLACK_S:
                if wait >= 1 and self.events is not None:
                    await self.events.emit(Event(EventType.WAIT, self.clock.now(),
                                                 line=f"waiting {math.ceil(wait)}s before the next request to {site}",
                                                 data={"site": site, "seconds": wait}))
                await self.clock.sleep(wait)
                waited += wait

            def blocked(conn: sqlite3.Connection) -> float:
                row = conn.execute(f"SELECT max(blocked_until) FROM buckets WHERE key IN ({marks})", keys).fetchone()
                return float(row[0] or 0.0)

            # A rate limit may have landed while this caller slept.
            if await self.db.read(blocked) <= self._now() + _SLACK_S:
                return waited

    async def acquire(self, site: str, identity: IdentityMode, *, page_load: bool = False,
                      max_wait_s: float | None = None) -> float:
        """Wait for a slot on the site's bucket; return the seconds waited.

        With ``max_wait_s`` (5 min attended, 1 h unattended, SPN-117) a longer
        wait raises :class:`RateWaitTooLong` instead, so the node can suspend or
        queue rather than sleep through it.
        """

        return await self._take(self._specs(site, identity, page_load), site, max_wait_s)

    async def acquire_action(self, site: str, account_id: str, identity: IdentityMode) -> float:
        """A state-changing action (sign-in, submit, cart change) on one account."""

        spec = _Spec(f"act|{site}|{account_id}|{identity.value}", self.config.account_per_s, self.config.account_burst)
        return await self._take([spec], site, None)

    def penalize(self, site: str, identity: IdentityMode, retry_after_s: float | None = None) -> float:
        """Record a rate limit; halve the rate for 10 minutes and return when to retry.

        The default doubles (60, 120, 240 s) while limits keep coming; several
        requests refused at once count as one.
        """

        if retry_after_s is not None:
            retry_after_s = min(max(retry_after_s, 0.0), _DAY) if math.isfinite(retry_after_s) else _DAY
        specs = self._specs(site, identity, page_load=True)

        def job(conn: sqlite3.Connection) -> float:
            now = self._now()
            row = conn.execute("SELECT strikes, blocked_until, limited_at FROM buckets WHERE key = ?",
                               (specs[0].key,)).fetchone()
            strikes, blocked, limited = tuple(row) if row else (0, 0.0, 0.0)
            if now >= blocked:  # a new refusal, not another of the same burst
                quiet = now - max(blocked, limited) > constants.RATE_LIMIT_HALVING_S
                strikes = 1 if quiet else strikes + 1
            strikes = max(strikes, 1)
            retry = retry_after_s
            if retry is None:
                retry = constants.RATE_RETRY_DEFAULT_S * constants.RATE_RETRY_FACTOR ** (strikes - 1)
            until = max(blocked, now + retry)
            for spec in specs:
                conn.execute(
                    "INSERT INTO buckets (key, tat, slowed_until, blocked_until, strikes, limited_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET tat = max(tat, excluded.tat), "
                    "slowed_until = excluded.slowed_until, blocked_until = max(blocked_until, excluded.blocked_until), "
                    "strikes = excluded.strikes, limited_at = excluded.limited_at",
                    (spec.key, until, now + constants.RATE_LIMIT_HALVING_S, until, strikes, now))
            return float(retry)

        retry = self.db.write_sync(job)
        logger.info("rate limit on %s (%s): wait %.0fs, rate halved for %.0fs", site, identity.value, retry,
                    constants.RATE_LIMIT_HALVING_S)
        return retry

    async def strikes(self, site: str, identity: IdentityMode) -> int:
        """Rate limits in the current episode; more than 3 means give up."""

        def job(conn: sqlite3.Connection) -> int:
            row = conn.execute("SELECT strikes, blocked_until, limited_at FROM buckets WHERE key = ?",
                               (f"req|{site}|{identity.value}",)).fetchone()
            if row is None or self._now() - max(row[1], row[2]) > constants.RATE_LIMIT_HALVING_S:
                return 0
            return int(row[0])

        return await self.db.read(job)

    async def set_observed(self, site: str, identity: IdentityMode, per_s: float) -> None:
        """Lower a site's rate to what the profile observed; it is never raised."""

        if not (per_s > 0 and math.isfinite(per_s)):
            raise ValueError("an observed rate is a positive number of requests a second")

        def job(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO buckets (key, tat, slowed_until, blocked_until, observed_rps, strikes, limited_at) "
                "VALUES (?, 0, 0, 0, ?, 0, 0) ON CONFLICT (key) DO UPDATE SET observed_rps = excluded.observed_rps",
                (f"req|{site}|{identity.value}", per_s))

        await self.db.write(job)
