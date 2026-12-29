"""A saved routine: the same goal again runs its verified program with no model call (§13.3, Procedure).

Why this keeps the person in charge: the program was compiled from these same
words, it is replayed only while the values the words state and every command in
it are unchanged, reads are read again, and writes pause as they did the first
time. A replay that does not verify is forgotten, so the next run plans again.
"""

from __future__ import annotations

from typing import Any

from ..schema import (Capability, DescriptorState, PlanProgram, RunResult, RunStatus, canonical_json, jsonable,
                      site_key)
from .interfaces import SpineDeps
from .state import RunState
from .values import digest

__all__ = ["recall", "recall_trail", "remember"]


def _key(state: RunState) -> str:
    return f"routine:{digest([state.goal, state.target])}"


def _trail_key(state: RunState) -> str:
    return f"trail:{digest([state.goal, state.target])}"


def _values(deps: SpineDeps, goal: str) -> Any:
    facts = deps.inputs(goal) if deps.inputs is not None else {}
    return jsonable({name: getattr(facts[name], "value", facts[name]) for name in facts})


async def _usable(deps: SpineDeps, command: Capability | None, version: int) -> bool:
    now = deps.clock.now()
    if command is None or command.version != version or command.validation.is_retired(now) \
            or command.availability.value in ("retired", "unavailable"):
        return False
    if command.validation.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED):
        return True
    profile = await deps.store.get_profile(command.site)
    return command.validation.state is DescriptorState.CANDIDATE and profile is not None \
        and not profile.is_stale(now)


async def recall(deps: SpineDeps, state: RunState) -> PlanProgram | None:
    """The saved program for this goal, with its commands loaded, or None."""

    if deps.routines is None or not state.options.asked_by.is_person or state.options.read_only:
        return None
    saved = await deps.routines.get_routine(_key(state))
    if saved is None or canonical_json(saved.get("values")) != canonical_json(_values(deps, state.goal)):
        return None
    commands: list[Capability] = []
    for capability_id, version in saved["commands"].items():
        command = await deps.store.get_capability(capability_id)
        if not await _usable(deps, command, int(version)):
            return None
        assert command is not None
        commands.append(command)
    program = PlanProgram.model_validate(saved["program"])
    for command in commands:
        state.commands[command.id] = command
        state.found_now.add(command.id)
    state.others = [u for u in state.others if site_key(u) != state.site]
    return program


async def recall_trail(deps: SpineDeps, state: RunState) -> dict[str, Any] | None:
    """The kept way of an earlier read for this goal (``core.replay``), or None."""

    if deps.routines is None or deps.replay is None or not state.options.asked_by.is_person:
        return None
    saved = await deps.routines.get_routine(_trail_key(state))
    if saved is None or canonical_json(saved.get("values")) != canonical_json(_values(deps, state.goal)) \
            or saved.get("fields_asked") != [list(f) for f in state.options.answer_fields]:
        return None
    return dict(saved["trail"])


async def remember(deps: SpineDeps, state: RunState, result: RunResult) -> None:
    """Keep a verified run's program or way; forget what did not verify or was found to read wrong."""

    if deps.routines is None or not state.options.asked_by.is_person or state.journal.get("direct") is not None:
        return
    if result.status is not RunStatus.VERIFIED:
        if state.from_routine:
            await deps.routines.drop_routine(_key(state))
            await deps.routines.drop_routine(_trail_key(state))
        return
    if state.trail is not None:
        await deps.routines.put_routine(_trail_key(state), {
            "trail": state.trail, "values": _values(deps, state.goal),
            "fields_asked": [list(f) for f in state.options.answer_fields]})
    if state.program is None:
        if state.stepped:  # the program did not give this answer: it must not give the next one
            await deps.routines.drop_routine(_key(state))
        return
    commands = {call.cap: state.commands[call.cap].version for call in state.program.calls()
                if call.cap in state.commands}
    if len(commands) != len({call.cap for call in state.program.calls()}):
        return
    await deps.routines.put_routine(_key(state), {
        "program": state.program.model_dump(mode="json"), "values": _values(deps, state.goal),
        "commands": commands})
