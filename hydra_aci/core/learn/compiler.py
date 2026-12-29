"""Compile verified runs into commands (§15.2, LRN-10, LRN-39..41).

Why in this order: take the verified path; turn the goal's literals into typed
parameters with source policies; lift to the request the act caused (one L3
binding serves every layout) and keep the human-face steps as the fallback;
write plain steps with checkable expectations; set the postcondition from the
result's shape and the side-effect class and pause from what was observed.

Safety rules that hold by construction:

* no value a run typed is stored: steps and URL patterns refer to parameters;
* a path with a secret in it is not compiled (sign-in and payment are the
  person's);
* a write is compiled only when it was read back (LRN-34), and its class is the
  strictest of the request and the control.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from ..ports import CapturedRequest, Clock, RequestTemplater, SideEffectClassifier, Snapshot
from ..schema import (AuthRequirement, BodyPath, Capability, ChangeEntry, Condition, ConditionKind, DescriptorState,
                      DriftFingerprint, ElementDescriptor, ElementFingerprint, Expectation, GuidedStep,
                      HumanStep, IdentityMode, Kind, Layout, LayoutBinding, OperationKey, OperationVerb,
                      PageBinding, Param, ParamRef, PauseKind, PausePoint, PredicateOp, Provenance, QueryParam, Rung,
                      SideEffect, SideEffectLabel, Source, SourcePolicy, Trust, UrlToken, ValidationRecord, ValuePredicate,
                      Verb, canonical_entity, json_path_values, origin_of, site_key, stricter)
from ..resolve.template import TemplateContext
from .acts import Act, VerifiedPath, split_by_site, writes
from .lifecycle import validation_kind
from .text import date_forms, fold, is_iso_date, param_name, safe_label, url_pattern, value_schema

logger = logging.getLogger("hydra_aci.core.learn.compiler")

Namer = Callable[..., tuple[OperationVerb, str, str | None]]

_FIELDS = frozenset({"textbox", "searchbox", "combobox", "spinbutton"})
_TOGGLES = frozenset({"checkbox", "switch", "radio"})
_SUGGESTIONS = frozenset({"option", "menuitem", "listitem", "gridcell", "clickable"})
_DATE_WORDS = re.compile(r"\b(date|depart|departure|return|check.?in|check.?out|day|when)\b")
_MONTH_NAV = re.compile(r"(?i)\b(next|previous|prev)\s+month\b|^[\u2039\u203a<>\u2190\u2192]$")
_CLASSED = frozenset({SideEffect.SEND, SideEffect.IDENTITY, SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE})
_DATA_TYPES = ("json",)


def _derive_operation(name: str, **kwargs: Any) -> tuple[OperationVerb, str, str | None]:
    """The same naming rule discovery and templating use, so two paths mint one key."""

    from ..resolve.names import derive_operation

    return derive_operation(name, **kwargs)


def _json(body: bytes | None) -> Any:
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _has_list(data: Any) -> bool:
    return isinstance(data, list) or isinstance(data, Mapping) and any(isinstance(v, list) for v in data.values())


def _result_request(request: CapturedRequest) -> bool:
    """A response that looks like results: a list of data, or a results page with inputs in its URL."""

    if request.method.upper() != "GET" or request.status is None or not 200 <= request.status < 300:
        return False
    kind = next((v for k, v in request.response_headers.items() if k.lower() == "content-type"), "")
    if request.resource_type == "document":
        return bool(urlsplit(request.url).query)
    return any(t in kind for t in _DATA_TYPES) and _has_list(_json(request.response_body))


def segments(acts: Sequence[Act]) -> list[tuple[Act, ...]]:
    """One segment per operation: it ends at a commit, or at a click that brought results."""

    out: list[list[Act]] = [[]]
    for act in acts:
        out[-1].append(act)
        if writes(act.requests) or act.verb is Verb.CLICK and any(_result_request(r) for r in act.requests):
            out.append([])
    return [tuple(segment) for segment in out if segment]


def _wire_values(value: Any) -> set[str]:
    if isinstance(value, bool):
        return {"true", "1", "on", "yes"} if value else {"false", "0", "off", "no"}
    forms = {str(value).casefold()}
    if is_iso_date(value):
        forms |= set(date_forms(value)) | {value.replace("-", "")}
    return forms


def _wire_of(capability: Capability, name: str, requests: Sequence[CapturedRequest]) -> set[str]:
    """What a captured request carried where this parameter goes."""

    param = next(p for p in capability.params if p.name == name)
    found: set[str] = set()
    for request in requests:
        parts = urlsplit(request.url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        body = _json(request.request_body)
        for ref in param.maps_to:
            if isinstance(ref, QueryParam):
                found |= {v.casefold() for k, v in query if k == ref.key}
            elif isinstance(ref, BodyPath) and body is not None:
                found |= {str(v).casefold() for v in json_path_values(body, ref.path)}
            elif isinstance(ref, BodyPath) and request.request_body:
                key = ref.path.removeprefix("$.")
                form = parse_qsl(request.request_body.decode("utf-8", errors="replace"), keep_blank_values=True)
                found |= {v.casefold() for k, v in form if k == key}
            elif isinstance(ref, UrlToken):
                pieces = [s for s in parts.path.split("/") if s]
                if ref.position.index < len(pieces):
                    found.add(pieces[ref.position.index].casefold())
    return found


def option_labels(param: Param) -> dict[str, str]:
    """A choice parameter's shown labels by wire value, from its ``value = label`` description."""

    values = {str(v).casefold() for v in param.ty.get("enum") or ()}
    found = {}
    for piece in param.description.removeprefix("options: ").split("; "):
        value, sep, label = piece.partition(" = ")
        if sep and value.strip().casefold() in values:
            found[value.strip().casefold()] = label
    return found


def labelled(label: str, value: Any) -> bool:
    """Whether an option's label says this value ("Zurich (ZRH)" says Zurich)."""

    return isinstance(value, str) and len(value) >= 3 and f" {fold(value)} " in f" {fold(label)} "


def param_map(capability: Capability, requests: Sequence[CapturedRequest],
              values: Mapping[str, Any]) -> dict[str, str]:
    """Which parameter of a templated command each input value fills."""

    names = [p.name for p in capability.params]
    mapping = {key: key for key in values if key in names}
    for name in names:
        if name in mapping.values():
            continue
        wire = _wire_of(capability, name, requests)
        labels = option_labels(next(p for p in capability.params if p.name == name))
        said = [labels[w] for w in wire if w in labels]
        matches = [key for key, value in values.items() if key not in mapping
                   and (wire & _wire_values(value) or any(labelled(label, value) for label in said))]
        if len(matches) == 1:
            mapping[matches[0]] = name
    return mapping


def _clean_descriptor(target: ElementDescriptor) -> ElementDescriptor:
    """What a stored step keeps of an element: no neighbouring text or vector ids."""

    name = safe_label(target.name, 200) if target.name else target.name
    return target.evolve(name=name, near=(), name_vec=None)


def _names_value(target: ElementDescriptor | None, values: Mapping[str, Any]) -> list[str]:
    """The inputs whose value the element's own name or row carries."""

    if target is None:
        return []
    text = f" {fold(target.name)} {fold(target.row_key)} "
    found = []
    for name, value in values.items():
        if isinstance(value, (bool, type(None))):
            continue
        forms = set(date_forms(value)) if is_iso_date(value) else {fold(str(value))}
        if any(len(form) >= 2 and f" {form} " in text for form in forms):
            found.append(name)
    return found


def _is_date_field(act: Act) -> bool:
    target = act.target
    if act.verb is not Verb.CLICK or target is None or target.role not in _FIELDS:
        return False
    return bool(_DATE_WORDS.search(fold(f"{target.name} {' '.join(target.attrs.values())}")))


def merge_gestures(acts: Sequence[Act], values: Mapping[str, Any]) -> list[Act]:
    """Turn widget gestures into one value act: typeahead picks, date pickers, toggles."""

    out: list[Act] = []
    index = 0
    while index < len(acts):
        act = acts[index]
        following = acts[index + 1] if index + 1 < len(acts) else None
        if act.verb is Verb.TYPE and following is not None and following.verb is Verb.CLICK \
                and following.target is not None and following.target.role in _SUGGESTIONS \
                and act.value is not None and str(act.value).casefold() in (following.target.name or "").casefold():
            out.append(replace(act, verb=Verb.CHOOSE, url_after=following.url_after,
                               requests=act.requests + following.requests, expect=None))
            index += 2
            continue
        if _is_date_field(act):
            used = index + 1
            picked: str | None = None
            while used < len(acts) and acts[used].verb is Verb.CLICK:
                clicked = acts[used].target
                if clicked is None:
                    break
                label = clicked.name or ""
                day = next((k for k, v in values.items() if is_iso_date(v)
                            and any(form == fold(label) for form in date_forms(v))), None)
                if day is None and not _MONTH_NAV.search(label):
                    break
                picked = day or picked
                used += 1
                if day is not None:
                    break
            if picked is not None:
                last = acts[used - 1]
                out.append(replace(act, verb=Verb.CHOOSE, name=picked, value=values[picked],
                                   source=SourcePolicy.GOAL, url_after=last.url_after, expect=None,
                                   requests=tuple(r for a in acts[index:used] for r in a.requests)))
                index = used
                continue
        if act.verb is Verb.CLICK and act.target is not None and act.target.role in _TOGGLES:
            label = param_name(act.target.name)
            known = label if label in values else None
            out.append(replace(act, verb=Verb.CHOOSE, name=known or label,
                               value=values.get(known, True) if known else True,
                               source=act.source or SourcePolicy.PAGE_OPTION))
            index += 1
            continue
        out.append(act)
        index += 1
    return out


class Compiler:
    def __init__(self, *, templater: RequestTemplater, classifier: SideEffectClassifier, clock: Clock,
                 namer: Namer = _derive_operation) -> None:
        self.templater = templater
        self.classifier = classifier
        self.clock = clock
        self.namer = namer

    # -- requests ---------------------------------------------------------------------

    def from_requests(self, requests: Sequence[CapturedRequest], inputs: Mapping[str, Any],
                      snapshot: Snapshot | None = None,
                      options: Mapping[str, Sequence[tuple[str, str]]] | None = None) -> list[Capability]:
        """Candidate request commands, each seeing the earlier requests as possible producers."""

        template_all = getattr(self.templater, "template_all", None)
        if template_all is not None:
            context = {"context": TemplateContext(options=options)} if options else {}
            found: list[Capability] = template_all(requests, snapshot=snapshot, inputs=inputs, **context)
            return found
        found = []
        for request in requests:
            try:
                command = self.templater.template(request, snapshot=snapshot, inputs=inputs)
            except ValueError as error:  # one refused record never loses the site's other commands
                logger.warning("a request on %s gave no command: %s", request.url.split("?")[0][:200], error)
                continue
            if command is not None:
                found.append(command)
        return found

    # -- a verified path --------------------------------------------------------------

    def compile_path(self, path: VerifiedPath, *, layout: Layout | None = None,
                     snapshot: Snapshot | None = None) -> list[Capability]:
        found: dict[str, Capability] = {}
        for run in split_by_site(path.acts):
            for segment in segments(run):
                try:
                    capability = self.compile_segment(segment, path, layout=layout, snapshot=snapshot)
                except ValueError as error:  # one refused record never loses the site's other commands
                    logger.warning("a path on %s gave no command: %s", segment[0].site, error)
                    continue
                if capability is not None:
                    found[capability.id] = capability
        return list(found.values())

    def compile_segment(self, acts: Sequence[Act], path: VerifiedPath, *, layout: Layout | None = None,
                        snapshot: Snapshot | None = None) -> Capability | None:
        site = next((a.site for a in acts if a.site), None)
        if site is None or any(a.secret for a in acts):
            return None
        requests = tuple(r for a in acts for r in a.requests)
        sent = writes(requests)
        if sent and not path.confirmed:
            return None  # a write that was not read back is never compiled (LRN-34)
        typed = {a.name: a.value for a in acts if a.name and a.value is not None and a.verb is not Verb.READ}
        context = {k: v for k, v in path.inputs.items() if not isinstance(v, (dict, list, type(None)))}
        values = {**context, **typed}
        acts = merge_gestures(acts, values)
        typed = {a.name: a.value for a in acts if a.name and a.value is not None and a.verb is not Verb.READ}
        values = {**context, **typed}
        sources = {a.name: a.source for a in acts if a.name and a.source}
        lifted = self._lift(site, path.requests or requests, requests, values, typed, sent, snapshot, path.options)
        if lifted is not None:
            capability, mapping = lifted
            return self._finish_lifted(capability, mapping, acts, values, sources, layout)
        return self._page_command(site, acts, typed, sources, sent, layout)

    def _lift(self, site: str, requests: Sequence[CapturedRequest], own: Sequence[CapturedRequest],
              values: Mapping[str, Any], typed: Mapping[str, Any], sent: Sequence[CapturedRequest],
              snapshot: Snapshot | None,
              options: Mapping[str, Sequence[tuple[str, str]]]) -> tuple[Capability, dict[str, str]] | None:
        """The request command that does everything the acts typed, or None.

        Every captured request may supply a looked-up value; the command itself
        must be one this segment caused (when its requests are known).
        """

        wanted = {name for name, value in typed.items() if not isinstance(value, bool) or value}
        if not requests or not (own or wanted):
            return None
        best: tuple[tuple[int, int, int], Capability, dict[str, str]] | None = None
        for order, candidate in enumerate(self.from_requests(requests, values, snapshot, options)):
            if candidate.site != site or candidate.side_effect.is_write != bool(sent) \
                    or own and not _sends(candidate, sent or own):
                continue
            mapping = param_map(candidate, requests, values)
            if wanted - set(mapping):
                continue  # it would ignore something the run chose
            score = (len(candidate.output.source_paths) > 0, len(mapping), order)
            if best is None or score > best[0]:
                best = ((int(score[0]), score[1], score[2]), candidate, mapping)
        return None if best is None else (best[1], best[2])

    def _finish_lifted(self, capability: Capability, mapping: Mapping[str, str], acts: Sequence[Act],
                       values: Mapping[str, Any], sources: Mapping[str, SourcePolicy | None],
                       layout: Layout | None) -> Capability:
        """The request command with the human-face steps kept as its fallback."""

        inverse = {param: key for key, param in mapping.items()}
        params = []
        for param in capability.params:
            policy = sources.get(inverse.get(param.name, ""))
            params.append(param.evolve(source_policy=policy) if policy else param)
        steps = self.guided(acts, {key: mapping[key] for key in mapping}, values)
        now = self.clock.now()
        history = capability.provenance.history + (
            ChangeEntry(kind="version", reason="compiled from a verified run", at=now),)
        record = capability.validation.evolve(kind=validation_kind(capability), unvalidated_since=now)
        fields: dict[str, Any] = {"params": tuple(params), "validation": record,
                                  "provenance": capability.provenance.evolve(history=history)}
        humans = tuple(s.human for s in steps if s.human is not None)
        unfilled = any(s.human is None for s in steps)
        usable = bool(humans) and not unfilled and all(
            h.value is None or getattr(h.value, "name", None) in {p.name for p in params} for h in humans)
        if usable:
            fields["steps"] = steps
            if layout is not None:
                fields["layouts"] = (LayoutBinding(layout=layout, binding=PageBinding(steps=humans),
                                                   validation=record),)
        return capability.evolve(**fields)

    # -- the human face -------------------------------------------------------------

    def guided(self, acts: Sequence[Act], names: Mapping[str, str],
               values: Mapping[str, Any]) -> tuple[GuidedStep, ...]:
        """Plain steps with checkable expectations; values appear only as parameters."""

        refs = {key: values[key] for key in names}
        by_param = {names[key]: values[key] for key in names}
        steps: list[GuidedStep] = []
        acts = list(acts)
        if acts and acts[0].verb is not Verb.OPEN and acts[0].url_before.startswith(("http://", "https://")):
            entry = url_pattern(acts[0].url_before, by_param)
            steps.append(GuidedStep(
                say=f"open {urlsplit(entry).path or '/'}",
                human=HumanStep(verb=Verb.OPEN, target=ElementDescriptor(role="document", target=entry)),
                expect=Expectation(url=_path_of(entry))))
        for index, act in enumerate(acts):
            following = acts[index + 1] if index + 1 < len(acts) else None
            step = self._step(act, following, names, refs, by_param)
            if step is not None:
                steps.append(step)
        return tuple(steps)

    def _step(self, act: Act, following: Act | None, names: Mapping[str, str], refs: Mapping[str, Any],
              by_param: Mapping[str, Any]) -> GuidedStep | None:
        target = act.target
        label = safe_label(target.name if target else None)
        if act.verb is Verb.OPEN:
            url = url_pattern(act.url_after or (target.target if target else "") or "", by_param)
            return GuidedStep(say=f"open {urlsplit(url).path or '/'}",
                              human=HumanStep(verb=Verb.OPEN, target=ElementDescriptor(role="document", target=url)),
                              expect=Expectation(url=_path_of(url)))
        if target is None:
            return None
        if act.verb in (Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD):
            param = names.get(act.name or "")
            if param is None:
                return GuidedStep(say=f'fill "{label}" with a value the person gives', observe=True)
            word = {Verb.TYPE: "type", Verb.CHOOSE: "choose", Verb.UPLOAD: "upload"}[act.verb]
            joiner = "into" if act.verb is Verb.TYPE else "in"
            clean = _clean_descriptor(target)
            value = refs.get(act.name or "")
            if is_iso_date(value) or isinstance(value, bool):
                check = ValuePredicate(op=PredicateOp.NOT_EMPTY)  # the field formats it its own way
            else:
                check = ValuePredicate(op=PredicateOp.CONTAINS, ref=ParamRef(name=param))
            return GuidedStep(say=f'{word} {{{param}}} {joiner} "{label}"',
                              human=HumanStep(verb=act.verb, target=clean, value=ParamRef(name=param)),
                              expect=Expectation(element=clean, value=check))
        if act.verb is Verb.CLICK:
            carried = _names_value(target, refs)
            if carried:  # a choice made from what the page offered: chosen again each time
                listed = ", ".join(f"{{{names[k]}}}" for k in carried)
                return GuidedStep(say=f"pick the result matching {listed}", observe=True,
                                  expect=self._click_expect(act, None, by_param))
            verb = "follow" if target.role == "link" else "press"
            return GuidedStep(say=f'{verb} "{label}"',
                              human=HumanStep(verb=Verb.CLICK, target=_clean_descriptor(target)),
                              expect=self._click_expect(act, following, by_param))
        if act.verb is Verb.READ:
            return GuidedStep(say=f'read "{label}"', human=HumanStep(verb=Verb.READ, target=_clean_descriptor(target)))
        return None

    def _click_expect(self, act: Act, following: Act | None, by_param: Mapping[str, Any]) -> Expectation:
        if act.url_after and act.url_after != act.url_before:
            return Expectation(url=_path_of(url_pattern(act.url_after, by_param)))
        if act.expect is not None and act.expect.is_exact and act.expect.url is None and act.expect.value is None \
                and act.expect.element is not None and not _names_value(act.expect.element, by_param):
            return Expectation(element=_clean_descriptor(act.expect.element))
        if following is not None and following.target is not None and following.verb is not Verb.OPEN \
                and not _names_value(following.target, by_param):
            return Expectation(element=_clean_descriptor(following.target))
        return Expectation()

    def _page_command(self, site: str, acts: Sequence[Act], typed: Mapping[str, Any],
                      sources: Mapping[str, SourcePolicy | None], sent: Sequence[CapturedRequest],
                      layout: Layout | None) -> Capability | None:
        names: dict[str, str] = {}
        for field in typed:
            names[field] = param_name(field, names.values())
        steps = self.guided(acts, names, {**typed})
        humans = tuple(s.human for s in steps if s.human is not None)
        if not any(h.verb is not Verb.OPEN for h in humans) and not names:
            return None  # opening a page is not an operation
        params = tuple(Param(name=names[k], ty=value_schema(v), required=True,
                             source_policy=sources.get(k) or SourcePolicy.GOAL) for k, v in typed.items())
        # The control that names the operation: the last click that is not itself a chosen result.
        commit = next((a for a in reversed(acts) if a.verb is Verb.CLICK and a.target is not None
                       and not _names_value(a.target, typed)), None)
        effect = self.effect_of(acts, sent)
        final = next((a.url_after for a in reversed(acts) if a.url_after), "")
        entry = next((a.url_before or a.url_after for a in acts), "")
        verb, entity = self._operation(commit, effect, commit.url_after if commit else final, typed, sent)
        key = OperationKey(site=site, side_effect=effect, verb=verb, entity=entity)
        by_param = {names[k]: v for k, v in typed.items()}
        expected = Expectation()
        if final and final != entry:
            expected = Expectation(url=_path_of(url_pattern(final, by_param)))
        elif steps and steps[-1].expect.is_exact:
            expected = steps[-1].expect
        now = self.clock.now()
        record = ValidationRecord(state=DescriptorState.CANDIDATE, unvalidated_since=now)
        label = None
        if effect.is_write and commit is not None and commit.target is not None and commit.target.name:
            label = SideEffectLabel(label=safe_label(commit.target.name, 200), role=commit.target.role)
        fingerprint = DriftFingerprint(
            elements=tuple(ElementFingerprint(descriptor=_clean_descriptor(h.target), score=1.0,
                                              write=effect.is_write and h.verb is Verb.CLICK)
                           for h in humans if h.target is not None and h.verb is not Verb.OPEN),
            url_patterns=tuple(dict.fromkeys(_path_of(url_pattern(u, by_param)) for u in (entry, final) if u)),
            side_effect_label=label, recorded_at=now)
        identity = IdentityMode.PERSON_SESSION if effect.is_write else IdentityMode.AGENT
        pause = PauseKind.for_side_effect(effect)
        listed = f" with {', '.join(names.values())}" if names else ""
        origins = tuple(dict.fromkeys(origin_of(u) for a in acts for u in (a.url_before, a.url_after)
                                      if u.startswith(("http://", "https://")) and site_key(u) == site))
        capability = Capability.build(
            op_key=key, description=f"{verb.value} {entity} on {site}{listed}",
            kind=Kind.ACT if effect.is_write else Kind.READ, rung=Rung.L1, source=Source.DOM, params=params,
            steps=steps, expected=expected,
            post=(Condition(kind=ConditionKind.EXPECT, expect=expected),) if expected.is_exact else (),
            layouts=(LayoutBinding(layout=layout, binding=PageBinding(steps=humans), validation=record,
                                   drift=fingerprint),) if layout is not None and humans else (),
            pause=PausePoint(kind=pause) if pause else None,
            auth=AuthRequirement.SESSION if identity is IdentityMode.PERSON_SESSION else AuthRequirement.NONE,
            identity=identity, trust=Trust.LEARNED, validation=record, drift=fingerprint,
            provenance=Provenance(discovered_by=Source.DOM, discovered_at=now, origins=origins,
                                  history=(ChangeEntry(kind="version", reason="compiled from a verified run",
                                                       at=now),)))
        return capability.evolve(validation=record.evolve(kind=validation_kind(capability)))

    def effect_of(self, acts: Sequence[Act], sent: Sequence[CapturedRequest]) -> SideEffect:
        """The strictest of every state-changing request and every control that says it changes things."""

        effects = [SideEffect.READ]
        for request in sent:
            effects.append(stricter(SideEffect.REVERSIBLE,
                                    self.classifier.classify(method=request.method, url=request.url)))
        for act in acts:
            if act.verb is not Verb.CLICK or act.target is None:
                continue
            labelled = self.classifier.classify(label=act.target.name, role=act.target.role, url=act.target.target)
            if labelled in _CLASSED or (sent and writes(act.requests) and labelled.is_write):
                effects.append(labelled)
        return stricter(*effects)

    def _operation(self, commit: Act | None, effect: SideEffect, final: str, typed: Mapping[str, Any],
                   sent: Sequence[CapturedRequest]) -> tuple[OperationVerb, str]:
        label = fold(commit.target.name if commit is not None and commit.target else "")
        path = _without_values(urlsplit(sent[-1].url if sent else final).path, typed)
        inputs = tuple(typed)
        collection = bool(urlsplit(final).query) or "search" in label or "find" in label
        hint = None
        if commit is not None and commit.target is not None:
            hint = next((w for w in reversed(label.split()) if canonical_entity(w)), None)
        verb, entity, _ = self.namer(
            label if effect.is_write else ("search" if collection else ""),
            method=sent[-1].method if sent else "GET", path=path, write=effect.is_write, collection=collection,
            filtered=bool(inputs), entity_hint=hint, inputs=inputs)
        return verb, entity


def _sends(capability: Capability, requests: Sequence[CapturedRequest]) -> bool:
    """Whether one of these requests is the command's own call."""

    binding = capability.binding
    url = getattr(binding, "url", None) or getattr(binding, "endpoint", None)
    if url is None:
        return False
    pattern = re.compile("[^/]+".join(re.escape(part) for part in re.split(r"\{[^{}]*\}", urlsplit(url).path)))
    return any(pattern.fullmatch(urlsplit(r.url).path) for r in requests)


def _without_values(path: str, values: Mapping[str, Any]) -> str:
    """The path without segments that carry a typed value: they name one record, not the operation."""

    words = {w for v in values.values() if isinstance(v, str) for w in fold(v).split() if len(w) >= 3}
    kept = [s for s in path.split("/") if s and not words & set(fold(s).split())]
    return "/" + "/".join(kept)


def _path_of(pattern: str) -> str:
    """A URL pattern without its origin, so it holds wherever the site is served."""

    parts = urlsplit(pattern)
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
