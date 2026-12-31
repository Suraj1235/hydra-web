"""What a step needs from the run: its execution context, a page, the evidence sink and checkpoints."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ..ports import Event, EventType, ExecutionContext, Page
from ..schema import (Capability, Checkpoint, ComponentBinding, EffectState, Evidence, GoalValue, IdentityMode,
                      PageBinding, SourcePolicy, TimedValue, WebMcpBinding, find_secrets, jsonable, origin_of, site_key)
from .interfaces import Meter, SpineDeps
from .state import RunState

RUN_KEY = "@run"


def site_url(state: RunState, site: str) -> str:
    """The address to open for a site: the goal's own link when it names that site."""

    if state.target and site == state.site:
        return state.target
    return next((url for url in state.others if site_key(url) == site), f"https://{site}/")


def origins_of(state: RunState, capability: Capability) -> frozenset[str]:
    found = capability.request_origins()
    return found or frozenset({origin_of(site_url(state, capability.site))})


def needs_page(capability: Capability) -> bool:
    return (bool(capability.layouts) or capability.binding is None
            or isinstance(capability.binding, (PageBinding, ComponentBinding, WebMcpBinding)))


async def page_for(deps: SpineDeps, state: RunState, site: str, identity: IdentityMode) -> Page | None:
    """One page per site and identity; opened on the goal's link the first time."""

    page = state.pages.get((site, identity))
    if page is None and deps.browser is not None:
        if state.gate is None and deps.gate_factory is not None:
            state.gate = deps.gate_factory()
        url = site_url(state, site)
        own = identity  # the lane names no command: a site the person signed in to is used as them
        # one page may go on to the task's other sites, so a sign-in on any of them counts
        if state.options.identity is None and (signed_in := getattr(deps.browser, "signed_in", None)) \
                and any(signed_in(named) for named in (url, state.target, *state.others) if named):
            own = IdentityMode.PERSON_SESSION
        page = await deps.browser.open_page(identity=own, site=site, gate=state.gate)
        state.pages[(site, identity)] = page
        await page.goto(url)
    return page


def identity_of(state: RunState, capability: Capability | None) -> IdentityMode:
    if state.options.identity is not None:
        return state.options.identity
    return capability.identity if capability else IdentityMode.AGENT


async def context_for(deps: SpineDeps, state: RunState, node_id: str, meter: Meter,
                      capability: Capability | None = None, *, page: Page | None = None) -> ExecutionContext:
    if page is None and capability is not None and needs_page(capability):
        page = await page_for(deps, state, capability.site, identity_of(state, capability))
    if state.gate is None and deps.gate_factory is not None:
        state.gate = deps.gate_factory()
    return ExecutionContext(task_id=state.task.id, node_id=node_id, step=state.next_step(),
                            asked_by=state.options.asked_by, attended=state.attended, budget=meter.budget,
                            page=page, gate=state.gate, constraints=state.constraints)


def approve(deps: SpineDeps, state: RunState, capability_ids: Iterable[str]) -> None:
    """Tell a policy that binds tasks to their plan (``safety.HydraPolicy``) which commands this run may use."""

    state.approved.update(capability_ids)
    bind = getattr(deps.policy, "approve_plan", None)
    if bind is not None and state.approved:
        bind(state.task.id, sorted(state.approved))


async def keep_evidence(deps: SpineDeps, state: RunState, records: Iterable[Evidence]) -> None:
    for record in records:
        state.evidence[record.id] = record
        if await deps.store.get_evidence(record.id) is None:
            await deps.store.append_evidence(state.task.id, record)


async def emit(deps: SpineDeps, state: RunState, kind: EventType, line: str = "", *, node: str | None = None,
               **data: Any) -> None:
    await deps.events.emit(Event(kind, deps.clock.now(), task=state.task.id, node=node, line=line, data=data))


def _run_record(state: RunState) -> dict[str, Any]:
    options = state.options
    return jsonable({
        "goal": state.goal, "target": state.target, "site": state.site, "loop": state.loop.value,
        "others": list(state.others),
        "root": state.root, "inputs": {k: state.inputs[k] for k in state.inputs},
        "template": state.answer_template, "found": sorted(state.found_now), "typed": sorted(state.lane_typed),
        "promoted": state.promoted, "replanned": state.replanned,
        "form": [state.form_planned, state.form_broken], "dry_run": state.dry_run,
        "value_seeking": state.value_seeking, "step": state.step_counter,
        "bound": [state.plan_steps, state.extracts, state.repairs], "generation": state.generation,
        "lane_steps": state.lane_steps, "approved": sorted(state.approved),
        "options": {"identity": options.identity.value if options.identity else None,
                    "read_only": options.read_only, "show_plan_before_write": options.show_plan_before_write,
                    "asked_by": options.asked_by.to_dict(), "max_age_s": options.max_age_s,
                    "answer_fields": [list(f) for f in options.answer_fields], "notes": options.notes},
        "answers": [{"value": c.value.to_dict(), "key": c.key, "field": c.field_path} for c in state.answers],
    })


async def checkpoint(deps: SpineDeps, state: RunState, node_id: str, pointer: str = "") -> None:
    """Written after verified steps and before anything that may not return (§14.11.1)."""

    bindings: dict[str, Any] = dict(state.journal.bindings())
    record = _run_record(state)
    if find_secrets(record):
        record = {**record, "inputs": {}, "answers": []}
    bindings[RUN_KEY] = GoalValue(value=record, source=SourcePolicy.PERSON_SAVED)
    for name, result in state.env.items():
        for field_name, value in result.values.items():
            if isinstance(value, TimedValue) and not find_secrets(value.to_dict()):
                bindings[f"{name}.{field_name}"] = value
    effects = tuple(e for e in await deps.store.effects(state.task.id) if e.state is not EffectState.ATTEMPTING)
    await deps.store.save_checkpoint(Checkpoint(
        task=state.task.id, node=node_id, step=state.step_counter, at=deps.clock.now(), plan=state.program,
        pointer=pointer[:2000], bindings=bindings, effects=effects, constraints=state.constraints))
