"""One budget meter per node: the single deadline every timeout derives from (§13.6).

Why: a step timeout, a settle wait and a wall wait must all shrink as the
node's time runs out, so each asks :meth:`NodeBudget.timeout`. Time spent
waiting (a lease, a rate bucket, a device slot, the person) is not the node's
time (§13.6, §13.8.2). A child is carved from its parent and every call and step
it spends counts against every ancestor, so a nested loop never outspends the
node that opened it. The per-node bounds (plan calls, repairs per site, one
choose or check per step) are shared by a node and the loops it opens under its
own id. What was spent can be saved and restored, so a resume after a restart
keeps only the remaining budget (§14.11.8).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from ..ports import Clock
from ..schema import Budget, BudgetExhaustedError, Usage, call_bound, constants

CallKind = Literal["plan", "choose", "check", "repair", "write", "extract"]
_PLAN_CALLS = constants.PLAN_CALLS_PER_NODE + constants.PLAN_RETRIES_PER_NODE


@dataclass
class _NodeCounts:
    plans: int = 0
    repairs: Counter[str] = field(default_factory=Counter)
    judged: set[str] = field(default_factory=set)


class NodeBudget:
    """What one node (or the root task) may spend, and what it has."""

    def __init__(self, node: str, budget: Budget, clock: Clock, *, parent: NodeBudget | None = None,
                 used: Mapping[str, Any] | None = None) -> None:
        self.node = node
        self.budget = budget
        self.parent = parent
        self.on_change: Callable[[NodeBudget], None] | None = None
        self._clock = clock
        self._since = clock.monotonic()
        self._active = 0.0
        self._waited = 0.0
        self._holds: set[str] = set()
        self._held = False
        self._closed = False
        self._children: list[NodeBudget] = []
        self._model_calls = 0
        self._steps = 0
        self._per: _NodeCounts = parent._per if parent is not None and parent.node == node else _NodeCounts()
        if used:
            self._restore(used)

    def _chain(self) -> Iterator[NodeBudget]:
        meter: NodeBudget | None = self
        while meter is not None:
            yield meter
            meter = meter.parent

    def _changed(self) -> None:
        for meter in self._chain():
            if meter.on_change is not None:
                meter.on_change(meter)

    # -- time -------------------------------------------------------------

    def _accrue(self) -> None:
        now = self._clock.monotonic()
        if self._held:
            self._waited += now - self._since
        else:
            self._active += now - self._since
        self._since = now

    def _refresh(self) -> None:
        self._accrue()
        live = [child for child in self._children if not child._closed]
        # A parent waits when every child it is waiting for waits.
        self._held = bool(self._holds) or (bool(live) and all(child._held for child in live))
        if self.parent is not None:
            self.parent._refresh()

    def hold(self, reason: str) -> None:
        """Stop the node's clock (waiting or paused); holds by different reasons stack."""

        self._holds.add(reason)
        self._refresh()

    def unhold(self, reason: str) -> None:
        self._holds.discard(reason)
        self._refresh()

    def close(self) -> None:
        """The node ended; its time stops counting toward the parent's waiting."""

        self._closed = True
        self.hold("closed")

    @property
    def held(self) -> bool:
        return self._held

    def remaining_seconds(self) -> float:
        left = float("inf")
        for meter in self._chain():
            meter._accrue()
            left = min(left, meter.budget.wall_seconds - meter._active)
        return max(0.0, left)

    def timeout(self, cap: float | None = None) -> float:
        """Seconds the next operation may take: ``cap`` (default the step timeout), never past the node."""

        left = self.remaining_seconds()
        if left <= 0:
            raise BudgetExhaustedError(f"node {self.node} has no wall time left", field="wall_seconds")
        return min(cap if cap is not None else self.budget.step_seconds, left)

    def deadline(self) -> float:
        """The monotonic instant the node's time runs out if nothing waits."""

        return self._clock.monotonic() + self.remaining_seconds()

    # -- calls and steps ----------------------------------------------------

    def set_call_bound(self, steps: int, *, extractor_reads: int = 0, repairs: int = 0) -> int:
        """Bound model calls to n + 2 + e + r (§13.5.11), within the parent's remainder."""

        bound = call_bound(steps, extractor_reads, repairs)
        if self.parent is not None:
            left = self.parent._calls_left()
            bound = bound if left is None else min(bound, self._model_calls + left)
        self.budget = self.budget.evolve(model_calls=bound)
        self._changed()
        return bound

    def _calls_left(self) -> int | None:
        left = [m.budget.model_calls - m._model_calls for m in self._chain() if m.budget.model_calls is not None]
        return max(0, min(left)) if left else None

    def _steps_left(self) -> int | None:
        left = [m.budget.steps - m._steps for m in self._chain() if m.budget.steps is not None]
        return max(0, min(left)) if left else None

    def charge_model_call(self, kind: CallKind, *, site: str | None = None, step: object = None) -> None:
        """Count one call before making it; refuse the one that would cross a bound.

        ``repair`` needs ``site`` (4 per site per node); ``choose`` and ``check``
        take ``step`` (at most one such call per step).
        """

        per = self._per
        if self._calls_left() == 0:
            raise BudgetExhaustedError(f"node {self.node} reached its model-call bound", field="model_calls")
        if kind == "plan" and per.plans >= _PLAN_CALLS:
            raise BudgetExhaustedError("one plan call and one retry per node", field="plan_calls")
        if kind == "repair":
            if site is None:
                raise ValueError("a repair call names its site")
            if per.repairs[site] >= self.budget.repair_calls_per_site:
                raise BudgetExhaustedError(f"repairs for {site} are spent", field="repair_calls_per_site")
        judged = str(step) if kind in ("choose", "check") and step is not None else None
        if judged is not None and judged in per.judged:
            raise BudgetExhaustedError("at most one choose or check call per step", field="choose_calls_per_step")
        if kind == "plan":
            per.plans += 1
        if kind == "repair" and site is not None:
            per.repairs[site] += 1
        if judged is not None:
            per.judged.add(judged)
        for meter in self._chain():
            meter._model_calls += 1
        self._changed()

    def charge_step(self) -> None:
        if self._steps_left() == 0:
            raise BudgetExhaustedError(f"node {self.node} reached its step bound", field="steps")
        for meter in self._chain():
            meter._steps += 1
        self._changed()

    # -- reporting and carving ------------------------------------------------

    @property
    def usage(self) -> Usage:
        self._accrue()
        return Usage(model_calls=self._model_calls, steps=self._steps, active_seconds=max(0.0, self._active),
                     waited_seconds=max(0.0, self._waited))

    def exhausted(self) -> tuple[str, ...]:
        """The budgets spent here or above; a node with any ends partial (§13.6)."""

        names: list[str] = []
        for meter in self._chain():
            names += [n for n in meter.budget.exhausted(meter.usage) if n not in names]
        return tuple(names)

    def saved(self) -> dict[str, Any]:
        """What was spent, as JSON (restore with ``used=``)."""

        usage = self.usage
        return {"budget": self.budget.to_dict(), "model_calls": usage.model_calls, "steps": usage.steps,
                "active": usage.active_seconds, "waited": usage.waited_seconds, "plans": self._per.plans,
                "repairs": dict(self._per.repairs), "judged": sorted(self._per.judged)}

    def _restore(self, used: Mapping[str, Any]) -> None:
        self._model_calls = int(used["model_calls"])
        self._steps = int(used["steps"])
        self._active = float(used["active"])
        self._waited = float(used["waited"])
        self._per.plans = max(self._per.plans, int(used["plans"]))
        self._per.repairs |= Counter({str(k): int(v) for k, v in used["repairs"].items()})
        self._per.judged |= {str(k) for k in used["judged"]}

    def carve(self, node: str, budget: Budget | None = None, *,
              used: Mapping[str, Any] | None = None) -> NodeBudget:
        """A child bounded by what this node has left.

        ``used`` restores a child that already spent part of its share (its
        spending is already in this node's totals).
        """

        wanted = budget or Budget()
        spent_calls = int(used["model_calls"]) if used else 0
        spent_steps = int(used["steps"]) if used else 0
        calls_left, steps_left = self._calls_left(), self._steps_left()
        calls = wanted.model_calls
        if calls_left is not None:
            calls = calls_left + spent_calls if calls is None else min(calls, calls_left + spent_calls)
        steps = wanted.steps
        if steps_left is not None:
            steps = steps_left + spent_steps if steps is None else min(steps, steps_left + spent_steps)
        wall = self.remaining_seconds() + (float(used["active"]) if used else 0.0)
        child = NodeBudget(node, wanted.evolve(model_calls=calls, steps=steps,
                                               wall_seconds=min(wanted.wall_seconds, wall)),
                           self._clock, parent=self, used=used)
        self._children.append(child)
        self._refresh()
        return child
