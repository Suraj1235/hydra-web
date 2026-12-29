"""Page steps as data: expected results by step kind, no-call rules, and commit commands.

Why rules and not model confidence: a first visit takes a step without a model
call only when a fixed rule names it (report 04 §3.5): the most private consent
choice, a field that carries one of the goal's own values, or a Next button on a
form that commits nothing. Each has an exact postcondition from its kind
(§13.5.11). Anything that commits is turned into a command so it goes through
the write protocol, never a bare click.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Any, Final

from ..ports import BoundArg, ElementCandidate, Snapshot
from ..schema import (Capability, ElementDescriptor, Expectation, GoalRef, GuidedStep, HumanStep, IdentityMode, Kind,
                      LayoutBinding, Layout, OperationKey, OperationVerb, PageBinding, PageState, Param,
                      PauseKind, PausePoint, ParamRef, PredicateOp, Provenance, Rung, SideEffect, Source,
                      SourcePolicy, Trust, ValuePredicate, VarRef, Verb, find_secrets, jsonable)
from .values import Result, Unbound, goal_value, lookup, plain

TEXT_ROLES: Final = frozenset({"textbox", "searchbox", "spinbutton", "combobox"})
CHOICE_ROLES: Final = frozenset({"combobox", "listbox"})
CLICK_ROLES: Final = frozenset({"button", "link", "tab", "menuitem", "checkbox", "radio", "switch", "option"})
_SECRET_FIELD = re.compile(r"password|passcode|\bpin\b|otp|one[- ]time|security code|cvv|cvc", re.I)
_CONSENT = re.compile(r"cookie|consent|datenschutz|traceurs|rgpd|gdpr|privacy choices", re.I)
# Most private answers only, never "accept". Matched whole, case-folded.
_REJECT: Final = frozenset({
    "reject all", "reject", "decline", "decline all", "deny", "deny all", "refuse all", "only necessary",
    "necessary only", "only essential", "essential only", "use necessary cookies only", "use only necessary cookies",
    "reject non-essential", "reject non-essential cookies", "reject optional cookies", "reject all cookies",
    "continue without accepting", "alle ablehnen", "ablehnen", "nur notwendige", "nur erforderliche",
    "tout refuser", "refuser", "continuer sans accepter", "rechazar todo", "rechazar todas", "rifiuta tutto",
    "rejeitar tudo", "alles weigeren",
})
NEXT_LABELS: Final = frozenset({"next", "continue", "weiter", "suivant", "continuer", "siguiente", "continuar", "avanti",
                          "volgende", "seguinte", "próximo"})


def folded(text: str | None) -> str:
    return " ".join((text or "").casefold().split()).strip(" .:*")


def label_of(candidate: ElementCandidate) -> str:
    return candidate.descriptor.name or candidate.text or candidate.descriptor.role


def actionable(snapshot: Snapshot) -> list[ElementCandidate]:
    return [e for e in snapshot.elements if e.visible and e.enabled]


def is_secret_field(candidate: ElementCandidate) -> bool:
    attrs = " ".join(candidate.descriptor.attrs.values())
    return bool(_SECRET_FIELD.search(f"{candidate.descriptor.name or ''} {attrs}")) or "password" in attrs


# --- no-call rules -----------------------------------------------------------


def consent_choice(snapshot: Snapshot) -> ElementCandidate | None:
    """A consent banner's most private answer, only when exactly one button says it."""

    def consent_context(e: ElementCandidate) -> bool:
        around = " ".join([e.descriptor.region or "", *e.descriptor.near, label_of(e)])
        return bool(_CONSENT.search(around)) or (snapshot.state is PageState.OVERLAY
                                                 and bool(_CONSENT.search(snapshot.text)))

    found = [e for e in actionable(snapshot)
             if e.descriptor.role in ("button", "link") and folded(label_of(e)) in _REJECT and consent_context(e)]
    return found[0] if len(found) == 1 else None


def next_button(snapshot: Snapshot, inputs: Mapping[str, Any], typed: Collection[str]) -> ElementCandidate | None:
    """A Next or Continue button on a form, once every field we can fill is filled."""

    fields = [e for e in actionable(snapshot) if e.descriptor.role in TEXT_ROLES]
    if not fields:
        return None
    pending = {folded(k.replace("_", " ")) for k in inputs if k not in typed}
    if any(not e.value and folded(label_of(e)) in pending for e in fields):
        return None
    found = [e for e in actionable(snapshot)
             if e.descriptor.role in ("button", "link") and folded(label_of(e)) in NEXT_LABELS]
    return found[0] if len(found) == 1 else None


def typeable(value: Any) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value) != ""


# --- postconditions -----------------------------------------------------------


def step_expectation(step: HumanStep) -> Expectation:
    """The exact result a step kind promises; a click's is unknown until the page shows it."""

    if step.verb in (Verb.TYPE, Verb.CHOOSE) and step.target is not None and step.value is not None:
        return Expectation(element=step.target, value=ValuePredicate(op=PredicateOp.EQUALS, ref=step.value))
    return Expectation(text=f"{step.verb.value} {step.target.name if step.target else ''}".strip())


def step_bindings(value: Any, env: Mapping[str, Result], inputs: Mapping[str, Any],
                  goal_source: SourcePolicy) -> dict[str, BoundArg]:
    """The argument a human step's value refers to, keyed as the executor reads it."""

    if value is None:
        return {}
    if isinstance(value, GoalRef):
        return {value.key: BoundArg(value=jsonable(goal_value(inputs, value.key)), source=goal_source)}
    if isinstance(value, (VarRef, ParamRef)):
        result = env.get(value.name)
        if result is None:
            raise Unbound(value.name)
        cell = lookup(result, ())
        policy = SourcePolicy.MODEL_CHOICE if result.chosen_by_model else SourcePolicy.PAGE_OPTION
        evidence = next((v.evidence for v in result.timed()), None)
        return {value.name: BoundArg(value=plain(cell), source=policy, evidence=evidence)}
    return {}  # a vault handle: the executor releases it at the field


# --- commits --------------------------------------------------------------------


def _entity(name: str | None) -> str:
    words = re.findall(r"[A-Za-z0-9]+", name or "")[:4]
    return "".join(w.capitalize() for w in words)[:80] or "Form"


def _type_of(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "object" if isinstance(value, Mapping) else "array" if isinstance(value, (list, tuple)) else "string"


def _storable(target: ElementDescriptor) -> ElementDescriptor:
    """About 1 fingerprint in 200 passes the schema's card-number check, which would refuse the whole
    command; only then is the digest dropped (the element is still named by role, name and target)."""

    flagged = find_secrets(target.to_dict())
    if flagged and all(finding.path == "$.fingerprint" for finding in flagged):
        return target.evolve(fingerprint=0)
    return target


def commit_capability(site: str, target: ElementDescriptor, effect: SideEffect, *, inputs: Mapping[str, Any],
                      layout: Layout, expect: Expectation | None = None,
                      identity: IdentityMode = IdentityMode.AGENT) -> Capability:
    """The press that commits a form, as a command the write protocol can prepare and confirm."""

    target = _storable(target)
    step = HumanStep(verb=Verb.CLICK, target=target)
    expected = expect if expect is not None and expect.exact_parts() else Expectation(text="the site confirms it")
    params = tuple(Param(name=name, ty={"type": _type_of(inputs[name])}, source_policy=SourcePolicy.GOAL)
                   for name in sorted(inputs) if re.fullmatch(r"[^\s]{1,64}", name))[:32]
    return Capability.build(
        op_key=OperationKey(site=site, side_effect=effect, verb=OperationVerb.SUBMIT, entity=_entity(target.name)),
        description=f"Press {target.name or target.role!r} on {site}"[:2000], kind=Kind.ACT, rung=Rung.L1,
        source=Source.DOM, params=params,
        layouts=(LayoutBinding(layout=layout, binding=PageBinding(steps=(step,))),),
        steps=(GuidedStep(say=f"Press {target.name or target.role}"[:2000], human=step),), expected=expected,
        pause=PausePoint(kind=PauseKind.for_side_effect(effect) or PauseKind.UNVALIDATED_ACT),
        identity=identity, trust=Trust.LEARNED, provenance=Provenance(discovered_by=Source.DOM))
