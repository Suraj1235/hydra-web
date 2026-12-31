"""Run one command and handle surprise (§13.2 call-back, §14.10, §15.4.4).

Why: the model is called again only when a failed step's ladder ends in a call
(the unknown class, or a re-plan). A rate limit waits and retries, a wall goes
to the person or ends the node, and a repair is one call over the page's own
candidates, checked by the command's own postcondition before anything else.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from ..ports import (ActRequest, BoundArg, ElementCandidate, EventType, Option, Page, RepairRequest,
                     StepResult, ValueProvenance)
from ..schema import (AccountRef, Capability, Expectation, FailureClass, GoalRef, HumanStep, KernelUnit, NodeStatus,
                      Observation, Outcome, PauseCard, PauseReason, SourcePolicy, TaskState, VarRef,
                      Verb, Verdict, WallKind, WallRecord, constants)
from .ask import answer_for, open_card
from .context import context_for, emit, identity_of, keep_evidence, origins_of, page_for, site_url
from .forms import step_bindings
from .interfaces import Meter, RepairPlanLike, RepairReader, SpineConfig, SpineDeps
from .pauses import Pauses
from .planning import bound_run
from .state import Cancelled, RunState
from .values import Result, Unbound

REPAIR_CANDIDATES = 10
REPAIR_OPS = 2


@dataclass
class CommandOutcome:
    verdict: Verdict
    result: Result
    failure: FailureClass | None = None
    detail: str = ""


@dataclass(frozen=True)
class _Step:
    verb: Verb
    target: str | None = None
    value: GoalRef | VarRef | None = None


@dataclass(frozen=True)
class _Plan:
    steps: tuple[_Step, ...] = ()
    question: str | None = None


_LINE = re.compile(r'^(click|read|type|choose|scroll|wait|back)(?:\s+(\S+))?(?:\s+(goal\.\w+))?$')


def read_repair(text: str, candidates: Sequence[str]) -> _Plan:
    """The smallest strict reader of a repair reply; the wiring passes ``plan.parse_repair``."""

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) == 1 and lines[0].startswith("pause "):
        question = lines[0].partition('"')[2].rstrip('"')
        if question:
            return _Plan(question=question)
    steps: list[_Step] = []
    for line in lines:
        match = _LINE.match(line)
        if not match or len(steps) >= REPAIR_OPS:
            raise ValueError(f"not a repair operation: {line!r}")
        verb, target, value = Verb(match.group(1)), match.group(2), match.group(3)
        needs_target = verb in (Verb.CLICK, Verb.READ, Verb.TYPE, Verb.CHOOSE)
        if needs_target != (target is not None) or (target is not None and target not in candidates):
            raise ValueError(f"not a candidate: {line!r}")
        if (verb in (Verb.TYPE, Verb.CHOOSE)) != (value is not None):
            raise ValueError(f"a value comes from goal.<name>: {line!r}")
        steps.append(_Step(verb, target, GoalRef(key=value[5:]) if value else None))
    if not steps:
        raise ValueError("no operation")
    return _Plan(tuple(steps))


class Commands:
    def __init__(self, deps: SpineDeps, config: SpineConfig, pauses: Pauses) -> None:
        self.deps = deps
        self.config = config
        self.pauses = pauses

    def slot(self, state: RunState, site: str) -> asyncio.Semaphore:
        return state.site_slots.setdefault(site, asyncio.Semaphore(self.config.parallel_reads_per_site))

    def refusal(self, state: RunState, capability: Capability) -> str | None:
        now = self.deps.clock.now()
        if capability.validation.is_retired(now) or capability.availability.value in ("retired", "unavailable"):
            return f"{capability.name} is retired or unavailable"
        if capability.side_effect.is_write:
            return f"{capability.name} is a write and goes through the write protocol"
        return None

    async def run(self, state: RunState, key: str, node_id: str, meter: Meter, capability: Capability,
                  args: Mapping[str, BoundArg]) -> CommandOutcome:
        """One read command, with rate limits and walls handled; no repair here."""

        refusal = self.refusal(state, capability)
        if refusal:
            return CommandOutcome(Verdict.FAILED, Result(capability=capability.id), detail=refusal)
        origins = origins_of(state, capability)
        await self._check_policy(state, key, node_id, meter, capability, args, origins)
        meter.charge_step()
        await self._note_writer(state, capability)
        attempt = 0
        while True:
            await self._not_cancelled(state)
            context = await context_for(self.deps, state, node_id, meter, capability)
            async with self.slot(state, capability.site):
                try:
                    step = await asyncio.wait_for(self.deps.executor.run(capability, args, context),
                                                  timeout=max(0.001, meter.remaining_seconds()))
                except TimeoutError:
                    return CommandOutcome(Verdict.FAILED, Result(capability=capability.id),
                                          detail=f"{capability.name} did not finish within the node's time")
            await self.record(state, node_id, step)
            wall = step.wall
            if wall is not None and wall.passed_by is None:
                if wall.kind is WallKind.RATE_LIMIT or wall.retry_after is not None:
                    attempt += 1
                    if await self._rate_limited(state, node_id, meter, capability, wall, attempt):
                        continue
                else:
                    await self.wall(state, key, node_id, meter, capability.name, wall)
                    attempt += 1
                    if attempt <= 1:
                        continue  # the person passed it: run the step once more
            break
        result = Result(values=dict(step.values), rows=[dict(r) for r in step.rows], capability=capability.id,
                        args=dict(args), data=step.data)
        if self.deps.learner is not None and step.wall is None:
            if step.verdict is Verdict.PASSED:
                await self.deps.learner.record_outcome(capability.id, Outcome.VERIFIED)
            elif step.verdict is Verdict.FAILED and step.failure not in (FailureClass.GOAL_UNMET,
                                                                       FailureClass.WALL_OR_RATE_LIMIT):
                await self.deps.learner.record_outcome(capability.id, Outcome.FAILED)
        return CommandOutcome(step.verdict, result, step.failure, step.detail)

    async def record(self, state: RunState, node_id: str, step: StepResult) -> None:
        await keep_evidence(self.deps, state, step.evidence)
        state.request_count += max(1, len(step.requests))
        state.requests.extend(step.requests)
        if step.evidence:
            seen = state.tree.nodes[node_id].evidence
            fresh = tuple(e.id for e in step.evidence if e.id not in seen)
            await state.tree.set(node_id, evidence=(*seen, *fresh))

    async def _note_writer(self, state: RunState, capability: Capability) -> None:
        """Reads go on while another task writes the account; the answer says so (SPN-97)."""

        if self.deps.leases is None:
            return
        account = AccountRef(site=capability.site, identity=identity_of(state, capability),
                             account_id=self.config.account_id)
        holder = await self.deps.leases.holder(account)
        if holder is not None and holder.task != state.task.id:
            state.written_by_others.add(capability.site)

    async def _not_cancelled(self, state: RunState) -> None:
        if await self.deps.kernel.state_of(KernelUnit.TASK, state.task.id) == TaskState.CANCELLED:
            raise Cancelled()

    async def _check_policy(self, state: RunState, key: str, node_id: str, meter: Meter, capability: Capability,
                            args: Mapping[str, BoundArg], origins: frozenset[str]) -> None:
        decision = self.deps.policy.check_act(ActRequest(
            task_id=state.task.id, side_effect=capability.side_effect, target_origin=sorted(origins)[0],
            asked_by=state.options.asked_by, capability_id=capability.id,
            values=tuple(ValueProvenance(n, a.source, a.evidence) for n, a in args.items()),
            read_origins=frozenset(state.read_origins), write_origins=frozenset(state.write_origins)))
        if decision.outcome == "allow":
            return
        if decision.outcome == "refuse":
            raise PermissionError(f"refused: {decision.reason}")
        card = PauseCard(reason=decision.pause or PauseReason.CLARIFICATION, title="Allow this step?",
                         site=capability.site, action=capability.name, question=decision.reason,
                         asked_by=state.options.asked_by, capability=capability.id)
        pause_id = await open_card(self.pauses, state, f"{key}#policy", node_id, card)
        answered = await answer_for(self.deps, self.config, self.pauses, state, meter, pause_id)
        if answered.resolution.state.value != "approved":
            raise PermissionError("you declined this step")

    # --- rate limits and walls -----------------------------------------------

    async def _rate_limited(self, state: RunState, node_id: str, meter: Meter, capability: Capability,
                            wall: WallRecord, attempt: int) -> bool:
        """Wait and retry up to three times within the silent caps (A7); else report when."""

        now = self.deps.clock.now()
        if wall.retry_after is not None:
            delay = max(0.0, (wall.retry_after - now).total_seconds())
        else:
            delay = constants.RATE_RETRY_DEFAULT_S * constants.RATE_RETRY_FACTOR ** (attempt - 1)
        if self.deps.limiter is not None:
            self.deps.limiter.penalize(capability.site, identity_of(state, capability), delay)
        cap = (constants.RATE_SILENT_WAIT_ATTENDED_S if state.attended
               else constants.RATE_SILENT_WAIT_UNATTENDED_S)
        if attempt > constants.RATE_RETRY_TRIES or delay > cap:
            state.rate_limited_until = now + timedelta(seconds=delay)
            state.walls.append(wall)
            await emit(self.deps, state, EventType.WALL, f"{capability.site} asked to wait {delay:.0f}s; stopping here",
                       node=node_id)
            return False
        await emit(self.deps, state, EventType.WAIT, f"{capability.site} asked to slow down; waiting {delay:.0f}s",
                   node=node_id)
        waiting = state.tree.nodes[node_id].status is NodeStatus.RUNNING
        if waiting:
            await state.tree.move(node_id, "wait")
        meter.hold("rate")
        try:
            await self.deps.clock.sleep(delay)
        finally:
            meter.unhold("rate")
            if waiting:
                await state.tree.move(node_id, "resume")
        return True

    async def wall(self, state: RunState, key: str, node_id: str, meter: Meter, action: str,
                   wall: WallRecord) -> None:
        """A sign-in or a human check goes to the person; anything else ends the step."""

        state.walls.append(wall)
        await emit(self.deps, state, EventType.WALL, f"{wall.kind.value} at {wall.site}", node=node_id)
        if wall.kind not in (WallKind.SIGN_IN, WallKind.INTERACTIVE_CHECK) or not wall.honest_route:
            raise Unreachable(wall)
        if wall.kind is WallKind.INTERACTIVE_CHECK and self.deps.waiter is not None and wall.url \
                and await self.deps.waiter.wait_out(wall.url):  # it cleared itself, as for any visitor
            state.walls.remove(wall)
            await emit(self.deps, state, EventType.STEP, f"waited out the check at {wall.site}", node=node_id)
            await self._reload_pages(state, wall.site)
            return
        signing_in = wall.kind is WallKind.SIGN_IN
        if signing_in and self.deps.waiter is not None and wall.url:
            await self.deps.waiter.wait_out(wall.url)  # the sign-in page may sit behind the site's own check
        card = PauseCard(
            reason=PauseReason.AUTHENTICATION if signing_in else PauseReason.HUMAN_CHECK,
            title=f"Sign in to {wall.site}" if signing_in else f"{wall.site} asks you to show you are a person",
            site=wall.site, action=action, sign_in_url=wall.url, asked_by=state.options.asked_by)
        pause_id = await open_card(self.pauses, state, f"{key}#wall", node_id, card)
        answered = await answer_for(self.deps, self.config, self.pauses, state, meter, pause_id)
        if answered.resolution.state.value != "approved":
            raise Unreachable(wall)
        await self._reload_pages(state, wall.site)

    async def _reload_pages(self, state: RunState, site: str) -> None:
        """Pages opened before a wall was passed still show it: each loads its address again.

        Reloaded, not closed: the step-by-step lane still holds the page it was acting on.
        """

        for key, page in list(state.pages.items()):
            if key[0] == site:
                await page.goto(site_url(state, site))

    # --- repair --------------------------------------------------------------

    async def _ask_repair(self, state: RunState, node_id: str, meter: Meter, site: str, goal: str,
                          expected: Expectation, observed: str, failure: FailureClass | None
                          ) -> tuple[RepairPlanLike, dict[str, ElementCandidate], Page] | None:
        """One repair call over the page's own candidates; None when there is nothing to offer."""

        page = await page_for(self.deps, state, site, identity_of(state, None))
        if page is None:
            return None
        snapshot = await page.snapshot()
        ranked = await self.deps.retriever.ground(goal, snapshot.elements)
        candidates = [e for e, _ in ranked if e.visible and e.enabled][:REPAIR_CANDIDATES]
        if not candidates:
            return None
        options = tuple(Option(id=f"c{i}", label=f"{e.descriptor.role} \"{e.descriptor.name or ''}\"",
                               facts={"role": e.descriptor.role}) for i, e in enumerate(candidates, 1))
        state.repairs += 1
        bound_run(state)
        meter.charge_model_call("repair", site=site)
        reply = await self.deps.model.repair(RepairRequest(
            node_goal=goal, expected=expected,
            observed=Observation(kind="page", page_state=snapshot.state, value=observed or None),
            candidates=options, constraints=state.constraints, failure=failure))
        state.add_usage(reply.usage)
        await emit(self.deps, state, EventType.REPAIR, f"repairing on {site}", node=node_id)
        reader: RepairReader = self.deps.repair_reader or read_repair
        try:
            plan = reader(reply.program, [o.id for o in options])
        except ValueError:
            plan = _Plan(question="the repair was not understood")
        return plan, {o.id: e for o, e in zip(options, candidates, strict=True)}, page

    async def _apply(self, state: RunState, node_id: str, meter: Meter, plan: RepairPlanLike,
                     by_id: Mapping[str, ElementCandidate], page: Page, expect: Expectation
                     ) -> StepResult | str:
        """Run a repair's operations (the last against ``expect``), or why they may not run."""

        ops = list(plan.steps)[:REPAIR_OPS]
        done: StepResult | str = "the repair had no operation"
        for index, op in enumerate(ops):
            target = by_id[op.target].descriptor if op.target else None
            step_args: dict[str, BoundArg] = {}
            value = op.value
            if value is not None:
                try:
                    step_args = step_bindings(value, state.env, state.inputs,
                                              SourcePolicy.CALLER if state.options.asked_by.outside
                                              else SourcePolicy.GOAL)
                except Unbound:
                    return "the repair named a value that is not there"
            if op.verb is Verb.CLICK and target is not None and self.deps.classifier.classify(
                    label=target.name, role=target.role, url=target.target).is_write:
                return "a repair may not press a control that changes something"
            human = HumanStep(verb=op.verb, target=target, value=value)
            context = await context_for(self.deps, state, node_id, meter, page=page)
            done = await self.deps.executor.run_step(
                human, expect if index == len(ops) - 1 else Expectation(), step_args, context)
            await self.record(state, node_id, done)
        return done

    async def repair(self, state: RunState, key: str, node_id: str, meter: Meter, capability: Capability,
                     args: Mapping[str, BoundArg], outcome: CommandOutcome) -> CommandOutcome | None:
        """One repair call, then the command again, checked by its own postcondition.

        None means there was nothing to repair with. A repair never commits: a step
        the classifier calls a write is refused.
        """

        expected = capability.expected if capability.expected.exact_parts() else Expectation(text="the step succeeds")
        asked = await self._ask_repair(state, node_id, meter, capability.site,
                                       f"{state.tree.nodes[node_id].goal} ({capability.name})", expected,
                                       outcome.detail, outcome.failure)
        if asked is None:
            return None
        plan, by_id, page = asked
        applied = plan.question or await self._apply(state, node_id, meter, plan, by_id, page, Expectation())
        if isinstance(applied, str):
            return CommandOutcome(Verdict.FAILED, Result(capability=capability.id), outcome.failure, applied)
        again = await self.run(state, key, node_id, meter, capability, args)
        if again.verdict is Verdict.PASSED and self.deps.learner is not None:
            await self.deps.learner.record_outcome(capability.id, Outcome.VERIFIED_AFTER_REPAIR)
        return again

    async def repair_step(self, state: RunState, node_id: str, meter: Meter, expect: Expectation,
                          failed: StepResult) -> StepResult | None:
        """A planned page step that failed: one repair call, checked by the step's own expectation."""

        if state.site is None:
            return None
        asked = await self._ask_repair(state, node_id, meter, state.site, state.tree.nodes[node_id].goal, expect,
                                       failed.detail, failed.failure)
        if asked is None:
            return None
        plan, by_id, page = asked
        if plan.question:
            return None
        applied = await self._apply(state, node_id, meter, plan, by_id, page, expect)
        return None if isinstance(applied, str) else applied


class Unreachable(Exception):
    """A wall with no honest route left for this step."""

    def __init__(self, wall: WallRecord) -> None:
        super().__init__(f"{wall.kind.value} at {wall.site}")
        self.wall = wall
