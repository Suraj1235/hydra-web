"""Execute a checked plan program (§13.2, §11.6). The program never changes while it runs.

Why: the model wrote it once, from the person's words, before any page was read.
Page content only fills bound values and picks among branches the program already
has, so nothing a page says can add a step (the plan-then-execute pattern, and
CaMeL's rule that untrusted data never reaches control flow). Independent reads
run together, longest freshness window first; a join reports what is missing;
an unsure step's verdict is settled before any write or observe point.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..ports import BoundArg, ChooseRequest, EventType, Option
from ..schema import (ArgValue, FRESHNESS_WINDOWS_S, ActionSummary, BudgetExhaustedError, CallOp, Capability, CardLine, DoneOp,
                      Evidence, Expectation, FailureClass, ForEachOp, FreshnessClass, HumanOp, IfOp,
                      KernelUnit, Loop, NodeStatus, Observation, ObserveOp, PauseCard, PauseKind, PauseOp,
                      PauseReason, PauseState, PlanOp, PlanProgram, Rung, SideEffect, SourcePolicy, SourceRef, Span,
                      SubOp, TaskState, TimedValue, VarRef, Verb, Verdict, WriteState, jsonable, site_key, site_names)
from .aggregate import TOTALS, column, total
from .aggregate import number as figure
from .ask import answer_for, open_card
from .choice import (column_for, in_question, none_named, one_asked, one_day, quantities, stated_count,
                     stated_rows, whole_series)
from .context import approve, checkpoint, context_for, emit, identity_of, keep_evidence, origins_of, page_for
from .forms import commit_capability, step_bindings, step_expectation
from .interfaces import Meter, SpineConfig, SpineDeps, StallCounts
from .pauses import Pauses
from .planning import bound_run
from .recovery import CommandOutcome, Commands, Unreachable
from .stall import describe
from .textread import SPAN_CHARS, listed, lookup, needs_reading, passage, scalar_type, schema_of, stated
from .state import Abandoned, Cancelled, Pending, RunState, Stalled, Stop, Suspended
from .together import AllOrNone
from .unit_price import asked_amounts, per_unit
from .values import (Cell, Result, Unbound, bind_args, describe_condition, digest, evaluate, page_digest, resolve,
                     show, rows_name)
from .writes import Writes

PICK_OPTIONS = 20
_REPAIRABLE = (None, FailureClass.UNKNOWN, FailureClass.SILENT_NON_EFFECT)
_WRITE_PAUSES = (PauseReason.FINANCIAL, PauseReason.DESTRUCTIVE, PauseReason.SEND, PauseReason.IDENTITY,
                 PauseReason.UNVALIDATED_ACT)
Scope = dict[str, Result]


def freshness(capability: Capability) -> float:
    """The shortest window among a command's values: what is read last (SPN-12)."""

    windows = [FRESHNESS_WINDOWS_S[c.freshness] for c in capability.output.classes]
    return min(windows) if windows else FRESHNESS_WINDOWS_S[FreshnessClass.SCHEDULE]


def _refs(op: CallOp) -> set[str]:
    return {v.name for v in op.args.values() if isinstance(v, VarRef)}


def _has_write(ops: Sequence[PlanOp], commands: dict[str, Capability]) -> bool:
    for op in ops:
        if isinstance(op, CallOp) and (cap := commands.get(op.cap)) is not None and cap.side_effect.is_write:
            return True
        if isinstance(op, IfOp) and (_has_write(op.then, commands) or _has_write(op.otherwise, commands)):
            return True
        if isinstance(op, ForEachOp) and _has_write(op.body, commands):
            return True
        if isinstance(op, HumanOp) and op.step.verb is Verb.CLICK:
            return True
    return False


def resolve_or_empty(ref: VarRef, scope: Scope) -> Cell:
    try:
        return resolve(ref, scope)
    except Unbound:
        return []


logger = logging.getLogger("hydra_aci.core.spine")

# "the number of flights" counts; "my ticket number of" names an identifier.
_HOW_MANY = re.compile(r"(?i)\b(?:how many|(?:the |a |total |what |which )number of|^number of|count)\b")
_EVERY = re.compile(r"(?i)\b(?:list|all|every|each)\b")


def _wants_list(expect: str, question: str) -> bool:
    return expect.startswith(("list", "rows", "items", "array")) or (scalar_type(expect) is None
                                                                      and _EVERY.search(question) is not None)


def _is_record(result: Result, question: str) -> bool:
    """One record with text to read, none of whose fields the question names."""

    if result.rows or len(result.values) < 2 or not any(isinstance(v.value, str) for v in result.values.values()):
        return False
    words = set(re.findall(r"[a-z]+", question.casefold()))
    return not any(set(re.findall(r"[a-z]{3,}", name.casefold())) & words for name in result.values)


_LISTY = re.compile(r"(?:list|rows|items|array)(?![a-z_])")


def _lists(expect: str) -> bool:
    """The expected shape is rows: "list...", or a record holding one ("{currency, days: [{date}]}")."""

    return bool(_LISTY.match(expect)) or expect.startswith(("{", "[")) and "[" in expect


_FILTERS = frozenset({"q", "query", "search", "keyword", "keywords", "term"})


def _nothing(result: Result) -> bool:
    """The command returned an empty list, or nothing at all (a results page with no rows)."""

    lists = [v.value for v in result.values.values() if isinstance(v.value, (list, tuple))]
    return not result.rows and (bool(lists) and not any(lists) or not result.values)


def _widened(capability: Capability, args: Mapping[str, BoundArg]) -> list[dict[str, BoundArg]]:
    """The same call with less to match: optional text filters left out, else the query in the singular."""

    required = {p.name for p in capability.params if p.required}
    texts = [n for n, a in args.items() if (n in _FILTERS or n.endswith("_contains")) and isinstance(a.value, str)]
    if not texts:
        return []
    if not set(texts) & required:
        return [{n: a for n, a in args.items() if n not in texts}]
    out = []
    for name in texts:
        words = str(args[name].value).split()
        singular = " ".join(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words)
        for query in dict.fromkeys([singular, words[0] if words else ""]):
            if query and query != args[name].value:
                out.append({**args, name: replace(args[name], value=query)})
    return out


#: What a confirmed record calls itself, and what a plan may call that.
_RECORD_ID = ("reference", "id", "code", "number", "order_number", "booking_reference", "confirmation")
_REFERENCES = ("reference", "ref", "booking_reference", "booking_ref", "order_reference", "order_number", "order_id",
               "booking_id", "reservation_code", "reservation_id", "payment_reference", "confirmation",
               "confirmation_code", "confirmation_number", "reference_number", "code", "number")


class ProgramRunner:
    def __init__(self, deps: SpineDeps, config: SpineConfig, state: RunState, commands: Commands, writes: Writes,
                 pauses: Pauses, stalls: Callable[[str], StallCounts]) -> None:
        self.deps = deps
        self.config = config
        self.state = state
        self.commands = commands
        self.writes = writes
        self.pauses = pauses
        self.stalls = stalls
        self._seen: set[str] = set()  # result digests: a repeat is not progress
        self._steps_done = 0
        self.together = AllOrNone(self)

    # --- entry ---------------------------------------------------------------
        self._acted = 0  # writes sent or declined so far

    async def run(self, node_id: str, meter: Meter, program: PlanProgram) -> None:
        """Run ``program`` in ``node_id``; finished operations are replayed from the journal."""

        await self.load(program)
        self.together.restore()
        await self._block(program.ops, f"p{self.state.generation}.ops", "", self.state.env, node_id, meter)
        await self.settle_pending(node_id, meter)  # the last step's verdict has nothing to ride
        await self.together.flush(self.state.env, node_id, meter)  # an all-or-none set nothing needed yet

    async def load(self, program: PlanProgram) -> None:
        for call in program.calls():
            capability = self.state.commands.get(call.cap)
            if capability is None:
                capability = await self.deps.store.get_capability(call.cap)
                if capability is None:
                    continue
                self.state.commands[call.cap] = capability
            origins = origins_of(self.state, capability)
            (self.state.write_origins if capability.side_effect.is_write else self.state.read_origins).update(origins)
            approve(self.deps, self.state, (capability.id,))

    async def _guard(self, node_id: str, meter: Meter) -> None:
        if await self.deps.kernel.state_of(KernelUnit.TASK, self.state.task.id) == TaskState.CANCELLED:
            raise Cancelled()
        if meter.remaining_seconds() <= 0:
            raise BudgetExhaustedError(f"node {node_id} has no wall time left", field="wall_seconds")
        await self.writes.renew(self.state)

    async def _block(self, ops: Sequence[PlanOp], prefix: str, loop_key: str, scope: Scope, node_id: str,
                     meter: Meter) -> bool:
        index = 0
        while index < len(ops):
            await self._guard(node_id, meter)
            end = self._group_end(ops, index)
            if self.together.needs(ops[index:end]):  # a held write's result: the set goes first
                await self.together.flush(scope, node_id, meter)
            if end - index > 1:
                group = [ops[k] for k in range(index, end)]
                keys = [f"{prefix}[{k}]{loop_key}" for k in range(index, end)]
                await self._parallel(group, keys, scope, node_id, meter)  # type: ignore[arg-type]
                index = end
                continue
            op, path = ops[index], f"{prefix}[{index}]"
            key = f"{path}{loop_key}"
            if isinstance(op, DoneOp):
                await self.together.flush(scope, node_id, meter)
                self.state.answer_template = op.answer.text
                self.state.journal.record(key, kind="done", stage="done")
                return True
            if isinstance(op, IfOp):
                if await self._if(op, key, path, loop_key, scope, node_id, meter):
                    return True
            elif isinstance(op, ForEachOp):
                if await self._for_each(op, path, loop_key, scope, node_id, meter):
                    return True
            elif isinstance(op, CallOp):
                await self._call(op, key, scope, node_id, meter)
            elif isinstance(op, ObserveOp):
                await self._observe(op, key, scope, node_id, meter)
            elif isinstance(op, HumanOp):
                await self._human(op, key, scope, node_id, meter)
            elif isinstance(op, PauseOp):
                if op.reason in _WRITE_PAUSES and index + 1 < len(ops) and self._writes(ops[index + 1]):
                    # The check puts this before each write; the write protocol's card, with the
                    # prepared values, is that pause, and it can only be at least this careful.
                    self.state.required_pause[f"{prefix}[{index + 1}]{loop_key}"] = op.reason
                else:
                    await self._pause(op, key, node_id, meter)
            elif isinstance(op, SubOp):
                await self._sub(op, scope, node_id, meter)
            index += 1
        return False

    def _writes(self, op: PlanOp) -> bool:
        if isinstance(op, CallOp):
            capability = self.state.commands.get(op.cap)
            return capability is not None and capability.side_effect.is_write
        if isinstance(op, HumanOp) and op.step.verb is Verb.CLICK and op.step.target is not None:
            target = op.step.target
            return self.deps.classifier.classify(label=target.name, role=target.role, url=target.target).is_write
        return False

    async def _child(self, key: str, goal: str, parent: str) -> str:
        """The child node for ``key``: created once, reused when the plan is replayed."""

        entry = self.state.journal.get(f"child:{key}")
        if entry and entry.get("node") in self.state.tree.nodes:
            node = str(entry["node"])
        else:
            node = await self.state.tree.add(goal, parent=parent)
            self.state.journal.record(f"child:{key}", kind="child", node=node)
        await self.state.tree.start(node)
        return node

    # --- calls ------------------------------------------------------------------

    def _group_end(self, ops: Sequence[PlanOp], start: int) -> int:
        """The run of reads from ``start`` that do not depend on each other."""

        end, binds = start, set[str]()
        while end < len(ops):
            op = ops[end]
            if not isinstance(op, CallOp):
                break
            capability = self.state.commands.get(op.cap)
            if capability is None or capability.side_effect.is_write or _refs(op) & binds or op.bind in binds:
                break
            if op.bind:
                binds.add(op.bind)
            end += 1
        return max(end, start + 1)

    async def _call(self, op: CallOp, key: str, scope: Scope, node_id: str, meter: Meter) -> None:
        capability = self.state.commands.get(op.cap)
        if capability is None:
            self._drop(node_id, f"unknown command {op.cap}")
            return
        if capability.side_effect.is_write:
            await self._write(op, capability, key, scope, node_id, meter)
        else:
            await self._read(op, capability, key, scope, node_id, meter, escalate=True)

    async def _read(self, op: CallOp, capability: Capability, key: str, scope: Scope, node_id: str, meter: Meter,
                    *, escalate: bool) -> bool:
        """True when the read delivered. Stalls inside a parallel group are judged at its join."""

        if self._replay(key, op.bind, scope):
            return self.state.verdicts.get(key) is not Verdict.FAILED
        try:
            args = bind_args(op.args, env=scope, inputs=self.state.inputs, asked_by=self.state.options.asked_by,
                             capability=capability)
        except Unbound as missing:
            self._drop(node_id, f"{capability.name} was skipped: {missing} is missing")
            self.state.journal.record(key, kind="call", stage="done", verdict=Verdict.FAILED.value)
            return False
        args = self._fitted(capability, args, scope)
        try:
            outcome = await self.commands.run(self.state, key, node_id, meter, capability, args)
        except (Unreachable, PermissionError) as blocked:
            self._drop(node_id, f"{capability.name}: {blocked}",
                       status=NodeStatus.BLOCKED if isinstance(blocked, Unreachable) else None)
            self.state.journal.record(key, kind="call", stage="done", verdict=Verdict.FAILED.value)
            return False
        if outcome.verdict is Verdict.FAILED:
            outcome = await self._recover(capability, args, key, node_id, meter, outcome)
        elif _nothing(outcome.result):
            outcome = await self._wider(capability, args, key, node_id, meter, outcome)
        await self._by_unit_price(node_id, outcome)
        self._bind(op.bind, key, capability, outcome, scope, node_id)
        if outcome.verdict is Verdict.UNSURE:
            self.state.pending.append(Pending(key, node_id, self.state.tree.nodes[node_id].goal, capability.expected,
                                              self._observed(outcome), meter, capability.id))
        await self._after_step(key, node_id, meter, digest([capability.id, {n: a.value for n, a in args.items()}]),
                               digest([outcome.verdict.value, [plain_row(v) for v in outcome.result.timed()]]),
                               progressed=outcome.verdict is not Verdict.FAILED, judge=escalate)
        if outcome.verdict is Verdict.FAILED and escalate and outcome.failure in _REPAIRABLE and self._can_explore():
            raise Abandoned(f"{capability.name} failed and no fallback is left", loop=Loop.REPAIR)
        return outcome.verdict is not Verdict.FAILED

    async def _by_unit_price(self, node_id: str, outcome: CommandOutcome) -> None:
        """Put the rows in price-per-unit order when the goal compares that way, before a step takes one."""

        rows = outcome.result.rows
        if (ranked := per_unit(self.state.goal, rows)) is None:
            return
        name, figures, order = ranked
        columns = {name: figures, **{wanted: [round(f * factor, 2) for f in figures]
                                     for wanted, factor in asked_amounts(self.state.goal).items()}}
        first = next(iter(rows[0].values()))
        record = await self._computed_record(node_id, first, columns,
                                             f"{name} of {len(rows)} rows, in code")
        outcome.result.rows = [{**rows[i], **{name: first.evolve(
            value=figures[i], name=name, evidence=record.id,
            derived_from=tuple(dict.fromkeys(c.evidence for c in rows[i].values()))[:32])
            for name, figures in columns.items()}} for i in order]
        for key, held in outcome.result.values.items():  # the same list read by name takes the same order
            items = jsonable(held.value)
            if isinstance(items, list) and len(items) == len(order) and all(isinstance(x, Mapping) for x in items):
                outcome.result.values[key] = held.evolve(value=[
                    {**items[i], **{wanted: figures_[i] for wanted, figures_ in columns.items()}} for i in order])

    async def _wider(self, capability: Capability, args: dict[str, BoundArg], key: str, node_id: str, meter: Meter,
                     outcome: CommandOutcome) -> CommandOutcome:
        """A filter or search found nothing: ask again without the filter, or with a shorter query.

        The rows are still narrowed by the steps that follow; an empty answer stays reported as empty.
        """

        candidates = _widened(capability, args)
        if not candidates:
            return outcome
        for number, wider in enumerate(candidates):
            try:
                again = await self.commands.run(self.state, f"{key}#wider{number}", node_id, meter, capability, wider)
            except (Unreachable, PermissionError):
                break
            if again.verdict is not Verdict.FAILED and not _nothing(again.result):
                return again
        self.state.dropped.append(f"{capability.name} found nothing")
        return outcome

    def _can_explore(self) -> bool:
        return self.deps.explorer is not None or (self.deps.browser is not None and self.state.site is not None)

    def _look_first(self, question: str, why: str) -> None:
        """Before the person is asked, the step-by-step agent looks at the site; they are asked if it cannot tell."""

        if self.deps.takeover is None or not self._can_explore() or self.state.writes or self.state.dry_run \
                or not getattr(self.deps.model, "supports_steps", False) \
                or self.state.journal.get("look_first") is not None:
            return
        self.state.journal.record("look_first", question=question[:2000])
        raise Stop(why)

    async def _recover(self, capability: Capability, args: dict[str, BoundArg], key: str, node_id: str, meter: Meter,
                       outcome: CommandOutcome) -> CommandOutcome:
        """Lower rungs the command names, then the repair loop: one call, two tries."""

        if outcome.failure not in _REPAIRABLE:
            return outcome
        for fallback_id in capability.fallback_ids:
            fallback = await self.deps.store.get_capability(fallback_id)
            if fallback is not None and not fallback.side_effect.is_write:
                self.state.read_origins |= origins_of(self.state, fallback)  # named by the planned command
                approve(self.deps, self.state, (fallback.id,))
                lower = await self.commands.run(self.state, f"{key}~{fallback_id}", node_id, meter, fallback, args)
                if lower.verdict is Verdict.PASSED:
                    return lower
        previous = self.state.tree.nodes[node_id].loop
        await self.state.tree.set(node_id, loop=Loop.REPAIR)
        try:
            for _ in range(self.config.repair_attempts):
                repaired = await self.commands.repair(self.state, key, node_id, meter, capability, args, outcome)
                if repaired is None:
                    return outcome  # nothing to repair with (no page)
                if repaired.verdict is not Verdict.FAILED:
                    return repaired
                outcome = repaired
        finally:
            await self.state.tree.set(node_id, loop=previous)
        return outcome

    def _observed(self, outcome: CommandOutcome) -> Observation:
        return Observation(kind="value", value=jsonable([plain_row(v) for v in outcome.result.timed()][:20]))

    def _bind(self, bind: str | None, key: str, capability: Capability, outcome: CommandOutcome, scope: Scope,
              node_id: str) -> None:
        self.state.verdicts[key] = outcome.verdict
        failed = outcome.verdict is Verdict.FAILED
        if failed:
            why = outcome.detail or (outcome.failure.value.replace("_", " ") if outcome.failure else "failed")
            self._drop(node_id, f"{capability.name}: {why}", failure=outcome.failure)
        elif bind:
            scope[bind] = outcome.result
        self.state.journal.record(key, None if failed else outcome.result, kind="call", stage="done",
                                  verdict=outcome.verdict.value, capability=capability.id, bind=bind)

    def _replay(self, key: str, bind: str | None, scope: Scope) -> bool:
        entry = self.state.journal.get(key)
        if not entry or entry.get("stage") != "done":
            return False
        result = self.state.journal.result(key)
        if result is not None and bind:
            scope[bind] = result
        if verdict := entry.get("verdict"):
            self.state.verdicts[key] = Verdict(verdict)
        return True

    def _drop(self, node_id: str, what: str, *, failure: FailureClass | None = None,
              status: NodeStatus | None = None) -> None:
        self.state.dropped.append(what[:500])
        if status is NodeStatus.BLOCKED:
            self.state.blocked.add(node_id)
        if failure is not None:
            self.state.tree.failures[node_id] = (failure, what[:500])

    async def _parallel(self, ops: list[CallOp], keys: list[str], scope: Scope, node_id: str,
                        meter: Meter) -> None:
        """Independent reads together: a child per site, waves by freshness, an honest join (SPN-04/05/12)."""

        caps = [self.state.commands[op.cap] for op in ops]
        children: dict[str, tuple[str, Meter]] = {}
        sites = sorted({c.site for c in caps})
        if len(sites) > 1:
            for site in sites:
                child = await self._child(f"{keys[0]}:{site}", f"read from {site}", node_id)
                children[site] = (child, meter.carve(child))
        items = list(zip(ops, caps, keys, strict=True))
        waves = sorted({freshness(c) for c in caps}, reverse=True)
        failed: dict[str, int] = {}
        for window in waves:
            jobs: dict[asyncio.Task[bool], tuple[Capability, str]] = {}
            for op, capability, key in items:
                if freshness(capability) != window:
                    continue
                target, budget = children.get(capability.site, (node_id, meter))
                jobs[asyncio.create_task(self._read(op, capability, key, scope, target, budget,
                                                    escalate=False))] = (capability, target)
            await self._join(jobs, meter, failed)
        for site, (child, budget) in children.items():
            outputs = {f"{op.bind}.{name}": value for op, capability, _ in items
                       if capability.site == site and op.bind and op.bind in scope
                       for name, value in (scope[op.bind].rows[0] if scope[op.bind].rows else scope[op.bind].values).items()}
            for refused in await self.state.tree.output(child, outputs):
                self._drop(child, f"{refused} has no stored evidence and was not handed on")
            total = sum(1 for _, c, _ in items if c.site == site)
            lost = failed.get(child, 0)
            status = NodeStatus.FAILED if lost >= total else NodeStatus.PARTIAL if lost else NodeStatus.DONE
            if child in self.state.blocked:
                status = NodeStatus.BLOCKED
            budget.close()
            await self.state.tree.finish(child, status)
        if sum(failed.values()) >= len(ops):  # nothing arrived: judge the stall now
            signs = tuple(str(s) for s in self.stalls(node_id).signs())
            if signs:
                self.stalls(node_id).reset()
                raise Stalled(describe(signs), loop=self.state.tree.nodes[node_id].loop, signs=signs)

    async def _join(self, jobs: dict[asyncio.Task[bool], tuple[Capability, str]], meter: Meter,
                    failed: dict[str, int]) -> None:
        """Wait for all of them or for the node's time; what did not arrive is named."""

        if not jobs:
            return
        done, late = await asyncio.wait(jobs, timeout=max(0.001, meter.remaining_seconds()))
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        for task in late:
            capability, node = jobs[task]
            failed[node] = failed.get(node, 0) + 1
            self._drop(node, f"{capability.name} ({capability.site}) did not finish in time")
        for task in done:
            error = task.exception()
            if isinstance(error, (Suspended, Cancelled, BudgetExhaustedError, KeyboardInterrupt)):
                raise error
        for task in done:
            capability, node = jobs[task]
            error = task.exception()
            if error is not None:
                self._drop(node, f"{capability.name}: {type(error).__name__}: {error}")
            if error is not None or not task.result():
                failed[node] = failed.get(node, 0) + 1

    # --- writes --------------------------------------------------------------------

    async def _write(self, op: CallOp, capability: Capability, key: str, scope: Scope, node_id: str,
                     meter: Meter) -> None:
        await self.settle_pending(node_id, meter)  # never reach a write on an unsure step
        entry = self.state.journal.get(key)
        settled = bool(entry and (entry.get("stage") == "done" or entry.get("sending")))
        if not settled and any(w.state in (WriteState.UNCONFIRMED, WriteState.MISMATCH)
                               for k, w in self.state.writes.items() if k != key):
            self._drop(node_id, f"{capability.name} was not run: an earlier write could not be confirmed")
            return
        args: dict[str, BoundArg] = {}
        if not entry:
            await self._lease_all(node_id, meter)
            try:
                args = bind_args(self._stated(op, scope), env=scope, inputs=self.state.inputs,
                                 asked_by=self.state.options.asked_by, capability=capability)
                args = self._fitted(capability, args, scope)
            except Unbound as missing:
                self._drop(node_id, f"{capability.name} was not run: {missing} is missing")
                return
            args = await self._contents(op, capability, key, scope, args)
        if self.state.together and not self.state.dry_run:  # held until the whole set is prepared
            await self.together.write(op, capability, key, scope, node_id, meter, args)
            return
        done = await self.writes.perform(self.state, key, node_id, meter, capability, args)
        if done.state not in (WriteState.PREPARED, WriteState.FAILED):
            self._acted += 1
        if done.state is WriteState.CONFIRMED and op.bind:
            scope[op.bind] = self._confirmed(done.evidence, capability)
        await self._after_step(key, node_id, meter, digest([capability.id, key]), done.state.value,
                               progressed=done.state is WriteState.CONFIRMED)

    async def _contents(self, op: CallOp, capability: Capability, key: str, scope: Scope,
                        args: dict[str, BoundArg]) -> dict[str, BoundArg]:
        """A note or message held against what the goal asks it to hold, before it is prepared; what
        cannot be confirmed in it is recorded and the run is not done."""

        if self.deps.compose is None:
            return args
        found = self.deps.compose(self.state.goal, capability, op.args, args, scope, self.state.inputs,
                                  await self._written())
        if found is None:
            return args
        args, kind, lacking = found
        self.state.journal.record(f"content:{key}", kind="content", what=kind, missing=lacking)
        return args

    async def _written(self) -> list[dict[str, TimedValue]]:
        """The record each confirmed write of this run returned."""

        records = []
        for entry in self.state.journal.entries():
            if entry.get("kind") != "write" or entry.get("write_state") != WriteState.CONFIRMED.value:
                continue
            command = self.state.commands.get(str(entry.get("capability")))
            evidence_id = str(entry.get("evidence") or "")
            if command is None:
                continue
            if evidence_id not in self.state.evidence:
                stored = await self.deps.store.get_evidence(evidence_id)
                if stored is None:
                    continue
                self.state.evidence[evidence_id] = stored
            records.append(self._confirmed(evidence_id, command).values)
        return records

    def _stated(self, op: CallOp, scope: Scope) -> Mapping[str, ArgValue]:
        """A write aimed at the first row of a list, when the goal states which row: that row (before preparing)."""

        args = dict(op.args)
        for name, value in op.args.items():
            if isinstance(value, VarRef):
                stated = self._stated_ref(value, scope, "")
                args[name] = value if stated is None else stated
        return args

    def _program_writes(self) -> bool:
        program = self.state.program
        return program is not None and any((cap := self.state.commands.get(call.cap)) is not None
                                           and cap.side_effect.is_write for call in program.calls())

    def _stated_ref(self, ref: VarRef, scope: Scope, node_id: str) -> VarRef | None:
        """``r1.items[0]`` moved to the row the goal states. None (and dropped, when ``node_id`` is given) when
        every row has a name and the goal says none of them."""

        at = next((i for i, part in enumerate(ref.path) if isinstance(part, int)), None)
        if (result := scope.get(ref.name)) is None or at is None or ref.path[at] != 0:
            return ref
        kept = stated_rows(self.state.goal, result.rows, one_day(self.state.inputs))
        if kept and 0 not in kept:
            return VarRef(name=ref.name, path=(*ref.path[:at], kept[0], *ref.path[at + 1:]))
        if node_id and none_named(self.state.goal, result.rows):
            self._drop(node_id, "nothing listed is what the goal names, so no row was taken")
            return None
        return ref

    def _fitted(self, capability: Capability, args: dict[str, BoundArg], scope: Scope) -> dict[str, BoundArg]:
        """An id or an option taken from a row's own column when the plan passed the row's name."""

        rows = [row for result in scope.values() for row in (result.rows or [result.values])]
        for param in capability.params:
            if (bound := args.get(param.name)) is None:
                continue
            fitted = column_for(bound.value, param.name, param.ty.get("enum") or (), rows)
            if fitted != bound.value:
                args = {**args, param.name: replace(bound, value=fitted)}
        return args

    def _confirmed(self, evidence_id: str | None, capability: Capability) -> Result:
        evidence = self.state.evidence.get(evidence_id or "")
        result = Result(capability=capability.id)
        if evidence is None or evidence.observed.value is None:
            return result
        value = evidence.observed.value
        if isinstance(value, Mapping) and isinstance(value.get("fields"), Mapping):
            value = value["fields"]  # the record as read back: its fields are the write's result
        elif isinstance(value, Mapping) and isinstance(value.get("response"), Mapping) and value["response"]:
            value = value["response"]  # confirmed by the site's own reply, which names the record
        items = value.items() if isinstance(value, Mapping) else [("value", value)]
        for name, item in items:
            result.values[str(name)] = TimedValue(name=str(name), value=item, class_=FreshnessClass.BALANCE_STATUS,
                                                  read_at=evidence.read_at or evidence.at, evidence=evidence.id)
        record = next((result.values[n] for n in _RECORD_ID if n in result.values), None)
        if "status" not in result.values:
            result.aliases["status"] = TimedValue(name="status", value="confirmed", class_=FreshnessClass.BALANCE_STATUS,
                                                  read_at=evidence.read_at or evidence.at, evidence=evidence.id)
        if record is not None:
            result.aliases |= {name: record.evolve(name=name) for name in _REFERENCES if name not in result.values}
        return result

    async def _lease_all(self, node_id: str, meter: Meter) -> None:
        """Every account the program writes to, before the first prepare, in one order (§13.8.3)."""

        program = self.state.program
        if program is None or self.deps.leases is None:
            return
        accounts = {self.writes.account(self.state, cap)
                    for call in program.calls()
                    if (cap := self.state.commands.get(call.cap)) is not None and cap.side_effect.is_write}
        for account in sorted(accounts, key=lambda a: a.order_key):
            if not await self.writes.lease(self.state, node_id, meter, account):
                await self.writes.release(self.state)
                raise Stop(f"the {account.site} account is in use by another task")

    # --- observe -------------------------------------------------------------------

    async def _observe(self, op: ObserveOp, key: str, scope: Scope, node_id: str, meter: Meter) -> None:
        if self._replay(key, op.bind, scope):
            return
        await self.settle_pending(node_id, meter)  # never observe on an unsure step
        meter.charge_step()
        of = op.question.of
        if of is not None and self._program_writes():  # an id taken for a write: the row the goal states
            of = self._stated_ref(of, scope, node_id)
            if of is None:
                scope[op.bind] = Result()
                return
        if of is not None and (lacking := self._unread([of, *op.question.also], scope)):
            self._drop(node_id, f"{lacking} was not found, so nothing can be chosen from it")
            scope[op.bind] = Result()
            return
        if of is None:
            result = await self._read_page(op, key, node_id, meter)
        else:
            try:
                cell = resolve(of, scope)
            except Unbound:
                cell = []
            result = self._as_result(cell, scope.get(of.name))
            expect = op.question.expect.lower()
            wanted = scalar_type(expect)
            single = next(iter(cell.values())) if isinstance(cell, dict) and len(cell) == 1 else cell  # one document
            # "observe r1 : Rooms" names the list itself: no row is picked from it
            whole = bool(result.rows) and not op.question.also and op.question.question is None \
                and self._looped(op.bind) and self._the_list(expect, result)
            if len(result.rows) == 1 and not whole and not op.question.also and expect not in TOTALS \
                    and expect != "count" and not _lists(expect):
                result.values, result.rows = result.rows[0], []  # one record was asked for, not a list
            if expect in TOTALS:
                refs = self._series([of, *op.question.also], scope)
                more = [resolve_or_empty(ref, scope) for ref in refs[1:]]
                lists = [result, *(self._as_result(c, None) for c in more)]
                result = await self._total(op, node_id, self._paged(refs, scope) or lists)
            elif op.question.also:
                result = await self._pick_across(op, key, node_id, meter, scope, [of, *op.question.also])
            elif result.timed() and (expect == "count" or wanted in ("integer", "number")
                                     and isinstance(cell, list) and _HOW_MANY.search(op.question.question or "")):
                result = await self._count(op, node_id, result)
            elif wanted and isinstance(single, TimedValue) and needs_reading(single.value, wanted):
                result = await self._read_text(op, key, node_id, meter, single, wanted, scope.get(of.name))
            elif isinstance(single, TimedValue) and isinstance(single.value, str) and "\n" in single.value.strip() \
                    and _wants_list(expect, op.question.question or self.state.goal):
                result = await self._read_list(op, key, node_id, meter, single)
            elif len(result.rows) > 1 and not whole and not _lists(expect):
                result = await self._pick(op, key, node_id, meter, result)
                if wanted and _is_record(result, op.question.question or self.state.goal):
                    result = await self._read_record(op, key, node_id, meter, result, wanted)
            elif wanted and _is_record(result, op.question.question or self.state.goal):
                result = await self._read_record(op, key, node_id, meter, result, wanted)
            elif len(result.rows) > 1:
                result.rows = self._within(op, result.rows)
        scope[op.bind] = result
        self.state.journal.record(key, result, kind="observe", stage="done", verdict=Verdict.PASSED.value)
        await self._after_step(key, node_id, meter, digest(["observe", key]),
                               digest([plain_row(v) for v in result.timed()]), progressed=not result.empty)

    def _unread(self, refs: Sequence[VarRef], scope: Scope) -> str | None:
        """The name of a single value this choice rests on that was not found. Choosing without it would be a
        guess ("the first lesson after my appointment", with no appointment time), and a write would act on it."""

        if self.state.program is None:
            return None
        made = {o.bind: o for _, o in self.state.program.walk() if isinstance(o, ObserveOp)}
        for ref in refs:
            read = made.get(ref.name)
            found = scope.get(ref.name)
            if read is not None and found is not None and found.empty and scalar_type(read.question.expect):
                return ref.name
        return None

    def _looped(self, bind: str) -> bool:
        """Does a loop walk what ``bind`` holds? Otherwise the plan reads one row's fields from it."""

        return self.state.program is not None and any(isinstance(op, ForEachOp) and op.over.name == bind
                                                      for _, op in self.state.program.walk())

    def _the_list(self, expect: str, result: Result) -> bool:
        command = self.state.commands.get(result.capability or "")
        names = [rows_name(result.rows) or "", command.op_key.entity.lower() if command else ""]
        return any(expect == (n if n.endswith("s") else f"{n}s") for n in names if n and n != "items")

    def _series(self, refs: list[VarRef], scope: Scope) -> list[VarRef]:
        """A total over some columns of one numbered series, when all of it was asked, takes every column."""

        first = refs[0]
        if any(r.name != first.name or len(r.path) != 1 or not isinstance(r.path[0], str) for r in refs) \
                or (result := scope.get(first.name)) is None:
            return refs
        fields = [str(r.path[0]) for r in refs]
        held = list(result.values or (result.rows[0] if len(result.rows) == 1 else {}))
        every = whole_series(self.state.goal, fields, held)
        return refs if every == fields else [VarRef(name=first.name, path=(name,)) for name in every]

    def _paged(self, refs: list[VarRef], scope: Scope) -> list[Result] | None:
        """The rows' own column, when a series of fields holds fewer entries than the goal counts and the
        list holds them all (a paged table whose first page also reads as named figures)."""

        asked = stated_count(self.state.goal)
        result = scope.get(refs[0].name)
        if asked is None or result is None or len(refs) >= asked or len(result.rows) != asked \
                or not all(len(r.path) == 1 and r.name == refs[0].name and r.path[0] in result.values for r in refs):
            return None
        rows = quantities(result.rows)
        return None if rows is None else [Result(rows=rows, capability=result.capability)]

    async def _total(self, op: ObserveOp, node_id: str, lists: Sequence[Result]) -> Result:
        """Add up one column of each list in code and record how (§14.6.3)."""

        result = lists[0]
        hint = set(re.findall(r"[a-z]+", f"{op.question.question or ''} {self.state.goal}".lower()))
        cells: list[TimedValue] = []
        names: list[str] = []
        parts = []
        for one in lists:
            rows = one.rows or ([one.values] if one.values else [])
            name = column(rows, hint) or await self._pick_column(op, node_id, rows)
            if name is None:
                self._drop(node_id, "nothing here says which figures to add up")
                return Result(capability=result.capability)
            parts.append(total(rows, name))
            cells += [row[name] for row in rows]
            names.append(name)
        asked = stated_count(self.state.goal)
        if asked is not None and len(cells) < asked:
            self._drop(node_id, f"the goal counts {asked} figures and only {len(cells)} were added")
            return Result(capability=result.capability)
        summed = round(sum(p[0] for p in parts), 6)
        summed = int(summed) if summed == int(summed) else summed
        records = tuple(dict.fromkeys(r for p in parts for r in p[1]))
        label = "total_" + names[0].removesuffix("_cents")  # the sum is in whole money units
        return await self._computed(node_id, result, cells, records, label, summed,
                                    {"total": summed, "rows": len(cells)},
                                    f"sum of {', '.join(names)} over {len(cells)} rows")

    async def _pick_column(self, op: ObserveOp, node_id: str, rows: list[dict[str, TimedValue]]) -> str | None:
        """Code cannot tell which column the goal means: the model names one; the adding stays in code."""

        names = [n for n in rows[0] if all(n in row and figure(row[n].value) is not None for row in rows)] \
            if rows else []
        if len(names) < 2:
            return None
        options = tuple(Option(id=f"c{i}", label=n, facts={"examples": [jsonable(r[n].value) for r in rows[:3]]})
                        for i, n in enumerate(names))
        self.state.repairs += 1
        bound_run(self.state)
        try:
            self.state.meter.charge_model_call("choose", step=f"column:{node_id}")
            reply = await self.deps.model.choose(ChooseRequest(
                question=f"Which figures must be added up for: {op.question.question or self.state.goal}",
                options=options, inputs=dict(self._inputs()), constraints=self.state.constraints))
        except Exception as error:  # no pick: the sum is left out and the step-by-step agent may take over
            logger.warning("asking which column to add failed: %s", type(error).__name__)
            return None
        self.state.add_usage(reply.usage)
        return next((n for i, n in enumerate(names) if f"c{i}" == reply.choice), None)

    def _within(self, op: ObserveOp, rows: list[dict[str, TimedValue]]) -> list[dict[str, TimedValue]]:
        """The rows within the limits the question (else the goal) states; unchanged when it states none."""

        if self.deps.narrow is None:
            return rows
        options = [Option(id=str(i), label="", facts={n: jsonable(v.value) for n, v in row.items()})
                   for i, row in enumerate(rows)]
        kept = self.deps.narrow(op.question.question or "", options)
        if kept is None:
            kept = self.deps.narrow(self.state.goal, options)
        return rows if kept is None else [rows[int(o.id)] for o in kept]

    async def _count(self, op: ObserveOp, node_id: str, result: Result) -> Result:
        """Count rows in code, within the stated limits (§14.6.3)."""

        rows = result.rows or [result.values]
        kept = self._within(op, rows)
        cells = [next(iter(row.values())) for row in rows]
        records = tuple(dict.fromkeys(c.evidence for c in cells))
        return await self._computed(node_id, result, cells, records, "count", len(kept),
                                    {"count": len(kept), "rows": len(rows)}, f"count of {len(kept)} of {len(rows)} rows")

    async def _computed(self, node_id: str, result: Result, cells: list[TimedValue], records: tuple[str, ...],
                        name: str, number: float, observed: Mapping[str, Any], description: str) -> Result:
        """A value computed from earlier reads, with its own record of how."""

        read_at = min(c.read_at for c in cells)
        oldest = cells[0].evolve(read_at=read_at, evidence=records[0])
        record = await self._computed_record(node_id, oldest, observed, description)
        value = TimedValue(name=name, value=number, class_=cells[0].class_, read_at=read_at,
                           evidence=record.id, derived_from=records[:32])
        return Result(values={name: value}, capability=result.capability, args=dict(result.args))

    async def _read_text(self, op: ObserveOp, key: str, node_id: str, meter: Meter, cell: TimedValue,
                         wanted: str, source: Result | None = None) -> Result:
        """One typed value from a text result; kept only when the text states it."""

        question = op.question.question or self.state.goal
        value = lookup(str(cell.value), question, wanted)  # a table cell or a code's line needs no model
        if value is None:
            if self.deps.extractor is None:
                self._drop(node_id, f"nothing here can read {op.question.expect} out of text")
                return Result()
            self.state.extracts += 1
            bound_run(self.state)
            meter.charge_model_call("extract", step=key)
            span = passage(str(cell.value), question)
            value = await self._extract(span, schema_of(wanted), question)
        if value is None or not stated(value, str(cell.value)):
            other = await self._elsewhere(key, node_id, meter, source, question, wanted)
            if other is None:
                self._drop(node_id, f"{question}: the text does not state it")
                return Result()
            value, cell = other
        return Result(values={"value": cell.evolve(value=value, name="value")})

    async def _elsewhere(self, key: str, node_id: str, meter: Meter, source: Result | None, question: str,
                         wanted: str) -> tuple[Any, TimedValue] | None:
        """The plan opened the wrong document: the model picks which other one the command offers, twice at most."""

        command = self.state.commands.get((source.capability if source else None) or "")
        if source is None or command is None or command.side_effect.is_write or self.deps.extractor is None:
            return None
        offered = next(((p.name, source.args[p.name], list(p.ty.get("enum") or ())) for p in command.params
                        if p.name in source.args and p.name not in ("sort", "order")
                        and len(p.ty.get("enum") or ()) > 1), None)
        if offered is None:
            return None
        name, bound, choices = offered
        left = [c for c in choices if c != bound.value]
        for turn in range(2):
            if not left:
                break
            options = tuple(Option(id=f"d{i}", label=str(c)) for i, c in enumerate(left[:PICK_OPTIONS]))
            try:
                meter.charge_model_call("choose", step=f"{key}#else{turn}")
                reply = await self.deps.model.choose(ChooseRequest(
                    question=f"Which {name} most likely states the answer to: {question}", options=options,
                    inputs=dict(self._inputs()), constraints=self.state.constraints))
                self.state.add_usage(reply.usage)
                picked = next((left[i] for i, o in enumerate(options) if o.id == reply.choice), None)
                if picked is None:
                    break
                left.remove(picked)
                args = {**source.args, name: replace(bound, value=picked)}
                outcome = await self.commands.run(self.state, f"{key}#else{turn}", node_id, meter, command, args)
                cell = next(iter(outcome.result.values.values()), None)
                if outcome.verdict is Verdict.FAILED or cell is None or not isinstance(cell.value, str):
                    continue
                value = lookup(cell.value, question, wanted)
                if value is None:
                    self.state.extracts += 1
                    bound_run(self.state)
                    meter.charge_model_call("extract", step=f"{key}#else{turn}")
                    value = await self._extract(passage(cell.value, question), schema_of(wanted), question)
            except (BudgetExhaustedError, Unreachable, PermissionError):
                break
            if value is not None and stated(value, cell.value):
                return value, cell
        return None

    async def _read_list(self, op: ObserveOp, key: str, node_id: str, meter: Meter, cell: TimedValue) -> Result:
        """A list out of a text: read in code where it is written as one, else by the extractor; every
        entry must be stated by the text, and the list keeps a record of what was read."""

        question = op.question.question or self.state.goal
        text = str(cell.value)
        rows = listed(text, question)
        if rows is None and self.deps.extractor is not None:
            self.state.extracts += 1
            bound_run(self.state)
            meter.charge_model_call("extract", step=key)
            entries = await self._extract(text[:SPAN_CHARS], {"type": "array", "items": {"type": "string"}}, question)
            rows = [{"item": str(e)} for e in entries or [] if str(e).strip() and stated(str(e), text)]
        if not rows:
            self._drop(node_id, f"{question}: the text does not state it")
            return Result()
        record = await self._computed_record(node_id, cell, {"count": len(rows), "rows": rows},
                                             f"{len(rows)} entries read from the text")
        return Result(rows=[{name: cell.evolve(value=value, name=f"entries[{index}].{name}", evidence=record.id,
                                               derived_from=(cell.evidence,))
                             for name, value in row.items()} for index, row in enumerate(rows)])

    async def _read_record(self, op: ObserveOp, key: str, node_id: str, meter: Meter, result: Result,
                           wanted: str) -> Result:
        """One typed value out of a record's text fields ("the ticket number" of a message).

        The record stays: a later step may still name its fields, while the bare
        reference is the value read. A value no field states leaves the record as it was.
        """

        question = op.question.question or self.state.goal
        texts = {name: str(v.value) for name, v in result.values.items() if isinstance(v.value, str)}
        value, source = None, None
        for name, text in texts.items():
            if (found := lookup(text, question, wanted)) is not None:
                value, source = found, result.values[name]
                break
        if value is None and self.deps.extractor is not None:
            joined = "\n".join(f"{name}: {text}" for name, text in texts.items())
            self.state.extracts += 1
            bound_run(self.state)
            meter.charge_model_call("extract", step=key)
            value = await self._extract(joined[:SPAN_CHARS], schema_of(wanted), question)
            if value is not None and stated(value, joined):
                source = next((result.values[n] for n, t in texts.items() if stated(value, t)), None)
        if source is None:
            return result
        read = source.evolve(value=value, name="value")
        return replace(result, values={**result.values, "value": read}, primary="value")

    async def _computed_record(self, node_id: str, cell: TimedValue, observed: Mapping[str, Any],
                               description: str) -> Evidence:
        first = self.state.evidence.get(cell.evidence) or await self.deps.store.get_evidence(cell.evidence)
        record = Evidence(
            id=self.deps.ids.new_id("ev"), node=node_id, step=self.state.next_step(), at=self.deps.clock.now(),
            read_at=cell.read_at, class_=cell.class_, rung=first.rung if first else Rung.L1,
            action=ActionSummary(verb="compute", description=description),
            observed=Observation(kind="value", value=jsonable(dict(observed))),
            source=first.source if first else SourceRef())
        await keep_evidence(self.deps, self.state, (record,))
        return record

    async def _extract(self, span: str, schema: Mapping[str, Any], name: str) -> Any:
        """The quarantined call, with its usage counted when the extractor reports it."""

        extractor = self.deps.extractor
        assert extractor is not None
        with_usage = getattr(extractor, "extract_with_usage", None)
        if with_usage is None:
            return await extractor.extract(span, schema, name=name)
        value, usage = await with_usage(span, schema, name=name)
        self.state.add_usage(usage)
        return value

    def _as_result(self, cell: Cell, source: Result | None) -> Result:
        chosen = bool(source and source.chosen_by_model)
        capability = source.capability if source else None
        args = dict(source.args) if source else {}
        if isinstance(cell, TimedValue):
            value = cell.value
            if isinstance(value, (list, tuple)) and all(isinstance(v, dict) for v in value):
                rows = [{k: cell.evolve(value=v, name=k) for k, v in item.items()} for item in value]
                return Result(rows=rows, capability=capability, args=args, chosen_by_model=chosen)
            return Result(values={cell.name or "value": cell}, capability=capability, args=args,
                          chosen_by_model=chosen, primary=cell.name or "value")  # the bare name is the value
        if isinstance(cell, dict):
            return Result(values=dict(cell), capability=capability, args=args, chosen_by_model=chosen)
        return Result(rows=[dict(r) for r in cell], capability=capability, args=args, chosen_by_model=chosen)

    async def _pick(self, op: ObserveOp, key: str, node_id: str, meter: Meter, result: Result) -> Result:
        """The decision layer picks a row; only when it is unsure is the model asked (SPN-14)."""

        def option(i: int, row: Mapping[str, TimedValue]) -> Option:
            return Option(id=f"r{i}", label=" | ".join(show(v.value) for v in row.values())[:200],
                          facts={n: jsonable(v.value) for n, v in row.items()})

        rows = result.rows
        options = tuple(option(i, row) for i, row in enumerate(rows))
        question = op.question.question or f"Which {op.question.expect} answers: {self.state.goal}"
        telling = question  # "the message about my ticket": every row is a message, so that word tells none apart
        if scalar_type(op.question.expect) is None and op.question.expect.isidentifier():
            telling = re.sub(rf"(?i)\b{re.escape(op.question.expect)}s?\b", " ", question)
        # Code compares every row; the model is shown at most PICK_OPTIONS.
        stated = stated_rows(op.question.question or "", rows) \
            or stated_rows(self.state.goal, rows, one_day(self.state.inputs))
        if stated:  # the goal names it: only those rows are in question
            options = tuple(options[i] for i in stated)
        ranked = None if self.deps.rank is None else self.deps.rank(
            op.question.expect, op.question.question, self.state.goal, rows, stated)
        computed = ranked is not None and ranked.sure and bool(ranked.rows)
        if computed and ranked is not None:  # the model never chooses the extreme, only among equals
            options = tuple(option(i, rows[i]) for i in ranked.rows)
        chosen = options[0].id if len(options) == 1 and (stated or computed) \
            else await self.deps.decider.choose(telling, options)
        options = options[:PICK_OPTIONS] if chosen is None else options
        counts = self.stalls(node_id)
        by_model = chosen is None
        counts.deferral(by_model)
        if chosen is None:
            await emit(self.deps, self.state, EventType.DEFERRAL, "asking the model to choose", node=node_id,
                       decision="observe")
            meter.charge_model_call("choose", step=key)
            reply = await self.deps.model.choose(ChooseRequest(question=question, options=options,
                                                               inputs=dict(self._inputs()),
                                                               constraints=self.state.constraints))
            self.state.add_usage(reply.usage)
            chosen = reply.choice
            if getattr(reply, "needs_person", False):
                chosen = await self._ask_choice(key, node_id, meter, question, options)
        if stated and not any(o.id == chosen for o in options):
            chosen = options[0].id  # "none", while rows the goal names are there
        index = next((int(o.id[1:]) for o in options if o.id == chosen), None)
        if index is None:
            self._drop(node_id, f"no {op.question.expect} fits")
            return Result(capability=result.capability)
        if ranked is not None and index not in ranked.rows:
            self.state.journal.record(f"unconfirmed:{key}", kind="unconfirmed",
                                      missing=f"the row taken could not be confirmed to be {ranked.label}")
        return Result(values=rows[index], capability=result.capability, args=dict(result.args),
                      chosen_by_model=by_model or result.chosen_by_model)

    async def _pick_across(self, op: ObserveOp, key: str, node_id: str, meter: Meter, scope: Scope,
                           refs: Sequence[VarRef]) -> Result:
        """One row chosen from several lists; each row carries the site it came from."""

        parts = [self._as_result(resolve_or_empty(ref, scope), scope.get(ref.name)) for ref in refs]
        parts = [replace(p, rows=p.rows or ([p.values] if p.values else []), values={}) for p in parts]
        sites = [self._site_of(p) for p in parts]
        names = site_names(self.state.goal, [s for s in sites if s])
        rows: list[dict[str, TimedValue]] = []
        source: list[Result] = []
        for part, site in zip(parts, sites):
            named = await self._site_value(node_id, part, site, names.get(site or "") or site or "")
            for row in part.rows:
                if named is not None and "site" not in row:
                    row = {**row, "site": named}
                rows.append(row)
                source.append(part)
        if not rows:
            self._drop(node_id, f"no {op.question.expect} to choose from")
            return Result()
        expect = op.question.expect.lower()
        if expect == "count" or scalar_type(expect) in ("integer", "number") and _HOW_MANY.search(op.question.question or ""):
            return await self._count(op, node_id, Result(rows=rows))
        if expect.startswith(("list", "rows", "items")):
            return Result(rows=self._within(op, rows))
        chosen = await self._pick(op, key, node_id, meter, Result(rows=rows))
        index = next((i for i, row in enumerate(rows) if row is chosen.values or row == chosen.values), None)
        if index is None:
            return chosen
        return replace(chosen, capability=source[index].capability, args=dict(source[index].args))

    async def _site_value(self, node_id: str, part: Result, site: str | None, name: str) -> TimedValue | None:
        """The person's name for the site that served these rows, with a record of how it is known."""

        first = next((v for row in part.rows for v in row.values()), None)
        if first is None or not site or not name:
            return None
        read = self.state.evidence.get(first.evidence) or await self.deps.store.get_evidence(first.evidence)
        record = Evidence(
            id=self.deps.ids.new_id("ev"), node=node_id, step=self.state.next_step(), at=self.deps.clock.now(),
            read_at=first.read_at, rung=read.rung if read else Rung.L1,
            action=ActionSummary(verb="compute", description="the name the goal gives the site these rows came from"),
            observed=Observation(kind="value", value={"site": name, "address": site}),
            source=read.source if read else SourceRef())
        await keep_evidence(self.deps, self.state, (record,))
        return TimedValue(name="site", value=name, class_=first.class_, read_at=first.read_at, evidence=record.id,
                          derived_from=(first.evidence,))

    def _site_of(self, result: Result) -> str | None:
        command = self.state.commands.get(result.capability or "")
        if command is not None:
            return command.site
        record = next((self.state.evidence.get(v.evidence) for v in result.timed()), None)
        return site_key(record.source.url) if record is not None and record.source.url else None

    async def _ask_choice(self, key: str, node_id: str, meter: Meter, question: str,
                          options: Sequence[Option]) -> str | None:
        if not self.state.journal.get(f"{key}#choice"):
            self._look_first(question, "still missing: which one the goal means")
        card = PauseCard(reason=PauseReason.CLARIFICATION, title="Which one?", site=self.state.site or "choice",
                         question=question[:2000], options=tuple(o.label[:2000] for o in options),
                         asked_by=self.state.options.asked_by)
        pause_id = await open_card(self.pauses, self.state, f"{key}#choice", node_id, card)
        answered = await answer_for(self.deps, self.config, self.pauses, self.state, meter, pause_id)
        answer = answered.resolution.answer
        picked = (answer.values or {}).get("choice") if answer else None
        return next((o.id for o in options if picked in (o.id, o.label)), None)

    async def _read_page(self, op: ObserveOp, key: str, node_id: str, meter: Meter) -> Result:
        """A value from the settled page through the quarantined extractor; grounded or dropped."""

        page = next((p for (site, _), p in self.state.pages.items() if site == self.state.site),
                    next(iter(self.state.pages.values()), None))
        if page is None and self.state.site is not None:
            page = await page_for(self.deps, self.state, self.state.site, identity_of(self.state, None))
        if page is None or self.deps.extractor is None:
            self._drop(node_id, f"the page could not be read for {op.question.expect}")
            return Result()
        await page.settle()
        snapshot = await page.snapshot()
        self.state.extracts += 1
        bound_run(self.state)
        meter.charge_model_call("extract")
        value = await self._extract(passage(snapshot.text, op.question.question or op.question.expect),
                                    {"type": "string"}, op.question.expect)
        return await read_value(self.deps, self.state, node_id, op.question.expect, value, snapshot)

    # --- branches and loops --------------------------------------------------------

    async def _if(self, op: IfOp, key: str, path: str, loop_key: str, scope: Scope, node_id: str,
                  meter: Meter) -> bool:
        entry = self.state.journal.get(key)
        if entry and "choice" in entry:
            taken, settled = bool(entry["choice"]), bool(entry.get("settled", True))  # the same branch on replay
        else:
            await self.settle_pending(node_id, meter)
            value = evaluate(op.cond, scope, self.state.inputs)
            taken = value if value is not None else await self._undecided(op, key, node_id, meter)
            settled = value is not None
            self.state.journal.record(key, kind="if", stage="done", choice=taken, settled=settled)
        branch, ops = ("then", op.then) if taken else ("otherwise", op.otherwise)
        self._note_left_out(op, path, taken, settled, scope)
        return await self._block(ops, f"{path}.{branch}", loop_key, scope, node_id, meter)

    def _note_left_out(self, op: IfOp, path: str, taken: bool, settled: bool, scope: Scope) -> None:
        """A write on the side not taken, when this side writes nothing in its place: said at the end (§17.4)."""

        ran, skipped = (op.then, op.otherwise) if taken else (op.otherwise, op.then)
        if self._write_names(ran):
            self.state.wrote_at.add(path)  # in a loop, one item that gets the write is enough
        elif names := self._write_names(skipped):
            words, seen = describe_condition(op.cond, scope, self.state.inputs)
            if settled:
                why = f"the condition '{words}' {'held' if taken else 'did not hold'}" + (f" ({seen})" if seen else "")
            else:
                why = f"you chose to skip it (Hydra could not check '{words}')"
            verb = "was" if len(names) == 1 else "were"
            self.state.left_out.setdefault(path, f"{' and '.join(names)} {verb} not done: {why}"[:500])

    def _write_names(self, ops: Sequence[PlanOp]) -> list[str]:
        """The writes these operations hold, as the person knows them."""

        names: list[str] = []
        for op in ops:
            if isinstance(op, CallOp) and self._writes(op):
                names.append(self.state.commands[op.cap].name)
            elif isinstance(op, HumanOp) and op.step.target is not None and self._writes(op):
                names.append(f"pressing '{op.step.target.name or op.step.target.role}'")
            elif isinstance(op, IfOp):
                names += self._write_names((*op.then, *op.otherwise))
            elif isinstance(op, ForEachOp):
                names += self._write_names(op.body)
            elif isinstance(op, SubOp) and (child := self.state.tree.nodes.get(op.node)) and child.plan:
                names += self._write_names(child.plan.ops)
        return list(dict.fromkeys(names))

    async def _undecided(self, op: IfOp, key: str, node_id: str, meter: Meter) -> bool:
        """A condition the values cannot settle: the person before any write, else one choose call."""

        if _has_write((*op.then, *op.otherwise), self.state.commands):
            if not self.state.journal.get(f"{key}#if"):
                self._look_first(f"Does this hold: {condition_text(op)}?", "the condition could not be checked")
            card = PauseCard(reason=PauseReason.CLARIFICATION, title="Should Hydra continue?",
                             site=self.state.site or "plan", question="Hydra could not check the condition: "
                             f"{condition_text(op)}. Approve to take the step, decline to skip it.",
                             asked_by=self.state.options.asked_by)
            pause_id = await open_card(self.pauses, self.state, f"{key}#if", node_id, card)
            answered = await answer_for(self.deps, self.config, self.pauses, self.state, meter, pause_id)
            return answered.resolution.state is PauseState.APPROVED
        meter.charge_model_call("choose", step=key)
        reply = await self.deps.model.choose(ChooseRequest(
            question=f"Does this hold: {condition_text(op)}? Goal: {self.state.goal}",
            options=(Option("yes", "yes"), Option("no", "no")), inputs=dict(self._inputs()),
            constraints=self.state.constraints))
        self.state.add_usage(reply.usage)
        return reply.choice == "yes"

    async def _for_each(self, op: ForEachOp, path: str, loop_key: str, scope: Scope, node_id: str,
                        meter: Meter) -> bool:
        await self.settle_pending(node_id, meter)
        try:
            cell = resolve(op.over, scope)
        except Unbound as missing:
            self._drop(node_id, f"the loop over {op.over.name} was skipped: {missing} is missing")
            return False
        items = self._items(cell, scope.get(op.over.name), op.item)[: op.max]
        calls = [o for o in op.body if isinstance(o, CallOp)]
        independent = (len(calls) == len(op.body) and self._group_end(op.body, 0) == len(op.body)
                       and all((c := self.state.commands.get(o.cap)) is not None and not c.side_effect.is_write
                               for o in calls))
        if independent and len(items) > 1:
            await self._fan_out(calls, path, loop_key, scope, node_id, meter, op.item, items)
            return False
        once = bool(self._write_names(op.body)) and one_asked(self.state.goal)
        if once and items and all(item.values for item in items):  # which row first: as the goal states
            rows = [item.values for item in items]
            items = [items[i] for i in in_question(self.state.goal, rows, one_day(self.state.inputs))]
        acted = self._acted
        for index, item in enumerate(items):
            scope[op.item] = item
            if await self._block(op.body, f"{path}.body", f"{loop_key}#{index}", scope, node_id, meter):
                return True
            if once and self._acted > acted:  # sent or declined: the next row would be a second one
                break
        return False

    def _items(self, cell: Cell, source: Result | None, name: str) -> list[Result]:
        result = self._as_result(cell, source) if not isinstance(cell, list) else Result(
            rows=[dict(r) for r in cell], capability=source.capability if source else None,
            chosen_by_model=bool(source and source.chosen_by_model))
        if result.rows:
            return [Result(values=row, capability=result.capability, chosen_by_model=result.chosen_by_model)
                    for row in result.rows]
        out = []
        for value in result.values.values():
            if isinstance(value.value, (list, tuple)):
                out += [Result(values={name: value.evolve(value=v, name=name)}) for v in value.value]
        return out

    async def _fan_out(self, calls: list[CallOp], path: str, loop_key: str, scope: Scope, node_id: str,
                       meter: Meter, item_name: str, items: list[Result]) -> None:
        """One child per item, items together within each site's limit."""

        scopes: list[tuple[str, Scope, Meter]] = []
        jobs: list[asyncio.Task[None]] = []
        for index, item in enumerate(items):
            child = await self._child(f"{path}{loop_key}:{index}", f"{item_name} {index + 1}", node_id)
            local = dict(scope, **{item_name: item})
            scopes.append((child, local, meter.carve(child)))

        async def one(index: int, child: str, local: Scope, budget: Meter) -> None:
            for position, call in enumerate(calls):
                capability = self.state.commands[call.cap]
                await self._read(call, capability, f"{path}.body[{position}]{loop_key}#{index}", local, child,
                                 budget, escalate=False)

        for index, (child, local, budget) in enumerate(scopes):
            jobs.append(asyncio.create_task(one(index, child, local, budget)))
        done, late = await asyncio.wait(jobs, timeout=max(0.001, meter.remaining_seconds()))
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        for task in done:
            error = task.exception()
            if isinstance(error, (Suspended, Cancelled, BudgetExhaustedError)):
                raise error
        for (child, local, budget), task in zip(scopes, jobs, strict=True):
            bound = [c.bind for c in calls if c.bind and c.bind in local]
            missing = sum(1 for c in calls if c.bind and c.bind not in local)
            if task in late or task.exception() is not None:
                self._drop(child, f"{self.state.tree.nodes[child].goal} did not finish")
                missing = len(calls)
            outputs = {f"{b}.{n}": v for b in bound for n, v in local[b].values.items()}
            await self.state.tree.output(child, outputs)
            budget.close()
            await self.state.tree.finish(child, NodeStatus.DONE if not missing else
                                         NodeStatus.FAILED if missing == len(calls) else NodeStatus.PARTIAL)
            for b in bound:
                scope[b] = local[b]

    async def _sub(self, op: SubOp, scope: Scope, node_id: str, meter: Meter) -> None:
        child = self.state.tree.nodes.get(op.node)
        if child is None or child.plan is None:
            self._drop(node_id, f"the sub-goal {op.node} has no plan")
            return
        await self.state.tree.start(op.node)
        budget = meter.carve(op.node, child.budget)
        await self.load(child.plan)
        await self._block(child.plan.ops, f"sub.{op.node}", "", dict(scope), op.node, budget)
        budget.close()
        await self.state.tree.finish(op.node, NodeStatus.DONE)

    # --- human steps and pauses -----------------------------------------------

    async def _human(self, op: HumanOp, key: str, scope: Scope, node_id: str, meter: Meter) -> None:
        entry = self.state.journal.get(key)
        if entry and entry.get("kind") == "write":
            capability = await self.deps.store.get_capability(str(entry.get("capability")))
            capability = capability or self.state.commands.get(str(entry.get("capability")))
            if capability is not None:
                await self.writes.perform(self.state, key, node_id, meter, capability, {})
                return
        if self._replay(key, op.bind, scope):
            return
        await self.settle_pending(node_id, meter)
        step = op.step
        site = self.state.site
        if site is None:
            self._drop(node_id, "a page step needs a site")
            return
        goal = SourcePolicy.CALLER if self.state.options.asked_by.outside else SourcePolicy.GOAL
        try:
            args = step_bindings(step.value, scope, self.state.inputs, goal)
        except Unbound as missing:
            self._drop(node_id, f"the page step was skipped: {missing} is missing")
            return
        page = await page_for(self.deps, self.state, site, identity_of(self.state, None))
        if page is None:
            self._drop(node_id, "no browser for a page step")
            return
        target = step.target
        if target is not None and step.verb in (Verb.CLICK, Verb.CHOOSE, Verb.UPLOAD):
            effect = self.deps.classifier.classify(label=target.name, role=target.role, url=target.target)
            if step.verb is Verb.CLICK and effect.is_write:
                if self.state.form_broken:  # never press the commit over a form that was not filled
                    self._drop(node_id, f"not committed: an earlier field of the form failed ({target.name})")
                    return
                if self.state.together:  # a page's own press cannot be held: the set goes before it
                    await self.together.flush(scope, node_id, meter)
                    if self.together.broken:
                        self._drop(node_id, f"not pressed ({target.name}): {self.together.broken}")
                        return
                capability = commit_capability(site, target, effect, inputs=self.state.inputs,
                                               layout=await page.layout(), identity=page.identity)
                self.state.write_origins |= origins_of(self.state, capability)
                self.state.commands[capability.id] = capability
                approve(self.deps, self.state, (capability.id,))
                await self.writes.perform(self.state, key, node_id, meter, capability, args)
                return
            if effect.is_write or step.verb is Verb.UPLOAD:
                await self.consent(key, node_id, meter, effect,
                                   f"{step.verb.value} {target.name or target.role}", args)
        meter.charge_step()
        expect = step_expectation(step)
        context = await context_for(self.deps, self.state, node_id, meter, page=page)
        done = await self.deps.executor.run_step(step, expect, args, context)
        await self.commands.record(self.state, node_id, done)
        if done.verdict is Verdict.FAILED and done.failure in _REPAIRABLE:  # repair, never back to per-step
            repaired = await self.commands.repair_step(self.state, node_id, meter, expect, done)
            done = repaired or done
        self.state.verdicts[key] = done.verdict
        if done.verdict is Verdict.FAILED:
            self.state.form_broken = True
            self._drop(node_id, f"{step.verb.value} {target.name if target else ''}: {done.detail or 'failed'}",
                       failure=done.failure)
        elif done.verdict is Verdict.UNSURE:
            self.state.pending.append(Pending(key, node_id, self.state.tree.nodes[node_id].goal,
                                              step_expectation(step),
                                              Observation(kind="page", text=done.detail[:2000]), meter))
        self.state.journal.record(key, kind="human", stage="done", verdict=done.verdict.value)
        await page.settle()
        # The page, not the step's words, tells progress from a loop: paging changes it every time.
        await self._after_step(key, node_id, meter,
                               digest([step.verb.value, target.fingerprint if target else 0, str(args)]),
                               page_digest(await page.snapshot()), progressed=done.verdict is not Verdict.FAILED)

    async def consent(self, key: str, node_id: str, meter: Meter, effect: SideEffect, action: str,
                      args: dict[str, BoundArg]) -> None:
        """The person approves a consequential step that is not a commit press (an upload, a choice)."""

        if self.state.options.read_only:
            raise Stop(f"this run is read-only; {action} was not done")
        kind = PauseKind.for_side_effect(effect)
        card = PauseCard(reason=PauseReason(kind.value) if kind else PauseReason.UNVALIDATED_ACT,
                         title=f"Allow: {action}?"[:2000], site=self.state.site or "page", action=action[:2000],
                         side_effect=effect, asked_by=self.state.options.asked_by,
                         lines=tuple(CardLine(label=n, value=jsonable(a.value), source=a.source)
                                     for n, a in args.items()))
        pause_id = await open_card(self.pauses, self.state, f"{key}#consent", node_id, card)
        answered = await answer_for(self.deps, self.config, self.pauses, self.state, meter, pause_id)
        if answered.resolution.state is not PauseState.APPROVED:
            raise Stop(f"you declined: {action}")

    async def _pause(self, op: PauseOp, key: str, node_id: str, meter: Meter) -> None:
        if (entry := self.state.journal.get(key)) and entry.get("stage") == "done":
            return
        if entry is None and op.reason is PauseReason.CLARIFICATION:  # a plan that only asks
            self._look_first(self.state.goal, "still missing: what the plan asked you for")
        card = PauseCard(reason=op.reason, title="Hydra needs your go-ahead", site=self.state.site or "plan",
                         question=self.state.goal[:2000], asked_by=self.state.options.asked_by)
        pause_id = await open_card(self.pauses, self.state, key, node_id, card)
        answered = await answer_for(self.deps, self.config, self.pauses, self.state, meter, pause_id)
        if answered.resolution.state not in (PauseState.APPROVED, PauseState.ANSWERED):
            raise Stop("you declined at the pause in the plan")
        self.state.journal.record(key, kind="pause", stage="done", pause_id=pause_id)

    # --- verdicts and stalls ------------------------------------------------------

    async def settle_pending(self, node_id: str, meter: Meter) -> None:
        """One check call for each unsure step nothing else judged (§13.5.11)."""

        while self.state.pending:
            await self._check(self.state.pending.pop(0))

    async def _check(self, pending: Pending) -> None:
        # Its own id: a step that chose by a call and stayed unsure spends the final end check.
        pending.meter.charge_model_call("check", step=f"{pending.key}:verdict")
        expected = pending.expected if isinstance(pending.expected, Expectation) else Expectation()
        seen = jsonable(pending.observed.value if pending.observed.value is not None else pending.observed.text)
        # Page text rides only as option facts, which the prompt fences as data; the question is ours.
        facts = {"step": pending.goal[:300], "expected": str(expected.text or expected.exact_parts())[:300],
                 "page_shows": str(seen)[:600]}
        reply = await self.deps.model.choose(ChooseRequest(
            question="Did the step described in the facts succeed?",
            options=(Option("done", "yes, it happened", facts), Option("not_done", "no, it did not")),
            constraints=self.state.constraints))
        self.state.add_usage(reply.usage)
        verdict = Verdict.PASSED if reply.choice == "done" else Verdict.FAILED
        self.state.verdicts[pending.key] = verdict
        self.state.journal.record(pending.key, verdict=verdict.value)
        if verdict is Verdict.FAILED:
            self._drop(pending.node, f"{pending.goal}: the step did not happen")
            for name, result in list(self.state.env.items()):
                if pending.capability and result.capability == pending.capability:
                    del self.state.env[name]

    async def _after_step(self, key: str, node_id: str, meter: Meter, action: str, result: str, *,
                          progressed: bool, judge: bool = True) -> None:
        counts = self.stalls(node_id)
        fresh = progressed and f"{action}:{result}" not in self._seen
        self._seen.add(f"{action}:{result}")
        counts.step(action, result, changed=fresh)
        if progressed:
            self._steps_done += 1
        if not progressed and self.state.plan_steps and self._steps_done:
            # Only spend that bought nothing counts as burning ahead; a tight budget on a
            # working plan ends with the budget's own reason, not a loop change.
            counts.progress(meter, done=self._steps_done, planned=self.state.plan_steps)
        await checkpoint(self.deps, self.state, node_id, key)
        signs = tuple(str(s) for s in counts.signs()) if judge else ()
        if signs:
            counts.reset()
            raise Stalled(describe(signs), loop=self.state.tree.nodes[node_id].loop, signs=signs)

    def _inputs(self) -> dict[str, Any]:
        return {k: self.state.inputs[k] for k in self.state.inputs}


def plain_row(value: TimedValue) -> Any:
    return jsonable(value.value)


def condition_text(op: IfOp) -> str:
    cond = op.cond

    def side(value: Any) -> str:
        if isinstance(value, VarRef):
            return ".".join([value.name, *map(str, value.path)])
        return str(getattr(value, "key", getattr(value, "value", "?")))

    if cond.left is not None and cond.right is not None:
        return f"{side(cond.left)} {cond.op} {side(cond.right)}"
    return f"{cond.op} {side(cond.left) if cond.left is not None else ''}".strip()


async def read_value(deps: SpineDeps, state: RunState, node_id: str, name: str, value: Any, snapshot: Any) -> Result:
    """Keep an extracted value only when the page's own text holds it, with evidence."""

    text = " ".join(str(snapshot.text).split())
    needle = " ".join(str(value).split()) if value is not None else ""
    at = text.casefold().find(needle.casefold()) if needle else -1
    if at < 0:
        state.dropped.append(f"{name}: the page does not show it")
        return Result()
    now = deps.clock.now()
    evidence = Evidence(
        id=deps.ids.new_id("ev"), node=node_id, step=state.next_step(), at=now, read_at=now,
        class_=FreshnessClass.PRICE, rung=Rung.L1, action=ActionSummary(verb="read", description=name),
        observed=Observation(kind="value", value=jsonable(value)), source=SourceRef(url=snapshot.url),
        verbatim=Span(text=text[max(0, at - 200): at + len(needle) + 200]))
    await keep_evidence(deps, state, (evidence,))
    seen = state.tree.nodes[node_id].evidence
    await state.tree.set(node_id, evidence=(*seen, evidence.id))
    timed = TimedValue(name=name, value=jsonable(value), class_=FreshnessClass.PRICE, read_at=now,
                       evidence=evidence.id)
    return Result(values={"value": timed})
