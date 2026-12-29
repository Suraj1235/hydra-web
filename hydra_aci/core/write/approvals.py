"""Pauses asked and answered, and approvals checked against the recorded answer.

Why (§13.8.1, §16.4; BUILD decision 8): only the person answers, through a
person-only :class:`~hydra_aci.core.ports.PauseChannel`; the host versions the
answers, so a later "no" beats an earlier "yes" whatever device clocks say. An
:class:`Approval` object is never trusted on its own: it must match a recorded,
standing yes to exactly this card, and it is consumed once.
"""

from __future__ import annotations

from datetime import timedelta

from ..ports import Clock, Event, EventSink, EventType, IdSource, PauseChannel, PauseReply, PauseStore
from ..schema import (Approval, OperationKey, PauseAnswer, PauseCard, PauseRecord, PauseState, Resolution,
                      TimedValue, constants)
from .errors import ApprovalError
from .intents import approval_from, card_binding, same_bound

__all__ = ["ApprovalDesk"]

_WHY = {PauseState.OPEN: "nobody has answered", PauseState.DECLINED: "you declined it",
        PauseState.CONFLICT: "the answers disagree; answer the card again",
        PauseState.EXPIRED: "the card expired; it must be asked again", PauseState.ANSWERED: "not a yes"}


def _why(resolution: Resolution) -> str:
    """EXE-93: a refusal names the answers, where and when (host clock, UTC)."""

    if resolution.state is PauseState.DECLINED and resolution.answer is not None:
        return f"you declined it on {resolution.answer.device} at {resolution.answer.at:%H:%M} UTC"
    if resolution.state is PauseState.CONFLICT:
        answers = " and ".join(f"{a.decision.value} on {a.device} at {a.at:%H:%M}" for a in resolution.conflicting)
        return f"the answers disagree ({answers}); answer the card again"
    return _WHY[resolution.state]


class ApprovalDesk:
    def __init__(self, pauses: PauseStore, *, clock: Clock, ids: IdSource, channel: PauseChannel | None = None,
                 events: EventSink | None = None, claimed_by_host: bool = False) -> None:
        self.pauses, self.clock, self.ids, self.channel, self.events = pauses, clock, ids, channel, events
        self.claimed_by_host = claimed_by_host  # the spine uses each answer once before it asks for a commit

    async def ask(self, card: PauseCard, *, task_id: str, node_id: str | None = None) -> PauseRecord:
        """Record the card and show it to the person; the answer comes later."""

        now = self.clock.now()
        record = PauseRecord(id=self.ids.new_id("pause"), task=task_id, node=node_id, card=card, created_at=now,
                             expires_at=now + timedelta(seconds=constants.PAUSE_LIFETIME_S))
        await self.pauses.put_pause(record)
        if self.events is not None:
            await self.events.emit(Event(EventType.PAUSE, self.clock.now(), task_id, node_id,
                                         f"waiting for you: {card.title}", {"pause": record.id}))
        if self.channel is not None:
            await self.channel.present(record)
        return record

    async def record(self, pause_id: str, answer: PauseAnswer) -> PauseRecord:
        """Version and keep one answer (compare-and-set, so none is lost)."""

        for _ in range(16):
            current = await self.pauses.get_pause(pause_id)
            if current is None:
                raise ApprovalError(f"there is no pause {pause_id}")
            now = self.clock.now()
            if now >= current.expires_at:
                raise ApprovalError(_WHY[PauseState.EXPIRED])
            updated = current.record(answer, now)
            if await self.pauses.update_pause(updated, expected_version=current.version):
                return updated
        raise ApprovalError("the pause kept changing; answer again")

    async def wait(self, pause_id: str, *, timeout_s: float) -> tuple[PauseRecord, PauseReply | None]:
        """Wait for the person; a one-time code in the reply is returned, never stored."""

        if self.channel is None:
            raise ApprovalError("no person-only surface is attached to ask on")
        reply = await self.channel.wait(pause_id, timeout_s=timeout_s)
        if reply is not None:
            return await self.record(pause_id, reply.answer), reply
        record = await self.pauses.get_pause(pause_id)
        if record is None:
            raise ApprovalError(f"there is no pause {pause_id}")
        return record, None

    async def approval(self, pause_id: str, *, operation: OperationKey, intent_id: str,
                       bound: tuple[TimedValue, ...]) -> Approval:
        """The standing yes on a recorded pause, as an intent; raises if there is none."""

        record = await self.pauses.get_pause(pause_id)
        if record is None:
            raise ApprovalError(f"there is no pause {pause_id}")
        resolution = record.resolve(self.clock.now())
        if resolution.state is not PauseState.APPROVED or resolution.answer is None:
            raise ApprovalError(_why(resolution))
        return approval_from(record, resolution.answer, operation=operation, intent=intent_id, bound=bound)

    async def check(self, approval: Approval, *, card: PauseCard, operation: OperationKey, intent_id: str,
                    bound: tuple[TimedValue, ...], task_id: str) -> PauseRecord:
        """Refuse unless ``approval`` is the standing yes to exactly this write. Consumes nothing."""

        record = await self.pauses.get_pause(approval.intent.card)
        if record is None:
            raise ApprovalError("no recorded pause backs this approval")
        if record.task != task_id:
            raise ApprovalError("the approval belongs to another task")
        if card_binding(record.card) != card_binding(card):
            raise ApprovalError("what you approved differs from what would be sent now")
        intent = approval.intent
        if intent.intent_id != intent_id or intent.operation != operation or not same_bound(intent.bound, bound):
            raise ApprovalError("the approval is for a different call")
        if any(limit.kind != "exact" for limit in intent.limits):
            raise ApprovalError("only exact values can be approved")
        now = self.clock.now()
        resolution = record.resolve(now)
        if resolution.state is not PauseState.APPROVED or resolution.answer is None:
            raise ApprovalError(_why(resolution))
        answer = resolution.answer
        if answer.version_seen != approval.version_seen or answer.at != approval.given_at:
            raise ApprovalError("a later answer replaced this one")
        if intent.expires > record.expires_at or now >= intent.expires:
            raise ApprovalError("the approval expired; it must be asked again")
        return record

    async def consume(self, pause_id: str) -> bool:
        """One commit per yes: used here, or already claimed by the host and still a yes."""

        if await self.pauses.consume_pause(pause_id):
            return True
        if not self.claimed_by_host:
            return False
        record = await self.pauses.get_pause(pause_id)
        return record is not None and record.resolve(self.clock.now()).state is PauseState.APPROVED
