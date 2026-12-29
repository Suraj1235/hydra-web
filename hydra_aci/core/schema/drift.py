"""Drift fingerprints and the drift formula (§15.4).

Why: a command is compared only with its own layout's fingerprint, and drift is
the largest of element, shape and route drift. A missing bound field, route
drift, a failing write element or a changed side-effect label breaks it
outright (Table 41).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from pydantic import Field

from . import constants
from .base import NonEmpty, SchemaModel, ShortText, Timestamp
from .elements import ElementDescriptor
from .enums import Method
from .paths import UrlPattern

Score = Annotated[float, Field(ge=0.0, le=1.0)]


class ElementFingerprint(SchemaModel):
    descriptor: ElementDescriptor
    score: Score  # resolution score when recorded
    write: bool = False


class RequestFingerprint(SchemaModel):
    method: Method
    url: NonEmpty  # template
    status: int
    field_paths: tuple[str, ...] = ()
    bound_paths: tuple[str, ...] = ()


class SideEffectLabel(SchemaModel):
    """The commit control as shown: a relabelled control is a different capability."""

    label: ShortText
    role: ShortText


class DriftFingerprint(SchemaModel):
    elements: tuple[ElementFingerprint, ...] = ()
    requests: tuple[RequestFingerprint, ...] = ()
    url_patterns: tuple[UrlPattern, ...] = ()
    page_types: tuple[ShortText, ...] = ()
    side_effect_label: SideEffectLabel | None = None
    recorded_at: Timestamp | None = None


class DriftLevel(StrEnum):
    HEALTHY = "healthy"
    DRIFTING = "drifting"  # run the reads that still resolve; mark for repair
    BROKEN = "broken"  # drop one rung and record the failure


def element_score(name: float, target: float, context: float) -> float:
    """Weighted resolution score (.55 name, .25 target, .20 context)."""

    return (constants.MATCH_WEIGHT_NAME * name + constants.MATCH_WEIGHT_TARGET * target
            + constants.MATCH_WEIGHT_CONTEXT * context)


def meets_binding_threshold(best: float, runner_up: float, *, write: bool) -> bool:
    """Bind only above the score and margin; writes need more (§14.4).

    Page matching adds a row-key gate (and for writes a same-name-or-target
    gate) on top: thresholds alone bound the wrong neighbour after a removal.
    """

    score, margin = ((constants.BIND_SCORE_WRITE, constants.BIND_MARGIN_WRITE) if write
                     else (constants.BIND_SCORE_READ, constants.BIND_MARGIN_READ))
    return best >= score - 1e-9 and best - runner_up >= margin - 1e-9


def element_drift(best_live: float, recorded: float) -> float:
    if recorded <= 0:
        return 1.0
    return max(0.0, 1.0 - best_live / recorded)


def shape_drift(recorded: Collection[str], observed: Collection[str]) -> float:
    """1 - Jaccard similarity of the response field-path sets."""

    a, b = set(recorded), set(observed)
    if not a and not b:
        return 0.0
    return 1.0 - len(a & b) / len(a | b)


@dataclass(frozen=True)
class ElementReading:
    """How one recorded element resolved on the live page."""

    recorded: float
    best: float
    runner_up: float = 0.0
    write: bool = False


@dataclass(frozen=True)
class DriftAssessment:
    element: float
    shape: float
    route: float
    drift: float
    level: DriftLevel
    reasons: tuple[str, ...] = ()


def assess_drift(elements: Sequence[ElementReading] = (), *,
                 recorded_fields: Collection[str] = (), observed_fields: Collection[str] | None = None,
                 bound_fields: Collection[str] = (), route_drift: bool = False,
                 label_changed: bool = False) -> DriftAssessment:
    """Capability drift and level for one use on one layout."""

    element = max((element_drift(e.best, e.recorded) for e in elements), default=0.0)
    shape = 0.0 if observed_fields is None else shape_drift(recorded_fields, observed_fields)
    route = 1.0 if route_drift else 0.0
    drift = max(element, shape, route)
    broken: list[str] = []
    drifting: list[str] = []
    if drift >= constants.DRIFT_BROKEN_AT:
        broken.append(f"drift {drift:.2f}")
    if observed_fields is not None and set(bound_fields) - set(observed_fields):
        broken.append("bound field missing")
    if route_drift:
        broken.append("route drift")
    if label_changed:
        broken.append("side-effect label changed")
    for reading in elements:
        if meets_binding_threshold(reading.best, reading.runner_up, write=reading.write):
            continue
        if reading.write:
            broken.append("write element below threshold")
        elif reading.best < constants.BIND_SCORE_READ:
            # The doc's states leave this case open; an unresolved read cannot
            # "still resolve", so it is broken (drop a rung).
            broken.append("read element unresolved")
        else:
            drifting.append("read element inside margin")
    if drift >= constants.DRIFT_HEALTHY_BELOW:
        drifting.append(f"drift {drift:.2f}")
    if broken:
        return DriftAssessment(element, shape, route, drift, DriftLevel.BROKEN, tuple(broken))
    level = DriftLevel.DRIFTING if drifting else DriftLevel.HEALTHY
    return DriftAssessment(element, shape, route, drift, level, tuple(drifting))
