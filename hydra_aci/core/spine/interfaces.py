"""Ports the spine needs that ``ports.py`` does not declare yet, and its wiring.

Why local protocols: BUILD.md has modules meet through ``ports`` and ``schema``.
Planning once, exploring, the compile lane, budget meters, stall counts and a
few helpers have no port there, so each is stated here in the shape its owner
provides (``plan.NodePlanner``, ``kernel.SqliteKernel``, ``learn/``), and the
wiring passes it in. This package imports no other core package.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from ..ports import (BrowserHost, CapturedRequest, Clock, CommitResult, DecisionLayer, Discovery, ElementCandidate,
                     EventSink, ExecutionContext, Executor, Extractor, Grounder, IdSource, Kernel, Learner, LeaseTable,
                     ModelProvider, ModelUsage, Option, Page, PauseChannel, PlanFinding, PreparedWrite, RateLimiter,
                     RequestGate, Retriever, SafetyPolicy, Shortlisted, SideEffectClassifier, Snapshot, Store, Writer)
from ..schema import (Approval, Budget, Caller, Capability, CardLine, ConstraintLedger, Grant, HumanStep, OperationKey,
                      PauseCard, PauseReason, PlanProgram, TimedValue, Usage, Verb, WallRecord, constants)

CallKind = Literal["plan", "choose", "check", "repair", "write", "extract"]


# === planning (plan/) ========================================================


class CheckedProgram(Protocol):
    """``plan.CheckedPlan``: the program may run only when ``ok``."""

    @property
    def program(self) -> PlanProgram | None: ...
    @property
    def findings(self) -> Sequence[PlanFinding]: ...
    @property
    def pauses(self) -> Sequence[PauseReason]: ...
    @property
    def steps(self) -> int: ...
    @property
    def bound(self) -> int: ...
    @property
    def question(self) -> str | None: ...
    @property
    def ok(self) -> bool: ...


class PlanResult(Protocol):
    """``plan.PlanOutcome``: one checked program, the goal's typed inputs and what planning cost."""

    @property
    def checked(self) -> CheckedProgram: ...
    @property
    def inputs(self) -> Any: ...  # mapping-like: input name -> typed value
    @property
    def shortlist(self) -> Sequence[Shortlisted]: ...
    @property
    def model_calls(self) -> int: ...
    @property
    def usage(self) -> ModelUsage: ...


class Planner(Protocol):
    """``plan.NodePlanner``: shortlist, one plan call, the check, one retry (A1)."""

    async def plan(self, goal: str, *, sites: Sequence[str] = (), grant: Grant | None = None,
                   asked_by: Caller = ..., page_summary: str | None = None,
                   constraints: ConstraintLedger | None = None, read_only: bool = False,
                   confirm_reversible: bool = False, task: str | None = None,
                   node: str | None = None, include: Sequence[Capability] = (),
                   answer_fields: tuple[tuple[str, str], ...] = ()) -> PlanResult: ...


class InputReader(Protocol):
    """Typed values stated in the goal, read without a model (``decide.inputs``)."""

    def __call__(self, goal: str) -> Any: ...  # mapping-like: input name -> typed value


# === learning (learn/) =======================================================


@dataclass(frozen=True)
class Exploration:
    """What one explore pass found (§15.1)."""

    capabilities: tuple[Capability, ...] = ()
    dead_probes: int = 0
    walls: tuple[WallRecord, ...] = ()
    replaced: frozenset[str] = frozenset()  # commands the explore found to be useless, no longer offered


class Explorer(Protocol):
    async def explore(self, site: str, goal: str, *, url: str | None = None, budget: Budget) -> Exploration:
        """Read-only discovery and probing; never a POST, never a sign-in (§15.1.5)."""
        ...


class CompileLane(Protocol):
    """The second lane of a first visit: reads settled pages, never gets the act tab, no model call."""

    async def observe(self, task_id: str, site: str, snapshot: Snapshot,
                      requests: Sequence[CapturedRequest], step: HumanStep | None) -> None: ...

    async def covering(self, task_id: str, goal: str, site: str) -> Sequence[Capability]:
        """Validated commands that cover the rest of the task, else nothing (promotion)."""
        ...


@dataclass(frozen=True)
class Look:
    """A crop of the region a step concerns (PNG, at most 1,024 px on its longer side)."""

    image: bytes
    region: tuple[int, int, int, int]  # x, y, width, height in viewport CSS px
    boxes: tuple[ElementCandidate, ...] = ()  # the controls inside it; box n in the picture is boxes[n-1]

    def point(self, thousandths: tuple[int, int]) -> tuple[int, int] | None:
        """A model's point, 0 to 1000 across the crop, as a viewport point; None outside the crop."""

        if not all(0 <= v <= 1000 for v in thousandths):
            return None
        x, y, width, height = self.region
        return x + min(width - 1, thousandths[0] * width // 1000), y + min(height - 1, thousandths[1] * height // 1000)


class PointResolver(Protocol):
    """The pixel rung on a page (page/): crop, map an answer back, click, keep the crop."""

    async def look(self, page: Page) -> Look | None: ...

    async def element_at(self, page: Page, point: tuple[int, int]) -> ElementCandidate | None: ...

    async def click(self, page: Page, point: tuple[int, int]) -> None:
        """Press a place on a picture that has no element of its own; the point is not kept."""
        ...

    def keep(self, image: bytes) -> str:
        """Store a crop as evidence and say where."""
        ...


class RepairStepLike(Protocol):
    @property
    def verb(self) -> Verb: ...
    @property
    def target(self) -> str | None: ...
    @property
    def value(self) -> Any: ...


class RepairPlanLike(Protocol):
    @property
    def steps(self) -> Sequence[RepairStepLike]: ...
    @property
    def question(self) -> str | None: ...


class RepairReader(Protocol):
    """``plan.parse_repair``: one or two operations over the offered candidate ids."""

    def __call__(self, text: str, candidates: Sequence[str]) -> RepairPlanLike: ...


# === all or none (write/transaction) =========================================


class ComposedWrites(Protocol):
    """``write.PreparedTransaction``: prepared writes in commit order, behind one card."""

    @property
    def id(self) -> str: ...
    @property
    def parts(self) -> Sequence[PreparedWrite]: ...
    @property
    def card(self) -> PauseCard: ...
    @property
    def operation(self) -> OperationKey: ...
    @property
    def bound(self) -> tuple[TimedValue, ...]: ...


class TransactionOutcome(Protocol):
    @property
    def state(self) -> str: ...  # committed, undone, partial, not_sent
    @property
    def commits(self) -> Sequence[tuple[PreparedWrite, CommitResult]]: ...
    @property
    def undone(self) -> Sequence[tuple[PreparedWrite, CommitResult]]: ...
    @property
    def stuck(self) -> Sequence[str]: ...
    @property
    def detail(self) -> str: ...


class Transactions(Protocol):
    """``write.Transaction``: all of the writes or none, as far as each site lets one be cancelled."""

    def compose(self, parts: Sequence[Any], contexts: Sequence[ExecutionContext]) -> ComposedWrites: ...
    def annotate(self, tx: Any, lines: Sequence[CardLine]) -> ComposedWrites: ...
    def recall(self, card: PauseCard, parts: Sequence[Any],
               contexts: Sequence[ExecutionContext]) -> ComposedWrites: ...
    async def commit(self, tx: Any, approval: Approval, context: ExecutionContext, *,
                     allow: Callable[[Capability], None] | None = None, broken: str = "",
                     unwinding: Callable[[str], Awaitable[None]] | None = None) -> TransactionOutcome: ...


# === admission (resolve/) ====================================================


class ServerOffer(Protocol):
    """One found MCP server the person has not admitted yet (``resolve.admission.Offer``)."""

    @property
    def server(self) -> str: ...
    @property
    def url(self) -> str: ...
    def question(self, *, read_only: bool) -> str: ...


class Admissions(Protocol):
    async def offers(self, interfaces: Sequence[Any], capabilities: Sequence[Capability]) -> Sequence[ServerOffer]: ...
    async def admit(self, offer: Any, *, owner: str, read_only: bool) -> Sequence[Capability]: ...


# === budgets and stall counts (kernel/) ======================================


class Meter(Protocol):
    """``kernel.NodeBudget``: one node's deadline, call bound and step count."""

    budget: Budget

    def set_call_bound(self, steps: int, *, extractor_reads: int = 0, repairs: int = 0) -> int: ...
    def charge_model_call(self, kind: CallKind, *, site: str | None = None, step: object = None) -> None: ...
    def charge_step(self) -> None: ...
    def hold(self, reason: str) -> None: ...
    def unhold(self, reason: str) -> None: ...
    def close(self) -> None: ...
    def remaining_seconds(self) -> float: ...
    @property
    def usage(self) -> Usage: ...
    def carve(self, node: str, budget: Budget | None = None) -> Meter: ...


class MeterProvider(Protocol):
    """``kernel.SqliteKernel``'s budget methods (persisted across restarts there)."""

    def task_meter(self, task_id: str, budget: Budget | None = None, *, nodes: int = 1) -> Meter: ...
    def node_meter(self, task_id: str, node_id: str, budget: Budget | None = None) -> Meter: ...


class StallCounts(Protocol):
    """``kernel.StallCounter``: the five signs of §13.3.2 for one node."""

    def reset(self) -> None: ...
    def step(self, action: str, result: str, *, changed: bool) -> Sequence[str]: ...
    def deferral(self, deferred: bool) -> Sequence[str]: ...
    def feasibility(self, command: str, score: float) -> Sequence[str]: ...
    def progress(self, meter: Any, *, done: int, planned: int) -> Sequence[str]: ...
    def signs(self) -> Sequence[str]: ...


# === wiring ==================================================================


class RoutineStore(Protocol):
    """Saved programs by goal (``store.SqliteStore``)."""

    async def get_routine(self, key: str) -> Mapping[str, Any] | None: ...
    async def put_routine(self, key: str, record: Mapping[str, Any]) -> None: ...
    async def drop_routine(self, key: str) -> None: ...


class CheckWaiter(Protocol):
    """``access.ChallengeWaiter``: wait out a self-clearing check; True once the page shows none."""

    async def wait_out(self, url: str) -> bool: ...


@dataclass
class SpineDeps:
    """Every part the spine drives. A missing optional part removes its ability; it never fakes it."""

    store: Store
    kernel: Kernel
    clock: Clock
    ids: IdSource
    events: EventSink
    planner: Planner
    model: ModelProvider
    executor: Executor
    retriever: Retriever
    decider: DecisionLayer
    person: PauseChannel
    policy: SafetyPolicy
    classifier: SideEffectClassifier
    writer: Writer | None = None  # without one, writes are refused
    transactions: Transactions | None = None  # without it, an all-or-none goal's writes are refused
    leases: LeaseTable | None = None
    limiter: RateLimiter | None = None
    browser: BrowserHost | None = None
    gate_factory: Callable[[], RequestGate] | None = None
    discovery: Discovery | None = None
    admissions: Admissions | None = None  # without it, found MCP servers stay unusable
    explorer: Explorer | None = None
    compile_lane: CompileLane | None = None
    learner: Learner | None = None
    extractor: Extractor | None = None
    grounder: Grounder | None = None
    inputs: InputReader | None = None
    # ``decide.choose.narrowed``: the rows within a question's limits, or None when it states none
    narrow: Callable[[str, Sequence[Option]], Sequence[Option] | None] | None = None
    # ``core.extreme.ranked_rows``: the rows holding an asked maximum or earliest, or None when none is asked
    rank: Callable[..., Any] | None = None
    # ``core.contents.checked``: a note or message held against what the goal asks it to contain
    compose: Callable[..., Any] | None = None
    meters: MeterProvider | None = None
    stalls: Callable[[str, str], StallCounts] | None = None
    repair_reader: RepairReader | None = None
    points: PointResolver | None = None
    waiter: CheckWaiter | None = None
    routines: RoutineStore | None = None
    #: Why a run that would be verified does not do what was asked (state, values, answer text).
    completion: Callable[[Any, Sequence[TimedValue], str], list[str]] | None = None
    #: ``stepper.take_over``: (spine, state, status, values, text) -> whether the run changed and is judged anew.
    takeover: Callable[..., Any] | None = None
    #: ``stepper.replay_trail``: (spine, state, trail) -> whether a kept read answered with no model call.
    replay: Callable[..., Any] | None = None
    tools: Callable[..., Any] | None = None  # ``toolrun.run_tools``: a task over admitted tools, as one program
    #: Reads answer fields the plan left empty or wrong: (deps, state, text, grounding text, values).
    fill: Callable[[Any, Any, str, str, list[TimedValue]],
                   Awaitable[tuple[str, str, list[TimedValue]]]] | None = None


@dataclass(frozen=True)
class SpineConfig:
    """The spine's own bounds (§13.6 names the rest); values marked ours fill gaps."""

    pause_wait_s: float = constants.PAUSE_WAIT_S  # attended person; callers and unattended never block
    act_max_steps: int = 30  # ours: a first visit longer than this needs a plan or the person
    account_id: str = "default"
    duplicate_window_s: float = 86_400.0  # ours: how far back the pre-commit duplicate check looks
    lease_poll_s: float = 5.0  # ours
    parallel_reads_per_site: int = constants.PARALLEL_READS_PER_SITE
    repair_attempts: int = 2  # Table 25: the repair loop is abandoned after two failed repairs

