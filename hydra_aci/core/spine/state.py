"""The state of one run and the signals that move it between loops.

Why one object: the task tree, the bound values, the journal and the counts that
end up in the result belong together, and a suspended run keeps exactly this.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..ports import Page, RequestGate, RunOptions
from ..schema import (Capability, ConstraintLedger, Evidence, IdentityMode, Loop, PauseReason, PauseRecord,
                      PlanProgram, TaskRecord, TimedValue, Verdict, WallRecord, WriteOutcome)
from .interfaces import Meter
from .journal import Journal
from .tree import TaskTree
from .values import Result


class Suspended(Exception):
    """A person must answer before anything else runs."""

    def __init__(self, record: PauseRecord) -> None:
        super().__init__(record.card.title)
        self.record = record


class Abandoned(Exception):
    """A loop gave up by its own rule; the node moves to the next loop."""

    def __init__(self, reason: str, *, loop: Loop | None = None, signs: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.reason, self.loop, self.signs = reason, loop, signs


class Stalled(Abandoned):
    """The stall supervisor saw one of its five signs."""


class Cancelled(Exception):
    """The task was cancelled; nothing further runs."""


class Stop(Exception):
    """The node cannot go on; ``detail`` says why in the person's terms."""


@dataclass
class Pending:
    """An unsure step whose verdict rides the next model call (§13.5.11)."""

    key: str
    node: str
    goal: str
    expected: Any  # Expectation
    observed: Any  # Observation
    meter: Meter
    capability: str | None = None  # whose bound values go if the verdict is "not done"


@dataclass
class Held:
    """A write of an all-or-none goal: prepared, not sent until something needs it or the plan ends."""

    key: str
    node: str
    bind: str | None
    write: Any  # spine.writes.Made


@dataclass(frozen=True)
class Report:
    """What became of an all-or-none set that did not all happen: the run's answer, from the ledger."""

    text: str
    values: tuple[TimedValue, ...] = ()


@dataclass
class Claimed:
    """An answer's value with the journal key of the read that produced it."""

    value: TimedValue
    key: str | None = None
    field_path: str = ""


@dataclass
class RunState:
    task: TaskRecord
    goal: str
    target: str | None
    site: str | None
    options: RunOptions
    tree: TaskTree
    root: str
    meter: Meter
    started: float
    journal: Journal = field(default_factory=Journal)
    env: dict[str, Result] = field(default_factory=dict)
    inputs: Mapping[str, Any] = field(default_factory=dict)
    loop: Loop = Loop.PROCEDURE
    program: PlanProgram | None = None
    answer_template: str | None = None
    constraints: ConstraintLedger = field(default_factory=ConstraintLedger)
    commands: dict[str, Capability] = field(default_factory=dict)
    found_now: set[str] = field(default_factory=set)  # discovered or compiled in this run
    evidence: dict[str, Evidence] = field(default_factory=dict)
    requests: list[Any] = field(default_factory=list)  # captured, for compiling
    walls: list[WallRecord] = field(default_factory=list)
    blocked: set[str] = field(default_factory=set)  # nodes stopped by a wall
    written_by_others: set[str] = field(default_factory=set)  # sites another task was writing while we read
    writes: dict[str, WriteOutcome] = field(default_factory=dict)  # op key -> outcome
    verdicts: dict[str, Verdict] = field(default_factory=dict)  # op key -> standing verdict
    pending: list[Pending] = field(default_factory=list)  # unsure steps awaiting a verdict
    generation: int = 0  # which plan this is: journal keys never collide across plans
    approved: set[str] = field(default_factory=set)  # commands the run may use (§16.7)
    dropped: list[str] = field(default_factory=list)
    left_out: dict[str, str] = field(default_factory=dict)  # "if" path -> the write its other side left undone
    wrote_at: set[str] = field(default_factory=set)  # "if" paths that ran a side holding a write
    errors: list[str] = field(default_factory=list)
    exhausted: list[str] = field(default_factory=list)
    rate_limited_until: datetime | None = None
    read_origins: set[str] = field(default_factory=set)
    write_origins: set[str] = field(default_factory=set)
    others: list[str] = field(default_factory=list)  # other sites the person's goal names, explored too
    from_routine: bool = False  # this run replays a saved program
    pages: dict[tuple[str, IdentityMode], Page] = field(default_factory=dict)
    gate: RequestGate | None = None
    answers: list[Claimed] = field(default_factory=list)
    value_seeking: bool = False
    pixel_reads: list[str] = field(default_factory=list)  # values only the picture showed: never verified
    lane_no_call: int = 0  # steps the act lane took without a model call
    lane_steps: int = 0
    lane_typed: set[str] = field(default_factory=set)
    promoted: bool = False
    form_planned: bool = False  # a first-visit write planned once, up to its commit
    form_broken: bool = False  # a planned field failed: the commit is not pressed
    replanned: bool = False
    dry_run: bool = False  # the build loop prepares writes and never commits them
    together: bool = False  # the goal's writes stand or fall together (§14.11.10)
    held: list[Held] = field(default_factory=list)
    report: Report | None = None
    stepped: bool = False  # the step-by-step agent has had its turn
    composed: str | None = None  # a tool program's answer
    card_notes: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # op key -> where values came from
    trail: dict[str, Any] | None = None  # the way the step-by-step agent read the answer, to take again
    replaying: dict[str, Any] | None = None  # a kept way to try before anything else
    undecided: bool = False  # no loop is chosen yet
    superseded: set[str] = field(default_factory=set)  # nodes whose outcome the step-by-step agent replaced
    step_counter: int = 0
    plan_steps: int = 0  # n of the call bound
    extracts: int = 0  # e
    repairs: int = 0  # r
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    request_count: int = 0
    re_reads: int = 0
    learned: list[str] = field(default_factory=list)
    pauses: list[PauseRecord] = field(default_factory=list)
    answered: dict[str, Any] = field(default_factory=dict)  # pause id -> (record, resolution, secret)
    required_pause: dict[str, PauseReason] = field(default_factory=dict)  # op key -> the plan's pause
    site_slots: dict[str, asyncio.Semaphore] = field(default_factory=dict)

    @property
    def attended(self) -> bool:
        return self.task.attended

    def next_step(self) -> int:
        self.step_counter += 1
        return self.step_counter

    def add_usage(self, usage: Any) -> None:
        if usage is None:
            return
        self.input_tokens += usage.input_tokens
        self.cached_tokens += usage.cached_input_tokens
        self.output_tokens += usage.output_tokens
