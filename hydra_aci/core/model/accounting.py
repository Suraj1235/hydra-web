"""Count every model call and enforce the bound n+2+e+r (§13.5.11, SPN-69/73).

Why a wrapper: the bound only means something if no call path can bypass it, so
the node gets a model whose calls are refused once the bound would be crossed.
A reply that failed validation and was asked for again counts as a call (it is a
repair, r), and a call that failed after the model answered counts too.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Mapping
from datetime import date
from typing import Any, TypeVar

from ..ports import (StepReply, StepRequest, ChooseReply, ChooseRequest, Extractor, ModelProvider, ModelUsage, PlanReply, PlanRequest,
                     RepairReply, RepairRequest, WriteReply, WriteRequest)
from ..schema import BudgetExhaustedError, Cost, HydraError
from .prompts import CallKind

_Reply = TypeVar("_Reply", PlanReply, RepairReply, ChooseReply, WriteReply)


class UsageMeter:
    def __init__(self, bound: int | None = None) -> None:
        self.bound = bound
        self.calls: Counter[CallKind] = Counter()
        self.input_tokens = self.cached_input_tokens = self.output_tokens = self.wall_ms = 0

    @property
    def model_calls(self) -> int:
        return sum(self.calls.values())

    def check(self) -> None:
        """Refuse a call that would cross the node's bound."""

        if self.bound is not None and self.model_calls >= self.bound:
            raise BudgetExhaustedError(f"the node's {self.bound} model calls are used up", field="model_calls")

    def record(self, kind: CallKind, usage: ModelUsage | None) -> None:
        self.calls[kind] += max(1, usage.requests) if usage else 1
        if usage is None:
            return
        self.input_tokens += usage.input_tokens
        self.cached_input_tokens += usage.cached_input_tokens
        self.output_tokens += usage.output_tokens
        self.wall_ms += usage.wall_ms

    def cost(self) -> Cost:
        """The model's part of the run cost; site requests and wall time are the run's."""

        return Cost(model_calls=self.model_calls, bound=self.bound, input_tokens=self.input_tokens,
                    cached_input_tokens=self.cached_input_tokens, output_tokens=self.output_tokens)


class MeteredModel:
    """A :class:`~hydra_aci.core.ports.ModelProvider` that meters and bounds another."""

    def __init__(self, inner: ModelProvider, meter: UsageMeter | None = None) -> None:
        self.inner = inner
        self.meter = meter or UsageMeter()
        self.name = inner.name
        self.supports_images = inner.supports_images
        self.supports_steps = bool(getattr(inner, "supports_steps", False))
        self.reads_pages_first = bool(getattr(inner, "reads_pages_first", False))

    async def _metered(self, kind: CallKind, call: Awaitable[_Reply]) -> _Reply:
        try:
            reply = await call
        except HydraError as exc:
            spent = getattr(exc, "usage", None)
            if spent is not None and spent.requests:
                self.meter.record(kind, spent)
            raise
        self.meter.record(kind, reply.usage)
        return reply

    async def plan(self, request: PlanRequest) -> PlanReply:
        self.meter.check()
        return await self._metered(CallKind.PLAN, self.inner.plan(request))

    async def promote(self, request: PlanRequest) -> PlanReply:
        """The first-visit promotion plan, on the second model if the person added one."""

        self.meter.check()
        call = getattr(self.inner, "promote", self.inner.plan)
        return await self._metered(CallKind.PLAN, call(request))

    async def repair(self, request: RepairRequest) -> RepairReply:
        self.meter.check()
        return await self._metered(CallKind.REPAIR, self.inner.repair(request))

    async def choose(self, request: ChooseRequest) -> ChooseReply:
        self.meter.check()
        return await self._metered(CallKind.CHOOSE, self.inner.choose(request))

    async def step(self, request: StepRequest, *, today: date | None = None) -> StepReply:
        self.meter.check()
        return await self._metered(CallKind.STEP, self.inner.step(request, today=today))  # type: ignore[attr-defined]

    async def review(self, request: StepRequest, *, today: date | None = None) -> StepReply | None:
        call = getattr(self.inner, "review", None)
        if call is None:
            return None
        self.meter.check()
        return await self._metered(CallKind.REVIEW, call(request, today=today))

    async def write(self, request: WriteRequest) -> WriteReply:
        self.meter.check()
        return await self._metered(CallKind.WRITE, self.inner.write(request))


class MeteredExtractor:
    """Extractor calls count against the same bound (e)."""

    def __init__(self, inner: Extractor, meter: UsageMeter) -> None:
        self.inner = inner
        self.meter = meter

    async def extract(self, span: str, schema: Mapping[str, Any], *, name: str) -> Any | None:
        self.meter.check()
        with_usage = getattr(self.inner, "extract_with_usage", None)
        if with_usage is None:
            self.meter.record(CallKind.EXTRACT, None)
            return await self.inner.extract(span, schema, name=name)
        value, usage = await with_usage(span, schema, name=name)
        self.meter.record(CallKind.EXTRACT, usage)
        return value
