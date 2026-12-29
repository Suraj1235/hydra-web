"""Run results and the one run-status function (§11.8, §17.4).

Why one function: the first Hydra's record has six ways a status disagreed with
its result. A status is computed from the result's claims, writes, pauses and
walls, never set by the code that ran a step, and computed again after every
recovery.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .base import Id, NonEmpty, SchemaModel, ShortText, Text, Timestamp
from .bindings import HttpUrl
from .callers import PERSON, Caller
from .enums import FailureClass, NodeStatus, PauseReason, Route, RunStatus, Verdict, WallKind
from .identity import SiteKey
from .keys import CapabilityId
from .pause import PauseRecord
from .values import FreshnessStatus, TimedValue


class Answer(SchemaModel):
    """Typed timed values and text; every value points at its evidence."""

    text: Text = ""
    values: tuple[TimedValue, ...] = ()


class ArtifactRef(SchemaModel):
    id: Id
    kind: Literal["document", "sheet", "deck", "dataset", "file"]
    location: NonEmpty  # path or URL
    media_type: NonEmpty | None = None


class NodeSummary(SchemaModel):
    id: Id
    goal: ShortText
    status: NodeStatus
    failure: FailureClass | None = None
    children: tuple[Id, ...] = ()


class TaskTreeSummary(SchemaModel):
    root: Id | None = None
    nodes: tuple[NodeSummary, ...] = ()


class WallRecord(SchemaModel):
    site: SiteKey
    kind: WallKind
    url: HttpUrl | None = None
    at: Timestamp
    routes_tried: tuple[Route, ...] = ()
    passed_by: Route | None = None
    honest_route: bool = True  # false: no honest route remains
    retry_after: Timestamp | None = None


class Cost(SchemaModel):
    model_calls: Annotated[int, Field(ge=0)] = 0
    bound: Annotated[int, Field(ge=0)] | None = None
    input_tokens: Annotated[int, Field(ge=0)] = 0
    cached_input_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    requests: Annotated[int, Field(ge=0)] = 0
    wall_ms: Annotated[int, Field(ge=0)] = 0
    bytes: Annotated[int, Field(ge=0)] = 0
    re_reads: Annotated[int, Field(ge=0)] = 0


class CauseKind(StrEnum):
    """Table 46's causes, so a partial says what is missing and why."""

    PAUSE = "pause"
    WRITE_UNCONFIRMED = "write_unconfirmed"
    STEP_UNSURE = "step_unsure"
    WRITE_MISMATCH = "write_mismatch"
    DECLINED = "declined"
    BUDGET = "budget"
    RATE_LIMIT = "rate_limit"
    STALE = "stale"
    WALL = "wall"
    FAILURE_CLASS = "failure_class"
    INCOMPLETE = "incomplete"
    UNGROUNDED = "ungrounded"
    DROPPED = "dropped"
    ERROR = "error"
    CANCELLED = "cancelled"


class StatusCause(SchemaModel):
    kind: CauseKind
    detail: ShortText = ""
    node: Id | None = None
    retry_after: Timestamp | None = None
    failure: FailureClass | None = None


class WriteState(StrEnum):
    PREPARED = "prepared"  # not sent
    DECLINED = "declined"
    CONFIRMED = "confirmed"  # read back and matching
    MISMATCH = "mismatch"  # committed, read back differs
    UNCONFIRMED = "unconfirmed"  # sent; could not be read back
    FAILED = "failed"  # not sent or refused by the site


@dataclass(frozen=True)
class Claim:
    """One statement in the answer: grounded in evidence or not."""

    grounded: bool
    stale: bool = False
    name: str = ""


@dataclass(frozen=True)
class WriteOutcome:
    state: WriteState
    intent_id: str = ""
    detail: str = ""


@dataclass(frozen=True)
class NodeOutcome:
    id: str
    status: NodeStatus
    failure: FailureClass | None = None
    detail: str = ""


@dataclass(frozen=True)
class RunFacts:
    """Everything the status is computed from."""

    value_seeking: bool = False
    claims: Sequence[Claim] = ()
    writes: Sequence[WriteOutcome] = ()
    nodes: Sequence[NodeOutcome] = ()
    step_verdicts: Sequence[Verdict] = ()  # verdicts still standing after recovery
    open_pauses: Sequence[PauseReason] = ()
    walls: Sequence[WallRecord] = ()
    exhausted_budgets: Sequence[str] = ()
    rate_limited_until: datetime | None = None
    dropped: Sequence[str] = ()
    errors: Sequence[str] = field(default=())
    cancelled: bool = False
    from_pixels: Sequence[str] = ()  # values read only from a picture: at most partial (§12.5)


@dataclass(frozen=True)
class StatusReport:
    status: RunStatus
    causes: tuple[StatusCause, ...]
    recoverable: bool


_PAUSE_ORDER = (RunStatus.NEEDS_CONFIRMATION, RunStatus.NEEDS_AUTH, RunStatus.NEEDS_CLARIFICATION)


def compute_status(facts: RunFacts) -> StatusReport:
    """The §17.4 status, with our precedence for coinciding causes:

    an unconfirmed write (it may have happened: nobody may retry blindly), then
    a pause for the person, then any unsure step, then partial; ``blocked`` and
    ``failed`` only when nothing was achieved and nothing else explains it.
    """

    causes: list[StatusCause] = []
    add = causes.append
    for write in facts.writes:
        if write.state is WriteState.UNCONFIRMED:
            add(StatusCause(kind=CauseKind.WRITE_UNCONFIRMED, detail=write.detail or write.intent_id))
        elif write.state is WriteState.MISMATCH:
            add(StatusCause(kind=CauseKind.WRITE_MISMATCH, detail=write.detail or write.intent_id))
        elif write.state is WriteState.DECLINED:
            add(StatusCause(kind=CauseKind.DECLINED, detail=write.detail or write.intent_id))
        elif write.state in (WriteState.PREPARED, WriteState.FAILED):
            add(StatusCause(kind=CauseKind.INCOMPLETE, detail=write.detail or f"write {write.state}"))
    for reason in facts.open_pauses:
        add(StatusCause(kind=CauseKind.PAUSE, detail=reason.value))
    unsure = any(v is Verdict.UNSURE for v in facts.step_verdicts) or any(
        n.status is NodeStatus.UNSURE for n in facts.nodes)
    if unsure:
        add(StatusCause(kind=CauseKind.STEP_UNSURE, detail="a success condition could not be checked"))
    if any(v is Verdict.FAILED for v in facts.step_verdicts):
        add(StatusCause(kind=CauseKind.INCOMPLETE, detail="a step failed"))
    for node in facts.nodes:
        if node.status in (NodeStatus.DONE, NodeStatus.UNSURE):
            continue
        if node.failure is not None:
            add(StatusCause(kind=CauseKind.FAILURE_CLASS, failure=node.failure, node=node.id, detail=node.detail))
        elif node.status is NodeStatus.FAILED:  # an error no ladder classified
            add(StatusCause(kind=CauseKind.ERROR, node=node.id, detail=node.detail or "failed"))
        elif node.status is not NodeStatus.BLOCKED:
            add(StatusCause(kind=CauseKind.INCOMPLETE, node=node.id, detail=node.detail or node.status.value))
    for budget in facts.exhausted_budgets:
        add(StatusCause(kind=CauseKind.BUDGET, detail=budget))
    if facts.rate_limited_until is not None:
        add(StatusCause(kind=CauseKind.RATE_LIMIT, retry_after=facts.rate_limited_until))
    stale = [c.name for c in facts.claims if c.stale]
    if stale:
        add(StatusCause(kind=CauseKind.STALE, detail=", ".join(filter(None, stale))))
    ungrounded = any(not c.grounded for c in facts.claims)
    if ungrounded or (facts.value_seeking and not any(c.grounded for c in facts.claims)):
        add(StatusCause(kind=CauseKind.UNGROUNDED, detail="no grounded answer"))
    if facts.from_pixels:
        add(StatusCause(kind=CauseKind.UNGROUNDED, detail="read from the picture of the page only, not checked "
                        "against its text: " + ", ".join(facts.from_pixels)))
    for wall in facts.walls:
        if wall.passed_by is None and not wall.honest_route:
            add(StatusCause(kind=CauseKind.WALL, detail=f"{wall.kind} at {wall.site}"))
    if any(n.status is NodeStatus.BLOCKED for n in facts.nodes) and not any(c.kind is CauseKind.WALL for c in causes):
        add(StatusCause(kind=CauseKind.WALL, detail="blocked"))
    for item in facts.dropped:
        add(StatusCause(kind=CauseKind.DROPPED, detail=item))
    for error in facts.errors:
        add(StatusCause(kind=CauseKind.ERROR, detail=error))
    if facts.cancelled:
        add(StatusCause(kind=CauseKind.CANCELLED, detail="cancelled"))

    kinds = {c.kind for c in causes}
    achieved = (any(n.status in (NodeStatus.DONE, NodeStatus.PARTIAL) for n in facts.nodes)
                or any(c.grounded for c in facts.claims)
                or any(w.state is WriteState.CONFIRMED for w in facts.writes))
    if not causes:
        status = RunStatus.VERIFIED
    elif CauseKind.WRITE_UNCONFIRMED in kinds:
        status = RunStatus.UNSURE
    elif facts.open_pauses:
        wanted = {reason.run_status for reason in facts.open_pauses}
        status = next(s for s in _PAUSE_ORDER if s in wanted)
    elif unsure:
        status = RunStatus.UNSURE
    elif achieved or kinds & {CauseKind.BUDGET, CauseKind.RATE_LIMIT, CauseKind.STALE, CauseKind.DECLINED,
                              CauseKind.WRITE_MISMATCH, CauseKind.CANCELLED}:
        status = RunStatus.PARTIAL
    elif CauseKind.WALL in kinds:
        status = RunStatus.BLOCKED
    elif CauseKind.FAILURE_CLASS in kinds:
        status = RunStatus.PARTIAL
    elif kinds & {CauseKind.ERROR, CauseKind.UNGROUNDED}:
        status = RunStatus.FAILED
    else:
        status = RunStatus.PARTIAL
    recoverable = status not in (RunStatus.BLOCKED, RunStatus.VERIFIED, RunStatus.FAILED)
    return StatusReport(status=status, causes=tuple(causes), recoverable=recoverable)


class RunResult(SchemaModel):
    """§11.8. ``causes`` is our addition: what a run did not do and why (SAF-136)."""

    status: RunStatus
    verified_as_of: Timestamp  # oldest read behind any claim; always set
    asked_by: Caller = PERSON
    answer: Answer | None = None
    artifacts: tuple[ArtifactRef, ...] = ()
    tree: TaskTreeSummary = Field(default_factory=lambda: TaskTreeSummary())
    pauses: tuple[PauseRecord, ...] = ()
    walls: tuple[WallRecord, ...] = ()
    cost: Cost = Field(default_factory=lambda: Cost())
    learned: tuple[CapabilityId, ...] = ()
    causes: tuple[StatusCause, ...] = ()

    @model_validator(mode="after")
    def _cannot_contradict_itself(self) -> RunResult:
        values = self.answer.values if self.answer else ()
        if values and self.verified_as_of > min(v.read_at for v in values):
            raise ValueError("verified_as_of is the oldest read time behind any claim")
        if any(v.status is None for v in values):
            raise ValueError("a returned value states its freshness (call at_return)")
        if self.status is RunStatus.VERIFIED:
            if any(v.status is FreshnessStatus.STALE for v in values):
                raise ValueError("a verified result holds no stale value")
            if self.causes or any(n.status is not NodeStatus.DONE for n in self.tree.nodes):
                raise ValueError("a verified result has no unfinished node or cause")
            if any(not w.honest_route and w.passed_by is None for w in self.walls):
                raise ValueError("a verified result was not stopped by a wall")
        return self
