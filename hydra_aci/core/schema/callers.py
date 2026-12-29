"""Callers and their grants (§20.5.6).

Why: an outside agent is a caller, never the person. It starts with public
reads on named sites; anything more is granted by the person, and no caller,
tool call or model output can approve a pause.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any

from pydantic import Field, model_validator

from .base import Id, NonEmpty, SchemaModel, Timestamp
from .identity import SiteKey


class ReadKind(StrEnum):
    PUBLIC = "public"
    PERSONAL = "personal"


class CallerBudget(SchemaModel):
    model_calls_per_day: Annotated[int, Field(ge=0)] | None = None
    concurrent_tasks: Annotated[int, Field(ge=0)] | None = None
    requests_per_minute_per_site: Annotated[int, Field(ge=0)] | None = None


class SiteGrant(SchemaModel):
    site: SiteKey
    read: ReadKind = ReadKind.PUBLIC
    raw_rows: bool = False  # identifying and content fields, not only status
    allowed_fields: tuple[str, ...] = ()  # site-specific fields the person allowed


class Grant(SchemaModel):
    """What one paired caller may do; widened only through a pause."""

    sites: tuple[SiteGrant, ...] = ()
    may_prepare_writes: bool = False
    may_use_store: bool = False
    budget: CallerBudget = Field(default_factory=lambda: CallerBudget())
    label: NonEmpty = "read-only"

    def site(self, site: str) -> SiteGrant | None:
        return next((g for g in self.sites if g.site == site), None)


class Caller(SchemaModel):
    """Who asked: ``{"caller": "person"}`` or a paired agent with its grant."""

    caller: NonEmpty = "person"  # the paired name, shown as "calls itself X"
    grant: NonEmpty | None = None  # grant label, e.g. "read-only"
    outside: bool = False
    caller_id: Id | None = None
    program: NonEmpty | None = None  # OS-reported path or app
    device: NonEmpty | None = None
    paired_at: Timestamp | None = None

    @model_validator(mode="before")
    @classmethod
    def _outside_unless_the_person(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("outside") is None:
            named = data.get("caller", "person") != "person" or data.get("caller_id") is not None
            data = {**data, "outside": named}
        return data

    @model_validator(mode="after")
    def _only_the_person_is_inside(self) -> Caller:
        if not self.outside and (self.caller != "person" or self.caller_id is not None):
            raise ValueError("a named or paired caller is an outside caller")
        return self

    @property
    def is_person(self) -> bool:
        return not self.outside


PERSON = Caller()
