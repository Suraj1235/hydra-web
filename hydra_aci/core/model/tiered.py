"""One model for every call, and an optional second used only to promote a first visit.

Why (§13.4, SPN-31): the person may add a stronger model at a second address. It
is used for one call, the plan that turns what a first visit compiled into the
rest of the task; every other call, and every later visit, goes to the first.
"""

from __future__ import annotations

from datetime import date

from ..ports import (ChooseReply, ChooseRequest, ModelProvider, PlanReply, PlanRequest, RepairReply, RepairRequest,
                     StepReply, StepRequest, WriteReply, WriteRequest)


class TieredModel:
    """A :class:`~hydra_aci.core.ports.ModelProvider` with an optional promotion model."""

    def __init__(self, primary: ModelProvider, promotion: ModelProvider | None = None) -> None:
        self.primary = primary
        self.promotion = promotion
        self.name = primary.name
        self.supports_images = primary.supports_images
        self.supports_steps = bool(getattr(primary, "supports_steps", False))
        self.reads_pages_first = bool(getattr(primary, "reads_pages_first", False))

    async def plan(self, request: PlanRequest) -> PlanReply:
        return await self.primary.plan(request)

    async def promote(self, request: PlanRequest) -> PlanReply:
        return await (self.promotion or self.primary).plan(request)

    async def repair(self, request: RepairRequest) -> RepairReply:
        return await self.primary.repair(request)

    async def choose(self, request: ChooseRequest) -> ChooseReply:
        return await self.primary.choose(request)

    async def step(self, request: StepRequest, *, today: date | None = None) -> StepReply:
        return await self.primary.step(request, today=today)  # type: ignore[attr-defined]

    async def review(self, request: StepRequest, *, today: date | None = None) -> StepReply | None:
        call = getattr(self.primary, "review", None)
        return None if call is None else await call(request, today=today)

    async def write(self, request: WriteRequest) -> WriteReply:
        return await self.primary.write(request)
