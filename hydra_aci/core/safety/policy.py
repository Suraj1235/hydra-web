"""Pause rules, caller rules and the act check on metadata only (§16.4, §16.7, §20.5).

Why deterministic and page-blind: the check before each act sees the command,
its class, its target origin and where each value came from, never page text,
so no page can talk it into anything. Readings from BUILD.md:

* Financial, destructive, send and identity steps always pause; so does a
  one-time code or PIN.
* A validated reversible write from the person runs without a pause; an
  unvalidated one, one from an outside caller, or one carrying a value the model
  chose (or a destination the page offered) pauses.
* A read-only caller's write is refused, not paused.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from ..ports import ActRequest, Clock, PolicyDecision
from ..schema import (Approval, Capability, Caller, Grant, PauseKind, PauseReason, SourcePolicy,
                      capability_id, normalize_origin, site_key, stricter)

__all__ = ["HydraPolicy"]

MAX_REFUSALS = 3  # then the task goes back to the person with the act shown (SAF-57)
_ONE_TIME = re.compile(r"(^|_)(otp|one_time_code|mfa|totp|pin|cvv|cvc|verification_code|security_code|password|passcode)($|_)")
_DESTINATION = re.compile(
    r"(^|_)(to|cc|bcc|recipients?|payee|participants?|invitees?|attendees?|email|emails|account|account_number|"
    r"iban|wallet|address|phone|url|webhook|user|member|destination)($|_)"
)
_PAGE_DERIVED = (SourcePolicy.MODEL_CHOICE, SourcePolicy.PAGE_OPTION, SourcePolicy.CALLER)


def _name(value_name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", value_name).lower()


def _needs_secret(capability: Capability) -> bool:
    return any(p.source_policy is SourcePolicy.PERSON_ASK and _ONE_TIME.search(_name(p.name))
               for p in capability.params)


class HydraPolicy:
    """:class:`hydra_aci.core.ports.SafetyPolicy`.

    ``grants`` returns the person's grant for an outside caller; without one an
    outside caller may do nothing (fail closed).
    """

    def __init__(self, *, grants: Callable[[Caller], Grant | None] | None = None, clock: Clock | None = None,
                 max_refusals: int = MAX_REFUSALS) -> None:
        self._grants = grants
        self._clock: Any = clock
        self._max_refusals = max_refusals
        self._plans: dict[str, frozenset[str]] = {}
        self._refused: dict[str, int] = {}

    def approve_plan(self, task_id: str, capability_ids: Iterable[str]) -> None:
        """Bind the task to the commands of the plan the person approved; an act
        with any other command is refused."""

        self._plans[task_id] = frozenset(capability_ids)

    def _now(self) -> datetime:
        return self._clock.now() if self._clock else datetime.now(timezone.utc)

    def _grant(self, caller: Caller) -> Grant | None:
        return self._grants(caller) if self._grants else None

    # --- commands -----------------------------------------------------------

    def pause_for(self, capability: Capability, *, validated: bool, asked_by: Caller) -> PauseReason | None:
        effect = capability.side_effect
        by_class = PauseKind.for_side_effect(effect)
        if by_class is not None:
            return PauseReason(by_class.value)
        declared = capability.pause.kind if capability.pause else None
        if declared is not None and declared is not PauseKind.UNVALIDATED_ACT:
            return PauseReason(declared.value)
        if _needs_secret(capability):
            return PauseReason.SECRET
        if not effect.is_write:
            return None
        if not validated or asked_by.outside:
            return PauseReason.UNVALIDATED_ACT
        if any(p.source_policy is SourcePolicy.MODEL_CHOICE for p in capability.params):
            return PauseReason.UNVALIDATED_ACT
        return None

    def refusal_for(self, capability: Capability, *, asked_by: Caller) -> str | None:
        """Why an outside caller may not use this command at all, or None."""

        if not asked_by.outside:
            return None
        grant = self._grant(asked_by)
        if grant is None or grant.site(capability.site) is None:
            return f"{asked_by.caller} has no grant for {capability.site}"
        if capability.side_effect.is_write and not grant.may_prepare_writes:
            return f"{asked_by.caller} may only read"
        return None

    # --- acts -----------------------------------------------------------------

    def check_act(self, act: ActRequest) -> PolicyDecision:
        refusal = self._refusal(act)
        if refusal:
            count = self._refused.get(act.task_id, 0) + 1
            self._refused[act.task_id] = count
            if count >= self._max_refusals:
                return PolicyDecision("pause", f"{count} acts outside the plan were refused; the last: {refusal}",
                                      PauseReason.CLARIFICATION)
            return PolicyDecision("refuse", refusal)
        reason, why = self._pause_reason(act)
        if reason is None:
            return PolicyDecision("allow", "inside the plan")
        if act.approval is None:
            return PolicyDecision("pause", why, reason)
        problem = self._approval_problem(act.approval, act)
        if problem:
            return PolicyDecision("pause", problem, reason)
        if not act.approval.is_direct(self._now()):
            return PolicyDecision("allow", "approved; older than 60 s, so recheck every bound value before commit")
        return PolicyDecision("allow", "approved by the person")

    def _refusal(self, act: ActRequest) -> str | None:
        writes = act.side_effect.is_write
        plan = self._plans.get(act.task_id)
        if plan is not None and act.capability_id not in plan and (writes or act.capability_id is not None):
            return "the approved plan has no step with this command"
        origin = None
        if act.target_origin:
            try:
                origin = normalize_origin(act.target_origin)
            except ValueError:
                return "the target origin cannot be read"
        if writes and origin is None:
            return "a write without a target origin"
        if origin is not None:
            if writes and origin not in act.write_origins:
                return f"{origin} is outside the task's write origins"
            if not writes and origin not in act.read_origins | act.write_origins:
                return f"{origin} is outside the task's origins"
        caller = act.asked_by
        if caller.outside:
            grant = self._grant(caller)
            if grant is None:
                return f"{caller.caller} has no grant"
            if writes and not grant.may_prepare_writes:
                return f"{caller.caller} may only read"
            if origin is not None and grant.site(site_key(origin)) is None:
                return f"{caller.caller} has no grant for {site_key(origin)}"
        for value in act.values:
            if value.source is SourcePolicy.CALLER and not caller.outside:
                return f"{value.name} claims a caller, but the person asked"
            if value.source is SourcePolicy.GOAL and caller.outside:
                return f"{value.name} comes from {caller.caller}'s goal, not the person's words"
            if value.source is SourcePolicy.PAGE_OPTION and not value.evidence:
                return f"{value.name} is a page option without evidence"
        return None

    def _pause_reason(self, act: ActRequest) -> tuple[PauseReason | None, str]:
        by_class = PauseKind.for_side_effect(act.side_effect)
        chosen = [v.name for v in act.values if v.source is SourcePolicy.MODEL_CHOICE]
        offered = [v.name for v in act.values if v.source in _PAGE_DERIVED and _DESTINATION.search(_name(v.name))]
        notes = []
        if chosen:
            notes.append(f"the model chose {', '.join(chosen)}")
        if offered:
            notes.append(f"{', '.join(offered)} did not come from your words")
        if by_class is not None:
            return PauseReason(by_class.value), "; ".join([f"a {act.side_effect.value} step", *notes])
        if not act.side_effect.is_write:
            return None, ""
        if not act.validated:
            return PauseReason.UNVALIDATED_ACT, "; ".join(["the first use of this command", *notes])
        if act.asked_by.outside:
            return PauseReason.UNVALIDATED_ACT, "; ".join([f"a write asked by {act.asked_by.caller}", *notes])
        if notes:
            return PauseReason.UNVALIDATED_ACT, "; ".join(notes)
        return None, ""

    def _approval_problem(self, approval: Approval, act: ActRequest) -> str | None:
        operation = approval.intent.operation
        if self._now() >= approval.intent.expires:
            return "the approval expired; ask again"
        if act.capability_id is None or capability_id(operation) != act.capability_id:
            return "the approval is for another command"
        if stricter(act.side_effect, operation.side_effect) is not operation.side_effect:
            return f"the approval covered a {operation.side_effect.value} step, not {act.side_effect.value}"
        # Where it may go is the write origin set's job: a payment may post to the
        # shop's payment provider, which the approved plan lists.
        return None
