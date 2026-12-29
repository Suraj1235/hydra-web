"""Long-task records: effects, constraints, checkpoints and failures (§14.10-14.11).

Why: after a crash, a resume or a change of device, the ledgers alone say what
was done. A commit is written to the effect ledger *before* it is sent; a
checkpoint never holds a half-committed write; the person's limits are never
compacted or dropped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Final, Literal

from pydantic import Field, model_validator

from . import constants
from .base import FrozenDict, Id, JsonValue, NonEmpty, SchemaModel, ShortText, Timestamp
from .bindings import CapabilityCall
from .enums import FailureClass, IdentityMode
from .identity import SiteKey
from .keys import OperationKey
from .plan import PlanProgram, TypedMap


class EffectState(StrEnum):
    ATTEMPTING = "attempting"  # ledgered, request may be in flight: reconcile before any retry
    CONFIRMED = "confirmed"
    MISMATCH = "mismatch"
    UNCONFIRMED = "unconfirmed"
    FAILED = "failed"  # read back shows it did not land
    UNDONE = "undone"


class EffectEntry(SchemaModel):
    """One per commit (§14.11.2)."""

    site: SiteKey
    intent_id: Id
    operation: OperationKey
    at: Timestamp
    state: EffectState = EffectState.ATTEMPTING
    read_back: Id | None = None  # evidence id
    inverse: CapabilityCall | None = None
    cannot_undo: bool = False

    @model_validator(mode="after")
    def _inverse_or_mark(self) -> EffectEntry:
        if (self.inverse is None) != self.cannot_undo:
            raise ValueError("an effect names its inverse or says it cannot be undone")
        if self.state in (EffectState.CONFIRMED, EffectState.MISMATCH, EffectState.UNDONE) and self.read_back is None:
            raise ValueError(f"a {self.state} effect cites its read-back")
        return self


class Constraint(SchemaModel):
    """One of the person's limits, typed where it can be."""

    id: Id
    text: NonEmpty  # the person's words, verbatim
    kind: Literal["budget", "deadline", "quantity", "require", "avoid", "other"] = "other"
    field: NonEmpty | None = None
    op: Literal["at_most", "at_least", "equals", "before", "after", "one_of", "not"] | None = None
    value: JsonValue = None


class ConstraintLedger(SchemaModel):
    """Append-only; given in full to every plan, repair and choose call."""

    constraints: tuple[Constraint, ...] = ()

    @model_validator(mode="after")
    def _unique(self) -> ConstraintLedger:
        ids = [c.id for c in self.constraints]
        if len(ids) != len(set(ids)):
            raise ValueError("constraint ids are unique")
        return self

    def add(self, *more: Constraint) -> ConstraintLedger:
        return self.evolve(constraints=self.constraints + more)


class SiteSession(SchemaModel):
    site: SiteKey
    identity: IdentityMode
    signed_in: bool = False
    expires_at: Timestamp | None = None


class Checkpoint(SchemaModel):
    """Written after every verified step (§14.11.1)."""

    task: Id
    node: Id
    step: Annotated[int, Field(ge=0)]
    at: Timestamp
    plan: PlanProgram | None = None
    pointer: ShortText = ""  # path of the next operation, e.g. "ops[2].body[0]"
    bindings: TypedMap = Field(default_factory=lambda: FrozenDict())
    effects: tuple[EffectEntry, ...] = ()
    constraints: ConstraintLedger = Field(default_factory=lambda: ConstraintLedger())
    open_questions: tuple[ShortText, ...] = ()
    sessions: tuple[SiteSession, ...] = ()

    @model_validator(mode="after")
    def _no_half_commit(self) -> Checkpoint:
        if any(e.state is EffectState.ATTEMPTING for e in self.effects):
            raise ValueError("a checkpoint holds no half-committed write; reconcile it first")
        return self


class FailureRecord(SchemaModel):
    """A classified step failure and how far its ladder got (§14.10.1)."""

    failure: FailureClass
    node: Id
    evidence: tuple[Id, ...] = ()
    detail: ShortText = ""
    attempts: Annotated[int, Field(ge=0)] = 0


FAILURE_LADDER_BOUNDS: Final[Mapping[FailureClass, int | None]] = MappingProxyType({
    FailureClass.OBSTRUCTION: constants.OBSTRUCTION_CLOSES_PER_OVERLAY,  # per overlay, then repair
    FailureClass.WRONG_STATE: constants.WRONG_STATE_REENTRIES_PER_STATE,  # per state per node
    FailureClass.REJECTION: constants.REJECTION_REFILLS_PER_FIELD,  # per field, then ask
    FailureClass.SILENT_NON_EFFECT: constants.REPAIR_CALLS_PER_SITE_PER_NODE,  # repair budget
    FailureClass.LOSS: None,  # no write repeated until reconciled
    FailureClass.PARTIAL_COMPLETION: None,  # node budget
    FailureClass.WALL_OR_RATE_LIMIT: None,  # wall sequence, then suspend
    FailureClass.GOAL_UNMET: constants.GOAL_UNMET_ALTERNATIVE_SITES,
    FailureClass.UNKNOWN: constants.UNKNOWN_FAILURE_MODEL_CALLS,
})


def failure_attempts_left(failure: FailureClass, attempts: int) -> bool:
    """Whether the class's ladder allows another attempt (None = bounded by budgets)."""

    bound = FAILURE_LADDER_BOUNDS[failure]
    return bound is None or attempts < bound


def unreconciled(effects: Iterable[EffectEntry]) -> tuple[EffectEntry, ...]:
    """Commits to read back before anything else is written (LOSS, crash recovery)."""

    return tuple(e for e in effects if e.state in (EffectState.ATTEMPTING, EffectState.UNCONFIRMED))
