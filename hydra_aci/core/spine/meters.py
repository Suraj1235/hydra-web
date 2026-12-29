"""Default node budget meters (§13.6): one deadline and one call bound per node.

Why here too: the kernel keeps persisted meters of the same shape
(``task_meter`` / ``node_meter``), and the wiring passes the kernel. These serve
a host without it and the tests. The rules match: a child charges every
ancestor, waiting is not node time, four repair calls per site and at most one
choose or check call per step.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator

from ..ports import Clock
from ..schema import Budget, BudgetExhaustedError, Usage, call_bound, constants
from .interfaces import CallKind, Meter


class LocalMeter:
    def __init__(self, node: str, budget: Budget, clock: Clock, parent: LocalMeter | None = None) -> None:
        self.node = node
        self.budget = budget
        self.parent = parent
        self._clock = clock
        self._last = clock.monotonic()
        self._active = 0.0
        self._waited = 0.0
        self._holds: set[str] = set()
        self._calls = 0
        self._steps = 0
        self._plans = 0
        self._repairs: Counter[str] = Counter()
        self._judged: set[str] = set()

    def _chain(self) -> Iterator[LocalMeter]:
        meter: LocalMeter | None = self
        while meter is not None:
            yield meter
            meter = meter.parent

    def _accrue(self) -> None:
        now = self._clock.monotonic()
        if self._holds:
            self._waited += now - self._last
        else:
            self._active += now - self._last
        self._last = now

    def hold(self, reason: str) -> None:
        for meter in self._chain():
            meter._accrue()
            meter._holds.add(reason)

    def unhold(self, reason: str) -> None:
        for meter in self._chain():
            meter._accrue()
            meter._holds.discard(reason)

    def close(self) -> None:
        self._accrue()
        self._holds.add("closed")

    def remaining_seconds(self) -> float:
        left = float("inf")
        for meter in self._chain():
            meter._accrue()
            left = min(left, meter.budget.wall_seconds - meter._active)
        return max(0.0, left)

    def _calls_left(self) -> int | None:
        left = [m.budget.model_calls - m._calls for m in self._chain() if m.budget.model_calls is not None]
        return max(0, min(left)) if left else None

    def set_call_bound(self, steps: int, *, extractor_reads: int = 0, repairs: int = 0) -> int:
        bound = call_bound(steps, extractor_reads, repairs)
        if self.parent is not None:
            left = self.parent._calls_left()
            bound = bound if left is None else min(bound, self._calls + left)
        self.budget = self.budget.evolve(model_calls=bound)
        return bound

    def charge_model_call(self, kind: CallKind, *, site: str | None = None, step: object = None) -> None:
        if self._calls_left() == 0:
            raise BudgetExhaustedError(f"node {self.node} reached its model-call bound", field="model_calls")
        if kind == "plan" and self._plans >= constants.PLAN_CALLS_PER_NODE + constants.PLAN_RETRIES_PER_NODE:
            raise BudgetExhaustedError("one plan call and one retry per node", field="plan_calls")
        if kind == "repair":
            if site is None:
                raise ValueError("a repair call names its site")
            if self._repairs[site] >= self.budget.repair_calls_per_site:
                raise BudgetExhaustedError(f"repairs for {site} are spent", field="repair_calls_per_site")
        judged = str(step) if kind in ("choose", "check") and step is not None else None
        if judged is not None and judged in self._judged:
            raise BudgetExhaustedError("at most one choose or check call per step", field="choose_calls_per_step")
        if kind == "plan":
            self._plans += 1
        if kind == "repair" and site is not None:
            self._repairs[site] += 1
        if judged is not None:
            self._judged.add(judged)
        for meter in self._chain():
            meter._calls += 1

    def charge_step(self) -> None:
        for meter in self._chain():
            if meter.budget.steps is not None and meter._steps >= meter.budget.steps:
                raise BudgetExhaustedError(f"node {meter.node} reached its step bound", field="steps")
        for meter in self._chain():
            meter._steps += 1

    @property
    def usage(self) -> Usage:
        self._accrue()
        return Usage(model_calls=self._calls, steps=self._steps, active_seconds=max(0.0, self._active),
                     waited_seconds=max(0.0, self._waited))

    def carve(self, node: str, budget: Budget | None = None) -> Meter:
        """A child bounded by what this node has left."""

        wanted = budget or Budget()
        calls, steps = wanted.model_calls, wanted.steps
        calls_left = self._calls_left()
        if calls_left is not None:
            calls = calls_left if calls is None else min(calls, calls_left)
        if self.budget.steps is not None:
            left = max(0, self.budget.steps - self._steps)
            steps = left if steps is None else min(steps, left)
        wall = min(wanted.wall_seconds, self.remaining_seconds())
        return LocalMeter(node, wanted.evolve(model_calls=calls, steps=steps, wall_seconds=wall), self._clock,
                          parent=self)


class LocalMeters:
    """In-memory :class:`~.interfaces.MeterProvider`."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._tasks: dict[str, LocalMeter] = {}
        self._nodes: dict[str, Meter] = {}

    def task_meter(self, task_id: str, budget: Budget | None = None, *, nodes: int = 1) -> LocalMeter:
        meter = self._tasks.get(task_id)
        wall = constants.NODE_WALL_S * max(1, nodes)
        if meter is None:
            meter = self._tasks[task_id] = LocalMeter(task_id, budget or Budget(wall_seconds=wall), self._clock)
        elif nodes > 1 and wall > meter.budget.wall_seconds:
            meter.budget = meter.budget.evolve(wall_seconds=wall)
        return meter

    def node_meter(self, task_id: str, node_id: str, budget: Budget | None = None) -> Meter:
        meter = self._nodes.get(node_id)
        if meter is None:
            meter = self._nodes[node_id] = self.task_meter(task_id).carve(node_id, budget)
        return meter
