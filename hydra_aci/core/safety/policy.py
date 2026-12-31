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
* The person may narrow approval to payments (``approvals="payments"``): then a
  validated write that neither spends money nor changes where it goes runs
  without a pause, and so does a step that can be undone and costs nothing
  (:func:`undoable`), even the first time (the person, 30 Dec). Only the program
  that builds the policy sets the mode.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any, Literal

from ..ports import ActRequest, BoundArg, Clock, PolicyDecision
from ..schema import (Approval, Capability, Caller, Grant, PauseCard, PauseKind, PauseReason, SideEffect,
                      SourcePolicy, capability_id, normalize_origin, site_key, stricter)

__all__ = ["ApprovalMode", "HydraPolicy", "spends", "undoable"]

ApprovalMode = Literal["payments", "all"]

MAX_REFUSALS = 3  # then the task goes back to the person with the act shown (SAF-57)
_ONE_TIME = re.compile(r"(^|_)(otp|one_time_code|mfa|totp|pin|cvv|cvc|verification_code|security_code|password|passcode)($|_)")
_DESTINATION = re.compile(
    r"(^|_)(to|cc|bcc|recipients?|payee|participants?|invitees?|attendees?|email|emails|account|account_number|"
    r"iban|wallet|address|phone|url|webhook|user|member|destination)($|_)"
)
_PAGE_DERIVED = (SourcePolicy.MODEL_CHOICE, SourcePolicy.PAGE_OPTION, SourcePolicy.CALLER)


def _name(value_name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", value_name).lower()


# Words of a command or of a card line that say money is spent, committed or redirected. A booking commits to
# something, so it counts, except where only a price matters (:func:`undoable`).
_PRICED = (r"pay\w*|payee|bank\w*|iban|bic|swift|routing|sort code|(?:credit|debit|payment|bank|gift) ?cards?|card number|"
           r"wallet|billing|invoice\w*|subscri\w*|trial|recurring|renew\w*|upgrade\w*|auto ?pay|price\w*|total\w*|amount\w*|"
           r"cost\w*|fees?|charg\w*|checkout|check out|purchas\w*|buy\w*|order\w*|rent|donat\w*|transfer\w*|withdraw\w*|"
           r"deposit\w*|refund\w*|tip|bid|money|funds|payout\w*")
_PRICE_WORDS = re.compile(rf"\b(?:{_PRICED})\b")
_MONEY_WORDS = re.compile(rf"\b(?:{_PRICED}|book|booking\w*|reserv\w*)\b")

# Steps that set something aside and can be taken back: a basket, cart or wish-list add or removal, a saved draft.
_SET_ASIDE = re.compile(r"\b(?:add(?:ed|ing)?(?: \w+){0,2}? to (?:your |my |the )?(?:basket|cart|bag|wish ?list|favou?rites)|"
                        r"remove(?: \w+){0,2}? from (?:your |my |the )?(?:basket|cart|bag)|save (?:as )?(?:a )?draft|"
                        r"save for later)\b")
_SLOT = re.compile(r"\b(?:book|booking|reserve|reservation|hold)\b")


def spends(capability: Capability, args: Mapping[str, BoundArg] | None = None,
           card: PauseCard | None = None) -> bool:
    """Whether a write spends money, commits to spending or changes where money goes, or shows a price.

    Read from the command and, once prepared, from what its card would show. A
    doubtful word counts: the cost of a wrong yes is one more card.
    """

    if capability.side_effect is SideEffect.FINANCIAL:
        return True
    from ..write.quote import parse_money  # the write package imports this module

    lines = card.lines if card is not None else ()
    words = [capability.name, capability.description, *(p.name for p in capability.params),
             *(s.human.target.name for s in capability.steps if s.human is not None and s.human.target is not None),
             *(line.label for line in lines)]
    if any(_MONEY_WORDS.search(_name(w or "").replace("_", " ")) for w in words):
        return True
    values = [a.value for a in (args or {}).values()] + [line.value for line in lines]
    return any(parse_money(str(v)) is not None for v in values if v is not None)


def _plain(*texts: object) -> str:
    """The words of the texts; a card value that is not text (the fields a form sends) is not read as words."""

    return " ".join(_name(t).replace("_", " ") for t in texts if isinstance(t, str))


def undoable(capability: Capability, args: Mapping[str, BoundArg] | None = None,
             card: PauseCard | None = None, page: str | None = None) -> bool:
    """Whether a write can be undone and costs nothing: setting something aside (a basket or wish-list step, a
    draft), or holding or booking a slot when no price or payment shows anywhere, the whole page included (so only
    where the page's text is given). Read from the command and the page, never from a model; anything not
    recognised here is not."""

    if capability.side_effect not in (SideEffect.REVERSIBLE, SideEffect.DESTRUCTIVE):
        return False
    from ..write.quote import parse_money  # the write package imports this module

    lines = card.lines if card is not None else ()
    label = _plain(capability.name, *(s.human.target.name for s in capability.steps
                                      if s.human is not None and s.human.target is not None))
    sends = _plain(*(line.value for line in lines if line.label in ("sends", "to")))
    if _SET_ASIDE.search(label) or (re.search(r"\badd\b", label) and re.search(r"\b(?:basket|cart|bag)\b", sends)):
        # "Buy now" or "Subscribe and add" is more than setting aside; a price on the button is only the item's
        return basket_step(capability, args, card)
    if page is None or capability.side_effect is not SideEffect.REVERSIBLE or not _SLOT.search(label):
        return False
    values = [a.value for a in (args or {}).values()] + [line.value for line in lines] + [page]
    words = _plain(capability.description, label, *(p.name for p in capability.params),
                   *(line.label for line in lines), *(str(v) for v in values if isinstance(v, str)))
    return not _PRICE_WORDS.search(words) and not any(parse_money(str(v)) for v in values if v is not None)


def basket_step(capability: Capability, args: Mapping[str, BoundArg] | None = None,
                card: PauseCard | None = None) -> bool:
    """A step that only sets something aside (a basket, a draft): it moves no money and can be taken back."""

    lines = card.lines if card is not None else ()
    label = _plain(capability.name, *(s.human.target.name for s in capability.steps
                                      if s.human is not None and s.human.target is not None))
    sends = _plain(*(line.value for line in lines if line.label in ("sends", "to")))
    set_aside = _SET_ASIDE.search(label) or (re.search(r"\badd\b", label) and re.search(r"\b(?:basket|cart|bag)\b", sends))
    return bool(set_aside) and not _MONEY_WORDS.search(_SET_ASIDE.sub(" ", label))


def _needs_secret(capability: Capability) -> bool:
    return any(p.source_policy is SourcePolicy.PERSON_ASK and _ONE_TIME.search(_name(p.name))
               for p in capability.params)


class HydraPolicy:
    """:class:`hydra_aci.core.ports.SafetyPolicy`.

    ``grants`` returns the person's grant for an outside caller; without one an
    outside caller may do nothing (fail closed).
    """

    def __init__(self, *, grants: Callable[[Caller], Grant | None] | None = None, clock: Clock | None = None,
                 max_refusals: int = MAX_REFUSALS, approvals: ApprovalMode = "all") -> None:
        if approvals not in ("payments", "all"):
            raise ValueError(f"approvals is 'payments' or 'all', not {approvals!r}")
        self._approvals = approvals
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

    sets_aside = staticmethod(basket_step)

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

    def waives(self, capability: Capability, *, validated: bool, args: Mapping[str, BoundArg] | None = None,
               card: PauseCard | None = None, page: str | None = None) -> bool:
        """In "payments" mode: this write goes ahead without a pause, because it is no payment.

        A step that can be undone and costs nothing (:func:`undoable`) does, even the
        first time. Otherwise never the first use of a command (it may charge), a
        one-time code, or a pause of another kind the command declares. Refusals are
        decided elsewhere and stay.
        """

        declared = capability.pause.kind if capability.pause else None
        if (self._approvals != "payments" or not capability.side_effect.is_write or _needs_secret(capability)
                or declared not in (None, PauseKind.SEND, PauseKind.DESTRUCTIVE, PauseKind.IDENTITY,
                                    PauseKind.UNVALIDATED_ACT)):
            return False
        return undoable(capability, args, card, page) or validated and not spends(capability, args, card)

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

    def check_act(self, act: ActRequest, *, waived: bool = False) -> PolicyDecision:
        """``waived``: :meth:`waives` said this write needs no pause. Refusals are checked all the same."""

        refusal = self._refusal(act)
        if refusal:
            count = self._refused.get(act.task_id, 0) + 1
            self._refused[act.task_id] = count
            if count >= self._max_refusals:
                return PolicyDecision("pause", f"{count} acts outside the plan were refused; the last: {refusal}",
                                      PauseReason.CLARIFICATION)
            return PolicyDecision("refuse", refusal)
        reason, why = (None, "") if waived else self._pause_reason(act)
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
