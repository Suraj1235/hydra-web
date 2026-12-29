"""Pause records on the task's host: show, wait, record the answer, claim it once.

Why: only the person answers, on their own surface, and only the host versions
and timestamps the record (SPN-91/92). Disagreeing answers show the card again
and write nothing (SPN-93). An answer is claimed with the store's single-use
mark before anything acts on it, so two concurrent resumes commit once.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from pydantic import SecretStr

from ..ports import Event, EventType
from ..schema import PauseAnswer, PauseCard, PauseRecord, PauseState, Resolution, constants
from .interfaces import SpineDeps

CONFLICT_ROUNDS = 3  # then the run stays suspended until the person settles it


@dataclass(frozen=True)
class Answered:
    record: PauseRecord
    resolution: Resolution
    secret: SecretStr | None = None


class Pauses:
    def __init__(self, deps: SpineDeps) -> None:
        self.deps = deps

    async def open(self, task_id: str, node_id: str, card: PauseCard) -> PauseRecord:
        now = self.deps.clock.now()
        record = PauseRecord(id=self.deps.ids.new_id("pause"), task=task_id, node=node_id, card=card, created_at=now,
                             expires_at=now + timedelta(seconds=constants.PAUSE_LIFETIME_S))
        await self.deps.store.put_pause(record)
        await self.deps.person.present(record)
        await self.deps.events.emit(Event(EventType.PAUSE, self.deps.clock.now(), task=task_id, node=node_id,
                                          line=f"waiting for you: {card.title}",
                                          data={"pause": record.id, "reason": card.reason.value}))
        return record

    async def current(self, pause_id: str) -> Answered | None:
        record = await self.deps.store.get_pause(pause_id)
        if record is None:
            return None
        return Answered(record, record.resolve(self.deps.clock.now()))

    async def wait(self, pause_id: str, *, timeout_s: float) -> Answered:
        """The stored answer, else the person's surface for up to ``timeout_s``."""

        secret: SecretStr | None = None
        for _ in range(CONFLICT_ROUNDS):
            found = await self.current(pause_id)
            assert found is not None, "a pause is stored before it is waited on"
            if found.resolution.state is PauseState.OPEN:
                reply = await self.deps.person.wait(pause_id, timeout_s=timeout_s)
                if reply is None:
                    again = await self.current(pause_id)  # a surface may have recorded it itself
                    assert again is not None
                    return Answered(again.record, again.resolution, secret)
                secret = reply.secret
                record = await self._record(found.record, reply.answer)
                found = Answered(record, record.resolve(self.deps.clock.now()))
            if found.resolution.state is PauseState.CONFLICT:
                await self.deps.person.present(found.record)
                continue
            return Answered(found.record, found.resolution, secret)
        found = await self.current(pause_id)
        assert found is not None
        return Answered(found.record, found.resolution, secret)

    async def _record(self, record: PauseRecord, answer: PauseAnswer) -> PauseRecord:
        for _ in range(CONFLICT_ROUNDS):
            updated = record.record(answer, self.deps.clock.now())
            if await self.deps.store.update_pause(updated, expected_version=record.version):
                return updated
            latest = await self.deps.store.get_pause(record.id)
            assert latest is not None
            record = latest
        return record

    async def claim(self, pause_id: str) -> bool:
        """Take the answer, once. A "no" or an expired card authorises nothing: it is retired instead."""

        found = await self.current(pause_id)
        if found is not None and found.resolution.state in (PauseState.DECLINED, PauseState.EXPIRED):
            return await self.deps.store.close_pause(pause_id)
        return await self.deps.store.consume_pause(pause_id)

    async def withdraw(self, pause_id: str) -> None:
        await self.deps.person.withdraw(pause_id)
