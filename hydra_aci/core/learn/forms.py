"""Search forms on a settled page: find them, fill them from the goal, replay a command's steps.

Why here: the explore loop learns a site's search request by submitting its form
once with the goal's own values (never invented ones), and validation needs what
the site shows for given inputs. Both act only on a page with no write gate, so
the runtime holds every state-changing request (§15.1.5): a form that posts is
never sent. Sign-in, payment and account forms are never touched.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

from ..ports import ActReport, ElementCandidate, Page, Snapshot
from ..schema import (Capability, ComponentKind, ComponentOp, ElementDescriptor, HumanStep, ParamRef, Verb,
                      canonical_name, url_matches)
from .acts import Act
from .text import fold, is_iso_date

logger = logging.getLogger("hydra_aci.core.learn")

_FIELD_ROLES = frozenset({"textbox", "searchbox", "combobox", "spinbutton", "checkbox", "switch", "radio", "slider"})
_SUBMIT = re.compile(r"\b(search|find|show|go|look|apply|filter|see|check|view|submit)\b")
# Forms Hydra never fills while looking around: accounts, money, messages.
_PRIVATE_FIELD = re.compile(r"\b(password|passwd|otp|card|cvc|cvv|iban|email|e mail|phone|username|login)\b")
_CONCEPTS: Mapping[str, str] = {
    "from": "origin", "leaving from": "origin", "departure": "origin", "departure city": "origin",
    "flying from": "origin", "to": "destination", "going to": "destination", "arrival": "destination",
    "flying to": "destination", "when": "date", "day": "date", "departure date": "date", "depart on": "date",
    "depart": "date", "check in": "check_in", "check out": "check_out", "return date": "return_on",
    "where": "location", "area": "location", "near": "location", "passengers": "people", "travellers": "people",
    "travelers": "people", "adults": "people", "guests": "people", "party size": "people", "people": "people",
    "covers": "people", "q": "query", "search": "query", "keyword": "query", "keywords": "query",
}
_GROUPS = (frozenset({"date", "depart_on", "start_date", "check_in"}), frozenset({"check_out", "end_date", "return_on"}),
           frozenset({"people", "adults", "covers"}), frozenset({"location", "city", "area", "destination"}),
           frozenset({"query", "q"}))


@dataclass(frozen=True)
class SearchForm:
    fields: tuple[ElementCandidate, ...]
    submit: ElementCandidate
    kinds: Mapping[str, ComponentKind]  # by handle


def concept(label: str | None) -> str:
    words = fold(label)
    return _CONCEPTS.get(words) or canonical_name(words.replace(" ", "_")) or words.replace(" ", "_")


def match_input(element: ElementCandidate, inputs: Mapping[str, Any], taken: set[str]) -> str | None:
    """The one goal value that belongs in this field, by its label or name attribute."""

    d = element.descriptor
    wanted = {concept(d.name), concept(d.attrs.get("name"))} - {""}
    for key in inputs:
        if key in taken or isinstance(inputs[key], (dict, list)):
            continue
        key_concept = concept(key.replace("_", " "))
        if key_concept in wanted or key in wanted:
            return key
        if any(key_concept in group or key in group for group in _GROUPS
               if any(w in group for w in wanted)):
            return key
    return None


def find_forms(snapshot: Snapshot) -> list[SearchForm]:
    """A submit control with the fields in the same region (one command per form, not per control)."""

    kinds = {str(c.state.get("handle")): c.kind for c in snapshot.components}
    forms: list[SearchForm] = []
    for button in snapshot.elements:
        d = button.descriptor
        submits = d.role == "button" and (d.attrs.get("type") == "submit" or _SUBMIT.search(fold(d.name)))
        if not submits or d.region is None:
            continue
        fields = tuple(e for e in snapshot.elements if e.descriptor.role in _FIELD_ROLES and e.visible
                       and e.descriptor.region == d.region and e.enabled)
        if not fields or any(_PRIVATE_FIELD.search(fold(f"{e.descriptor.name} {e.descriptor.attrs.get('type', '')} "
                                                        f"{e.descriptor.attrs.get('autocomplete', '')}"))
                             for e in fields):
            continue
        if not any(f.fields == fields for f in forms):
            forms.append(SearchForm(fields, button, {f.handle: kinds[f.handle] for f in fields if f.handle in kinds}))
    return forms


_CHOSEN = frozenset({ComponentKind.TYPEAHEAD, ComponentKind.COMBOBOX, ComponentKind.SELECT,
                     ComponentKind.DATE_PICKER, ComponentKind.DATE_RANGE})


def _verb_for(element: ElementCandidate, kind: ComponentKind | None) -> Verb:
    if element.options or kind in _CHOSEN or element.descriptor.role in ("checkbox", "switch", "radio"):
        return Verb.CHOOSE
    return Verb.TYPE


class FormDriver:
    async def fill(self, page: Page, form: SearchForm, inputs: Mapping[str, Any]) -> list[Act] | None:
        """Fill the form from the goal and submit it; None when a value could not be put in.

        Every act is recorded as a run would record it, so the compiler treats a
        probe like any other verified run.
        """

        matched: list[tuple[ElementCandidate, str]] = []
        taken: set[str] = set()
        for field in form.fields:
            key = match_input(field, inputs, taken)
            if key is not None:
                matched.append((field, key))
                taken.add(key)
        if not matched:
            return None
        acts: list[Act] = []
        for field, key in matched:
            found = await page.resolve(field.descriptor)
            if found.handle is None:
                return None
            act = await self._put(page, field, found.handle, form.kinds.get(field.handle), key, inputs[key])
            if act is None:
                return None
            acts.append(act)
        found = await page.resolve(form.submit.descriptor)
        if found.handle is None:
            return None
        before = await page.url()
        report = await page.act(HumanStep(verb=Verb.CLICK, target=form.submit.descriptor), found.handle)
        if not report.performed:
            return None
        await page.settle()
        acts.append(Act(verb=Verb.CLICK, target=form.submit.descriptor, url_before=before, url_after=await page.url(),
                        requests=report.requests))
        return acts

    async def _put(self, page: Page, field: ElementCandidate, handle: str, kind: ComponentKind | None, key: str,
                   value: Any) -> Act | None:
        before = await page.url()
        verb, report = await put_value(page, field.descriptor, handle, kind, _verb_for(field, kind), value)
        if report is None or not report.performed:
            logger.info("could not put %s into %r: %s", key, field.descriptor.name,
                        report.detail if report else "no value of this kind fits")
            return None
        await page.settle()
        return Act(verb=verb, target=field.descriptor, name=key, value=value, url_before=before,
                   url_after=await page.url(), requests=report.requests)


async def put_value(page: Page, target: ElementDescriptor, handle: str, kind: ComponentKind | None, verb: Verb,
                    value: Any) -> tuple[Verb, ActReport | None]:
    """Put one value into one field, the same way when probing and when replaying.

    A date picker takes an ISO date through its component. A typeahead with
    several matching suggestions takes the site's first, as the compiled lookup
    will (``$[0]``); one that offers nothing takes free text. A select never
    guesses. Read probes only: a write is never filled here.
    """

    if kind in (ComponentKind.DATE_PICKER, ComponentKind.DATE_RANGE):
        if not is_iso_date(value):
            return verb, None
        return Verb.CHOOSE, await page.component(target, ComponentOp.SET, {"value": value})
    text = str(value).lower() if isinstance(value, bool) else str(value)
    step = HumanStep(verb=verb, target=target, value=ParamRef(name="value"))
    report = await page.act(step, handle, value=text)
    if report.performed or kind is not ComponentKind.TYPEAHEAD:
        return verb, report
    picked = await _top_suggestion(page, text)
    if picked is None:  # the field offers nothing: free text is what it takes
        return Verb.TYPE, await page.act(step.evolve(verb=Verb.TYPE), handle, value=text)
    return verb, picked


async def _top_suggestion(page: Page, text: str) -> ActReport | None:
    await page.settle()
    snapshot = await page.snapshot()
    wanted = f" {fold(text)} "
    offered = [e for e in snapshot.elements if e.descriptor.role == "option" and e.visible
               and wanted in f" {fold(e.descriptor.name)} "]
    if not offered:
        return None
    return await page.act(HumanStep(verb=Verb.CLICK, target=offered[0].descriptor), offered[0].handle)


async def replay(page: Page, capability: Capability, args: Mapping[str, Any], *,
                 base_url: str | None = None) -> str | None:
    """Do a command's read steps on a page with these inputs and return what the site shows.

    None when a step cannot be done. A write stops before its first control that
    commits (the dry run of §15.3); nothing it sends can leave a read-only page.
    """

    kinds: dict[str, ComponentKind] = {}
    steps = [s for s in capability.steps if s.human is not None]
    if capability.side_effect.is_write and steps:
        last_click = max((i for i, s in enumerate(steps) if s.human and s.human.verb is Verb.CLICK), default=len(steps))
        steps = steps[:last_click]
    for step in steps:
        human = step.human
        assert human is not None
        if human.verb is Verb.OPEN:
            target = human.target.target if human.target else None
            if not target:
                return None
            url = urljoin(base_url or f"https://{capability.site}/", target)
            for name, value in args.items():
                url = url.replace(f"{{{name}}}", str(value))
            if "{" in urlsplit(url).path:
                return None
            await page.goto(url)
            continue
        if human.target is None:
            continue
        snapshot = await page.snapshot()
        kinds = {str(c.element.fingerprint): c.kind for c in snapshot.components}
        found = await page.resolve(human.target)
        if found.handle is None:
            return None
        value = args.get(human.value.name) if isinstance(human.value, ParamRef) else None
        if isinstance(human.value, ParamRef):
            if value is None:
                return None
            kind = kinds.get(str(human.target.fingerprint)) or next(
                (c.kind for c in snapshot.components if c.element.name == human.target.name), None)
            _, report = await put_value(page, human.target, found.handle, kind, human.verb, value)
        else:
            report = await page.act(human, found.handle)
        if report is None or not report.performed:
            return None
        await page.settle()
        if step.expect.url and not url_matches(_filled(step.expect.url, args), await page.url()):
            logger.info("after %r the page was not where expected", step.say)
    snapshot = await page.snapshot()
    return snapshot.text


def _filled(pattern: str, args: Mapping[str, Any]) -> str:
    for name, value in args.items():
        pattern = pattern.replace(f"{{{name}}}", str(value))
    return pattern

