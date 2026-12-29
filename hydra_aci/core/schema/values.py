"""Timed values and freshness (§11.8, §15.8, Table 80).

Why: the schema has no untimed type for anything read from a site, so no
surface can drop the read time. A value's status is computed when it is
returned, against its class's window; a site dossier may shorten a window,
never lengthen it; a value bound into a write is always revalidated.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, Discriminator, Field, Tag, model_validator

from .base import Id, JsonValue, NonEmpty, SchemaModel, ShortText, Timestamp
from .constants import FRESHNESS_WINDOWS_S
from .enums import FreshnessClass, SourcePolicy
from .paths import JsonPath

def freshness_window(cls: FreshnessClass, site_windows: Mapping[FreshnessClass, float] | None = None) -> float:
    """The window in seconds; a site's shorter window wins, a longer one is ignored."""

    default = FRESHNESS_WINDOWS_S[cls]
    override = (site_windows or {}).get(cls)
    return default if override is None else max(0.0, min(default, override))


class FreshnessStatus(StrEnum):
    FRESH = "fresh"  # "fresh until" fresh_until
    STALE = "stale"
    CURRENT = "current"  # only a value bound into a write, at the write


class Validator(SchemaModel):
    """The site's own way to revalidate a value, where it gave one."""

    etag: NonEmpty | None = None
    last_modified: NonEmpty | None = None
    stand_in: JsonPath | None = None  # a field that co-changes (§15.8)


class TimedValue(SchemaModel):
    """A value read from a site: value, read time, validator, class, status."""

    name: ShortText | None = None
    value: JsonValue
    class_: FreshnessClass = Field(validation_alias=AliasChoices("class", "class_"), serialization_alias="class")
    read_at: Timestamp
    validator: Validator | None = None
    status: FreshnessStatus | None = None  # set when the value is returned
    fresh_until: Timestamp | None = None
    evidence: Id
    derived_from: tuple[Id, ...] = ()  # further records a computed value uses

    @model_validator(mode="before")
    @classmethod
    def _fresh_until_means_fresh(cls, data: Any) -> Any:
        # The doc's JSON result (p211) gives ``fresh_until`` and no status.
        if isinstance(data, dict) and data.get("status") is None and data.get("fresh_until") is not None:
            data = {**data, "status": FreshnessStatus.FRESH}
        return data

    @model_validator(mode="after")
    def _status_consistent(self) -> TimedValue:
        if self.status is FreshnessStatus.FRESH and self.fresh_until is None:
            raise ValueError("a fresh value states until when")
        if self.fresh_until is not None and self.fresh_until < self.read_at:
            raise ValueError("fresh_until precedes read_at")
        return self

    def is_fresh(self, now: datetime, site_windows: Mapping[FreshnessClass, float] | None = None) -> bool:
        window = freshness_window(self.class_, site_windows)
        return window > 0 and now < self.read_at + timedelta(seconds=window)

    def at_return(self, now: datetime, site_windows: Mapping[FreshnessClass, float] | None = None) -> TimedValue:
        """This value as it leaves: ``fresh`` until a time, or ``stale``."""

        until = self.read_at + timedelta(seconds=freshness_window(self.class_, site_windows))
        if self.is_fresh(now, site_windows):
            return self.evolve(status=FreshnessStatus.FRESH, fresh_until=until)
        return self.evolve(status=FreshnessStatus.STALE, fresh_until=None)

    def revalidated(self, at: datetime) -> TimedValue:
        """The same value confirmed by the site at ``at`` for a write."""

        return self.evolve(read_at=at, status=FreshnessStatus.CURRENT, fresh_until=None)


class GoalValue(SchemaModel):
    """A value that did not come from a site: the goal, the person or a model choice."""

    type: Literal["goal"] = "goal"
    value: JsonValue
    source: SourcePolicy  # required: a caller's or model's value must not pass as the goal's
    value_type: ShortText | None = None  # "date", "money", "airport", ...


def _typed_tag(value: Any) -> str:
    if isinstance(value, TimedValue) or (isinstance(value, Mapping) and "read_at" in value):
        return "timed"
    return "goal"


TypedValue = Annotated[
    Annotated[TimedValue, Tag("timed")] | Annotated[GoalValue, Tag("goal")],
    Discriminator(_typed_tag),
]


def verified_as_of(values: Iterable[TimedValue], fallback: datetime) -> datetime:
    """The oldest read time behind any claim; ``fallback`` (return time) if none (§11.8)."""

    times = [value.read_at for value in values]
    return min(times) if times else fallback
