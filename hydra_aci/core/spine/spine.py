"""The spine (§13.1): one orchestrator whose state is a task tree.

Why: the harness carries the task. A goal comes in; the store is read first; a
local chooser puts the root in one of seven loops; a plan is written once over
the shortlist and checked before anything runs; the executor verifies every
step; the model is called again only on surprise; the person answers every
pause; a stalled or abandoned loop hands over to the next one instead of
retrying; and the result is built from evidence.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from ..ports import BoundArg, EventType, PlanPreview, RunOptions
from ..schema import (FormBinding, Budget, BudgetExhaustedError, Caller, Capability, Constraint, DoneOp, ExpiredPause,
                      CauseKind, FreshnessStatus, RunStatus, StatusCause,
                      DescriptorState, GrantRefused, IdentityMode, KernelUnit, Loop, NodeStatus, ObserveOp, PauseCard,
                      PageState, PauseReason, SiteProfile, Source, WallKind,
                      PauseState, PlanProgram, RunResult, SourcePolicy, TaskRecord, TaskState, TimedValue, VarRef,
                      Verdict, constants, site_key)
from .actlane import ActLane
from .ask import answer_for, open_card
from .context import RUN_KEY, approve, emit, identity_of, origins_of, page_for
from .finish import Finisher
from .interfaces import Meter, MeterProvider, SpineConfig, SpineDeps, StallCounts
from .journal import Journal
from .loops import RULES, next_loop
from .meters import LocalMeters
from .pauses import Pauses
from .planning import PLANNED, bound_run, plan_once
from .program import ProgramRunner
from .recovery import Commands, CommandOutcome, Unreachable
from .stall import LocalStallCounter
from .state import Abandoned, Cancelled, Claimed, Pending, RunState, Stop, Suspended
from .tree import TaskTree
from .values import Result, digest
from .routine import recall, recall_trail, remember
from .writes import Writes

logger = logging.getLogger("hydra_aci.core.spine")

OTHER_SITES = 6  # sites one goal may name beside the start page
PROBE_SOURCES = 2
RESEARCH_SOURCES = 3
LANE_READ_STEPS = 2  # the step lane's steps for a question when the step-by-step agent can take over
_TERMINAL = (TaskState.DONE, TaskState.PARTIAL, TaskState.FAILED, TaskState.CANCELLED)


def _as_of(result: RunResult, now: datetime) -> RunResult:
    """A stored answer handed back later: each value is fresh or stale now (LRN-80, EVL-59)."""

    if result.answer is None:
        return result
    values = tuple(v if v.status is FreshnessStatus.STALE else v.at_return(now) for v in result.answer.values)
    changed: dict[str, Any] = {"answer": result.answer.evolve(values=values)}
    if result.status is RunStatus.VERIFIED and any(v.status is FreshnessStatus.STALE for v in values):
        since = min(v.read_at for v in values).isoformat(timespec="minutes")
        changed.update(status=RunStatus.PARTIAL, causes=(
            *result.causes, StatusCause(kind=CauseKind.STALE, detail=f"values read at {since} were not read again")))
    return result.evolve(**changed)


def lists(capability: Capability) -> bool:
    """Whether the command answers with a list of records."""

    schema = capability.output.schema_
    parts = [schema, *(schema.get("properties") or {}).values()]
    return any(part.get("type") == "array" and (part.get("items") or {}).get("type") == "object" for part in parts)


def unseen_page(profile: SiteProfile, target: str | None) -> bool:
    """The person's link names a page of a known site that exploring never opened."""

    path = urlsplit(target).path.rstrip("/") if target else ""
    seen = {urlsplit(e.url_template).path.rstrip("/") for e in profile.dossier.endpoints if e.source == "page"}
    return bool(path and seen) and path not in seen


def _typed_rows(capability: Capability) -> bool:
    """A read whose result has named fields; an untyped list is what a page rendered by script leaves."""

    properties = (capability.output.schema_ or {}).get("properties") or {}
    return any(not (p.get("type") == "array" and not (p.get("items") or {}).get("properties"))
               for p in properties.values() if isinstance(p, Mapping))


class Spine:
    """``run``, ``plan``, ``resume`` and ``cancel`` of the core API (§22); nothing here approves."""

    def __init__(self, deps: SpineDeps, config: SpineConfig | None = None) -> None:
        self.deps = deps
        self.config = config or SpineConfig()
        self.pauses = Pauses(deps)
        self.commands = Commands(deps, self.config, self.pauses)
        self.writes = Writes(deps, self.config, self.pauses, self.commands)
        self.finisher = Finisher(deps, self.config, self.writes)
        self.meters: MeterProvider = deps.meters or LocalMeters(deps.clock)
        self._stall_counts: dict[str, StallCounts] = {}
        self._parked: dict[str, RunState] = {}  # pause id -> the suspended run, same process

    # --- the core API -------------------------------------------------------------

    async def run(self, goal: str, target: str | None = None, options: RunOptions | None = None, *,
                  program: PlanProgram | None = None) -> RunResult:
        """``program``: the caller already named its commands (a site tool), so nothing is planned (§22.3.1)."""

        state = await self._start(goal, target, options or RunOptions())
        if program is not None:
            await self._given(state, program)
        elif (saved := await recall(self.deps, state)) is not None:
            await self._routine(state, saved)
        elif (trail := await recall_trail(self.deps, state)) is not None:
            state.replaying, state.undecided = trail, True
            await emit(self.deps, state, EventType.LOOP_CHOSEN, "reading it the way that worked last time",
                       loop=Loop.PROCEDURE.value)
            await emit(self.deps, state, EventType.RUN_STARTED, goal=state.goal)
        else:
            state.undecided = True
        result = await self._drive(state)
        await remember(self.deps, state, result)
        return result

    async def admit(self, url: str, options: RunOptions | None = None) -> RunResult:
        """Find the MCP server at ``url`` and put its admission card to the person (§12.1.3); no model call."""

        state = await self._start(f"Use the MCP server at {url}", url, options or RunOptions())
        state.journal.record("admit", kind="admit", url=url)  # replayed on resume, like a direct call
        await emit(self.deps, state, EventType.RUN_STARTED, goal=state.goal)
        return await self._drive(state)

    async def _start(self, goal: str, target: str | None, options: RunOptions) -> RunState:
        """A new task, its root node and state."""

        deps = self.deps
        now = deps.clock.now()
        task = TaskRecord(id=deps.ids.new_id("task"), goal=goal[:2000], asked_by=options.asked_by,
                          attended=deps.person.attended(), created_at=now, updated_at=now)
        await deps.store.put_task(task)
        await deps.kernel.apply_task(task.id, "plan")
        await deps.kernel.apply_task(task.id, "start")
        self.meters.task_meter(task.id, options.budget)
        tree = TaskTree(task.id, deps.store, deps.kernel, deps.ids)
        root = await tree.add(goal, budget=options.budget)
        meter = self.meters.node_meter(task.id, root, options.budget)
        await tree.start(root)
        state = RunState(task=task, goal=goal, target=target, site=site_key(target) if target else None,
                         options=options, tree=tree, root=root, meter=meter, started=deps.clock.monotonic())
        state.constraints = await deps.store.constraints(task.id)
        state.others = self._named_sites(state)
        state.together = self._all_or_none(goal)
        return state

    async def plan(self, goal: str, target: str | None = None) -> PlanPreview:
        site = site_key(target) if target else None
        outcome = await self.deps.planner.plan(goal, sites=[site] if site else [])
        checked = outcome.checked
        sites = (site,) if site else tuple(sorted({s.capability.site for s in outcome.shortlist}))
        return PlanPreview(program=checked.program if checked.ok else None, model_calls_bound=checked.bound,
                           pauses=tuple(checked.pauses), sites=sites)

    async def resume(self, pause_id: str, *, withdraw: bool = False, asked_by: Caller | None = None) -> RunResult:
        """Collect the rest after the person answered, or withdraw; never answers (§22.3.4)."""

        deps = self.deps
        record = await deps.store.get_pause(pause_id)
        task = await deps.store.get_task(record.task) if record else None
        if record is None or task is None:
            raise ExpiredPause(f"no pause {pause_id}")
        if asked_by is not None and asked_by.outside and asked_by.caller_id != task.asked_by.caller_id:
            raise GrantRefused("that pause belongs to another caller's task")
        status = await deps.kernel.state_of(KernelUnit.TASK, task.id)
        if status in _TERMINAL:
            return await self._stored(task.id)
        if status != TaskState.SUSPENDED and not withdraw:  # its own run is still waiting on the person
            return await self._stored(task.id)
        state = self._parked.get(pause_id) or await self._restore(task)
        if withdraw:
            if not await deps.store.close_pause(pause_id):  # an unanswered card cannot be claimed, only retired
                return await self._stored(task.id)
            self._parked.pop(pause_id, None)
            await self.pauses.withdraw(pause_id)
            state.dropped.append("you withdrew the request")
            await deps.kernel.apply_task(task.id, "cancel")
            return await self.finisher.finish(state, cancelled=True)
        found = await self.pauses.current(pause_id)
        assert found is not None
        if found.resolution.state is PauseState.OPEN:
            await deps.person.present(found.record)
            waited = self.config.pause_wait_s if deps.person.attended() else 0.0  # the person is here to answer
            found = await self.pauses.wait(pause_id, timeout_s=waited)
        if found.resolution.state in (PauseState.OPEN, PauseState.CONFLICT):
            return await self._stored(task.id)
        if not await self.pauses.claim(pause_id):
            if not await self._left_sending(task.id, state):  # another resume has it: change nothing
                return await self._stored(task.id)
        self._parked.pop(pause_id, None)
        state.answered[pause_id] = found
        return await self._continue(state, "continuing with your answer")

    async def recover(self, task_id: str) -> RunResult:
        """Continue a task the kernel suspended after a stop: replay, and read back any send.

        Anything that needs the person suspends again; nothing unanswered is approved.
        """

        task = await self.deps.store.get_task(task_id)
        if task is None:
            raise ExpiredPause(f"no task {task_id}")
        if await self.deps.kernel.state_of(KernelUnit.TASK, task_id) != TaskState.SUSPENDED:
            return await self._stored(task_id)
        state = await self._restore(task)
        return await self._continue(state, "recovering after a stop")

    async def _continue(self, state: RunState, line: str) -> RunResult:
        state.meter.unhold("suspended")
        await self.deps.kernel.apply_task(state.task.id, "resume")
        await state.tree.start(state.root)
        await emit(self.deps, state, EventType.RUN_STARTED, line)
        return await self._drive(state)

    async def _left_sending(self, task_id: str, state: RunState) -> bool:
        """A claimed pause whose write was mid-send when its process died: only read it back."""

        if await self.deps.kernel.state_of(KernelUnit.TASK, task_id) != TaskState.SUSPENDED:
            return False
        return any((state.journal.get(k) or {}).get("stage") == "committing" for k in state.journal.keys())

    async def _stored(self, task_id: str) -> RunResult:
        result = await self.deps.store.get_result(task_id)
        if result is None:
            raise ExpiredPause(f"task {task_id} has no result yet")
        return _as_of(result, self.deps.clock.now())

    async def cancel(self, task_id: str) -> RunResult | None:
        """Stop at the next step; a prepared write is not sent."""

        if await self.deps.kernel.state_of(KernelUnit.TASK, task_id) in _TERMINAL:
            return await self.deps.store.get_result(task_id)
        await self.deps.kernel.apply_task(task_id, "cancel")
        for record in await self.deps.store.open_pauses(task_id):
            await self.pauses.withdraw(record.id)  # a card for a cancelled task must not be answerable
        for pause_id, state in list(self._parked.items()):
            if state.task.id == task_id:
                del self._parked[pause_id]
                return await self.finisher.finish(state, cancelled=True)
        return None

    # --- driving the loops ------------------------------------------------------------

    def _named_sites(self, state: RunState) -> list[str]:
        """Addresses of other sites in the person's own words (an outside caller's are not explored)."""

        if self.deps.inputs is None or state.options.asked_by.outside:
            return []
        facts = self.deps.inputs(state.goal)
        found: dict[str, str] = {}
        for name in facts:
            if str(name).split("_")[0] != "url":
                continue
            value = facts[name]
            url = str(getattr(value, "value", value))
            if url.startswith(("http://", "https://")) and site_key(url) != state.site:
                found.setdefault(site_key(url), url)
        return list(found.values())[:OTHER_SITES]

    async def _choose_loop(self, state: RunState) -> None:
        deps = self.deps
        profile = await deps.store.get_profile(state.site) if state.site else None
        if state.site:
            commands = await self._known(state, state.site)
            for url in state.others:
                commands += await self._known(state, site_key(url))
        else:
            commands = [s.capability for s in await deps.retriever.shortlist(state.goal)]
        choice = await deps.decider.choose_loop(state.goal, profile=profile, commands=commands)
        state.loop = choice.loop
        reason = choice.reason
        if deps.explorer is not None and profile is not None and unseen_page(profile, state.target) \
                and choice.loop in (Loop.PROBE, Loop.PROCEDURE):  # "open this page" outranks what another page taught
            state.loop, reason = Loop.EXPLORE, "exploring: this page has not been seen before"
        await emit(deps, state, EventType.LOOP_CHOSEN, reason, loop=state.loop.value)
        await emit(deps, state, EventType.RUN_STARTED, goal=state.goal)

    async def _look_first(self, state: RunState) -> bool:
        """A question about a site Hydra has nothing for: look at its pages at once, as a person would.

        Discovery, a plan and the act lane would take tens of seconds before anything is read, and the
        step-by-step agent checks what they read anyway. A goal that asks for a change, a site seen before,
        an announced interface and a page behind a check still go the usual way.
        """

        glance = getattr(self.deps.discovery, "glance", None)
        if not (getattr(self.deps.model, "reads_pages_first", False) and self._steps_after(state)
                and glance is not None and state.target and state.site and not state.others):
            return False
        self._read_inputs(state)
        intent = getattr(state.inputs, "intent", None)
        if intent is None or intent.actions or intent.requested:
            return False
        if await self.deps.store.get_profile(state.site) or await self.deps.store.capabilities_for_site(state.site):
            return False
        web, walls = await glance(state.target)
        refused = next((w for w in walls if w.kind in (WallKind.REFUSAL, WallKind.RATE_LIMIT)), None)
        why = "a question about a new site: looking at its pages"
        if refused is not None:
            # §14.8: a refusal is answered with another route, not another face: Hydra's own browser, which says
            # what it is. A rate limit means come back later, and a browser refused too is the answer.
            if refused.kind is not WallKind.REFUSAL or not await self._browser_is_served(state):
                raise Unreachable(refused.evolve(honest_route=False))
            why = "the site refused a plain request: reading its pages in Hydra's browser"
        elif any(w.kind is WallKind.INTERACTIVE_CHECK for w in walls):
            # A check the browser waits out on its own (AWS, Cloudflare) is no reason to take the slow way.
            if not await self._browser_is_served(state):
                return False
        elif not web:
            return False
        state.loop, state.value_seeking = Loop.NEGOTIATE, True
        await emit(self.deps, state, EventType.LOOP_CHOSEN, why, loop=state.loop.value)
        await emit(self.deps, state, EventType.RUN_STARTED, goal=state.goal)
        return True

    async def _browser_is_served(self, state: RunState) -> bool:
        """Whether the browser is given the page itself where a plain request was refused."""

        assert state.site is not None
        try:
            page = await page_for(self.deps, state, state.site, identity_of(state, None))
            if page is None:
                return False
            report = await page.settle()
        except Exception as error:  # a browser that cannot open it changes nothing: the refusal stands
            logger.info("the browser could not open %s either: %s", state.site, type(error).__name__)
            return False
        return report.state not in (PageState.WALL, PageState.LOGIN, PageState.ERROR)

    async def _known(self, state: RunState, site: str) -> list[Capability]:
        """A site's stored commands. Those a fresh profile found stay usable in this run."""

        commands = list(await self.deps.store.capabilities_for_site(site))
        profile = await self.deps.store.get_profile(site)
        if profile is not None and not profile.is_stale(self.deps.clock.now()):
            # §12.1.2: a fresh profile stands for discovery, so the reads it found stay usable. A learned
            # read is validated by this next visit's use, a fresh session (Table 40). A learned write is
            # not; a site's own form is read fresh when prepared and always pauses, a button's write is
            # pressed afresh and always pauses, and a published write is the site's contract, still paused
            # while unvalidated.
            for capability in commands:
                usable = (not capability.side_effect.is_write or capability.source.is_published
                          or isinstance(capability.binding, FormBinding) or capability.is_pressed)
                if usable and capability.validation.state is DescriptorState.CANDIDATE:
                    state.found_now.add(capability.id)
                    state.commands[capability.id] = capability
        return commands

    async def _routine(self, state: RunState, program: PlanProgram) -> None:
        """Run the saved program for these words, with no model call (§13.3, Procedure)."""

        state.program = program
        state.from_routine = True
        state.loop = Loop.PROCEDURE
        self._read_inputs(state)
        await self._runner(state).load(program)
        state.value_seeking = self._seeks_value(state, program)
        state.plan_steps = len(program.calls())
        bound_run(state)
        await emit(self.deps, state, EventType.LOOP_CHOSEN, "running your saved routine for this goal",
                   loop=state.loop.value)
        await emit(self.deps, state, EventType.RUN_STARTED, goal=state.goal)

    async def _given(self, state: RunState, program: PlanProgram) -> None:
        state.program = program
        state.journal.record("direct", kind="direct")  # replayed on resume: still no other loop
        for call in program.calls():
            capability = await self.deps.store.get_capability(call.cap)
            if capability is not None:
                state.commands[capability.id] = capability
        state.value_seeking = self._seeks_value(state, program)
        state.plan_steps = len(program.calls())
        bound_run(state)
        await emit(self.deps, state, EventType.RUN_STARTED, goal=state.goal)

    async def _drive(self, state: RunState) -> RunResult:
        try:
            if state.journal.get("stepper") is None:  # cut off while stepping: go on stepping
                await self._start_work(state)
        except Suspended as stop:
            self._parked[stop.record.id] = state
            return await self.finisher.suspend(state, stop.record)
        except Cancelled:
            return await self.finisher.finish(state, cancelled=True)
        except BudgetExhaustedError as spent:
            state.exhausted.append(spent.field or "budget")
            await emit(self.deps, state, EventType.STEP, f"stopping: {spent}", node=state.root)
        except Stop as stop:
            state.dropped.append(str(stop))
        except Unreachable as blocked:
            state.walls = [w for w in state.walls if w != blocked.wall]
            state.walls.append(blocked.wall.evolve(honest_route=False))
            state.blocked.add(state.root)
        except PermissionError as refused:
            state.dropped.append(str(refused))
        except Exception as error:  # reported as a failed run, never swallowed as success
            logger.exception("run %s failed", state.task.id)
            state.errors.append(f"{type(error).__name__}: {error}"[:500])
        try:
            takeover = self.deps.takeover
            return await self.finisher.finish(state, takeover=None if takeover is None else partial(takeover, self))
        except Suspended as stop:
            self._parked[stop.record.id] = state
            return await self.finisher.suspend(state, stop.record)
        except Cancelled:
            return await self.finisher.finish(state, cancelled=True)

    async def _start_work(self, state: RunState) -> None:
        """A kept way first (no model call); else the loops."""

        if self.deps.tools is not None and await self.deps.tools(self, state):
            return
        if state.replaying is not None and self.deps.replay is not None \
                and await self.deps.replay(self, state, state.replaying):
            return
        if state.undecided:
            state.undecided = False
            if await self._look_first(state):
                return  # the step-by-step agent takes it from here
            await self._choose_loop(state)
        await self._loops(state)

    def _asks_only(self, state: RunState) -> bool:
        """A question by the person's words: nothing on the site is to be changed."""

        self._read_inputs(state)
        return bool(getattr(getattr(state.inputs, "intent", None), "read_only", False))

    def _steps_after(self, state: RunState) -> bool:
        """Whether the step-by-step agent can take this run over when its loops give up."""

        return self.deps.takeover is not None and self._can_step(state) and not state.dry_run \
            and bool(getattr(self.deps.model, "supports_steps", False))

    def _stall(self, task_id: str, node_id: str) -> StallCounts:
        if self.deps.stalls is not None:
            return self.deps.stalls(task_id, node_id)
        return self._stall_counts.setdefault(node_id, LocalStallCounter())

    def _runner(self, state: RunState) -> ProgramRunner:
        return ProgramRunner(self.deps, self.config, state, self.commands, self.writes, self.pauses,
                             lambda node: self._stall(state.task.id, node))

    async def _loops(self, state: RunState) -> None:
        """Run the chosen loop; a stalled or abandoned one hands over, never restarted (SPN-24)."""

        tried: set[Loop] = {Loop(v) for v in (state.journal.get("loops") or {}).get("tried", [])}
        stuck = state.journal.get("stuck")
        if stuck and stuck.get("stage") == "paused":  # resumed at "stuck": the answer, not the loop again
            await self._stuck(state, Loop(str(stuck["left"])), str(stuck["reason"]))
            tried, state.loop, state.program = set(), Loop.PROCEDURE, None
        while True:
            loop = state.loop
            tried.add(loop)
            state.journal.record("loops", tried=sorted(x.value for x in tried))
            await state.tree.set(state.root, loop=loop)
            try:
                await self._strategy(state, loop)
                return
            except Abandoned as why:
                if state.journal.get("direct") is not None:  # the caller's command failed; theirs to decide
                    raise Stop(why.reason) from None
                left = why.loop or loop
                tried.add(left)
                target = next_loop(left, tried) or (next_loop(loop, tried) if left is not loop else None)
                self._stall(state.task.id, state.root).reset()
                await emit(self.deps, state, EventType.STEP,
                           f"{why.reason}: {'moving to ' + target.value if target else 'asking you'}",
                           node=state.root, decision="loop", left=left.value,
                           to=target.value if target else None, signs=list(why.signs))
                if target is None and self._steps_after(state):
                    raise Stop(why.reason) from None  # the step-by-step agent goes on before the person is asked
                if target is None:
                    await self._stuck(state, left, why.reason)
                    tried = set()  # new words from the person are new information, not a retry
                    target = Loop.PROCEDURE
                state.loop = target
                if target is not Loop.REPAIR:  # repair keeps the plan; every other loop takes a new approach
                    state.program = None

    async def _stuck(self, state: RunState, loop: Loop, reason: str) -> None:
        """Suspend for the person: their words start a new plan, a decline ends the run."""

        entry = state.journal.get("stuck")
        if entry and entry.get("stage") == "done":  # asked once already and still stuck: stop and report
            raise Stop(f"stuck: {reason}")
        card = PauseCard(reason=PauseReason.CLARIFICATION, title="Hydra is stuck", site=state.site or "task",
                         question=f"{reason} ({RULES[loop].abandoned_when}). Say how to continue, or decline "
                                  "to stop.", asked_by=state.options.asked_by)
        pause_id = await open_card(self.pauses, state, "stuck", state.root, card)
        state.journal.record("stuck", left=loop.value, reason=reason)
        answered = await answer_for(self.deps, self.config, self.pauses, state, state.meter, pause_id)
        state.journal.record("stuck", stage="done")
        answer = answered.resolution.answer
        words = " ".join(str(v) for v in (answer.values or {}).values()) if answer else ""
        if answered.resolution.state is not PauseState.ANSWERED or not words:
            raise Stop(f"stuck: {reason}")
        self._add_words(state, words)

    def _all_or_none(self, goal: str) -> bool:
        """The goal says its writes stand or fall together (§14.11.10)."""

        facts = self.deps.inputs(goal) if self.deps.inputs is not None else None
        return bool(getattr(getattr(facts, "intent", None), "all_or_none", False))

    def _add_words(self, state: RunState, words: str) -> None:
        state.goal = f"{state.goal}\n{words}"
        state.together = state.together or self._all_or_none(state.goal)
        state.constraints = state.constraints.add(Constraint(id=self.deps.ids.new_id("con"), text=words[:2000]))

    async def _strategy(self, state: RunState, loop: Loop) -> None:
        if (wanted := state.journal.get("admit")) is not None:
            await self._admit_server(state, str(wanted["url"]))
        elif state.program is not None:  # a plan already written (resumed): replay it, never re-plan
            await self._run_program(state)
        elif loop is Loop.PROBE:
            await self._probe(state)
        elif loop in (Loop.PROCEDURE, Loop.REPAIR):
            await self._procedure(state)
        elif loop is Loop.EXPLORE:
            await self._explore(state)
        elif loop is Loop.RESEARCH:
            await self._research(state)
        elif loop is Loop.NEGOTIATE:
            await self._negotiate(state)
        else:
            state.dry_run = True  # a build ends in a dry run, never a commit
            await self._procedure(state)

    # --- plan once -------------------------------------------------------------------

    async def _plan(self, state: RunState, why: str = "plan again") -> bool:
        """A checked program in ``state.program``, or False; a question goes to the person first."""

        asked = state.journal.get("clarify")
        if asked and asked.get("stage") == "paused":  # resumed: take the answer, then plan
            await self._clarify(state, state.root, state.meter, str(asked["question"]))
            why = "plan with your answer"
        node, meter, outcome = await plan_once(self.deps, state, why)
        state.inputs = outcome.inputs
        checked = outcome.checked
        if checked.question:
            if self._steps_after(state) and state.journal.get("clarify") is None:  # look first, then ask
                state.journal.record("look_first", question=checked.question)
                if node != state.root:
                    await state.tree.finish(node, NodeStatus.PARTIAL, detail="the plan asked a question")
                raise Stop(f"still missing: {checked.question}")
            await self._clarify(state, node, meter, checked.question)
            if node != state.root:
                await state.tree.finish(node, NodeStatus.DONE)
            return await self._plan(state, "plan with your answer")
        if not checked.ok or checked.program is None:
            if node != state.root:
                await state.tree.finish(node, NodeStatus.PARTIAL, detail="the plan did not pass the check")
            return False
        program = checked.program
        state.program = program
        state.generation += 1
        await self._runner(state).load(program)
        state.value_seeking = self._seeks_value(state, program)
        return True

    def _seeks_value(self, state: RunState, program: PlanProgram) -> bool:
        """An answer is owed when ``done`` names results, or the plan reads and writes nothing."""

        ops = [op for _, op in program.walk()]
        if any(isinstance(ref, VarRef) for op in ops if isinstance(op, DoneOp) for ref in op.answer.refs()):
            return True
        called = [state.commands.get(c.cap) for c in program.calls()]
        writes = any(c is not None and c.side_effect.is_write for c in called)
        reads = any(c is not None and not c.side_effect.is_write for c in called) or any(
            isinstance(op, ObserveOp) for op in ops)
        return reads and not writes

    async def _clarify(self, state: RunState, node_id: str, meter: Meter, question: str) -> None:
        if state.replanned:
            raise Stop(f"still missing: {question}")
        card = PauseCard(reason=PauseReason.CLARIFICATION, title="Hydra needs one more thing",
                         site=state.site or "goal", question=question[:2000], asked_by=state.options.asked_by)
        pause_id = await open_card(self.pauses, state, "clarify", node_id, card)
        state.journal.record("clarify", question=question)
        answered = await answer_for(self.deps, self.config, self.pauses, state, meter, pause_id)
        state.journal.record("clarify", stage="done")
        answer = answered.resolution.answer
        words = " ".join(str(v) for v in (answer.values or {}).values()) if answer else ""
        if not words:
            raise Stop(f"no answer to: {question}")
        state.replanned = True
        self._add_words(state, f"{question} {words}")

    async def _run_program(self, state: RunState) -> None:
        program = state.program
        assert program is not None
        node = str((state.journal.get(PLANNED) or {}).get("node") or state.root)
        meter = state.meter
        if node != state.root:
            await state.tree.start(node)
            meter = state.meter.carve(node)
        await self._runner(state).run(node, meter, program)
        if node != state.root:
            await state.tree.finish(node, NodeStatus.DONE)

    async def _procedure(self, state: RunState) -> None:
        if state.others:  # a plan can only name the commands of sites that have been looked at
            await self._discover_others(state)
            if state.site and state.target:
                await self._look_closer(state, [(state.site, state.target), *self._named_others(state)])
        if await self._plan(state):
            await self._run_program(state)
        elif state.dry_run:  # Table 25: a build whose plan check rejects it suspends
            raise Abandoned("the plan check rejected the new command", loop=Loop.BUILD)
        elif self._can_step(state):  # SPN-11: a second failed check means step by step for this node
            state.loop = Loop.NEGOTIATE  # its own exits, should the step-by-step lane stall
            await state.tree.set(state.root, loop=Loop.NEGOTIATE)
            await self._negotiate(state)
        else:
            state.dropped.append("the plan did not pass the check")

    def _can_step(self, state: RunState) -> bool:
        return self.deps.browser is not None and state.site is not None

    # --- probe and research -------------------------------------------------------------

    def _read_inputs(self, state: RunState) -> None:
        if not state.inputs and self.deps.inputs is not None:
            state.inputs = self.deps.inputs(state.goal)

    async def _reads(self, state: RunState, limit: int) -> list[Capability]:
        sites = list(dict.fromkeys([*([state.site] if state.site else []), *(site_key(u) for u in state.others)]))
        found = await self.deps.retriever.shortlist(state.goal, sites=sites, limit=constants.SHORTLIST_SIZE)
        now = self.deps.clock.now()
        reads = [s.capability for s in found if s.score > 0 and not s.capability.side_effect.is_write
                 and not s.capability.validation.is_retired(now)]
        return reads[:limit]

    def _probe_args(self, state: RunState, capability: Capability) -> dict[str, Any] | None:
        """Arguments filled from the goal's typed inputs, or None when a required one is missing."""

        source = SourcePolicy.CALLER if state.options.asked_by.outside else SourcePolicy.GOAL
        args: dict[str, BoundArg] = {}
        for param in capability.params:
            if param.name in list(state.inputs):
                args[param.name] = BoundArg(value=state.inputs[param.name], source=source)
            elif param.required:
                return None
        return args

    async def _source(self, state: RunState, capability: Capability, args: dict[str, Any]) -> CommandOutcome | None:
        """One read for a probe or research, replayed on resume; None when a wall blocks it."""

        key = f"probe[{capability.id}]"
        state.read_origins |= origins_of(state, capability)  # the harness chose it from the store
        if state.approved:
            approve(self.deps, state, (capability.id,))
        stored = state.journal.result(key)
        if stored is not None:
            return CommandOutcome(Verdict(str((state.journal.get(key) or {})["verdict"])), stored)
        try:
            outcome = await self.commands.run(state, key, state.root, state.meter, capability, args)
        except (Unreachable, PermissionError) as blocked:
            state.dropped.append(f"{capability.name}: {blocked}")
            return None
        state.journal.record(key, outcome.result if outcome.verdict is not Verdict.FAILED else None, kind="call",
                             stage="done", verdict=outcome.verdict.value, capability=capability.id)
        self._stall(state.task.id, state.root).step(
            digest([capability.id, {n: str(a.value) for n, a in args.items()}]),
            digest([v.value for v in outcome.result.timed()]), changed=not outcome.result.empty)
        return outcome

    def _answer_from(self, state: RunState, capability: Capability, result: Result) -> None:
        key = f"probe[{capability.id}]"
        row = result.rows[0] if result.rows else result.values
        state.answers = [Claimed(value.evolve(name=f"{capability.name}.{name}"), key, name)
                         for name, value in row.items()]
        state.commands[capability.id] = capability
        state.value_seeking = True

    async def _probe(self, state: RunState) -> None:
        """One read with a known command, without a plan; two empty or walled reads go to explore."""

        self._read_inputs(state)
        usable = [(c, args) for c in await self._reads(state, PROBE_SOURCES)
                  if not lists(c) and (args := self._probe_args(state, c)) is not None]  # rows need a plan
        if not usable:
            await self._procedure(state)  # the one plan call the probe may spend
            return
        state.plan_steps += len(usable)
        bound_run(state)
        for capability, args in usable:
            outcome = await self._source(state, capability, args)
            if outcome is not None and outcome.verdict is not Verdict.FAILED and not outcome.result.empty:
                state.verdicts[f"probe[{capability.id}]"] = outcome.verdict
                self._answer_from(state, capability, outcome.result)
                if outcome.verdict is Verdict.UNSURE:
                    state.pending.append(Pending(f"probe[{capability.id}]", state.root, state.goal,
                                                 capability.expected, self._runner(state)._observed(outcome),
                                                 state.meter, capability.id))
                    await self._runner(state).settle_pending(state.root, state.meter)
                return
        raise Abandoned(f"{len(usable)} empty or walled reads", loop=Loop.PROBE)

    async def _research(self, state: RunState) -> None:
        """A multi-source plan when one passes, else sources read apart that must agree."""

        if state.journal.get("research") is None:
            await self._discover(state)
            if state.others and state.site and state.target:
                await self._look_closer(state, [(state.site, state.target), *self._named_others(state)])
            if await self._plan(state, "research plan"):
                await self._run_program(state)
                return
            state.journal.record("research", kind="research")  # no plan passed: read sources apart
        self._read_inputs(state)
        sources = [(c, a) for c in await self._reads(state, RESEARCH_SOURCES)
                   if (a := self._probe_args(state, c)) is not None]
        state.plan_steps += len(sources)
        bound_run(state)
        answers: dict[str, list[tuple[Capability, Result]]] = {}
        for capability, args in sources:
            got = await self._source(state, capability, args)
            if got is None or got.verdict is not Verdict.PASSED or got.result.empty:
                continue
            row = got.result.rows[0] if got.result.rows else got.result.values
            answers.setdefault(digest({n: v.value for n, v in row.items()}), []).append((capability, got.result))
            agreed = next((group for group in answers.values() if len(group) >= 2), None)
            if agreed:
                self._answer_from(state, *agreed[0])
                return
        total = sum(len(g) for g in answers.values())
        if total >= RESEARCH_SOURCES:
            raise Abandoned("three sources disagree", loop=Loop.RESEARCH)
        if total == 0:
            raise Abandoned("no source answered", loop=Loop.RESEARCH)
        capability, result = next(iter(answers.values()))[0]
        self._answer_from(state, capability, result)
        state.dropped.append("the sources did not agree; only one is shown" if total > 1
                             else "only one source answered; not cross-checked")

    # --- explore and negotiate ------------------------------------------------------------

    async def _discover(self, state: RunState) -> list[Capability]:
        """L4 discovery of the start site and of the other sites the goal names."""

        if self.deps.discovery is None:
            return []
        found: list[Capability] = []
        if state.target is not None and state.site is not None:
            found = await self._discover_at(state, state.target, state.site)
        return found + await self._discover_others(state)

    async def _discover_others(self, state: RunState) -> list[Capability]:
        if self.deps.discovery is None:
            return []
        found: list[Capability] = []
        for url in state.others:
            try:
                found += await self._discover_at(state, url, site_key(url))
            except Unreachable as blocked:  # one walled site must not hide what the others serve
                state.walls.append(blocked.wall)
                state.dropped.append(f"{blocked.wall.site} could not be read")
        return found

    async def _discover_at(self, state: RunState, target: str, site: str) -> list[Capability]:
        """Discovery of one site when its profile is missing or older than 7 days (LRN-08)."""

        assert self.deps.discovery is not None
        profile = await self.deps.store.get_profile(site)
        if profile is not None and not profile.is_stale(self.deps.clock.now()):
            return []
        try:
            found = await self.deps.discovery.discover(target)
        except Exception as error:  # exploring continues without published interfaces
            logger.warning("discovery of %s failed: %s", site, error)
            return []
        if not found.capabilities and found.walls:  # the site serves nothing past its wall
            wall = next((w for w in found.walls if w.kind is WallKind.SIGN_IN), found.walls[0])
            if wall.kind is WallKind.SIGN_IN and wall.honest_route:  # everything is behind the person's sign-in
                await self.commands.wall(state, f"discover[{site}]", state.root, state.meter,
                                         "read your account pages", wall)
                found = await self.deps.discovery.discover(target, force=True)
            elif wall.kind is WallKind.INTERACTIVE_CHECK and wall.honest_route:  # the person passes the check
                await self.commands.wall(state, f"discover[{site}]", state.root, state.meter,
                                         "read the pages behind the check", wall)
                found = await self.deps.discovery.discover(target, force=True)
                signin = next((w for w in found.walls if w.kind is WallKind.SIGN_IN and w.honest_route), None)
                if signin is not None and not found.capabilities:
                    await self.commands.wall(state, f"discover[{site}]#signin", state.root, state.meter,
                                             "read your account pages", signin)
                    found = await self.deps.discovery.discover(target, force=True)
            elif wall.kind in (WallKind.REFUSAL, WallKind.RATE_LIMIT):
                raise Unreachable(wall.evolve(honest_route=False))
        await self.deps.store.put_profile(found.profile)
        admitted = await self._admissions(state, site, found.profile.interfaces, found.capabilities)
        if admitted:
            ids = {c.id for c in admitted}
            found = replace(found, capabilities=(*admitted, *(c for c in found.capabilities if c.id not in ids)))
        state.walls.extend(found.walls)
        return await self._keep_found(state, found.capabilities)

    async def _admit_server(self, state: RunState, url: str) -> None:
        """The admission card for the server at ``url``, asked for by name (``hydra_import_mcp``)."""

        if self.deps.discovery is None:
            raise Stop("nothing here can look for an MCP server")
        found = await self.deps.discovery.discover(url, force=True)
        servers = [i for i in found.profile.interfaces if i.source is Source.MCP]
        if not servers:
            raise Stop(f"no MCP server answered at {url}")
        if any(i.detail.get("auth_required") for i in servers) and not found.capabilities:
            raise Stop(f"the MCP server at {url} needs a sign-in")
        await self._admissions(state, site_key(url), found.profile.interfaces, found.capabilities, read_only=False)

    async def _admissions(self, state: RunState, site: str, interfaces: Sequence[Any],
                          capabilities: Sequence[Capability], *, read_only: bool | None = None) -> list[Capability]:
        """A found MCP server is used only once the person admits it (§12.1.3); reads only unless the goal writes."""

        if self.deps.admissions is None:
            return []
        admitted: list[Capability] = []
        for offer in await self.deps.admissions.offers(interfaces, capabilities):
            if not self.deps.person.attended():
                state.dropped.append(f"the MCP server at {offer.url} needs you to admit it")
                continue
            facts = self.deps.inputs(state.goal) if self.deps.inputs is not None and read_only is None else None
            reads = not getattr(getattr(facts, "intent", None), "requested", True) if read_only is None else read_only
            card = PauseCard(reason=PauseReason.ADMISSION, title="Use this MCP server?", site=site,
                             question=offer.question(read_only=reads), asked_by=state.options.asked_by)
            key = f"admit[{offer.server}]"
            pause_id = await open_card(self.pauses, state, key, state.root, card)
            answered = await answer_for(self.deps, self.config, self.pauses, state, state.meter, pause_id)
            if answered.resolution.state is not PauseState.APPROVED:
                state.dropped.append(f"you did not admit the MCP server at {offer.url}")
                continue
            admitted += await self.deps.admissions.admit(offer, owner=site, read_only=reads)
        return admitted

    async def _keep_found(self, state: RunState, capabilities: Sequence[Capability]) -> list[Capability]:
        for capability in capabilities:
            state.found_now.add(capability.id)
            state.commands[capability.id] = capability
            if await self.deps.store.get_capability(capability.id) is None:
                await self.deps.store.put_capability(capability)
        return list(capabilities)

    async def _look_closer(self, state: RunState, sites: Sequence[tuple[str, str]]) -> None:
        """The browser looks at a site whose pages gave no typed rows, or no write the goal asks for."""

        if self.deps.explorer is None:
            return
        facts = self.deps.inputs(state.goal) if self.deps.inputs is not None else None
        writes = bool(getattr(getattr(facts, "intent", None), "requested", False))
        for site, url in sites:
            key = f"explored[{site}]"
            commands = await self.deps.store.capabilities_for_site(site)
            if state.journal.get(key) is not None or any(c.source.is_published for c in commands):
                continue
            typed = any(not c.side_effect.is_write and _typed_rows(c) for c in commands)
            if typed and (not writes or any(c.side_effect.is_write for c in commands)):
                continue
            try:
                exploration = await self.deps.explorer.explore(site, state.goal, url=url,
                                                               budget=Budget(wall_seconds=constants.EXPLORE_WALL_S))
            except Unreachable as blocked:
                state.walls.append(blocked.wall)
                continue
            except Exception as error:  # the browser is one rung: its failure leaves the other ways in
                logger.warning("exploring %s with the browser failed: %s", site, error)
                continue
            state.walls.extend(exploration.walls)
            for gone in exploration.replaced:
                state.found_now.discard(gone)
                state.commands.pop(gone, None)
            await self._keep_found(state, exploration.capabilities)
            state.journal.record(key, kind="explore")

    def _named_others(self, state: RunState) -> list[tuple[str, str]]:
        return [(site_key(u), u) for u in state.others]

    async def _explore(self, state: RunState) -> None:
        """Published interfaces, then the site's own requests (no model call), then the page."""

        explored = state.journal.get("explored") is not None
        known = await self.deps.store.capabilities_for_site(state.site) if state.site else []
        found = [] if explored else await self._discover(state)
        dead = 0
        exploration = None
        compiled = any(c.source is Source.DOM for c in found) and self._steps_after(state) and self._asks_only(state)
        if not explored and self.deps.explorer is not None and state.site and not compiled \
                and not any(c.source.is_published for c in [*found, *known]):
            try:
                exploration = await self.deps.explorer.explore(state.site, state.goal, url=state.target,
                                                               budget=Budget(wall_seconds=constants.EXPLORE_WALL_S))
            except (Unreachable, Suspended, Cancelled):
                raise
            except Exception as error:  # the browser is one rung: what discovery found still stands
                logger.warning("exploring %s with the browser failed: %s", state.site, error)
        if exploration is not None:
            state.walls.extend(exploration.walls)
            for gone in exploration.replaced:
                state.found_now.discard(gone)
                state.commands.pop(gone, None)
            kept = await self._keep_found(state, exploration.capabilities)
            found = [*kept, *(c for c in found if c.id not in exploration.replaced
                              and c.id not in {k.id for k in kept})]
            dead = exploration.dead_probes
        state.journal.record("explored", kind="explore")
        await self._look_closer(state, self._named_others(state))
        if (found or known) and await self._plan(state, "plan over what exploring found"):
            await self._run_program(state)
            return
        if self._can_step(state):
            await self._act_lane(state, state.root, state.meter)
            return
        raise Abandoned("two dead probes" if dead >= 2 else "exploring found nothing to work with",
                        loop=Loop.EXPLORE)

    async def _negotiate(self, state: RunState) -> None:
        if not self._can_step(state):
            raise Abandoned("there is no page to work through", loop=Loop.NEGOTIATE)
        await self._act_lane(state, state.root, state.meter)

    async def _act_lane(self, state: RunState, node_id: str, meter: Meter) -> None:
        self._read_inputs(state)
        config = self.config
        if self._steps_after(state) and self._asks_only(state):
            # a lane lost on a question costs a call a step; the agent that reads the whole page goes on sooner
            config = replace(config, act_max_steps=min(config.act_max_steps, LANE_READ_STEPS))
        lane = ActLane(self.deps, config, state, self.commands, self.writes, self.pauses, self._runner(state),
                       lambda node: self._stall(state.task.id, node))
        try:
            await lane.run(node_id, meter)
        except Abandoned as why:
            if self._steps_after(state) and self._asks_only(state):  # a lost question: no research, look
                raise Stop(why.reason) from None
            raise
        state.value_seeking = not state.writes

    # --- resume after a restart ----------------------------------------------------------

    async def _restore(self, task: TaskRecord) -> RunState:
        """Rebuild the run from its checkpoint: the plan, the journal and the counts."""

        deps = self.deps
        checkpoint = await deps.store.latest_checkpoint(task.id)
        if checkpoint is None or RUN_KEY not in checkpoint.bindings:
            raise ExpiredPause("nothing was saved to resume from")
        run = checkpoint.bindings[RUN_KEY].value
        saved = run["options"]
        options = RunOptions(identity=IdentityMode(saved["identity"]) if saved["identity"] else None,
                             read_only=saved["read_only"], show_plan_before_write=saved["show_plan_before_write"],
                             asked_by=Caller.model_validate(dict(saved["asked_by"])), max_age_s=saved["max_age_s"],
                             answer_fields=tuple((str(n), str(t)) for n, t in saved.get("answer_fields", ())),
                             notes=str(saved.get("notes", "")))
        tree = TaskTree(task.id, deps.store, deps.kernel, deps.ids)
        await tree.load()
        root = str(run["root"])
        tree.root = root
        meter = self.meters.node_meter(task.id, root)
        attended = deps.person.attended()
        state = RunState(task=task.evolve(attended=attended), goal=run["goal"], target=run["target"],
                         site=run["site"], options=options, tree=tree, root=root, meter=meter,
                         started=deps.clock.monotonic())
        state.others = list(run.get("others", []))
        state.together = self._all_or_none(state.goal)
        state.journal = Journal.restore(checkpoint.bindings)
        state.program = checkpoint.plan
        state.loop = Loop(run["loop"])
        state.inputs = dict(run["inputs"])
        state.answer_template = run["template"]
        state.found_now = set(run["found"])
        state.lane_typed = set(run["typed"])
        state.promoted, state.replanned = run["promoted"], run["replanned"]
        state.form_planned, state.form_broken = run["form"]
        state.dry_run, state.value_seeking = run["dry_run"], run["value_seeking"]
        state.step_counter = run["step"]
        state.plan_steps, state.extracts, state.repairs = run["bound"]
        state.generation = run["generation"]
        approve(deps, state, run["approved"])
        state.answers = [Claimed(TimedValue.model_validate(dict(c["value"])), c["key"], c["field"])
                         for c in run["answers"]]
        state.constraints = checkpoint.constraints
        state.lane_steps = run["lane_steps"]
        for record in await deps.store.evidence_for_task(task.id):
            state.evidence[record.id] = record
        return state
