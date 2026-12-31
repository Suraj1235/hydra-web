"""The end of a run: the return pass, the grounded answer, the one status, and learning.

Why: a result is built from evidence, never from model text. Values past their
freshness window are read once more (§15.8); what is still old, missing or
unconfirmed is named; the status comes from :func:`compute_status` over the
claims, writes, pauses and walls (§17.4). Only a verified run teaches.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from ..ports import BoundArg, EventType, ExecutionContext, RunTrace, Sentence
from ..schema import (ActionSummary, Answer, CallOp, ForEachOp, IfOp, PlanOp, Claim, Cost, EffectState, Evidence, FreshnessClass, IllegalTransition,
                      KernelUnit, NodeStatus, Observation, PauseRecord, RunFacts, RunResult, RunStatus, Rung,
                      SourceRef, StatusReport, TaskState, TimedValue, Verdict, WriteOutcome, WriteState,
                      compute_status, constants, jsonable)
from .choice import numbered_entry
from .context import checkpoint, context_for, emit, keep_evidence
from .interfaces import SpineConfig, SpineDeps
from .state import RunState
from .values import Filled, fill_template, show
from .writes import Writes

logger = logging.getLogger("hydra_aci.core.spine")

PARTIAL_VALUES = 20
_VAR = re.compile(r"^([A-Za-z_]\w*)")
_ROW = re.compile(r"\[(\d+)\]")


@runtime_checkable
class Rereader(Protocol):
    """``execute.Executor.reread``: one pass over stale values from their recorded reads."""

    async def reread(self, values: Sequence[TimedValue], context: ExecutionContext, *,
                     write_bound: Collection[str] = (), max_age_s: float | None = None) -> Any: ...


Takeover = Callable[[RunState, StatusReport, list[TimedValue], str], Awaitable[bool]]

_TASK_END = {RunStatus.VERIFIED: TaskState.DONE, RunStatus.FAILED: TaskState.FAILED}
_NODE_END = {RunStatus.VERIFIED: NodeStatus.DONE, RunStatus.PARTIAL: NodeStatus.PARTIAL,
             RunStatus.UNSURE: NodeStatus.UNSURE, RunStatus.BLOCKED: NodeStatus.BLOCKED,
             RunStatus.FAILED: NodeStatus.FAILED}


_REFERENCE = re.compile(r"(?i)\b(?:(booking|order|reservation|payment|confirmation)[ _])?(reference|code|number)\b")
_SOLE = re.compile(r"\{([A-Za-z_]\w*)\}")


def _shown(state: RunState, template: str) -> str:
    """The plan's answer, made to say what the run got: a write's record, or what was read per row."""

    return _receipt(state, _per_row(state, template))


def _per_row(state: RunState, template: str) -> str:
    """``{r1}`` after reading something for one of r1's rows: the answer is that reading, not the list."""

    sole = _SOLE.fullmatch(template.strip())
    if sole is None or state.program is None:
        return template
    ops = list(state.program.ops)
    for op in ops:
        if isinstance(op, ForEachOp) and op.over.name == sole.group(1):
            read = [c.bind for c in _calls(op.body) if c.bind in state.env
                    and (cap := state.commands.get(c.cap)) is not None and not cap.side_effect.is_write]
            if len(set(read)) == 1:
                return "{" + str(read[0]) + "}"
    return template


def _calls(ops: Sequence[PlanOp]) -> list[CallOp]:
    out: list[CallOp] = []
    for op in ops:
        if isinstance(op, CallOp):
            out.append(op)
        elif isinstance(op, IfOp):
            out += _calls((*op.then, *op.otherwise))
    return out


def _receipt(state: RunState, template: str) -> str:
    """A confirmed write's reference, when the goal asks for one and the plan's answer does not use the write:
    "booking_reference=none" after a booking says the opposite of what happened."""

    asked = _REFERENCE.search(state.goal)
    writes = [bind for bind, result in state.env.items()
              if (cap := state.commands.get(result.capability or "")) is not None and cap.side_effect.is_write
              and not result.empty]
    if asked is None or not writes:
        return template
    used = set(re.findall(r"\{\s*([A-Za-z_]\w*)", template))
    if used & set(writes):
        return template
    wanted = [n for n, _ in state.options.answer_fields if _REFERENCE.search(n.replace("_", " "))]
    fields = wanted or ["_".join(w.lower() for w in asked.groups() if w)]
    parts = [f"{field}={{{bind}.{name}}}" for bind in writes for field in fields
             if (name := next((n for n in (field, "reference") if n in state.env[bind].values
                               or n in state.env[bind].aliases), None))]
    if not parts:
        return template
    reads = used - {"goal"}  # "none", "no slot at {goal.time}": nothing read stands behind it
    return "; ".join([template, *parts] if reads else parts)


def _entries(goal: str, filled: Filled) -> None:
    """"Item 2" of a numbered note: that line, not the whole note."""

    for index, value in enumerate(filled.values):
        if isinstance(value.value, str) and (line := numbered_entry(goal, value.value)) is not None:
            filled.text = filled.text.replace(value.value, line)
            filled.apart = filled.apart.replace(value.value, line)
            filled.values[index] = value.evolve(value=line)


class Finisher:
    def __init__(self, deps: SpineDeps, config: SpineConfig, writes: Writes) -> None:
        self.deps = deps
        self.config = config
        self.writes = writes

    # --- the answer ---------------------------------------------------------------

    async def _said(self, state: RunState, said: Sequence[tuple[str, Any]]) -> list[TimedValue]:
        """The person's own values the answer states, each with a record that they came from the goal."""

        if not said:
            return []
        now = self.deps.clock.now()
        facts = {key: jsonable(getattr(value, "value", value)) for key, value in said}
        record = Evidence(id=self.deps.ids.new_id("ev"), node=state.root, step=state.next_step(), at=now, read_at=now,
                          rung=Rung.L1, action=ActionSummary(verb="read", description="what the goal itself says"),
                          observed=Observation(kind="value", value={"goal": state.goal[:2000], **facts}),
                          source=SourceRef())
        await keep_evidence(self.deps, state, (record,))
        return [TimedValue(name=f"goal.{key}", value=value, class_=FreshnessClass.RARE_RECORD, read_at=now,
                           evidence=record.id) for key, value in facts.items()]

    def _answer(self, state: RunState, origins: dict[str, str]) \
            -> tuple[str, list[TimedValue], list[Claim], str, list[tuple[str, Any]]]:
        """The text, its values, what it claims, the text as the grounder reads it, and goal values it states.

        ``origins`` receives each renamed value's name as it was read, which the re-read recipes use.
        """

        claims: list[Claim] = []
        if state.composed is not None:  # a tool program's own answer, from typed values and quarantined text
            return state.composed, [], claims, "", []
        if state.report is not None:  # an all-or-none set that did not all happen: the ledger's account
            return state.report.text, list(state.report.values), claims, "", []
        if state.dry_run:  # a build commits nothing, so it owes no answer about what a commit returns
            return "a dry run: prepared, nothing sent", [], claims, "", []
        if state.answer_template is not None:
            template = _shown(state, state.answer_template)
            filled = fill_template(template, state.env, state.inputs, state.goal)
            _entries(state.goal, filled)
            for missing in filled.missing:
                state.dropped.append(f"the answer is missing {missing}")
            claims += [Claim(grounded=False, name=f"a number not in your goal: {n}") for n in filled.invented]
            origins.update(filled.origins)
            return filled.text, filled.values, claims, filled.apart, filled.said
        if state.answers:
            values = [c.value for c in state.answers]
            return "; ".join(f"{v.name}: {show(v.value)}" for v in values), values, claims, "", []
        values = [v.evolve(name=f"{var}.{name}") for var, result in state.env.items()
                  for name, v in (result.rows[0] if result.rows else result.values).items()][:PARTIAL_VALUES]
        if state.program is not None and values:  # stopped before ``done``: what was read, labelled partial
            partial = "read before stopping: " + "; ".join(f"{v.name}: {show(v.value)}" for v in values)
            return partial, values, claims, "", []
        return "", [], claims, "", []

    async def _reread(self, state: RunState, values: list[TimedValue],
                      origins: Mapping[str, str]) -> list[TimedValue]:
        """One pass, longest window first, within the per-site and time allowance; never a second."""

        now = self.deps.clock.now()
        max_age = state.options.max_age_s
        due = [i for i, v in enumerate(values) if not v.is_fresh(now)
               or (max_age is not None and (now - v.read_at).total_seconds() > max_age)]
        if not due:
            return values
        if isinstance(self.deps.executor, Rereader):
            context = await context_for(self.deps, state, state.root, state.meter)
            read = [v.evolve(name=origins.get(v.name or "", v.name)) for v in values]
            try:
                report = await self.deps.executor.reread(read, context, max_age_s=max_age)
            except Exception as error:  # the values stay as read, and are marked stale
                logger.warning("the return pass failed: %s", error)
                return values
            state.re_reads += report.requests
            return [new.evolve(name=old.name) for new, old in zip(report.values, values, strict=True)]
        return await self._reread_by_command(state, values, due)

    async def _reread_by_command(self, state: RunState, values: list[TimedValue], due: list[int]) -> list[TimedValue]:
        deadline = self.deps.clock.monotonic() + constants.REREAD_MAX_S
        per_site: dict[str, int] = {}
        done: dict[str, Any] = {}
        order = sorted(due, key=lambda i: -constants.FRESHNESS_WINDOWS_S[values[i].class_])
        for index in order:
            value = values[index]
            source, row, field_name = self._source(state, value)
            if source is None or self.deps.clock.monotonic() >= deadline:
                continue
            capability = state.commands.get(source[0])
            if capability is None or capability.side_effect.is_write:
                continue
            group = f"{capability.id}:{sorted((n, str(a.value)) for n, a in source[1].items())}"
            if group not in done:
                if per_site.get(capability.site, 0) >= constants.REREAD_MAX_REQUESTS_PER_SITE:
                    continue
                per_site[capability.site] = per_site.get(capability.site, 0) + 1
                context = await context_for(self.deps, state, state.root, state.meter, capability)
                state.re_reads += 1
                try:
                    done[group] = await self.deps.executor.run(capability, source[1], context)
                except Exception as error:
                    logger.warning("re-reading %s failed: %s", capability.name, error)
                    done[group] = None  # one attempt per read; the values stay stale
                    continue
                await keep_evidence(self.deps, state, done[group].evidence)
            step = done[group]
            if step is None or step.verdict is not Verdict.PASSED:
                continue
            fresh = (step.rows[row] if row is not None and row < len(step.rows)
                     else step.rows[0] if step.rows and row is None else step.values)
            new = fresh.get(field_name) if fresh else None
            if new is not None:
                values[index] = new.evolve(name=value.name)
        return values

    def _source(self, state: RunState,
                value: TimedValue) -> tuple[tuple[str, dict[str, BoundArg]] | None, int | None, str]:
        name = value.name or ""
        match = _VAR.match(name)
        field_name = name.rsplit(".", 1)[-1]
        row = int(found.group(1)) if (found := _ROW.search(name)) else None
        claimed = next((c for c in state.answers if c.value.name == name and c.key), None)
        result = state.journal.result(claimed.key) if claimed and claimed.key else (
            state.env.get(match.group(1)) if match else None)
        if result is None or result.capability is None:
            return None, row, field_name
        return (result.capability, result.args), row, field_name

    async def _grounded(self, state: RunState, text: str, values: list[TimedValue],
                        claims: list[Claim], checked: str) -> tuple[str, list[Claim]]:
        records = {}
        for value in values:
            record = state.evidence.get(value.evidence) or await self.deps.store.get_evidence(value.evidence)
            if record is not None:
                records[value.evidence] = record
        claims += [Claim(grounded=v.evidence in records, stale=v.status is not None and v.status.value == "stale",
                         name=v.name or "") for v in values]
        if state.report is not None or state.composed is not None:  # from the ledger, or the program's own
            return text, claims
        if self.deps.grounder is not None and text:
            sentence = Sentence(text=checked, evidence=tuple(dict.fromkeys(v.evidence for v in values)))
            grounding = self.deps.grounder.ground([sentence], records)
            if grounding.removed:
                claims += [Claim(grounded=False, name=reason) for _, reason in grounding.removed]
                text = " ".join(s.text for s in grounding.kept)
        return text, claims

    # --- suspend ------------------------------------------------------------------

    async def suspend(self, state: RunState, record: PauseRecord) -> RunResult:
        """Keep everything for the resume: checkpoint, leases held for an hour, pages open."""

        if state.tree.nodes[state.root].status is NodeStatus.RUNNING:
            await state.tree.move(state.root, "pause")
        if await self.deps.kernel.state_of(KernelUnit.TASK, state.task.id) == TaskState.RUNNING:
            await self.deps.kernel.apply_task(state.task.id, "suspend")
        state.meter.hold("suspended")  # waiting for the person is not the node's time (SPN-90)
        if self.deps.leases is not None:
            await self.deps.leases.suspend(state.task.id)
        await checkpoint(self.deps, state, state.root, "suspended")
        latest = await self.deps.store.get_pause(record.id) or record
        report = compute_status(RunFacts(writes=tuple(state.writes.values()), open_pauses=(latest.card.reason,),
                                         walls=tuple(state.walls), nodes=()))
        result = self._result(state, report, None, (), pauses=(latest,))
        await self.deps.store.put_result(state.task.id, result)
        await emit(self.deps, state, EventType.RESULT, f"{report.status.value}: {latest.card.title}",
                   status=report.status.value, pause=latest.id)
        return result

    async def _held(self, state: RunState) -> None:
        """What the ledger says of a set the run left unfinished: unsent, or to be checked."""

        sent = False
        for item in state.held:
            intent = item.write.prepared.intent_id
            entry = await self.deps.store.effect_by_intent(intent)
            if entry is None or entry.state is EffectState.FAILED:
                outcome = WriteOutcome(state=WriteState.FAILED, intent_id=intent, detail="not sent: all or none")
            else:
                sent = True
                outcome = WriteOutcome(state=WriteState.UNCONFIRMED, intent_id=intent,
                                       detail=f"sent before the run stopped ({entry.state.value}): check it")
            state.writes.setdefault(item.key, outcome)
        state.dropped.append("all or none: the run stopped before the set was complete" +
                             ("" if sent else ", so nothing was sent"))

    # --- the end ------------------------------------------------------------------

    async def finish(self, state: RunState, *, cancelled: bool = False,
                     takeover: Takeover | None = None) -> RunResult:
        """``takeover`` may still do the task step by step; True means the state changed and is judged anew."""

        now = self.deps.clock.now()
        said_before = list(state.dropped)
        origins: dict[str, str] = {}
        text, values, claims, apart, said = ("", [], [], "", []) if cancelled else self._answer(state, origins)
        values += await self._said(state, said)
        if not cancelled and values:
            values = await self._reread(state, values, origins)
            now = self.deps.clock.now()
        if self.deps.fill and not (cancelled or state.dry_run or state.report or state.stepped
                                   or state.composed is not None):
            text, apart, values = await self.deps.fill(self.deps, state, text, apart, values)
        values = [v.at_return(now) for v in values]
        if state.options.max_age_s is not None:
            values = [v.evolve(status="stale", fresh_until=None)
                      if (now - v.read_at).total_seconds() > state.options.max_age_s else v for v in values]
        text, claims = await self._grounded(state, text, values, claims, apart or text)
        if text and state.written_by_others:
            sites = ", ".join(sorted(state.written_by_others))
            text = f"{text} (a write by another task was in progress on {sites} while this was read)"
        if state.held:  # stopped before the set was complete
            await self._held(state)
        report = compute_status(self._facts(state, claims, cancelled))
        if report.status is RunStatus.VERIFIED and self.deps.completion and not (state.dry_run or state.report):
            state.dropped += self.deps.completion(state, values, text)
            report = compute_status(self._facts(state, claims, cancelled))
        if takeover is not None and not cancelled:
            found, state.dropped = state.dropped, list(said_before)
            if await takeover(state, report, values, text):
                return await self.finish(state)
            state.dropped = found
        await self._close_nodes(state)
        if report.status is RunStatus.VERIFIED:
            for node_id in state.superseded:  # what it left open was done step by step instead
                if state.tree.nodes[node_id].status is not NodeStatus.DONE:
                    state.tree.failures.pop(node_id, None)
                    await state.tree.set(node_id, status=NodeStatus.DONE)
        await self.writes.release(state)  # before the task ends: the kernel frees a finished task's leases
        await self._end_task(state, report.status, cancelled)  # the result shows the final tree
        result = self._result(state, report, Answer(text=text, values=tuple(values)) if text or values else None,
                              values)
        for page in state.pages.values():
            await page.close()
        state.pages.clear()
        await self.deps.store.put_result(state.task.id, result)
        if report.status is RunStatus.VERIFIED:
            result = await self._learn(state, result)
        await emit(self.deps, state, EventType.RESULT, f"{report.status.value}" + (f": {text}" if text else ""),
                   status=report.status.value, n=state.plan_steps + state.lane_steps, e=state.extracts,
                   r=state.repairs, lane_steps=state.lane_steps, no_call_steps=state.lane_no_call)
        return result

    def _facts(self, state: RunState, claims: list[Claim], cancelled: bool) -> RunFacts:
        nodes = [n for n in state.tree.outcomes() if n.id != state.root and n.id not in state.superseded]
        unsure_writes = any(w.state is WriteState.UNCONFIRMED for w in state.writes.values())
        in_force = (f"p{state.generation}.", "sub.")  # a replaced plan's branches no longer count
        left_out = [why for path, why in state.left_out.items()
                    if path not in state.wrote_at and path.startswith(in_force)]
        return RunFacts(
            value_seeking=state.value_seeking and not (cancelled or state.dry_run or state.report), claims=tuple(claims),
            writes=tuple(state.writes.values()), nodes=tuple(nodes),
            step_verdicts=tuple(v for v in state.verdicts.values() if not (unsure_writes and v is Verdict.UNSURE)),
            walls=tuple(state.walls), exhausted_budgets=tuple(dict.fromkeys(state.exhausted)),
            rate_limited_until=state.rate_limited_until,
            dropped=tuple(dict.fromkeys([*state.dropped, *left_out])),
            errors=tuple(state.errors), cancelled=cancelled, from_pixels=tuple(state.pixel_reads))

    def _result(self, state: RunState, report: StatusReport, answer: Answer | None, values: Sequence[TimedValue],
                *, pauses: tuple[PauseRecord, ...] = ()) -> RunResult:
        usage = state.meter.usage
        bound = state.meter.budget.model_calls
        read = [v.read_at for v in values]
        return RunResult(
            status=report.status, verified_as_of=min(read) if read else self.deps.clock.now(),
            asked_by=state.options.asked_by, answer=answer, tree=state.tree.summary(),
            pauses=pauses or tuple(state.pauses), walls=tuple(state.walls),
            cost=Cost(model_calls=usage.model_calls, bound=bound, input_tokens=state.input_tokens,
                      cached_input_tokens=state.cached_tokens, output_tokens=state.output_tokens,
                      requests=state.request_count,
                      wall_ms=max(0, int((self.deps.clock.monotonic() - state.started) * 1000)),
                      re_reads=state.re_reads),
            learned=tuple(state.learned), causes=report.causes)

    async def _close_nodes(self, state: RunState) -> None:
        """No node is left open: what never finished ended partial."""

        for node_id, node in list(state.tree.nodes.items()):
            if node_id != state.root and not node.status.terminal:
                await state.tree.finish(node_id, NodeStatus.PARTIAL, detail="not finished")

    async def _end_task(self, state: RunState, status: RunStatus, cancelled: bool) -> None:
        if cancelled:
            if state.tree.nodes[state.root].status.terminal:
                return
            try:
                await state.tree.move(state.root, "cancel")
            except IllegalTransition:  # the kernel already closed it with the task
                closed = await self.deps.kernel.state_of(KernelUnit.NODE, state.root)
                if closed is not None:
                    await state.tree.set(state.root, status=NodeStatus(closed))
            return
        await state.tree.finish(state.root, _NODE_END.get(status, NodeStatus.PARTIAL))
        task_state = await self.deps.kernel.state_of(KernelUnit.TASK, state.task.id)
        if task_state == TaskState.RUNNING:
            await self.deps.kernel.apply_task(state.task.id, "finish", to=_TASK_END.get(status, TaskState.PARTIAL))

    async def _learn(self, state: RunState, result: RunResult) -> RunResult:
        if self.deps.learner is None or state.composed is not None:
            return result
        task = await self.deps.store.get_task(state.task.id) or state.task
        nodes = tuple(n for n in state.tree.nodes.values()
                      if n.status is NodeStatus.DONE and n.id not in state.superseded)
        wanted = {e for n in nodes for e in n.evidence}
        trace = RunTrace(task=task, nodes=nodes,
                         evidence=tuple(e for i, e in state.evidence.items() if i in wanted),
                         requests=tuple(state.requests))
        try:
            learned = await self.deps.learner.compile_run(trace)
        except Exception as error:  # learning must never undo a verified result
            logger.warning("compiling the run failed: %s", error)
            return result
        state.learned = [c.id for c in learned]
        result = result.evolve(learned=tuple(state.learned))
        await self.deps.store.put_result(state.task.id, result)
        return result

