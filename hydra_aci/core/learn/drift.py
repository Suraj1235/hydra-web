"""Fingerprints and drift per layout (§15.4.1-15.4.3, LRN-51..55).

Why per layout: a phone's first run of a command learned on a desktop is not
drift. Each use compares only with its own layout's fingerprint; drift is the
largest of element, shape and route drift (the formulas and thresholds are the
schema's), and every check is written to the site profile, where rung choice
reads the latest one.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime

from ..ports import Page, ProfileStore
from ..schema import (Capability, DriftAssessment, DriftCheck, DriftFingerprint, ElementReading, Layout, SiteProfile,
                      assess_drift)

KEPT_CHECKS = 100


def fingerprint_of(capability: Capability, layout: Layout | None) -> DriftFingerprint:
    """The layout's own fingerprint; the command's for requests, which hold on every layout."""

    if layout is not None:
        entry = capability.layout_binding(layout)
        if entry is not None and (entry.drift.elements or entry.drift.url_patterns):
            return entry.drift
    return capability.drift


async def read_elements(page: Page, fingerprint: DriftFingerprint) -> list[ElementReading]:
    """How each recorded element resolves on the live page now."""

    readings = []
    for element in fingerprint.elements:
        found = await page.resolve(element.descriptor, write=element.write)
        ranked = sorted((score for _, score in found.candidates), reverse=True)
        best = ranked[0] if ranked else found.score
        runner_up = ranked[1] if len(ranked) > 1 else (found.score - found.margin if found.margin else 0.0)
        readings.append(ElementReading(recorded=element.score, best=best, runner_up=max(0.0, runner_up),
                                       write=element.write))
    return readings


def assess(capability: Capability, *, layout: Layout | None = None, readings: Sequence[ElementReading] = (),
           observed_fields: Collection[str] | None = None, route_drift: bool = False,
           label: str | None = None) -> DriftAssessment:
    """Capability drift for one use on one layout."""

    fingerprint = fingerprint_of(capability, layout)
    recorded = {path for request in capability.drift.requests for path in request.field_paths}
    bound = {path for request in capability.drift.requests for path in request.bound_paths}
    bound |= set(capability.output.source_paths)
    changed = label is not None and fingerprint.side_effect_label is not None \
        and label.strip() != fingerprint.side_effect_label.label.strip()
    return assess_drift(readings, recorded_fields=recorded,
                        observed_fields=None if observed_fields is None or not recorded else observed_fields,
                        bound_fields=bound, route_drift=route_drift, label_changed=changed)


async def record_check(profiles: ProfileStore, capability: Capability, assessment: DriftAssessment, *,
                       at: datetime, layout: Layout | None = None) -> None:
    """Append the check to the site profile (the latest one per layout counts)."""

    profile = await profiles.get_profile(capability.site) or SiteProfile(site=capability.site, last_explored=at)
    check = DriftCheck(capability=capability.id, at=at, drift=min(1.0, assessment.drift), level=assessment.level,
                       layout=layout)
    await profiles.put_profile(profile.evolve(drift_checks=(*profile.drift_checks, check)[-KEPT_CHECKS:]))
