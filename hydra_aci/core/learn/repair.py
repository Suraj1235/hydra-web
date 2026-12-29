"""Accept or reject a proposed repair (§15.4.4, LRN-56..60).

Why strict: in a study of 24 release pairs, about 40% of "healed" locators
returned a control with a different function (arXiv:2612.29633), and no score
threshold separated them. So a new element must resolve uniquely **and** look
like the same control; a new request must answer a fresh read with the page's
values; the side-effect class may never change; the first write through a
repaired binding pauses for the person; and a rejected repair counts towards
retirement.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..ports import Page, SideEffectClassifier
from ..schema import (Binding, Capability, ChangeEntry, ElementDescriptor, GraphQlBinding, HttpBinding, Layout,
                      LayoutBinding, Method, PageBinding, SideEffect, ValidationRecord, constants)
from .lifecycle import retire_if_due
from .text import fold

Rerun = Callable[[Capability], Awaitable[tuple[bool, str]]]
"""Run the repaired read in a fresh session and compare it with the page: (matched, why)."""

# The first write through a repaired binding must pause: below the "offered as validated" line.
PAUSE_HEALTH = constants.HEALTH_OFFERED - 0.01
_ROLE_FAMILIES = ({"button", "link", "menuitem", "tab", "clickable"}, {"textbox", "searchbox", "combobox",
                  "spinbutton"}, {"checkbox", "switch", "radio"}, {"option", "menuitemradio", "gridcell"})


@dataclass(frozen=True)
class RepairProposal:
    """What a verified fallback showed: a new request, or new elements for this layout's steps."""

    binding: Binding | None = None
    elements: Mapping[str, ElementDescriptor] = field(default_factory=dict)  # old fingerprint -> new element
    layout: Layout | None = None
    reason: str = "a verified fallback"


@dataclass(frozen=True)
class RepairDecision:
    accepted: bool
    capability: Capability  # updated (accepted) or with the rejection counted
    reason: str = ""


def same_function(old: ElementDescriptor, new: ElementDescriptor) -> bool:
    """The new element is the same kind of control with the same name, target or field."""

    if old.role != new.role and not any(old.role in f and new.role in f for f in _ROLE_FAMILIES):
        return False
    if old.row_key and fold(old.row_key) != fold(new.row_key):
        return False
    if old.name and fold(old.name) == fold(new.name):
        return True
    if old.target and new.target and old.target == new.target:
        return True
    return any(old.attrs.get(k) and old.attrs.get(k) == new.attrs.get(k)
               for k in ("data-testid", "data-test", "name", "autocomplete"))


def _method_of(binding: Any) -> str:
    if isinstance(binding, HttpBinding):
        return binding.method.value
    if isinstance(binding, GraphQlBinding):
        return Method.POST.value if binding.is_mutation else Method.GET.value
    return Method.GET.value


class Repairer:
    def __init__(self, *, classifier: SideEffectClassifier) -> None:
        self.classifier = classifier

    def _effect(self, capability: Capability, proposal: RepairProposal) -> str | None:
        """Why the side-effect class would change, or None."""

        effect = capability.side_effect
        if proposal.binding is not None:
            method = _method_of(proposal.binding)
            url = getattr(proposal.binding, "url", None) or getattr(proposal.binding, "endpoint", None)
            if not effect.is_write and method not in ("GET", "HEAD") and not isinstance(proposal.binding,
                                                                                       GraphQlBinding):
                return "a repair never turns a read into a state-changing request"
            if effect.is_write:
                found = self.classifier.classify(method=method, url=url, declared=effect)
                if method in ("GET", "HEAD") or found.rank > effect.rank:
                    return f"the new request reads as {found.value}, not {effect.value}"
        for descriptor in proposal.elements.values():
            labelled = self.classifier.classify(label=descriptor.name, role=descriptor.role, url=descriptor.target)
            if not effect.is_write and labelled.rank >= SideEffect.SEND.rank:
                return f"{descriptor.name!r} is a {labelled.value} control: a repair never widens a command"
            if effect.is_write and labelled.rank > effect.rank:
                return f"{descriptor.name!r} is a {labelled.value} control, the command is {effect.value}"
        return None

    async def _elements(self, capability: Capability, proposal: RepairProposal, page: Page | None) -> str | None:
        recorded = {str(s.human.target.fingerprint): s.human.target for s in capability.steps
                    if s.human is not None and s.human.target is not None}
        for entry in capability.layouts:
            if isinstance(entry.binding, PageBinding):
                recorded |= {str(h.target.fingerprint): h.target for h in entry.binding.steps if h.target is not None}
        write = capability.side_effect.is_write
        for old_print, new in proposal.elements.items():
            old = recorded.get(old_print)
            if old is None:
                return "the repair names an element the command does not use"
            if not same_function(old, new):
                return f"{new.name!r} does not do what {old.name!r} did"
            if page is not None:
                found = await page.resolve(new, write=write)
                if found.handle is None:
                    return f"{new.name!r} does not resolve uniquely on the live page"
        return None

    async def propose(self, capability: Capability, proposal: RepairProposal, *, at: datetime,
                      page: Page | None = None, rerun: Rerun | None = None) -> RepairDecision:
        """Apply the acceptance rules; the caller stores the returned capability."""

        def reject(reason: str) -> RepairDecision:
            record = capability.validation.record_repair(False)
            return RepairDecision(False, retire_if_due(capability.evolve(validation=record), at), reason)

        if proposal.binding is None and not proposal.elements:
            return RepairDecision(False, capability, "nothing to repair")
        if capability.validation.is_retired(at):
            return RepairDecision(False, capability, "a retired command is not repaired")
        why = self._effect(capability, proposal) or await self._elements(capability, proposal, page)
        if why:
            return reject(why)
        entry = capability.layout_binding(proposal.layout) if proposal.layout is not None else None
        learning = bool(proposal.elements) and proposal.layout is not None and entry is None
        try:
            repaired = self._apply(capability, proposal, at)
        except ValueError as error:
            return reject(f"the repaired command is not valid: {str(error)[:200]}")
        write = capability.side_effect.is_write
        if proposal.binding is not None and not write:
            if rerun is None:
                return RepairDecision(False, capability, "a repaired read needs a fresh re-run first")
            matched, detail = await rerun(repaired)
            if not matched:
                return reject(f"the new request does not match the page: {detail}")
        record: ValidationRecord = repaired.validation
        if write:
            record = record.evolve(health=min(record.health, PAUSE_HEALTH), rejected_repairs=0)
        else:
            record = record.revalidate(at).record_repair(True)
        repaired = repaired.evolve(validation=record)
        if learning:  # a new layout binding spends no repair budget (LRN-59)
            repaired = repaired.evolve(validation=record.evolve(
                rejected_repairs=capability.validation.rejected_repairs))
        return RepairDecision(True, repaired, "learned a binding for this layout" if learning else "repaired")

    def _apply(self, capability: Capability, proposal: RepairProposal, at: datetime) -> Capability:
        """A new version with the new binding or elements; only this layout's binding changes."""

        swaps = dict(proposal.elements)

        def swap(step: Any) -> Any:
            human = step.human if hasattr(step, "human") else step
            if human is None or human.target is None or str(human.target.fingerprint) not in swaps:
                return step
            new = human.evolve(target=swaps[str(human.target.fingerprint)])
            return step.evolve(human=new) if hasattr(step, "human") else new

        steps = tuple(swap(s) for s in capability.steps)
        layouts = list(capability.layouts)
        if swaps and proposal.layout is not None:
            entry = capability.layout_binding(proposal.layout)
            binding = PageBinding(steps=tuple(s.human for s in steps if s.human is not None))
            if entry is None:
                layouts.append(LayoutBinding(layout=proposal.layout, binding=binding, validation=capability.validation,
                                             drift=capability.drift))
            elif isinstance(entry.binding, PageBinding):
                changed = PageBinding(steps=tuple(swap(h) for h in entry.binding.steps))
                elements = tuple(e.evolve(descriptor=swaps.get(str(e.descriptor.fingerprint), e.descriptor))
                                 for e in entry.drift.elements)
                layouts[layouts.index(entry)] = entry.evolve(binding=changed,
                                                             drift=entry.drift.evolve(elements=elements))
        drift = capability.drift.evolve(
            elements=tuple(e.evolve(descriptor=swaps.get(str(e.descriptor.fingerprint), e.descriptor))
                           for e in capability.drift.elements),
            recorded_at=at)
        history = capability.provenance.history + (
            ChangeEntry(kind="repair", reason=proposal.reason[:2000], at=at,
                        detail={"elements": len(swaps), "request": proposal.binding is not None}),)
        changes: dict[str, Any] = {
            "steps": steps, "layouts": tuple(layouts), "drift": drift, "version": capability.version + 1,
            "provenance": capability.provenance.evolve(history=history)}
        if proposal.binding is not None:
            changes["binding"] = proposal.binding
        return capability.evolve(**changes)
