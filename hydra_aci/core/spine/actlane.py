"""The first visit's act lane (§15.1.8), also the step-by-step (negotiate) loop.

Why two lanes: a first visit must not be slower than a per-step agent. This lane
does the task on the settled page now, taking steps with no model call only by
fixed rule, else one choose call over at most 20 actions, widened once to 60,
then the pixel rung or the person. The compile lane reads the same settled pages
and never gets the tab. A page can only offer actions; values come from the
person's goal, and anything that commits goes through the write protocol.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from ..ports import BoundArg, ChooseReply, ChooseRequest, ElementCandidate, EventType, Option, Page, Snapshot
from ..schema import (ActionSummary, BudgetExhaustedError, CheckOutcome, Evidence, Expectation, FreshnessClass,
                      GoalRef, HumanStep, IdentityMode, KernelUnit, NodeStatus, Observation, PageState, PauseCard, PauseReason,
                      PauseState, PredicateOp, Rung, SideEffect, SourcePolicy, SourceRef, TaskState, TimedValue,
                      ValuePredicate, Verb, Verdict, WallKind, WallRecord, constants, jsonable,
                      meets_binding_threshold)
from .ask import answer_for, open_card
from .context import (approve, checkpoint, context_for, emit, identity_of, keep_evidence, origins_of,
                      page_for, site_url)
from .forms import (CHOICE_ROLES, CLICK_ROLES, TEXT_ROLES, NEXT_LABELS, actionable, commit_capability, consent_choice,
                    folded, is_secret_field, label_of, next_button, step_bindings, step_expectation, typeable)
from .interfaces import Meter, SpineConfig, SpineDeps, StallCounts
from .pauses import Pauses
from .planning import bound_run, plan_once
from .program import ProgramRunner, read_value
from .recovery import Commands, Unreachable
from .stall import describe
from .state import Abandoned, Cancelled, Pending, Result, RunState, Stalled, Stop
from .values import digest, numberless, page_digest, page_shape
from .writes import Writes

REJECTED_SUBMISSIONS = 3  # Table 25: the negotiate loop gives up after three
_ERROR_WORDS = ("invalid", "is required", "required field", "not valid", "please correct", "error")
# Pressed many times for the number they move (a quantity, a month): their result is compared exactly.
_STEPPERS = re.compile(r"[+\-−‹›«»]|(?:increase|decrease|increment|decrement)\b.*"
                       r"|(?:next|previous|prev) (?:month|year|week|day)\b.*")
_PART_OF_ADDRESS = re.compile(r"(?i)\b(?:post ?code|postal code|zip(?: code)?|plz|town|city)\b")
_URL_FIELD = re.compile(r"(?i)\b(?:url|website|web ?site|web address|home ?page|link)\b")


@dataclass
class Move:
    """One action the lane may take; its value, if any, is one of the goal's inputs."""

    kind: Literal["act", "done", "redo", "wait"]
    verb: Verb | None = None
    candidate: ElementCandidate | None = None
    input: str | None = None
    expect: Expectation | None = None
    rule: str = ""  # "" means the model chose it
    # A place on a picture that has no element of its own; used once, never journaled or learned.
    point: tuple[int, int] | None = None
    crop: bytes | None = None

    @property
    def signature(self) -> str:
        element = self.candidate.descriptor.fingerprint if self.candidate else 0
        return digest([self.kind, self.verb.value if self.verb else "", element, self.input])

    def label(self) -> str:
        if self.candidate is None or self.verb is None:
            return self.kind
        role, name = self.candidate.descriptor.role, label_of(self.candidate)[:120]
        if self.input:
            return f'{self.verb.value} goal.{self.input} into {role} "{name}"'
        return f'{self.verb.value} {role} "{name}"'


class ActLane:
    def __init__(self, deps: SpineDeps, config: SpineConfig, state: RunState, commands: Commands, writes: Writes,
                 pauses: Pauses, runner: ProgramRunner, stalls: Any) -> None:
        self.deps = deps
        self.config = config
        self.state = state
        self.commands = commands
        self.writes = writes
        self.pauses = pauses
        self.runner = runner
        self.stalls = stalls  # node id -> StallCounts
        self._observers: list[asyncio.Task[None]] = []
        self._last_request: str | None = None
        self._failed: set[str] = set()
        self._rejected = 0
        self._last_move: Move | None = None
        self._pictured = False  # the picture was said to hold the answer: read it before the page's text

    # --- the loop ------------------------------------------------------------

    async def run(self, node_id: str, meter: Meter) -> None:
        site = self.state.site
        page = None
        if site is not None:
            page = await page_for(self.deps, self.state, site, identity_of(self.state, None))
        if site is None or page is None:
            raise Abandoned("there is no page to work on")
        try:
            committed = await self._steps(node_id, meter, page)
            if not committed:
                page = await page_for(self.deps, self.state, site, identity_of(self.state, None)) or page
                await self._answer(node_id, meter, page)
        finally:
            await self._drain()

    async def _steps(self, node_id: str, meter: Meter, page: Page) -> bool:
        """Act until the model says the page answers the goal, or a commit ends the lane."""

        walls = 0
        while self.state.lane_steps < self.config.act_max_steps:
            await self._guard(meter)
            await page.settle()
            snapshot = await page.snapshot()
            if snapshot.state in (PageState.LOGIN, PageState.WALL):
                walls += 1
                await self._wall(node_id, meter, snapshot, walls)
                page = await self._signed_in(page)
                continue
            await self._compile_lane(page, snapshot)
            if await self._promote(node_id, meter) or await self._plan_form(snapshot):
                return True
            key = f"lane[{self.state.lane_steps}]"
            entry = self.state.journal.get(key)
            if entry and entry.get("kind") == "write":  # a commit, resumed or replayed: never repeated
                await self._commit(node_id, meter, page, key, None)
                return True
            move = None
            if self.state.journal.get(f"{key}#choice"):  # resumed: the person's choice, not a new call
                move = await self._ask_person_choice(node_id, meter, key,
                                                     await self._moves(snapshot, constants.SHORTLIST_WIDENED))
            elif self.state.journal.get(f"{key}#person"):
                move = await self._hand_over(node_id, meter, key)
            elif not self.state.pending:  # never act again before the last step's verdict is in
                move = await self._rule(snapshot)
            if move is None:
                move = await self._choose(node_id, meter, page, snapshot, key)
            if move.kind == "done":
                return False
            if move.kind == "redo":
                if self._last_move is not None:
                    self._failed.add(self._last_move.signature)
                self.state.lane_steps += 1
                continue
            if move.kind == "wait":  # the person did the step; read the page again
                self.state.lane_steps += 1
                continue
            if await self._perform(node_id, meter, page, snapshot, key, move):
                return True
        raise Abandoned(f"the step-by-step lane used its {self.config.act_max_steps} steps")

    async def _guard(self, meter: Meter) -> None:
        if await self.deps.kernel.state_of(KernelUnit.TASK, self.state.task.id) == TaskState.CANCELLED:
            raise Cancelled()
        if meter.remaining_seconds() <= 0:
            raise BudgetExhaustedError("the node has no wall time left", field="wall_seconds")

    # --- no-call rules ----------------------------------------------------------

    async def _rule(self, snapshot: Snapshot) -> Move | None:
        consent = consent_choice(snapshot)
        if consent is not None:
            move = Move("act", Verb.CLICK, consent, expect=Expectation(element_gone=consent.descriptor),
                        rule="consent")
            if self._safe(move):
                return move
        field_move = await self._field_for_input(snapshot)
        if field_move is not None and self._safe(field_move):
            return field_move
        button = next_button(snapshot, self.state.inputs, self.state.lane_typed)
        if button is not None:
            move = Move("act", Verb.CLICK, button, rule="next")
            if self._safe(move):
                return move
        return None

    def _safe(self, move: Move) -> bool:
        """A rule acts only on a step that commits nothing and has not already failed."""

        if move.signature in self._failed or move.candidate is None:
            return False
        return move.verb is not Verb.CLICK or not self._commits(move)

    def _commits(self, move: Move) -> bool:
        """A press that changes something. "Next" and "Continue" that are at most reversible move a
        form along (§15.1.8); the request gate still holds any change no one approved."""

        assert move.candidate is not None
        target = move.candidate.descriptor
        effect = self.deps.classifier.classify(label=target.name, role=target.role, url=target.target)
        if folded(label_of(move.candidate)) in NEXT_LABELS and effect.rank <= SideEffect.REVERSIBLE.rank:
            return False
        return effect.is_write

    async def _field_for_input(self, snapshot: Snapshot) -> Move | None:
        """An empty field that clearly matches one typed input of the goal."""

        fields = [e for e in actionable(snapshot)
                  if e.descriptor.role in TEXT_ROLES and not e.value and not is_secret_field(e)]
        if not fields:
            return None
        split = any(_PART_OF_ADDRESS.search(e.descriptor.name or "") for e in fields)
        for name in self.state.inputs:
            if name in self.state.lane_typed or not typeable(self.state.inputs[name]):
                continue
            if name == "address" and split and "," in str(self.state.inputs[name]):
                continue  # the form asks for the postcode and town apart: a whole address fits none of its fields
            if name == "url":  # the goal's own link: only a field for an address of a page takes it
                fields_for = [e for e in fields if _URL_FIELD.search(e.descriptor.name or "")]
                if not fields_for:
                    continue
                ranked = await self.deps.retriever.ground("url", fields_for, write=True)
            else:
                ranked = await self.deps.retriever.ground(name.replace("_", " "), fields, write=True)
            if not ranked:
                continue
            runner_up = ranked[1][1] if len(ranked) > 1 else 0.0
            candidate, score = ranked[0]
            if meets_binding_threshold(score, runner_up, write=True):
                return self._fill(candidate, name, rule="field")
        return None

    def _fill(self, candidate: ElementCandidate, name: str, *, rule: str = "") -> Move:
        value = str(self.state.inputs[name])
        choosing = candidate.descriptor.role in CHOICE_ROLES and folded(value) in {folded(o) for o in candidate.options}
        expect = Expectation(element=candidate.descriptor,
                             value=ValuePredicate(op=PredicateOp.EQUALS, ref=GoalRef(key=name)))
        return Move("act", Verb.CHOOSE if choosing else Verb.TYPE, candidate, input=name, expect=expect, rule=rule)

    # --- the choose call ----------------------------------------------------------

    async def _moves(self, snapshot: Snapshot, limit: int) -> list[Move]:
        """Actions over the best-matching controls; a field takes only the goal's own values."""

        query = " ".join([self.state.goal, *self.state.inputs])
        ranked = await self.deps.retriever.ground(query, actionable(snapshot))
        moves: list[Move] = []
        for candidate, _ in ranked:
            role = candidate.descriptor.role
            found: list[Move] = []
            if role in TEXT_ROLES or role in CHOICE_ROLES:
                if not is_secret_field(candidate):
                    names = sorted((n for n in self.state.inputs
                                    if n not in self.state.lane_typed and typeable(self.state.inputs[n])),
                                   key=lambda n: folded(n.replace("_", " ")) != folded(label_of(candidate)))
                    found = [self._fill(candidate, n) for n in names[:3]]
                    if role == "listbox":
                        found = [m for m in found if m.verb is Verb.CHOOSE]
            elif role in CLICK_ROLES:
                found = [Move("act", Verb.CLICK, candidate)]
            moves += [m for m in found if m.signature not in self._failed]
            if len(moves) >= limit:
                break
        return moves[:limit]

    async def _choose(self, node_id: str, meter: Meter, page: Page, snapshot: Snapshot, key: str) -> Move:
        moves = await self._moves(snapshot, constants.SHORTLIST_SIZE)
        pending = self.state.pending[0] if self.state.pending else None
        question = f"Which action comes next for the goal: {self.state.goal}"
        extra = [Option(id="done", label="finish: the page now shows what the goal asks for")]
        if pending is not None:  # the last step's verdict rides this call; its page text stays in option facts
            expected = pending.expected
            question += (" First judge the last step, described under not_done: if the page shows it did not "
                         "happen, answer not_done.")
            extra.append(Option(id="not_done", label="the last step did not happen", facts={
                "last_step": pending.goal[:300], "expected": str(expected.text or expected.exact_parts())[:300]}))
        bound_run(self.state, upcoming=1)
        meter.charge_model_call("choose", step=key)
        reply = await self._ask_model(question, moves, extra)
        if pending is not None:
            self.state.pending.remove(pending)
            verdict = Verdict.FAILED if reply.choice == "not_done" else Verdict.PASSED
            self.state.verdicts[pending.key] = verdict
            self.state.journal.record(pending.key, verdict=verdict.value)
            if reply.choice == "not_done":
                return Move("redo")
        if getattr(reply, "needs_person", False):
            if self._agent_follows() and getattr(getattr(self.state.inputs, "intent", None), "read_only", False):
                raise Stop("the step-by-step lane could not tell which to take")  # a question: look, do not ask
            return await self._ask_person_choice(node_id, meter, key, moves)
        if reply.choice == "done":
            return Move("done")
        chosen = self._picked(moves, reply)
        if chosen is not None:
            return chosen
        return await self._widen(node_id, meter, page, snapshot, key)

    async def _ask_model(self, question: str, moves: list[Move], extra: list[Option]) -> ChooseReply:
        options = tuple(Option(id=f"o{i}", label=m.label(), facts={"role": m.candidate.descriptor.role,
                               "value": m.candidate.value} if m.candidate else {})
                        for i, m in enumerate(moves, 1))
        reply = await self.deps.model.choose(ChooseRequest(
            question=question, options=(*options, *extra),
            inputs={k: jsonable(self.state.inputs[k]) for k in self.state.inputs},
            constraints=self.state.constraints))
        self.state.add_usage(reply.usage)
        return reply

    def _picked(self, moves: Sequence[Move], reply: ChooseReply) -> Move | None:
        choice = reply.choice
        if choice is None or not choice.startswith("o") or not choice[1:].isdigit():
            return None
        index = int(choice[1:]) - 1
        if not 0 <= index < len(moves):
            return None
        move = moves[index]
        if reply.expect is not None and reply.expect.exact_parts():
            move.expect = reply.expect
        return move

    async def _widen(self, node_id: str, meter: Meter, page: Page, snapshot: Snapshot, key: str) -> Move:
        """"None of these": once over the 60 best, then pixels for an image model, else the person."""

        moves = await self._moves(snapshot, constants.SHORTLIST_WIDENED)
        self._repair_call(meter)
        reply = await self._ask_model(f"A wider list. Which action comes next for: {self.state.goal}", moves,
                                      [Option(id="done", label="finish: the page now answers the goal")])
        if reply.choice == "done":
            return Move("done")
        chosen = self._picked(moves, reply)
        if chosen is not None:
            return chosen
        if self.deps.model.supports_images and self.deps.points is not None:
            seen = await self._look(meter, page)
            if seen is not None:
                return seen
        if self._agent_follows():  # the step-by-step agent looks before the person is asked
            raise Stop("the step-by-step lane found no next step")
        return await self._hand_over(node_id, meter, key)

    def _agent_follows(self) -> bool:
        return self.deps.takeover is not None and bool(getattr(self.deps.model, "supports_steps", False)) \
            and not self.state.dry_run

    async def _look(self, meter: Meter, page: Page) -> Move | None:
        """The last rung (§12.5): a crop, answered with a box number or else a point in it."""

        assert self.deps.points is not None
        look = await self.deps.points.look(page)
        if look is None:
            return None
        self._repair_call(meter)
        options = tuple(Option(id=f"o{i}", label=f"box {i}: {e.descriptor.role} {label_of(e)[:80]}")
                        for i, e in enumerate(look.boxes, 1))
        done = Option(id="done", label="finish: the picture already shows what the goal asks for; press nothing")
        seen = await self.deps.model.choose(ChooseRequest(
            question=f"The picture shows the part of the page this step concerns. Goal: {self.state.goal} If the "
                     "goal asks to press something that was not pressed yet, name its box, or answer none and give "
                     "point [x, y] of the place to press, x and y from 0 to 1000 across the picture. Choose done "
                     "only when nothing needs pressing and the picture shows the answer.",
            options=(*options, done), inputs={k: jsonable(self.state.inputs[k]) for k in self.state.inputs},
            image=look.image, constraints=self.state.constraints))
        self.state.add_usage(seen.usage)
        chosen = seen.choice
        if chosen == "done":
            self._pictured = True
            return Move("done")
        boxed = look.boxes[int(chosen[1:]) - 1] if chosen and chosen in {o.id for o in options} else None
        point = None if boxed or seen.point is None else look.point(seen.point)
        found = boxed or (await self.deps.points.element_at(page, point) if point else None)
        if found is None or is_secret_field(found):
            return None
        name = next((n for n in self.state.inputs if n not in self.state.lane_typed
                     and typeable(self.state.inputs[n])), None)
        if found.descriptor.role in TEXT_ROLES and name:
            return self._fill(found, name)
        if boxed or (found.descriptor.role in CLICK_ROLES and label_of(found)):
            return Move("act", Verb.CLICK, found, expect=seen.expect)  # the structure holds it: lifted
        return Move("act", Verb.CLICK, found, expect=seen.expect, point=point, crop=look.image)

    async def _hand_over(self, node_id: str, meter: Meter, key: str) -> Move:
        card = PauseCard(reason=PauseReason.CLARIFICATION, title="Hydra cannot find the next step",
                         site=self.state.site or "page", asked_by=self.state.options.asked_by,
                         question="Do the step in the browser and approve to let Hydra continue, "
                                  "or decline to stop.")
        pause_id = await open_card(self.pauses, self.state, f"{key}#person", node_id, card)
        answered = await answer_for(self.deps, self.config, self.pauses, self.state, meter, pause_id)
        if answered.resolution.state is PauseState.APPROVED:
            return Move("wait")
        raise Stop("you stopped the task where Hydra could not find the next step")

    async def _ask_person_choice(self, node_id: str, meter: Meter, key: str, moves: list[Move]) -> Move:
        if self._agent_follows() and not self.state.journal.get(f"{key}#choice"):
            raise Stop("the step-by-step lane could not tell which to take")  # the agent looks first
        card = PauseCard(reason=PauseReason.CLARIFICATION, title="Which one?", site=self.state.site or "page",
                         question=f"Your goal does not say which to take: {self.state.goal}"[:2000],
                         options=tuple(m.label()[:2000] for m in moves), asked_by=self.state.options.asked_by)
        pause_id = await open_card(self.pauses, self.state, f"{key}#choice", node_id, card)
        answered = await answer_for(self.deps, self.config, self.pauses, self.state, meter, pause_id)
        answer = answered.resolution.answer
        picked = (answer.values or {}).get("choice") if answer else None
        chosen = next((m for m in moves if m.label() == picked), None)
        if chosen is None:
            raise Stop("no choice was made")
        return chosen

    def _repair_call(self, meter: Meter) -> None:
        self.state.repairs += 1
        bound_run(self.state, upcoming=1)
        meter.charge_model_call("repair", site=self.state.site)

    # --- acting ---------------------------------------------------------------------

    async def _perform(self, node_id: str, meter: Meter, page: Page, snapshot: Snapshot, key: str,
                       move: Move) -> bool:
        """One act and its check; True when it was a commit, which ends the lane."""

        assert move.candidate is not None and move.verb is not None
        target = move.candidate.descriptor
        if move.point is not None:
            await self._press_picture(node_id, meter, page, snapshot, key, move)
            return False
        if move.verb is Verb.CLICK and self._commits(move):
            await self._commit(node_id, meter, page, key, move)
            return True
        value = GoalRef(key=move.input) if move.input else None
        step = HumanStep(verb=move.verb, target=target, value=value)
        if move.verb is Verb.CHOOSE:
            effect = self.deps.classifier.classify(label=target.name, role=target.role, url=target.target)
            if effect.is_write:
                await self.runner.consent(key, node_id, meter, effect, move.label(), {})
        goal_source = SourcePolicy.CALLER if self.state.options.asked_by.outside else SourcePolicy.GOAL
        args = step_bindings(value, {}, self.state.inputs, goal_source)
        expect = move.expect if move.expect is not None and move.expect.exact_parts() else step_expectation(step)
        meter.charge_step()
        if move.rule:
            self.state.lane_no_call += 1
        context = await context_for(self.deps, self.state, node_id, meter, page=page)
        done = await self.deps.executor.run_step(step, expect, args, context)
        await self.commands.record(self.state, node_id, done)
        await page.settle()
        after = await page.snapshot()
        verdict = done.verdict
        if verdict is Verdict.UNSURE and self._template_holds(move, snapshot, after):
            verdict = Verdict.PASSED
        await self._took(node_id, meter, snapshot, after, key, move, verdict, expect)
        return False

    async def _press_picture(self, node_id: str, meter: Meter, page: Page, snapshot: Snapshot, key: str,
                             move: Move) -> None:
        """Press a place on a picture, checked against what was expected before (SCH-69).

        The commit gate still holds any change the press tries to send.
        """

        points = self.deps.points
        assert points is not None and move.point is not None and move.crop is not None and move.candidate is not None
        meter.charge_step()
        expect = move.expect or Expectation()
        await points.click(page, move.point)
        await page.settle()
        verdict = (await page.check(expect)).verdict if expect.exact_parts() else Verdict.UNSURE
        after = await page.snapshot()
        now = self.deps.clock.now()
        descriptor = move.candidate.descriptor
        evidence = Evidence(
            id=self.deps.ids.new_id("ev"), node=node_id, step=self.state.next_step(), at=now, rung=Rung.L0,
            action=ActionSummary(verb="click", description="pointed at in the picture of the page"),
            observed=Observation(kind="element", element=descriptor),
            source=SourceRef(url=snapshot.url, element=descriptor.fingerprint, file=points.keep(move.crop)),
            check=CheckOutcome(post=verdict, expected=expect if expect.exact_parts() else None))
        await keep_evidence(self.deps, self.state, (evidence,))
        await self.state.tree.set(node_id, evidence=(*self.state.tree.nodes[node_id].evidence, evidence.id))
        await self._took(node_id, meter, snapshot, after, key, move, verdict, expect)

    async def _took(self, node_id: str, meter: Meter, snapshot: Snapshot, after: Snapshot, key: str, move: Move,
                    verdict: Verdict, expect: Expectation) -> None:
        """The books after one act: its verdict, the stall supervisor and rejected submissions."""

        assert move.candidate is not None and move.verb is not None
        self.state.verdicts[key] = verdict
        self._last_move = move
        await emit(self.deps, self.state, EventType.STEP, f"{move.label()}: {verdict.value}", node=node_id,
                   rule=move.rule or "choose")
        if verdict is Verdict.FAILED:
            self._failed.add(move.signature)
        elif verdict is Verdict.UNSURE:
            self.state.pending.append(Pending(key, node_id, move.label(), expect,
                                              Observation(kind="page", text=after.text[:1000]), meter))
        if move.input and verdict is not Verdict.FAILED:
            self.state.lane_typed.add(move.input)
        self.state.journal.record(key, kind="lane", stage="done", verdict=verdict.value)
        self.state.lane_steps += 1
        counts: StallCounts = self.stalls(node_id)
        action, brought, changed = self._counted(move, snapshot, after, verdict)
        counts.step(action, brought, changed=changed)
        await checkpoint(self.deps, self.state, node_id, key)
        if move.verb is Verb.CLICK and self._rejected_submission(snapshot, after, verdict):
            self._rejected += 1
            if self._rejected >= REJECTED_SUBMISSIONS:
                raise Abandoned("three submissions were rejected", loop=self.state.tree.nodes[node_id].loop)
        signs = tuple(str(s) for s in counts.signs())
        if signs:
            counts.reset()
            raise Stalled(describe(signs), loop=self.state.tree.nodes[node_id].loop, signs=signs)

    def _template_holds(self, move: Move, before: Snapshot, after: Snapshot) -> bool:
        """§13.5.11's step-kind templates, checked without a model."""

        assert move.candidate is not None
        descriptor = move.candidate.descriptor
        same = [e for e in after.elements if e.descriptor.role == descriptor.role
                and folded(e.descriptor.name) == folded(descriptor.name)]
        if move.input:
            wanted = str(self.state.inputs[move.input])
            return len(same) == 1 and folded(same[0].value) == folded(wanted)
        if move.rule == "consent":
            return not same
        if move.rule == "next":
            return before.url != after.url or _fields(before) != _fields(after)
        return False

    def _counted(self, move: Move, before: Snapshot, after: Snapshot, verdict: Verdict) -> tuple[str, str, bool]:
        """For the stall supervisor (§13.3.2): the act, what it brought, and whether the page moved.

        A press nothing confirmed that moved only numbers (a clock, "clicked 3 times") brought nothing new, and
        a control whose name carries a count is still the same control.
        """

        assert move.candidate is not None and move.verb is not None
        target = move.candidate.descriptor
        exact = verdict is Verdict.PASSED or _STEPPERS.fullmatch(folded(label_of(move.candidate))) is not None
        look = page_digest if exact else page_shape
        action = digest([move.verb.value, target.role, *map(numberless, (target.name, target.target, target.region,
                                                                        target.row_key)), move.input])
        return action, look(after), look(after) != look(before)

    def _rejected_submission(self, before: Snapshot, after: Snapshot, verdict: Verdict) -> bool:
        filled = any(e.value for e in before.elements if e.descriptor.role in TEXT_ROLES)
        if not filled:
            return False
        if after.state is PageState.ERROR:
            return True
        shown = after.text.casefold()
        return (after.url == before.url and verdict is not Verdict.PASSED
                and any(w in shown and w not in before.text.casefold() for w in _ERROR_WORDS))

    async def _commit(self, node_id: str, meter: Meter, page: Page, key: str, move: Move | None) -> None:
        """The one press that changes something: the write protocol, never the lane (§15.1.8)."""

        if self.state.together:  # step by step each press is final: all or none needs a plan
            raise Stop("all or none needs a plan, and no plan passed the check; nothing was sent")
        await self.runner.settle_pending(node_id, meter)
        if move is None:  # resumed: the write protocol finds the prepared write in the journal
            entry = self.state.journal.get(key) or {}
            capability = self.state.commands.get(str(entry.get("capability")))
            if capability is None:
                capability = await self.deps.store.get_capability(str(entry.get("capability")))
            assert capability is not None, "a paused commit keeps its command"
        else:
            assert move.candidate is not None
            target = move.candidate.descriptor
            effect = self.deps.classifier.classify(label=target.name, role=target.role, url=target.target)
            capability = commit_capability(self.state.site or "", target, effect, inputs=self.state.inputs,
                                           layout=await page.layout(), expect=move.expect, identity=page.identity)
            self.state.commands[capability.id] = capability
        goal = SourcePolicy.CALLER if self.state.options.asked_by.outside else SourcePolicy.GOAL
        args = {n: BoundArg(value=jsonable(self.state.inputs[n]), source=goal) for n in sorted(self.state.lane_typed)}
        self.state.write_origins |= origins_of(self.state, capability)
        approve(self.deps, self.state, (capability.id,))
        await self.writes.perform(self.state, key, node_id, meter, capability, args)
        self.state.lane_steps += 1

    # --- walls, compile lane, promotion, answer ----------------------------------------

    async def _wall(self, node_id: str, meter: Meter, snapshot: Snapshot, seen: int) -> None:
        kind = WallKind.SIGN_IN if snapshot.state is PageState.LOGIN else WallKind.INTERACTIVE_CHECK
        wall = WallRecord(site=self.state.site or "", kind=kind, url=snapshot.url, at=self.deps.clock.now())
        if seen > 1:
            self.state.walls.append(wall)
            raise Unreachable(wall)
        await self.commands.wall(self.state, f"lane[{self.state.lane_steps}]", node_id, meter,
                                 "the step-by-step lane", wall)

    async def _signed_in(self, page: Page) -> Page:
        """A page opened before the person signed in stays signed out: open the site again as them."""

        state = self.state
        assert state.site is not None
        signed = getattr(self.deps.browser, "signed_in", None)
        if state.options.identity is not None or signed is None or page.identity is IdentityMode.PERSON_SESSION \
                or not signed(site_url(state, state.site)):
            return page
        state.pages = {key: p for key, p in state.pages.items() if p is not page}
        await page.close()
        return await page_for(self.deps, state, state.site, identity_of(state, None)) or page

    async def _compile_lane(self, page: Page, snapshot: Snapshot) -> None:
        """Hand the settled page to the compile lane, which gets data, never the tab."""

        lane = self.deps.compile_lane
        if lane is None:
            return
        requests = await page.captured_requests(since=self._last_request)
        if requests:
            self._last_request = requests[-1].id
            self.state.requests.extend(requests)
        step = None
        last = self._last_move
        if last is not None and last.point is None and last.candidate is not None and last.verb:  # never a picture's
            step = HumanStep(verb=last.verb, target=last.candidate.descriptor,
                             value=GoalRef(key=last.input) if last.input else None)
        self._observers.append(asyncio.create_task(lane.observe(
            self.state.task.id, self.state.site or "", snapshot, requests, step)))

    async def _drain(self) -> None:
        if not self._observers:
            return
        results = await asyncio.gather(*self._observers, return_exceptions=True)
        self._observers = []
        for error in results:
            if isinstance(error, Exception):
                await emit(self.deps, self.state, EventType.REJECTED,
                           f"the compile lane failed: {type(error).__name__}")

    async def _promote(self, node_id: str, meter: Meter) -> bool:
        """Once validated commands cover the rest, one plan call finishes without pages."""

        lane = self.deps.compile_lane
        if lane is None or self.state.promoted or self.state.lane_steps == 0:
            return False
        await self._drain()
        covering = list(await lane.covering(self.state.task.id, self.state.goal, self.state.site or ""))
        if not covering:
            return False
        self.state.promoted = True
        for capability in covering:
            self.state.found_now.add(capability.id)
            self.state.commands[capability.id] = capability
            if await self.deps.store.get_capability(capability.id) is None:
                await self.deps.store.put_capability(capability)
        child, budget, outcome = await plan_once(self.deps, self.state, "finish with the compiled commands")
        if not outcome.checked.ok or outcome.checked.program is None:
            if child != self.state.root:
                await self.state.tree.finish(child, NodeStatus.PARTIAL, detail="the promotion plan did not pass")
            return False
        program = outcome.checked.program
        self.state.program = program
        self.state.generation += 1
        self.state.inputs = outcome.inputs or self.state.inputs
        await self.runner.load(program)
        await self.runner.run(child, budget, program)
        if child != self.state.root:
            await self.state.tree.finish(child, NodeStatus.DONE)
        return True

    async def _plan_form(self, snapshot: Snapshot) -> bool:
        """A write whose form is in view gets one program up to the commit (§15.1.8), not a call per field.

        The commit in that program still goes through the write protocol.
        """

        state = self.state
        if state.form_planned or state.pending or not self.deps.classifier.classify(label=state.goal).is_write:
            return False
        fields = [e for e in actionable(snapshot) if e.descriptor.role in TEXT_ROLES or e.descriptor.role in CHOICE_ROLES]
        presses = [e for e in actionable(snapshot) if e.descriptor.role in ("button", "link")]
        commits = [e for e in presses if self.deps.classifier.classify(
            label=e.descriptor.name, role=e.descriptor.role, url=e.descriptor.target).is_write]
        if len(fields) < 2 or len(commits) != 1:
            return False
        state.form_planned = True
        summary = "form: " + "; ".join(f'{e.descriptor.role} "{label_of(e)[:80]}"' for e in (*fields, *presses)[:30])
        child, budget, outcome = await plan_once(self.deps, state, "fill the form up to the commit", summary)
        program = outcome.checked.program
        if not outcome.checked.ok or program is None or outcome.checked.question:
            if child != state.root:
                await state.tree.finish(child, NodeStatus.PARTIAL, detail="no program for this form")
            return False  # step by step instead
        state.program = program
        state.generation += 1
        state.inputs = outcome.inputs or state.inputs
        await self.runner.load(program)
        await self.runner.run(child, budget, program)
        if child != state.root:
            await state.tree.finish(child, NodeStatus.DONE)
        return True

    async def _answer(self, node_id: str, meter: Meter, page: Page) -> None:
        if self.state.writes or self.deps.extractor is None:
            if not self.state.writes:
                self.state.dropped.append("the answer could not be read: no extractor is configured")
            return
        await page.settle()
        snapshot = await page.snapshot()
        result = await self._read_picture(node_id, meter, page, snapshot) if self._pictured else Result()
        if result.empty:
            self.state.extracts += 1
            bound_run(self.state)
            meter.charge_model_call("extract")
            wanted = {"type": "string", "description": self.state.goal[:500]}  # else it answers with any text
            value = await self.deps.extractor.extract(snapshot.text[:20_000], wanted, name="answer")
            result = await read_value(self.deps, self.state, node_id, "answer", value, snapshot)
        if result.empty and not self._pictured:
            result = await self._read_picture(node_id, meter, page, snapshot)
        if not result.empty:
            self.state.env["answer"] = result
            self.state.answer_template = "{answer.value}"

    async def _read_picture(self, node_id: str, meter: Meter, page: Page, snapshot: Snapshot) -> Result:
        """A value only pixels show (§12.5): read by the quarantined extractor, kept with its crop, never verified."""

        points = self.deps.points
        read = getattr(self.deps.extractor, "extract_image", None)
        if not self.deps.model.supports_images or points is None or read is None:
            return Result()
        look = await points.look(page)
        if look is None:
            return Result()
        self.state.extracts += 1
        bound_run(self.state)
        meter.charge_model_call("extract")
        value = await read(look.image, {"type": "string"}, name=self.state.goal)
        if value is None or not str(value).strip():
            return Result()
        if " ".join(str(value).split()).casefold() in " ".join(snapshot.text.split()).casefold():
            return await read_value(self.deps, self.state, node_id, "answer", value, snapshot)  # structure holds it
        now = self.deps.clock.now()
        evidence = Evidence(
            id=self.deps.ids.new_id("ev"), node=node_id, step=self.state.next_step(), at=now, read_at=now,
            class_=FreshnessClass.PRICE, rung=Rung.L0,
            action=ActionSummary(verb="read", description="read from the picture of the page"),
            observed=Observation(kind="value", value=jsonable(value)),
            source=SourceRef(url=snapshot.url, file=points.keep(look.image)))
        await keep_evidence(self.deps, self.state, (evidence,))
        await self.state.tree.set(node_id, evidence=(*self.state.tree.nodes[node_id].evidence, evidence.id))
        self.state.dropped = [d for d in self.state.dropped if d != "answer: the page does not show it"]
        self.state.pixel_reads.append("answer")
        return Result(values={"value": TimedValue(name="answer", value=jsonable(value), class_=FreshnessClass.PRICE,
                                                  read_at=now, evidence=evidence.id)})


def _fields(snapshot: Snapshot) -> list[tuple[str, str]]:
    return [(e.descriptor.role, e.descriptor.name or "") for e in snapshot.elements
            if e.descriptor.role in TEXT_ROLES or e.descriptor.role in CHOICE_ROLES]
