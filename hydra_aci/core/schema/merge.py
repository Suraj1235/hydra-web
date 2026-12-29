"""Merging what two discovery paths found (§11.10.2).

Why: a published interface and a learned one that describe the same operation
must become one command. The publisher supplies the contract (name,
description, types, side-effect class); the learned side supplies bindings to
the page, the observed postcondition, drift fingerprint and health. Anything
that would make the merge unsafe keeps the two apart and prefers the published
one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .base import thaw_json
from .capability import AlternateBinding, Capability, ChangeEntry, Param, PausePoint
from .enums import Kind, PauseKind, stricter
from .keys import CapabilityId, capability_id
from .lifecycle import DescriptorState, ValidationRecord
from .vocabulary import canonical_name, normalize_label


@dataclass(frozen=True)
class MergeOutcome:
    """``merged`` is None when the two are kept apart; ``preferred`` runs the step."""

    preferred: Capability
    merged: Capability | None
    log: tuple[ChangeEntry, ...]
    replaces: tuple[CapabilityId, ...] = ()  # ids the store should alias to merged.id

    @property
    def kept_apart(self) -> bool:
        return self.merged is None


def _types(schema: Any) -> set[str]:
    value = schema.get("type")
    return set() if value is None else {value} if isinstance(value, str) else set(value)


def narrower_schema(published: Any, learned: Any) -> dict[str, Any] | None:
    """The narrower compatible schema, or None if the types disagree.

    Only ``type`` and ``format`` narrow. Enums and patterns seen on one page are
    observations, not the contract, and never restrict the publisher's input.
    """

    pub, lrn = thaw_json(published) or {}, thaw_json(learned) or {}
    if not lrn:
        return pub
    if not pub:
        return {k: v for k, v in lrn.items() if k not in ("enum", "const", "pattern")}
    ptypes, ltypes = _types(pub), _types(lrn)
    if ptypes and ltypes and not all(t in ptypes or (t == "integer" and "number" in ptypes) for t in ltypes):
        return None
    if "format" in pub and "format" in lrn and pub["format"] != lrn["format"]:
        return None
    observed = lrn.get("enum", [lrn["const"]] if "const" in lrn else None)
    if "enum" in pub and observed is not None and any(v not in pub["enum"] for v in observed):
        return None
    merged = dict(pub)
    if ltypes and ltypes != ptypes:
        merged["type"] = lrn["type"]
    if "format" in lrn:
        merged.setdefault("format", lrn["format"])
    if "items" in pub or "items" in lrn:
        items = narrower_schema(pub.get("items", {}), lrn.get("items", {}))
        if items is None:
            return None
        merged["items"] = items
    return merged


def _input_key(name: str) -> str:
    return canonical_name(name) or normalize_label(name)


def _apart(published: Capability, at: datetime | None, reason: str) -> MergeOutcome:
    entry = ChangeEntry(kind="conflict", reason=reason, at=at)
    return MergeOutcome(preferred=published, merged=None, log=(entry,))


def merge(published: Capability, learned: Capability, *, at: datetime | None = None) -> MergeOutcome:
    """Apply §11.10.2 to a published and a learned description."""

    if published.op_key.merge_key != learned.op_key.merge_key:
        return _apart(published, at, "different operations")
    if published.identity != learned.identity:
        return _apart(published, at, "identity differs: a person capability is never merged into an agent one")
    declared = {_input_key(p.name): p for p in published.params}
    extra = sorted(p.name for p in learned.params if _input_key(p.name) not in declared)
    if extra:
        return _apart(published, at, f"the page sends inputs the publisher does not declare: {', '.join(extra)}")

    log: list[ChangeEntry] = []
    seen = {_input_key(p.name): p for p in learned.params}
    params: list[Param] = []
    for param in published.params:
        other = seen.get(_input_key(param.name))
        if other is None:
            params.append(param)
            continue
        schema = narrower_schema(param.ty, other.ty)
        if schema is None:
            return _apart(published, at, f"incompatible types for input {param.name!r}")
        if schema != thaw_json(param.ty):
            log.append(ChangeEntry(kind="conflict", reason=f"input {param.name!r} narrowed to the observed type", at=at))
        maps = param.maps_to + tuple(m for m in other.maps_to if m not in param.maps_to)
        params.append(param.evolve(ty=schema, maps_to=maps))
    unseen = tuple(p.name for p in published.params if _input_key(p.name) not in seen)
    if unseen:
        log.append(ChangeEntry(kind="merge", reason=f"published inputs not yet seen in use: {', '.join(unseen)}", at=at))

    effect = stricter(published.side_effect, learned.side_effect)
    disagree = published.side_effect != learned.side_effect
    if disagree:
        log.append(ChangeEntry(kind="conflict", reason=f"side effects disagree; the stricter {effect} wins", at=at))
    key = published.op_key.evolve(side_effect=effect)
    required = PauseKind.for_side_effect(effect)
    pause = published.pause or learned.pause
    if required is not None and (pause is None or pause.kind != required):
        pause = PausePoint(kind=required)

    alternates = list(published.alternate_bindings)
    if learned.binding is not None and learned.binding != published.binding:
        alternates.append(AlternateBinding(binding=learned.binding, rung=learned.rung, source=learned.source,
                                           validation=learned.validation, drift=learned.drift))
    alternates += [a for a in learned.alternate_bindings if a not in alternates]
    layouts = list(learned.layouts)
    known = {entry.layout for entry in layouts}
    layouts += [entry for entry in published.layouts if entry.layout not in known]
    post = learned.post + tuple(c for c in published.post if c not in learned.post)
    # A side-effect disagreement means neither validation covers the merged command.
    validation = (ValidationRecord(state=DescriptorState.CANDIDATE, unvalidated_since=at) if disagree
                  else learned.validation).evolve(unseen_params=unseen)
    log.append(ChangeEntry(kind="merge", reason="published contract merged with learned bindings", at=at,
                           detail={"published": published.id, "learned": learned.id}))

    fields: dict[str, Any] = {name: getattr(published, name) for name in Capability.model_fields}
    fields.update(
        id=capability_id(key), op_key=key, op_class=key.op_class, side_effect=effect, pause=pause,
        kind=Kind.ACT if effect.is_write and published.kind is Kind.READ else published.kind,
        params=tuple(params), binding=published.binding or learned.binding,
        layouts=tuple(layouts), alternate_bindings=tuple(alternates),
        steps=published.steps or learned.steps,
        expected=learned.expected if learned.expected.is_exact else published.expected,
        pre=published.pre + tuple(c for c in learned.pre if c not in published.pre), post=post,
        drift=learned.drift, validation=validation, cost=learned.cost,
        fallback_ids=published.fallback_ids + tuple(i for i in learned.fallback_ids if i not in published.fallback_ids),
        version=published.next_version(tuple(params), published.output),
        provenance=published.provenance.evolve(history=published.provenance.history + tuple(log)),
    )
    merged = Capability.model_validate(fields, by_name=True)
    replaces = tuple(dict.fromkeys(i for i in (published.id, learned.id) if i != merged.id))
    return MergeOutcome(preferred=merged, merged=merged, log=tuple(log), replaces=replaces)


def note_result_disagreement(capability: Capability, *, at: datetime | None = None, reason: str) -> Capability:
    """Published and learned answers differ on the same inputs (§11.10.2).

    The published interface is used; the learned bindings are not validated
    until the two agree on a second run.
    """

    def unvalidate(entry: Any) -> Any:
        return entry.evolve(validation=entry.validation.evolve(results_disagree=True))

    history = capability.provenance.history + (ChangeEntry(kind="conflict", reason=reason, at=at),)
    return capability.evolve(
        alternate_bindings=tuple(unvalidate(a) for a in capability.alternate_bindings),
        layouts=tuple(unvalidate(entry) for entry in capability.layouts),
        validation=capability.validation.evolve(results_disagree=True),
        provenance=capability.provenance.evolve(history=history),
    )
