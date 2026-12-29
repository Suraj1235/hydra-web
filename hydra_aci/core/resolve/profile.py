"""The site profile: what exists on a site, timestamped, read before probing again (§11.9, §15.1.3).

Why: discovery is remembered. A profile younger than seven days answers without
a probe; a new discovery replaces the interfaces it re-checked and keeps what
the site's other facts (dossier, layouts, rates) already hold.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from ..schema import InterfaceRecord, Rung, SiteProfile, WallKind, WallObservation, WallRecord, constants

_MAX_WALLS = 20


def observation(wall: WallRecord) -> WallObservation:
    return WallObservation(kind=wall.kind, at=wall.at, url=wall.url)


def build_profile(existing: SiteProfile | None, *, site: str, interfaces: Sequence[InterfaceRecord],
                  commands: Sequence[str], walls: Sequence[WallRecord], now: datetime,
                  probed: bool = True) -> SiteProfile:
    """A new profile; ``probed=False`` only adds what was seen (page tools on a fresh profile)."""

    old_interfaces = existing.interfaces if existing else ()
    kept = [i for i in old_interfaces if not probed or i.rung is not Rung.L4]
    fresh = {(i.source, i.location) for i in interfaces}
    merged = tuple(i for i in kept if (i.source, i.location) not in fresh) + tuple(interfaces)
    ids = tuple(dict.fromkeys([*(existing.commands if existing else ()), *commands]))
    seen = [*(existing.walls if existing else ()), *(observation(w) for w in walls)][-_MAX_WALLS:]
    base = existing or SiteProfile(site=site, last_explored=now)
    rate = base.rate
    for wall in walls:
        if wall.kind is WallKind.RATE_LIMIT:  # later runs start the site's bucket from this
            wait = (wall.retry_after - wall.at).total_seconds() if wall.retry_after else None
            rate = rate.evolve(limited_at=wall.at, retry_after_s=wait)
    return base.evolve(
        rate=rate, interfaces=merged, commands=ids[: constants.REGISTRY_MAX_ENTRIES], walls=tuple(seen),
        last_explored=now if probed or existing is None else existing.last_explored,
    )
