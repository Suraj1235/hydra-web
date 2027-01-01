"""Pause cards, answers, approvals and intents (§13.8.1, §14.7, §16.4).

Why: consent cannot rest on device clocks or on anything a model or page says.
Answers are ordered by the pause version they saw; a commit needs one settled
yes; an approval acts directly for 60 seconds, after which it is an intent (at
most an hour) whose every bound value is rechecked before the one commit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from . import constants
from .base import Id, JsonObject, JsonValue, NonEmpty, SchemaModel, ShortText, Timestamp, canonical_json
from .bindings import HttpUrl
from .callers import PERSON, Caller
from .enums import PauseReason, SideEffect, SourcePolicy
from .identity import SiteKey
from .keys import CapabilityId, OperationKey
from .values import TimedValue


class CardLine(SchemaModel):
    """One line of a card: the value, its source, and what changed."""

    label: NonEmpty
    value: JsonValue = None
    source: SourcePolicy | None = None
    from_caller: bool = False  # shown as "from the caller" (§20.5.6)
    previous: JsonValue = None  # set when a rechecked value changed


class Limit(SchemaModel):
    """What a rechecked value may be at commit; exact (unchanged) by default."""

    name: NonEmpty
    kind: Literal["exact", "at_most", "at_least", "one_of"] = "exact"
    value: JsonValue = None  # bound for at_most/at_least (default: the shown value), options for one_of


class PauseCard(SchemaModel):
    reason: PauseReason
    title: NonEmpty
    site: SiteKey
    action: ShortText = ""
    side_effect: SideEffect | None = None
    operation: OperationKey | None = None
    capability: CapabilityId | None = None
    intent_id: Id | None = None
    lines: tuple[CardLine, ...] = ()
    bound: tuple[TimedValue, ...] = ()
    asked_by: Caller = PERSON
    question: ShortText | None = None  # clarification
    options: tuple[ShortText, ...] = ()
    sign_in_url: HttpUrl | None = None
    drafted: bool = False  # a send card says whether Hydra drafted the words


class Decision(StrEnum):
    APPROVE = "approve"
    DECLINE = "decline"
    VALUE = "value"  # a clarification answer


class PauseAnswer(SchemaModel):
    decision: Decision
    version_seen: Annotated[int, Field(ge=1)]
    version: Annotated[int, Field(ge=2)] | None = None  # assigned by the host on record
    values: JsonObject = None  # the values it was given for
    device: Id
    at: Timestamp  # host clock when recorded
    surface: NonEmpty = "terminal"
    note: ShortText | None = None  # the person's own words with their answer: why not, or what instead


class PauseState(StrEnum):
    OPEN = "open"
    APPROVED = "approved"
    DECLINED = "declined"
    ANSWERED = "answered"
    CONFLICT = "conflict"  # disagreeing answers: show the card again, write nothing
    EXPIRED = "expired"


@dataclass(frozen=True)
class Resolution:
    state: PauseState
    answer: PauseAnswer | None = None
    conflicting: tuple[PauseAnswer, ...] = ()


class PauseRecord(SchemaModel):
    """The host's answer record; only the task's host versions it."""

    id: Id
    task: Id
    node: Id | None = None
    card: PauseCard
    version: Annotated[int, Field(ge=1)] = 1
    answers: tuple[PauseAnswer, ...] = ()
    created_at: Timestamp  # when the card was first shown (host clock)
    expires_at: Timestamp

    @model_validator(mode="before")
    @classmethod
    def _default_expiry(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("expires_at") is None and isinstance(data.get("created_at"), datetime):
            data = {**data, "expires_at": data["created_at"] + timedelta(seconds=constants.PAUSE_LIFETIME_S)}
        return data

    @model_validator(mode="after")
    def _no_stored_secrets(self) -> PauseRecord:
        versions = [a.version or 0 for a in self.answers]  # 0: never recorded by the host
        if 0 in versions or versions != sorted(set(versions)) or (versions and versions[-1] > self.version):
            raise ValueError("answers carry the host's increasing versions; use record()")
        if self.card.reason is PauseReason.SECRET and any(a.values for a in self.answers):
            raise ValueError("a one-time code or PIN is never stored in the answer record")
        if self.expires_at > self.created_at + timedelta(seconds=constants.PAUSE_LIFETIME_S):
            raise ValueError("a pause lives at most one hour")
        return self

    def record(self, answer: PauseAnswer, at: datetime) -> PauseRecord:
        """Record an answer on the host: stamp host time and the next version."""

        if answer.version_seen > self.version:
            raise ValueError("an answer cannot have seen a version the host never issued")
        version = self.version + 1
        stamped = answer.evolve(version=version, at=at)
        return self.evolve(version=version, answers=self.answers + (stamped,))

    def resolve(self, now: datetime) -> Resolution:
        """Answers no later answer saw must agree; otherwise nothing is written."""

        if now >= self.expires_at:
            return Resolution(PauseState.EXPIRED)
        if not self.answers:
            return Resolution(PauseState.OPEN)
        latest = [a for a in self.answers
                  if not any(b is not a and b.version_seen >= (a.version or 0) for b in self.answers)]
        if len({(a.decision, canonical_json(a.values)) for a in latest}) > 1:
            return Resolution(PauseState.CONFLICT, conflicting=tuple(latest))
        winner = latest[-1]
        state = {Decision.APPROVE: PauseState.APPROVED, Decision.DECLINE: PauseState.DECLINED,
                 Decision.VALUE: PauseState.ANSWERED}[winner.decision]
        return Resolution(state, answer=winner)


class Intent(SchemaModel):
    """§14.7: a yes not committed at once. Commits at most once per intent."""

    card: Id  # the pause card the person answered
    operation: OperationKey
    intent_id: Id
    bound: tuple[TimedValue, ...] = ()
    limits: tuple[Limit, ...] = ()
    expires: Timestamp
    answered_on: Id

    @model_validator(mode="after")
    def _named_values(self) -> Intent:
        names = [v.name for v in self.bound]
        if None in names or len(names) != len(set(names)):
            raise ValueError("bound values need unique names")
        if {limit.name for limit in self.limits} - set(names):
            raise ValueError("a limit names no bound value")
        return self


class Approval(SchemaModel):
    """A recorded yes; usable directly for 60 s, then only through its intent."""

    intent: Intent
    version_seen: Annotated[int, Field(ge=1)]
    given_at: Timestamp

    @model_validator(mode="after")
    def _within_the_pause_hour(self) -> Approval:
        if self.intent.expires - self.given_at > timedelta(seconds=constants.PAUSE_LIFETIME_S):
            raise ValueError("an intent expires with its pause, at most one hour")
        return self

    def is_direct(self, now: datetime) -> bool:
        return now - self.given_at <= timedelta(seconds=constants.APPROVAL_LIFETIME_S)


@dataclass(frozen=True)
class CommitDecision:
    allowed: bool
    reasons: tuple[str, ...] = ()


def _number(value: Any) -> tuple[float, str | None] | None:
    if isinstance(value, Mapping) and isinstance(value.get("amount"), (int, float)):
        return float(value["amount"]), value.get("currency")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value), None
    return None


def _within(limit: Limit, shown: Any, now_value: Any) -> bool:
    if limit.kind == "exact":
        return canonical_json(shown) == canonical_json(now_value)
    if limit.kind == "one_of":
        options = limit.value if isinstance(limit.value, (list, tuple)) else ()
        return any(canonical_json(option) == canonical_json(now_value) for option in options)
    bound = _number(limit.value if limit.value is not None else shown)
    current = _number(now_value)
    if bound is None or current is None or bound[1] != current[1]:
        return False
    return current[0] <= bound[0] if limit.kind == "at_most" else current[0] >= bound[0]


def commit_decision(approval: Approval, now: datetime,
                    rechecked: Mapping[str, Any] | None = None) -> CommitDecision:
    """May this approval's one commit be sent now?

    After 60 s every bound value must be rechecked (``rechecked[name]`` is its
    value read now) and stay within its limit; past ``expires`` nothing is sent.
    """

    intent = approval.intent
    if now >= intent.expires:
        return CommitDecision(False, ("the intent expired; ask again",))
    if rechecked is None:
        if approval.is_direct(now):
            return CommitDecision(True)
        return CommitDecision(False, ("approval is older than 60 s; recheck every bound value",))
    limits = {limit.name: limit for limit in intent.limits}
    reasons = []
    for value in intent.bound:
        name = value.name or ""
        if name not in rechecked:
            reasons.append(f"{name} was not rechecked")
        elif not _within(limits.get(name, Limit(name=name)), value.value, rechecked[name]):
            reasons.append(f"{name} changed beyond its limit")
    return CommitDecision(not reasons, tuple(reasons))
