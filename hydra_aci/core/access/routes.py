"""The routes to a page, which of them a step may use, and which passed before (§16.8.2, §14.8).

Why in the dossier: §16.8.1 item 3 records which route passed for which kind of
task and starts the next visit there, and a route that failed rests (1 h, 4 h,
16 h, up to 7 days) so it is not retried on every visit. The record is per
identity, because the agent's routes and the person's are never mixed (§16.1).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal

from ..ports import Clock, ProfileStore
from ..schema import (AccessRecord, IdentityMode, Route, SideEffect, SitePreference, SiteProfile,
                      WallObservation, thaw_json)
from .limits import rest_after

__all__ = ["Leg", "Recall", "RouteMemory", "Via", "ineligible", "order"]

logger = logging.getLogger("hydra_aci.core.access")

Via = Literal["http", "static", "browser", "archive"]
"""How a leg asks: a published interface, the page over plain HTTP, a real browser, or a copy."""

_NEVER: Final = datetime(1970, 1, 1, tzinfo=timezone.utc)  # a profile made here still counts as unexplored
_TTL: Final = timedelta(days=30)
_PASSED_TTL: Final = timedelta(days=7)
_KEEP_WALLS: Final = 50


@dataclass(frozen=True)
class Leg:
    """One way to ask for one URL."""

    route: Route
    via: Via
    url: str
    host: str = "hydra"  # "hydra", "person" (the person's browser) or "provider:<name>"

    @property
    def key(self) -> str:
        where = f"@{self.host}" if self.host.startswith("provider:") else ""
        return f"{self.route.value}/{self.via}{where}"


def ineligible(leg: Leg, *, identity: IdentityMode, side_effect: SideEffect, attended: bool, public: bool,
               credential: bool = False, provider_has_session: bool = False) -> str | None:
    """Why this step may not use this leg, or None. An identity is never changed to make a leg fit."""

    person = identity is IdentityMode.PERSON_SESSION
    if leg.host == "person" and not person:
        return "an agent step never borrows the person's session (SAF-04)"
    if leg.via == "archive" and (person or not public or side_effect.is_write):
        return "an archived copy answers public reads only (EXE-101)"
    if person and leg.via == "static":
        return "a second client would not be the person's session (SAF-65)"
    if person and leg.via == "http" and not credential:
        return "without a token this would not be the person's session"
    if person and leg.host.startswith("provider:") and not provider_has_session:
        return "the person is not signed in on the configured host"
    if person and not attended and side_effect in (SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE):
        return "nothing pays or deletes in the person's session while they are away (§14.8)"
    return None


@dataclass(frozen=True)
class Recall:
    """What the dossier remembers for one (identity, task kind) on a site."""

    passed: str | None = None
    rests: Mapping[str, tuple[int, datetime]] = field(default_factory=dict)  # key -> (failures, until)

    def resting_until(self, key: str, now: datetime) -> datetime | None:
        found = self.rests.get(key)
        return found[1] if found and found[1] > now else None


def order(legs: Sequence[Leg], recall: Recall, now: datetime) -> list[Leg]:
    """The last passing route first, routes still resting left out, else the given order."""

    ready = [leg for leg in legs if recall.resting_until(leg.key, now) is None]
    return sorted(ready, key=lambda leg: leg.key != recall.passed)  # stable


def _parse(value: Any) -> Recall:
    """A stored preference, read leniently: a damaged record is forgotten, never trusted."""

    data = thaw_json(value)
    if not isinstance(data, dict):
        return Recall()
    rests: dict[str, tuple[int, datetime]] = {}
    for key, entry in (data.get("rests") or {}).items():
        try:
            until = datetime.fromisoformat(str(entry[1]))
            if until.tzinfo is not None:
                rests[str(key)] = (int(entry[0]), until)
        except (TypeError, ValueError, IndexError):
            continue
    passed = data.get("passed")
    return Recall(str(passed) if isinstance(passed, str) else None, rests)


class _LocalProfiles:
    def __init__(self) -> None:
        self.profiles: dict[str, SiteProfile] = {}

    async def get_profile(self, site: str) -> SiteProfile | None:
        return self.profiles.get(site)

    async def put_profile(self, profile: SiteProfile) -> None:
        self.profiles[profile.site] = profile


class RouteMemory:
    """Route outcomes, walls and spend in the site's dossier (in memory without a store)."""

    def __init__(self, profiles: ProfileStore | None, clock: Clock) -> None:
        self.profiles: ProfileStore = profiles if profiles is not None else _LocalProfiles()
        self.clock = clock
        self._locks: dict[str, asyncio.Lock] = {}

    async def profile(self, site: str) -> SiteProfile | None:
        return await self.profiles.get_profile(site)

    async def _update(self, site: str, change: Callable[[SiteProfile], SiteProfile]) -> None:
        async with self._locks.setdefault(site, asyncio.Lock()):
            profile = await self.profiles.get_profile(site) or SiteProfile(site=site, last_explored=_NEVER)
            await self.profiles.put_profile(change(profile))

    async def _preference(self, site: str, name: str) -> Any:
        profile = await self.profiles.get_profile(site)
        if profile is None:
            return None
        now = self.clock.now()
        return next((p.value for p in profile.dossier.preferences if p.name == name and p.is_current(now)), None)

    def _with_preference(self, profile: SiteProfile, name: str, value: Any, ttl: timedelta) -> SiteProfile:
        now = self.clock.now()
        fact = SitePreference(name=name, value=value, source="access", found_at=now, expires_at=now + ttl)
        kept = tuple(p for p in profile.dossier.preferences if p.name != name)
        return profile.evolve(dossier=profile.dossier.evolve(preferences=(*kept, fact)))

    @staticmethod
    def _name(identity: IdentityMode, kind: str) -> str:
        return f"access:{identity.value}:{kind}"

    async def recall(self, site: str, identity: IdentityMode, kind: str) -> Recall:
        return _parse(await self._preference(site, self._name(identity, kind)))

    async def _change(self, site: str, identity: IdentityMode, kind: str,
                      change: Callable[[Recall], Recall], access: AccessRecord | None = None) -> None:
        name = self._name(identity, kind)

        def apply(profile: SiteProfile) -> SiteProfile:
            now = self.clock.now()
            current = next((p.value for p in profile.dossier.preferences if p.name == name and p.is_current(now)), None)
            new = change(_parse(current))
            value = {"passed": new.passed,
                     "rests": {k: [n, until.isoformat()] for k, (n, until) in new.rests.items() if until > now}}
            updated = self._with_preference(profile, name, value, _TTL)
            return updated.evolve(dossier=updated.dossier.evolve(access=access)) if access is not None else updated

        await self._update(site, apply)

    async def passed(self, site: str, identity: IdentityMode, kind: str, leg: Leg) -> None:
        now = self.clock.now()

        def change(recall: Recall) -> Recall:
            rests = {k: v for k, v in recall.rests.items() if k != leg.key}
            return Recall(leg.key, rests)

        await self._change(site, identity, kind, change,
                           AccessRecord(route=leg.route, passed_at=now, expires_at=now + _PASSED_TTL))

    async def failed(self, site: str, identity: IdentityMode, kind: str, leg: Leg) -> None:
        now = self.clock.now()

        def change(recall: Recall) -> Recall:
            count = recall.rests.get(leg.key, (0, now))[0] + 1
            rests = {**recall.rests, leg.key: (count, now + rest_after(count))}
            return Recall(None if recall.passed == leg.key else recall.passed, rests)

        await self._change(site, identity, kind, change)

    async def saw_wall(self, site: str, observation: WallObservation) -> None:
        def change(profile: SiteProfile) -> SiteProfile:
            return profile.evolve(walls=(*profile.walls, observation)[-_KEEP_WALLS:])

        await self._update(site, change)

    async def spent(self, site: str, month: str, currency: str) -> Decimal:
        value = thaw_json(await self._preference(site, "access:spend"))
        try:
            return Decimal(str(value[month][currency]))
        except (KeyError, TypeError, InvalidOperation):
            return Decimal(0)

    async def add_spend(self, site: str, month: str, currency: str, amount: Decimal) -> None:
        total = await self.spent(site, month, currency) + amount

        def change(profile: SiteProfile) -> SiteProfile:
            value = {month: {currency: str(total)}}  # only the current month is kept
            return self._with_preference(profile, "access:spend", value, timedelta(days=62))

        await self._update(site, change)
