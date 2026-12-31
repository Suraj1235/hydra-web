"""Spine test world: the testing fakes plus the few ports they do not cover yet.

The planner, writer, learner, decision layer, policy and classifier have no fake
in ``hydra_aci.core.testing``; these record every call so tests can assert what
never ran.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hydra_aci.core.ports import (ActRequest, BoundArg, CommitResult, ElementCandidate, ExecutionContext,
                                  LoopChoice, ModelUsage, PlanFinding, PolicyDecision, PreparedWrite, RunTrace,
                                  Snapshot, StepResult)
from hydra_aci.core.schema import (AnswerTemplate, CallOp, Capability, CardLine, DoneOp, ElementDescriptor,
                                   FailureClass, ForEachOp, FreshnessClass, GoalRef, HumanOp, IfOp, LiteralValue,
                                   Loop, ObserveOp, OperationVerb, Outcome, PageState, PauseCard, PauseKind,
                                   PauseReason, PlanOp, PlanProgram, SideEffect, SourcePolicy, TimedValue, VarRef,
                                   Verdict, WallRecord, WriteState, UnknownCapability)
from hydra_aci.core.spine import Spine, SpineConfig, SpineDeps
from hydra_aci.core.testing import (START, FakeBrowserHost, FakeClock, FakeExtractor, FakeModelProvider,
                                    FakePauseChannel, FakeRetriever, MemoryKernel, MemoryLeases, MemoryRateLimiter,
                                    MemoryStore, RecordingSink, ScriptedExecutor, ScriptedGate, SequentialIds,
                                    make_capability, make_evidence, make_key, make_param)


# --- programs -----------------------------------------------------------------


def goal(key: str) -> GoalRef:
    return GoalRef(key=key)


def var(name: str, *path: int | str) -> VarRef:
    return VarRef(name=name, path=path)


def lit(value: Any) -> LiteralValue:
    return LiteralValue(value=value, policy=SourcePolicy.GOAL)


def call(capability: Capability, bind: str | None = None, **args: Any) -> CallOp:
    return CallOp(cap=capability.id, args=args, bind=bind)


def done(text: str) -> DoneOp:
    return DoneOp(answer=AnswerTemplate(text=text))


def program(*ops: PlanOp) -> PlanProgram:
    return PlanProgram(ops=ops)


def steps_of(ops: Sequence[PlanOp]) -> int:
    total = 0
    for op in ops:
        if isinstance(op, (CallOp, HumanOp, ObserveOp)):
            total += 1
        elif isinstance(op, IfOp):
            total += max(steps_of(op.then), steps_of(op.otherwise))
        elif isinstance(op, ForEachOp):
            total += op.max * steps_of(op.body)
    return total


@dataclass
class Checked:
    program: PlanProgram | None
    findings: tuple[PlanFinding, ...] = ()
    pauses: tuple[PauseReason, ...] = ()
    steps: int = 0
    bound: int = 0
    question: str | None = None

    @property
    def ok(self) -> bool:
        return self.program is not None and not self.findings


@dataclass
class Planned:
    checked: Checked
    inputs: Mapping[str, Any]
    shortlist: tuple[Any, ...] = ()
    model_calls: int = 1
    usage: ModelUsage = field(default_factory=lambda: ModelUsage(input_tokens=400, output_tokens=60))


class FakePlanner:
    """One queued program per plan; none queued means the check failed twice."""

    def __init__(self, *programs: PlanProgram | Checked, inputs: Mapping[str, Any] | None = None) -> None:
        self.programs = list(programs)
        self.inputs = dict(inputs or {})
        self.calls: list[dict[str, Any]] = []

    async def plan(self, goal_text: str, **kwargs: Any) -> Planned:
        self.calls.append({"goal": goal_text, **kwargs})
        if not self.programs:
            failed = Checked(None, findings=(PlanFinding("program", "parse_error", "no plan"),))
            return Planned(failed, self.inputs, model_calls=2)
        queued = self.programs.pop(0)
        checked = queued if isinstance(queued, Checked) else Checked(queued, steps=steps_of(queued.ops))
        return Planned(checked, self.inputs)


# --- commands -----------------------------------------------------------------


def search_flights(**fields: Any) -> Capability:
    return make_capability(params=(make_param("origin"), make_param("destination")), **fields)


def search_hotels(**fields: Any) -> Capability:
    return make_capability(key=make_key(entity="Hotel", site="hotels.example"), params=(make_param("city"),), **fields)


def flight_details(**fields: Any) -> Capability:
    return make_capability(key=make_key(verb=OperationVerb.GET, entity="Fare"),
                           params=(make_param("flight_id", policy=SourcePolicy.PAGE_OPTION),), **fields)


def book_flight(effect: SideEffect = SideEffect.FINANCIAL, **fields: Any) -> Capability:
    return make_capability(key=make_key(verb=OperationVerb.CREATE, entity="Booking", side_effect=effect),
                           params=(make_param("flight_id", policy=SourcePolicy.PAGE_OPTION),), **fields)


def send_message(**fields: Any) -> Capability:
    return make_capability(key=make_key(verb=OperationVerb.SUBMIT, entity="Message", side_effect=SideEffect.SEND),
                           params=(make_param("to", policy=SourcePolicy.GOAL), make_param("body")), **fields)


# --- results ------------------------------------------------------------------


def row(evidence: str, *, read_at: datetime = START, cls: FreshnessClass = FreshnessClass.PRICE,
        **fields: Any) -> dict[str, TimedValue]:
    return {name: TimedValue(name=name, value=value, class_=cls, read_at=read_at, evidence=evidence)
            for name, value in fields.items()}


def passed(evidence: str, *rows: dict[str, TimedValue], values: dict[str, TimedValue] | None = None) -> StepResult:
    return StepResult(Verdict.PASSED, (make_evidence(evidence),), values=values or {}, rows=rows)


def unsure(evidence: str, *rows: dict[str, TimedValue]) -> StepResult:
    return StepResult(Verdict.UNSURE, (make_evidence(evidence),), rows=rows)


def failed(evidence: str, failure: FailureClass | None = FailureClass.UNKNOWN,
           wall: WallRecord | None = None, detail: str = "no such element") -> StepResult:
    return StepResult(Verdict.FAILED, (make_evidence(evidence),), failure=failure, wall=wall, detail=detail)


def money(amount: int) -> dict[str, Any]:
    return {"amount": amount, "currency": "CHF"}


# --- page elements --------------------------------------------------------------


def element(handle: str, role: str, name: str, **fields: Any) -> ElementCandidate:
    value = fields.pop("value", None)
    options = fields.pop("options", ())
    return ElementCandidate(handle=handle, descriptor=ElementDescriptor(role=role, name=name, **fields),
                            value=value, options=options)


def snapshot(*elements: ElementCandidate, url: str = "https://shop.example/", text: str = "",
             state: PageState = PageState.LOADED) -> Snapshot:
    return Snapshot(url=url, title="Shop", epoch=1, state=state, elements=elements, text=text)


# --- ports without a shared fake ------------------------------------------------


class FakeDecider:
    def __init__(self, loop: Loop = Loop.PROCEDURE, reason: str = "running your saved routine for this site",
                 choices: Sequence[str | None] = ()) -> None:
        self.loop, self.reason, self.choices = loop, reason, list(choices)
        self.asked: list[str] = []

    async def choose_loop(self, goal_text: str, *, profile: Any, commands: Sequence[Capability]) -> LoopChoice:
        return LoopChoice(self.loop, self.reason)

    def page_state(self, snap: Snapshot) -> PageState:
        return snap.state

    async def done_check(self, expect: Any, observation: Any) -> Verdict:
        return Verdict.UNSURE

    async def choose(self, question: str, options: Sequence[Any]) -> str | None:
        self.asked.append(question)
        return self.choices.pop(0) if self.choices else None


class FakeClassifier:
    WORDS = ((SideEffect.FINANCIAL, ("pay", "place order", "buy", "book now")), (SideEffect.SEND, ("send",)),
             (SideEffect.DESTRUCTIVE, ("delete",)), (SideEffect.REVERSIBLE, ("add to cart", "save")))

    def classify(self, *, method: str | None = None, url: str | None = None, label: str | None = None,
                 role: str | None = None, declared: SideEffect | None = None,
                 hints: Mapping[str, Any] | None = None) -> SideEffect:
        text = (label or "").casefold()
        return next((effect for effect, words in self.WORDS if any(w in text for w in words)), SideEffect.READ)


class FakePolicy:
    """Class writes pause; unvalidated or outside writes pause; nothing else does."""

    def __init__(self) -> None:
        self.acts: list[ActRequest] = []

    def waives(self, capability: Capability, **_: Any) -> bool:
        return False

    def pause_for(self, capability: Capability, *, validated: bool, asked_by: Any) -> PauseReason | None:
        by_class = PauseKind.for_side_effect(capability.side_effect)
        if by_class is not None:
            return PauseReason(by_class.value)
        if capability.side_effect.is_write and (not validated or asked_by.outside):
            return PauseReason.UNVALIDATED_ACT
        return None

    def check_act(self, act: ActRequest, **_: Any) -> PolicyDecision:
        self.acts.append(act)
        by_class = PauseKind.for_side_effect(act.side_effect)
        if by_class is not None and act.approval is None:
            return PolicyDecision("pause", f"a {act.side_effect} step", PauseReason(by_class.value))
        return PolicyDecision("allow", "inside the plan")


class FakeWriter:
    def __init__(self, clock: FakeClock, ids: SequentialIds, *, state: WriteState = WriteState.CONFIRMED,
                 confirm_state: WriteState = WriteState.CONFIRMED, crash_on_commit: bool = False) -> None:
        self.clock, self.ids = clock, ids
        self.state, self.confirm_state, self.crash = state, confirm_state, crash_on_commit
        self.prepared: list[PreparedWrite] = []
        self.commits: list[tuple[PreparedWrite, Any]] = []
        self.confirms: list[str] = []

    async def prepare(self, capability: Capability, args: Mapping[str, BoundArg],
                      context: ExecutionContext) -> PreparedWrite:
        lines = tuple(CardLine(label=n, value=a.value, source=a.source) for n, a in args.items())
        card = PauseCard(reason=PauseReason.FINANCIAL, title=f"Confirm {capability.name}", site=capability.site,
                         action=capability.name, lines=lines)
        prepared = PreparedWrite(capability, args, self.ids.new_id("intent"), capability.op_key, card)
        self.prepared.append(prepared)
        return prepared

    def _result(self, state: WriteState, node: str) -> CommitResult:
        if state not in (WriteState.CONFIRMED, WriteState.MISMATCH):
            return CommitResult(state, detail="no confirmation seen")
        evidence = make_evidence(self.ids.new_id("evw"), node, at=self.clock.now(), value={"reference": "ABC123"})
        return CommitResult(state, evidence)

    async def commit(self, prepared: PreparedWrite, approval: Any, context: ExecutionContext) -> CommitResult:
        self.commits.append((prepared, approval))
        if self.crash:
            raise ConnectionError("the tab closed")
        return self._result(self.state, context.node_id)

    async def confirm(self, prepared: PreparedWrite, context: ExecutionContext) -> CommitResult:
        self.confirms.append(prepared.intent_id)
        return self._result(self.confirm_state, context.node_id)


class FakeLearner:
    def __init__(self, store: Any = None) -> None:
        self.store = store
        self.outcomes: list[tuple[str, Outcome]] = []
        self.traces: list[RunTrace] = []

    async def record_outcome(self, capability_id: str, outcome: Outcome, *, layout: Any = None) -> Any:
        if self.store is not None and await self.store.get_capability(capability_id) is None:
            raise UnknownCapability(capability_id)  # as the real learner: only stored commands learn
        self.outcomes.append((capability_id, outcome))

    async def compile_run(self, trace: RunTrace) -> list[Capability]:
        self.traces.append(trace)
        return []


# --- the world ------------------------------------------------------------------


class World:
    def __init__(self, *, planner: FakePlanner | None = None, model: FakeModelProvider | None = None,
                 results: Mapping[str, Sequence[StepResult]] | None = None, person: FakePauseChannel | None = None,
                 decider: FakeDecider | None = None, snap: Snapshot | None = None, **extra: Any) -> None:
        self.clock = FakeClock()
        self.ids = SequentialIds()
        self.sink = RecordingSink()
        self.store = MemoryStore()
        self.kernel = MemoryKernel()
        self.leases = MemoryLeases(self.clock)
        self.limiter = MemoryRateLimiter(self.clock)
        self.planner = planner or FakePlanner()
        self.model = model or FakeModelProvider()
        self.executor = ScriptedExecutor(results)
        self.retriever = FakeRetriever()
        self.decider = decider or FakeDecider()
        self.person = person or FakePauseChannel(clock=self.clock)
        if self.person.clock is None:
            self.person.clock = self.clock
        self.policy = FakePolicy()
        self.writer = FakeWriter(self.clock, self.ids)
        self.learner = FakeLearner()
        self.browser = FakeBrowserHost(snap) if snap is not None else None
        self.extra = extra

    async def add(self, *capabilities: Capability) -> None:
        for capability in capabilities:
            await self.store.put_capability(capability)
        self.retriever.capabilities.extend(capabilities)

    def deps(self) -> SpineDeps:
        fields: dict[str, Any] = dict(
            store=self.store, kernel=self.kernel, clock=self.clock, ids=self.ids, events=self.sink,
            planner=self.planner, model=self.model, executor=self.executor, retriever=self.retriever,
            decider=self.decider, person=self.person, policy=self.policy, classifier=FakeClassifier(),
            writer=self.writer, leases=self.leases, limiter=self.limiter, browser=self.browser,
            gate_factory=ScriptedGate, learner=self.learner)
        fields.update(self.extra)
        if isinstance(fields["learner"], FakeLearner):
            fields["learner"].store = fields["store"]  # the store this run uses, real or in memory
        return SpineDeps(**fields)

    def spine(self, config: SpineConfig | None = None) -> Spine:
        return Spine(self.deps(), config)

    def calls(self, kind: str) -> int:
        return sum(1 for name, _ in self.model.calls if name == kind)

    def executed(self) -> list[str]:
        return [key for key, _, _ in self.executor.calls]


def extractor(**values: Any) -> FakeExtractor:
    return FakeExtractor(values)
