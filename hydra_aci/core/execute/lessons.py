"""Per-site lessons kept in the dossier (§14.10.2 rule 4, §15.1.7).

Why typed and scrubbed: an error message is the site's text, so it is kept only
as a message pattern naming a parameter and a format, never as an instruction,
and never with anything the person typed. Every fact expires.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from ..ports import Clock, ProfileStore
from ..schema import (Dossier, DriftCheck, ErrorMapping, Obstruction, ReentryRoute, SiteProfile, WallObservation,
                      redact_text)

__all__ = ["Lessons", "message_pattern"]

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_PHONE = re.compile(r"\+?\d[\d ()-]{6,}\d")
_DIGITS = re.compile(r"\d{4,}")
_NEVER = datetime(1970, 1, 1, tzinfo=timezone.utc)  # a profile made here still counts as unexplored
_KEEP = 50


def message_pattern(message: str, typed: Iterable[Any] = ()) -> str:
    """The message with every typed or personal value taken out."""

    text = " ".join(message.split())
    for value in sorted({str(v) for v in typed if isinstance(v, (str, int, float)) and len(str(v)) >= 2},
                        key=len, reverse=True):
        text = re.sub(re.escape(value), "{value}", text, flags=re.I)
    text = _EMAIL.sub("{personal}", text)
    text = _PHONE.sub("{personal}", text)
    text = _DIGITS.sub("{n}", text)
    return redact_text(text)[:200] or "{message}"


class Lessons:
    def __init__(self, profiles: ProfileStore | None, clock: Clock, *, ttl_days: int = 30) -> None:
        self.profiles = profiles
        self.clock = clock
        self.ttl = timedelta(days=ttl_days)
        self._locks: dict[str, asyncio.Lock] = {}

    async def profile(self, site: str) -> SiteProfile | None:
        return await self.profiles.get_profile(site) if self.profiles is not None else None

    async def dossier(self, site: str) -> Dossier:
        profile = await self.profile(site)
        return profile.dossier.current(self.clock.now()) if profile is not None else Dossier()

    async def formats(self, site: str) -> dict[str, str]:
        """Parameter -> the date format this site asked for, used the first time."""

        return {m.parameter: m.format for m in (await self.dossier(site)).error_map if m.format}

    async def _update(self, site: str, change: Any) -> None:
        if self.profiles is None:
            return
        async with self._locks.setdefault(site, asyncio.Lock()):
            profile = await self.profiles.get_profile(site) or SiteProfile(site=site, last_explored=_NEVER)
            await self.profiles.put_profile(change(profile))

    def _fact(self) -> Mapping[str, Any]:
        now = self.clock.now()
        return {"source": "executor", "found_at": now, "expires_at": now + self.ttl}

    async def obstruction(self, site: str, signature: str, close: str) -> None:
        fact = Obstruction(signature=signature[:500], close=close[:200], **self._fact())

        def change(profile: SiteProfile) -> SiteProfile:
            kept = tuple(o for o in profile.dossier.obstructions if o.signature != fact.signature)
            return profile.evolve(dossier=profile.dossier.evolve(obstructions=(*kept, fact)[-_KEEP:]))

        await self._update(site, change)

    async def error_mapping(self, site: str, pattern: str, parameter: str, fmt: str | None) -> None:
        fact = ErrorMapping(message_pattern=pattern, parameter=parameter, format=fmt, **self._fact())

        def change(profile: SiteProfile) -> SiteProfile:
            kept = tuple(m for m in profile.dossier.error_map if m.parameter != parameter)
            return profile.evolve(dossier=profile.dossier.evolve(error_map=(*kept, fact)[-_KEEP:]))

        await self._update(site, change)

    async def reentry(self, site: str, state: str, url: str) -> None:
        fact = ReentryRoute(state=state, steps=(f"open {url}"[:2000],), **self._fact())

        def change(profile: SiteProfile) -> SiteProfile:
            kept = tuple(r for r in profile.dossier.reentry_routes if r.state != state)
            return profile.evolve(dossier=profile.dossier.evolve(reentry_routes=(*kept, fact)[-_KEEP:]))

        await self._update(site, change)

    async def reentry_url(self, site: str, state: str) -> str | None:
        for route in (await self.dossier(site)).reentry_routes:
            if route.state == state and route.steps and route.steps[0].startswith("open "):
                return route.steps[0][5:]
        return None

    async def drift(self, site: str, check: DriftCheck) -> None:
        def change(profile: SiteProfile) -> SiteProfile:
            return profile.evolve(drift_checks=(*profile.drift_checks, check)[-2 * _KEEP:])

        await self._update(site, change)

    async def wall(self, site: str, observation: WallObservation) -> None:
        def change(profile: SiteProfile) -> SiteProfile:
            return profile.evolve(walls=(*profile.walls, observation)[-_KEEP:])

        await self._update(site, change)
