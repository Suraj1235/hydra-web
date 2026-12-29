"""Which pause a planned write needs, and whether a command counts as validated.

Why here as well as in safety/: the plan check must put every write behind its
pause before anything runs. A ``SafetyPolicy`` from safety/ replaces this
default when the caller passes one.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..ports import SafetyPolicy
from ..schema import Caller, Capability, DescriptorState, OfferLevel, PauseReason, SideEffect

CLASS_PAUSE = {
    SideEffect.SEND: PauseReason.SEND, SideEffect.IDENTITY: PauseReason.IDENTITY,
    SideEffect.FINANCIAL: PauseReason.FINANCIAL, SideEffect.DESTRUCTIVE: PauseReason.DESTRUCTIVE,
}


def is_validated(capability: Capability, now: datetime | None = None) -> bool:
    state = capability.validation.state
    return (state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED)
            and capability.validation.offer_level(now or datetime.now(timezone.utc)) is OfferLevel.VALIDATED)


def pause_for(capability: Capability, *, asked_by: Caller, validated: bool, confirm_reversible: bool = False,
              policy: SafetyPolicy | None = None) -> PauseReason | None:
    """The class pause; else unvalidated acts and outside callers' writes; else none for a
    validated reversible write from the person's own goal."""

    effect = capability.side_effect
    if not effect.is_write:
        return None
    if policy is not None:
        waived = policy.waives(capability, validated=validated)
        decided = None if waived else policy.pause_for(capability, validated=validated, asked_by=asked_by)
        if decided is not None:
            return decided
        return PauseReason.UNVALIDATED_ACT if confirm_reversible else None
    if effect in CLASS_PAUSE:
        return CLASS_PAUSE[effect]
    if capability.pause is not None:
        return PauseReason(capability.pause.kind.value)
    if not validated or asked_by.outside or confirm_reversible:
        return PauseReason.UNVALIDATED_ACT
    return None
