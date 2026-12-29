"""The compile lane of a first visit (§15.1.8, LRN-21..23, 29, 30).

Why beside the act lane: the person should not wait for exploring. The lane only
reads what the act lane settled and requested; it never touches the act tab and
makes no model call. When a read it compiled answers a fresh re-run with what the
page showed, and takes every value the goal gave, ``covering`` offers it and the
act lane stops stepping (promotion). Writes are never compiled here: only a
write that was read back is, after the run (LRN-34).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from ..ports import CapturedRequest, Clock, Snapshot
from ..schema import Capability, GoalRef, HumanStep, ParamRef, SourcePolicy, Verb, site_key
from .acts import Act, VerifiedPath, clean
from .admit import Admitter
from .compiler import Compiler, param_map
from .explore import FILTERABLE, args_for, covers, result_rows
from .protocols import InputReader
from .validate import Validator

logger = logging.getLogger("hydra_aci.core.learn")

@dataclass
class _Lane:
    site: str
    goal: str | None = None
    acts: list[Act] = field(default_factory=list)
    requests: dict[str, CapturedRequest] = field(default_factory=dict)
    snapshot: Snapshot | None = None
    ready: dict[str, Capability] = field(default_factory=dict)
    tried: set[tuple[str, int]] = field(default_factory=set)
    dirty: bool = False
    job: asyncio.Task[None] | None = None


class CompileLane:
    """The spine's ``CompileLane``."""

    def __init__(self, *, compiler: Compiler, admitter: Admitter, clock: Clock, validator: Validator | None = None,
                 inputs: InputReader | None = None, wait_s: float = 2.0, max_requests: int = 200) -> None:
        self.compiler = compiler
        self.admitter = admitter
        self.clock = clock
        self.validator = validator
        self.inputs = inputs
        self.wait_s = wait_s
        self.max_requests = max_requests
        self._lanes: dict[tuple[str, str], _Lane] = {}

    def _lane(self, task_id: str, site: str) -> _Lane:
        return self._lanes.setdefault((task_id, site), _Lane(site))

    async def observe(self, task_id: str, site: str, snapshot: Snapshot, requests: Sequence[CapturedRequest],
                      step: HumanStep | None) -> None:
        """Take in one settled page; compiling runs beside the act lane, not in this call."""

        lane = self._lane(task_id, site)
        for request in requests:
            if len(lane.requests) < self.max_requests:
                lane.requests.setdefault(request.id, request)
        before = lane.snapshot.url if lane.snapshot is not None else snapshot.url
        if step is None and not lane.acts:
            lane.acts.append(Act(verb=Verb.OPEN, url_before=snapshot.url, url_after=snapshot.url,
                                 requests=tuple(requests), layout=snapshot.layout))
        elif step is not None:
            name = step.value.key if isinstance(step.value, GoalRef) else \
                step.value.name if isinstance(step.value, ParamRef) else None
            lane.acts.append(Act(verb=step.verb, target=step.target, name=name,
                                 source=SourcePolicy.GOAL if name else None, url_before=before,
                                 url_after=snapshot.url, requests=tuple(requests), layout=snapshot.layout))
        lane.snapshot = snapshot
        lane.dirty = True
        self._schedule(lane)

    async def covering(self, task_id: str, goal: str, site: str) -> Sequence[Capability]:
        """Validated commands that take every value the goal gave; empty until there are some."""

        lane = self._lane(task_id, site)
        if lane.goal != goal:
            lane.goal, lane.dirty = goal, True
        self._schedule(lane)
        if lane.job is not None and not lane.job.done():
            await asyncio.wait({lane.job}, timeout=self.wait_s)
        inputs = self._read(goal)
        wanted = set(inputs) - FILTERABLE
        found = []
        for capability in lane.ready.values():
            taken = set(param_map(capability, list(lane.requests.values()), inputs))
            if (wanted and wanted <= taken) or (not wanted and covers(goal, [capability])):
                found.append(capability)
        return tuple(found)

    async def close(self, task_id: str) -> None:
        for key in [k for k in self._lanes if k[0] == task_id]:
            lane = self._lanes.pop(key)
            if lane.job is not None and not lane.job.done():
                lane.job.cancel()
                await asyncio.gather(lane.job, return_exceptions=True)

    def _read(self, goal: str) -> dict[str, Any]:
        return dict(self.inputs(goal)) if self.inputs is not None else {}

    def _schedule(self, lane: _Lane) -> None:
        if lane.goal is not None and lane.dirty and (lane.job is None or lane.job.done()):
            lane.job = asyncio.create_task(self._work(lane))

    async def _work(self, lane: _Lane) -> None:
        while lane.dirty:
            lane.dirty = False
            try:
                await self._compile(lane)
            except Exception:  # noqa: BLE001 - the act lane carries on without the compile lane
                logger.warning("the compile lane failed on %s", lane.site, exc_info=True)

    async def _compile(self, lane: _Lane) -> None:
        assert lane.goal is not None
        snapshot = lane.snapshot
        if snapshot is None or not lane.requests:
            return
        inputs = self._read(lane.goal)
        requests = tuple(lane.requests.values())
        acts = tuple(replace(a, value=inputs.get(a.name)) if a.name else a for a in lane.acts)
        path = VerifiedPath(node="compile-lane", goal=lane.goal, inputs=inputs, acts=clean(acts), requests=requests)
        compiled = {c.id: c for c in self.compiler.from_requests(requests, inputs, snapshot)
                    if c.site == lane.site or site_key(snapshot.url) == c.site}
        compiled |= {c.id: c for c in self.compiler.compile_path(path, layout=snapshot.layout, snapshot=snapshot)
                     if c.binding is not None}
        for command in compiled.values():
            if command.side_effect.is_write or (command.id, snapshot.epoch) in lane.tried:
                continue
            lane.tried.add((command.id, snapshot.epoch))
            await self._offer(lane, command, requests, inputs, snapshot)

    async def _offer(self, lane: _Lane, command: Capability, requests: Sequence[CapturedRequest],
                     inputs: Mapping[str, Any], snapshot: Snapshot) -> None:
        args = args_for(command, requests, inputs)
        if args is None or not command.output.source_paths:
            return  # nothing shown to compare with: it cannot be trusted in this run
        stored = await self.admitter.admit(command, at=self.clock.now())
        if self.validator is None:
            return
        outcome = await self.validator.validate_read(stored, args, snapshot.text,
                                                     expected_rows=result_rows(command, requests))
        if outcome.passed:  # one fresh, matching run: usable for the rest of this task (mid-run promotion)
            lane.ready[outcome.capability.id] = outcome.capability
