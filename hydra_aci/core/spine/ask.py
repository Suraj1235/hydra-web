"""Stop for the person, once per operation: show the card, wait or suspend, claim the answer.

Why one path: writes, walls, clarifications and the act lane must treat the
person the same way. Only the person at the screen is waited for; a caller or an
unattended run suspends at once, and an answer is used only by whoever claims it.
"""

from __future__ import annotations

from ..schema import PauseCard, PauseState
from .interfaces import Meter, SpineConfig, SpineDeps
from .pauses import Answered, Pauses
from .state import RunState, Suspended


def wait_seconds(deps: SpineDeps, config: SpineConfig, state: RunState) -> float:
    if state.options.asked_by.outside or not state.attended or not deps.person.attended():
        return 0.0
    return config.pause_wait_s


async def open_card(pauses: Pauses, state: RunState, key: str, node_id: str, card: PauseCard) -> str:
    """The pause for this operation: the one already open on replay, else a new one."""

    entry = state.journal.get(key)
    if entry and entry.get("pause_id"):
        return str(entry["pause_id"])
    record = await pauses.open(state.task.id, node_id, card)
    state.pauses.append(record)
    state.journal.record(key, kind="pause", stage="paused", pause_id=record.id)
    return record.id


async def answer_for(deps: SpineDeps, config: SpineConfig, pauses: Pauses, state: RunState, meter: Meter,
                     pause_id: str) -> Answered:
    """The claimed answer to ``pause_id``, or :class:`Suspended` while there is none."""

    held = state.answered.get(pause_id)
    if isinstance(held, Answered):
        return held
    timeout = wait_seconds(deps, config, state)
    found = await pauses.current(pause_id)
    assert found is not None, "a pause is stored before it is awaited"
    if found.resolution.state is PauseState.OPEN and timeout <= 0:
        raise Suspended(found.record)
    meter.hold("pause")
    try:
        answered = await pauses.wait(pause_id, timeout_s=timeout)
    finally:
        meter.unhold("pause")
    if answered.resolution.state in (PauseState.OPEN, PauseState.CONFLICT):
        raise Suspended(answered.record)
    if not await pauses.claim(pause_id):
        raise Suspended(answered.record)  # another resume holds this answer: act on nothing
    state.answered[pause_id] = answered
    return answered
