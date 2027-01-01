"""Run a task over admitted tools as one checked program (plan/script.py), outside the web loops.

Why here: it joins the program language to the spine's reads, writes and cards, as ``stepper`` joins the
step-by-step agent to them. The rules it keeps:

* the program is written from the person's words before any tool runs; only its calls can happen;
* a destination is the person's word, a typed field of a record, or written in a source their words name;
* every write that takes a value from a tool's output is shown on a card with where each came from;
* free text is read only by quarantined calls that have no tools.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from .model.extractor import DATA_MAX_CHARS, QuarantinedExtractor
from .model.prompts import CallKind, answer_prompt, compose_prompt
from .model.providers import BaseProvider, ModelError
from .plan.script import (Box, Interpreter, Read, ScriptError, Sources, Tag, TooLong, calls_tools, deep,
                          from_tool, is_destination, json_type, leaves, plain, unwrap, wrap)
from .plan.toolplan import ToolPlan, ToolPlanner
from .ports import BoundArg, EventType
from .safety.vault import HANDLE_PREFIX
from .schema import (ActionSummary, Capability, Evidence, Observation, Param, PauseReason, Rung, SourcePolicy,
                     SourceRef, Verdict, WriteState, jsonable, schema_errors)
from .spine.context import approve, emit, keep_evidence, origins_of
from .spine.planning import bound_run
from .spine.recovery import Unreachable
from .spine.state import Stop

if TYPE_CHECKING:
    from .spine.spine import Spine
    from .spine.state import RunState

__all__ = ["run_tools"]

logger = logging.getLogger("hydra_aci.core.toolrun")

MAX_CALLS = 200
MAX_WRITES = 40
MAX_QUARANTINE = 40
_ENTRY = "program"


async def run_tools(spine: Spine, state: RunState) -> bool:
    """Do the task by one tool program. False when this run is not one for it (nothing was done then)."""

    deps = spine.deps
    model = deps.model
    saved = state.journal.get(_ENTRY)
    if saved is None and (not isinstance(model, BaseProvider) or not getattr(model, "supports_programs", False)
                          or state.target or state.site or state.program is not None or state.together
                          or state.options.asked_by.outside or state.journal.get("admit") is not None
                          or state.replaying is not None):
        return False
    assert isinstance(model, BaseProvider)
    planner = ToolPlanner(model, deps.store, deps.retriever)
    capabilities = await planner.capabilities(state.goal)
    if not capabilities:
        return False
    today = deps.clock.now().astimezone().date()
    stated = getattr(deps.inputs(state.goal), "today", None) if deps.inputs is not None else None
    today = stated if isinstance(stated, date) else today
    if saved is not None:
        plan = planner.rebuild(capabilities, str(saved["source"]))
    else:
        found, calls, usage, rejections = await planner.plan(state.goal, capabilities, today)
        state.add_usage(usage)
        state.repairs += min(len(rejections), calls - 1)
        for number in range(calls):  # the second look at a passing program is not a retry of the plan
            state.meter.charge_model_call("plan" if number <= len(rejections) else "write")
        for why in rejections:
            await emit(deps, state, EventType.REJECTED, "the tool program did not pass the check", node=state.root,
                       findings=[why])
        if found is None:
            return False
        plan = found
        state.journal.record(_ENTRY, kind=_ENTRY, source=plan.source)
    await emit(deps, state, EventType.RUN_STARTED, goal=state.goal)
    await emit(deps, state, EventType.PLAN, "planned one tool program", node=state.root, program=plan.source[:4000])
    await ToolRun(spine, state, plan, model, today).run()
    return True


@dataclass
class _Step:
    number: int
    key: str


class ToolRun:
    """The program's host: its tool calls go through the spine, its free text through quarantine."""

    def __init__(self, spine: Spine, state: RunState, plan: ToolPlan, model: BaseProvider, today: date) -> None:
        self.deps = spine.deps
        self.commands = spine.commands
        self.writes = spine.writes
        self.state = state
        self.plan = plan
        self.model = model
        self.today = today
        self.extractor = QuarantinedExtractor(model)
        self.sources = Sources(state.goal)
        self.calls = 0
        self.written = 0
        self.asked = 0
        self.data: list[str] = []  # what was read, for the answer
        self.actions: list[str] = []
        self.refused: list[str] = []
        self.plan_evidence = ""

    async def run(self) -> None:
        state = self.state
        for capability in self.plan.tools.values():
            state.commands[capability.id] = capability
            origins = origins_of(state, capability)
            (state.write_origins if capability.side_effect.is_write else state.read_origins).update(origins)
            approve(self.deps, state, (capability.id,))
        state.plan_steps += max(1, len(self.plan.tools))
        bound_run(state)
        interpreter = Interpreter(self.plan.specs, self, self.today)
        try:
            outcome = await interpreter.run(self.plan.source)
        except TooLong as error:
            raise Stop(str(error)) from None
        except RecursionError:
            raise Stop("the program is nested too deeply") from None
        for why in outcome.failed:
            await emit(self.deps, state, EventType.STEP, f"a step could not be carried out: {why}", node=state.root)
        answer = outcome.answer if outcome.answer is not None else (
            outcome.printed[-1] if outcome.printed else None)
        text = "" if answer is None or answer.v is None else str(plain(answer))
        state.dropped += [w[:500] for w in [*self.refused, *outcome.failed]]
        # A question is answered from what was read: the program could not see the data when it chose how to
        # work the answer out. After changes, its own words stand unless something went wrong.
        asked = not any(self.plan.specs[name].write for name in calls_tools(self.plan.source, self.plan.specs))
        if asked or not text.strip() or outcome.failed or "None" in text:
            composed = await self._answer(outcome.failed, draft=text.strip()[:4000])
            text = composed or text
        if self.refused:
            text = f"{text}\n" + "\n".join(f"Not done: {r}" for r in self.refused)
        state.composed = text.strip()

    # --- the host ----------------------------------------------------------------

    async def call(self, name: str, args: Mapping[str, Box]) -> Box:
        self.calls += 1
        if self.calls > MAX_CALLS:
            raise TooLong("the program made too many calls")
        capability = self.plan.tools[name]
        step = _Step(self.calls, f"tool[{self.calls}]")
        params = self.plan.params[name]
        write = capability.side_effect.is_write
        values: dict[str, tuple[Param, Any, Box]] = {}
        for alias, box in args.items():
            param = params.get(alias)
            if param is None:
                raise ScriptError(f"{name} has no argument {alias}")
            value = _fitted(param, plain(box))
            if value is None:
                continue
            values[alias] = (param, value, box)
        described = f"{name}({', '.join(f'{a}={json.dumps(v, default=str)[:80]}' for a, (_, v, _) in values.items())})"
        missing = sorted(a for a, p in params.items() if p.required and a not in values)
        if missing:
            return self._refuse(write, f"{name} was not run: no value was found for {', '.join(missing)}")
        for alias, (param, value, box) in values.items():
            typed = param.ty.get("format") == "password"
            handle = isinstance(value, str) and value.startswith(HANDLE_PREFIX)
            if typed and not (handle and value in self.state.goal and not deep(box).reads):
                return self._refuse(write, f"{name} was not run: {alias} takes only the password typed in the task")
            if not typed and HANDLE_PREFIX in json.dumps(value, default=str):
                return self._refuse(write, f"{name} was not run: a password is never passed as {alias}")
            if is_destination(alias, write=write):
                problem = self.sources.problem(Box(box.v, deep(box)))
                if problem is not None:
                    return self._refuse(write, f"{described} was not run: {problem}")
            errors = schema_errors(param.ty, value) if param.ty else []
            if errors:
                return self._refuse(write, f"{described} was not run: {alias} {errors[0]}"[:400])
        bound = {param.name: await self._bound(value, box) for param, value, box in values.values()}
        if not write:
            return await self._read(step, capability, bound, args, described)
        return await self._write(step, capability, bound, values, described)

    def _refuse(self, write: bool, why: str) -> Box:
        self.refused.append(why[:400])
        return wrap({"status": "failed", "error": why}) if write else Box(None)

    async def _bound(self, value: Any, box: Box) -> BoundArg:
        if isinstance(value, str) and value.startswith(HANDLE_PREFIX):  # the secret itself stays in the vault
            return BoundArg(value=None, source=SourcePolicy.GOAL, handle=value, evidence=await self._from_plan(),
                            planned=True)
        tag = deep(box)
        if not tag.reads:
            source = SourcePolicy.GOAL if not tag.text and self.sources.stated(value) else SourcePolicy.MODEL_CHOICE
            return BoundArg(value=value, source=source, evidence=await self._from_plan(), planned=True)
        first = self.sources.reads.get(min(tag.reads))
        source = SourcePolicy.MODEL_CHOICE if tag.text else SourcePolicy.PAGE_OPTION
        return BoundArg(value=value, source=source, evidence=first.evidence if first else await self._from_plan(),
                        planned=True)

    async def _from_plan(self) -> str:
        if not self.plan_evidence:
            now = self.deps.clock.now()
            record = Evidence(id=self.deps.ids.new_id("ev"), node=self.state.root, step=self.state.next_step(), at=now,
                              read_at=now, rung=Rung.L1,
                              action=ActionSummary(verb="read", description="a value the plan itself sets"),
                              observed=Observation(kind="value", value={"goal": self.state.goal[:2000]}),
                              source=SourceRef())
            await keep_evidence(self.deps, self.state, (record,))
            self.plan_evidence = record.id
        return self.plan_evidence

    async def _read(self, step: _Step, capability: Capability, bound: Mapping[str, BoundArg], args: Mapping[str, Box],
                    described: str) -> Box:
        state = self.state
        entry = state.journal.get(step.key)
        if entry and entry.get("stage") == "done":
            data, evidence = entry.get("data"), str(entry.get("evidence") or "")
        else:
            try:
                outcome = await self.commands.run(state, step.key, state.root, state.meter, capability, bound)
            except (Unreachable, PermissionError) as blocked:
                self.refused.append(f"{described}: {blocked}"[:400])
                return Box(None)
            if outcome.verdict is Verdict.FAILED:
                why = outcome.detail or "failed"
                self.data.append(f"{described} failed: {why[:300]}")
                state.journal.record(step.key, kind="call", stage="done", data=None)
                return Box(None)
            data = jsonable(outcome.result.data)
            evidence = next((v.evidence for v in outcome.result.timed()), "")
            state.verdicts[step.key] = outcome.verdict
            state.journal.record(step.key, kind="call", stage="done", data=data, evidence=evidence,
                                 capability=capability.id)
        shown = unwrap(data)
        self.sources.reads[step.number] = Read(described, self.sources.names(args), "\n".join(leaves(shown)),
                                               evidence)
        self.data.append(f"{described} returned {json.dumps(shown, ensure_ascii=False, default=str)}")
        return from_tool(data, step.number)

    async def _write(self, step: _Step, capability: Capability, bound: Mapping[str, BoundArg],
                     values: Mapping[str, tuple[Param, Any, Box]], described: str) -> Box:
        state = self.state
        self.written += 1
        if self.written > MAX_WRITES:
            raise TooLong("the program made too many changes")
        notes = [(f"{alias} from", self.sources.describe(deep(box))) for alias, (_, _, box) in values.items()
                 if deep(box).reads]
        if notes or any(a.source is SourcePolicy.MODEL_CHOICE for a in bound.values()):
            state.card_notes[step.key] = notes
            state.required_pause[step.key] = PauseReason.UNVALIDATED_ACT  # shown with where each value came from
        done = await self.writes.perform(state, step.key, state.root, state.meter, capability, bound)
        # The server took it: a tool's write is often unconfirmed only because nothing reads it back.
        ok = done.state in (WriteState.CONFIRMED, WriteState.UNCONFIRMED)
        self.actions.append(f"{described}: {'done' if ok else done.state.value}"
                            + ("" if done.state is WriteState.CONFIRMED else f" ({done.detail[:200]})"))
        if ok:
            return wrap({"status": "done"})
        return wrap({"status": "failed", "error": done.detail[:300]})

    def _charge(self, kind: str) -> None:
        self.asked += 1
        if self.asked > MAX_QUARANTINE:
            raise TooLong("the program read too much free text")
        self.state.extracts += 1
        bound_run(self.state)
        self.state.meter.charge_model_call(kind)  # type: ignore[arg-type]

    async def extract(self, question: str, data: Box, kind: Any) -> Box:
        raw = plain(data)
        tag = deep(data)
        if raw is None or raw == "" or raw == []:
            return Box([], tag) if isinstance(kind, list) or str(kind).startswith("list") else Box(None, tag)
        schema = json_type(kind)
        key = f"quarantine[{self.asked + 1}]"
        entry = self.state.journal.get(key)
        self._charge("extract")
        if entry and entry.get("stage") == "done":
            value = entry.get("data")
        else:
            value, usage = await self.extractor.read(question, _packed(raw), schema)
            self.state.add_usage(usage)
            self.state.journal.record(key, kind="extract", stage="done", data=value)
        if value is None and schema.get("type") == "array":
            value = []
        return _traced(value, data, Tag(tag.reads, True))

    async def write(self, instruction: str, data: Box) -> Box:
        key = f"quarantine[{self.asked + 1}]"
        entry = self.state.journal.get(key)
        self._charge("write")
        if entry and entry.get("stage") == "done":
            text = str(entry.get("data") or "")
        else:
            text = await self._say(compose_prompt(instruction, _packed(plain(data))))
            self.state.journal.record(key, kind="extract", stage="done", data=text)
        if not text:
            raise ScriptError("the text could not be written")
        return Box(text, Tag(deep(data).reads, True))

    async def _say(self, prompt: Any) -> str:
        try:
            reply = await self.model.complete(prompt, max_tokens=self.model.max_tokens[CallKind.WRITE])
        except ModelError as error:
            self.state.add_usage(error.usage)
            logger.warning("writing failed: %s", error)
            return ""
        self.state.add_usage(reply.usage)
        return reply.text.strip()

    async def _answer(self, failed: list[str], *, draft: str = "") -> str:
        """The answer from what was read and done: for a question, or when the program gave none or a step
        failed."""

        if not self.data and not self.actions:
            return ""
        self._charge("write")
        log = "\n".join([*self.actions, *self.refused, *(f"not carried out: {f}" for f in failed)]) or "none"
        return await self._say(answer_prompt(self.state.goal, "\n".join(self.data)[:DATA_MAX_CHARS], log,
                                             today=self.today, draft=draft))


def _packed(value: Any) -> str:
    return (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))[:DATA_MAX_CHARS]


def _traced(value: Any, data: Box, tag: Tag) -> Box:
    """An extracted value, tagged as read out of free text; one that is exactly a typed field of the data it
    was chosen from keeps that field's own source."""

    fields: dict[str, Tag] = {}

    def index(box: Box) -> None:
        if isinstance(box.v, list):
            for x in box.v:
                index(x)
        elif isinstance(box.v, dict):
            for _, x in box.v.values():
                index(x)
        elif isinstance(box.v, str) and box.tag.reads and not box.tag.text:
            fields.setdefault(box.v, box.tag)

    index(data)

    # A record or list around the values says which reads it came from; each value in it says whether
    # it is free text. Tagged as text itself, a record would taint the typed field taken out of it.
    shape = Tag(tag.reads)

    def made(item: Any) -> Box:
        if isinstance(item, Mapping):
            return Box({k: (Box(k, tag), made(x)) for k, x in item.items()}, shape)
        if isinstance(item, list):
            return Box([made(x) for x in item], shape)
        return Box(item, fields.get(item, tag) if isinstance(item, str) else tag)

    return made(value)


def _fitted(param: Param, value: Any) -> Any:
    """``value`` in the parameter's own type where that changes nothing it says."""

    kinds = param.ty.get("type")
    kinds = {kinds} if isinstance(kinds, str) else set(kinds or ())
    for option in param.ty.get("anyOf", ()):
        if isinstance(option, Mapping) and isinstance(option.get("type"), str):
            kinds.add(option["type"])
    if isinstance(value, str) and kinds and "string" not in kinds:
        text = value.strip().replace(",", "").lstrip("$€£")
        try:
            if "integer" in kinds and text.lstrip("-").isdigit():
                return int(text)
            if "number" in kinds:
                return float(text)
        except ValueError:
            return value
        if "boolean" in kinds and text.lower() in ("true", "false"):
            return text.lower() == "true"
    if isinstance(value, float) and "integer" in kinds and "number" not in kinds and value.is_integer():
        return int(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and kinds == {"string"}:
        return str(value)
    options = param.ty.get("enum")
    if options and isinstance(value, str) and value not in options:
        same = [o for o in options if str(o).casefold() == value.casefold()]
        return same[0] if len(same) == 1 else value
    return value


