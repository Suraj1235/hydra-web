"""A write a page's buttons send, learned by pressing them where it cannot leave (§12.2.2, §15.1.8).

The request the gate held is templated (the record's id and the person's own values become inputs, the
rest stays as the site sends it) and the press path is kept as the command's human face for that layout.
The command is a candidate: every run goes through the page under the person's pause, and sends only if
the page would send exactly the request shown (§11.10.3). A new layout learns its own path; a changed
one is repaired; neither can change what is sent (§15.4.4).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from ..page.press import Pressed
from ..ports import CapturedRequest, SideEffectClassifier
from ..safety import GuardedRequest, read_body
from ..safety.gate import is_antiforgery_name
from ..safety.payload import Unreadable, leaves, show_path
from ..schema import (AuthRequirement, BodyPath, BodyTemplate, Capability, ChangeEntry, Condition, ConditionKind,
                      DescriptorState, DriftFingerprint, ElementFingerprint, ElementRef, Expectation,
                      GuidedStep, HttpBinding, HumanStep, IdentityMode, Kind, LayoutBinding, Method, OperationKey,
                      OperationVerb, OutputSchema, PageBinding, Param, ParamRef, PauseKind, PausePoint, PredicateOp,
                      Provenance, QueryParam, RequestFingerprint, Rung, ShapePredicate, SideEffect, Source,
                      SourcePolicy, TokenPos, Trust, UrlToken, ValidationKind, ValidationRecord, ValuePredicate,
                      Verb, origin_of, stricter)
from ..resolve.schemas import field_classes
from .text import date_forms, fold, is_iso_date, safe_label

__all__ = ["carries", "compile_press", "expected_of", "relearned", "shown_as"]

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_PERSONAL = re.compile(r"\b(name|e ?mail|phone|mobile|telephone)\b")
# The goal's verb -> what the command makes (and so what the site calls the result).
_MAKES = {**dict.fromkeys(("book", "reserve", "rent", "hold"), (OperationVerb.CREATE, "booking")),
          **dict.fromkeys(("order", "buy", "purchase"), (OperationVerb.SUBMIT, "order"))}
_RECORD_NAMES = {"booking": "booking_reference", "order": "order_number"}
# Words a button uses for the goal's verb: "Reserve spot" and "Confirm booking" book; "Add to cart" does not order.
_SAYS = {**dict.fromkeys(("book", "reserve", "rent", "hold"), r"book|booking|reserve|reservation|rsvp|register|hold|rent"),
         **dict.fromkeys(("order", "buy", "purchase"), r"order|buy|purchase|check ?out|pay")}
_DATETIME = re.compile(r"^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d)")


def shown_as(value: Any) -> tuple[str, ...]:
    """The ways a page may show a record's value."""

    if isinstance(value, bool) or value is None or isinstance(value, (Mapping, list, tuple)):
        return ()
    text = str(value)
    if is_iso_date(text):
        return date_forms(text)
    if stamp := _DATETIME.match(text):
        return (*date_forms(stamp[1]), stamp[2])
    return (text,)


def _is_record(key: str, value: Any, record_id: str) -> bool:
    """Whether a field names the record: its id, under an id-like key when the id is short or a bare number."""

    if isinstance(value, bool) or str(value) != record_id:
        return False
    return len(record_id) >= 3 and not record_id.isdigit() or re.search(r"(?i)id$", key) is not None


def carries(request: CapturedRequest, record_id: str) -> bool:
    """Whether a state-changing request names this record in its address or body."""

    if request.method.upper() not in _WRITE_METHODS:
        return False
    parts = urlsplit(request.url)
    if record_id in {unquote(s) for s in parts.path.split("/")} | {v for _, v in parse_qsl(parts.query)}:
        return True
    parsed = _body(request)
    return parsed is not None and any(_is_record(_leaf_key(path), value, record_id)
                                      for path, value in _leaves(parsed[0]).items())


def _param_name(key: str, taken: set[str]) -> str:
    base = re.sub(r"\W", "_", key).strip("_") or "value"
    if base[0].isdigit():
        base = f"v_{base}"
    name, number = base[:60], 2
    while name in taken:
        name, number = f"{base[:60]}_{number}", number + 1
    taken.add(name)
    return name


def _leaf_key(path: tuple[str | int, ...]) -> str:
    return next((k for k in reversed(path) if isinstance(k, str)), "value")


def _body(request: CapturedRequest) -> tuple[Any, str] | None:
    """The parsed body and its content type; None when it cannot be checked field by field."""

    content_type = next((v for k, v in request.request_headers.items() if k.lower() == "content-type"), "")
    if not request.request_body:
        return {}, content_type
    try:
        return read_body(request.request_headers, request.request_body), content_type
    except Unreadable:
        return None


def _leaves(data: Any) -> dict[tuple[str | int, ...], Any]:
    """Every field of a body as the commit gate reads it; anti-forgery tokens left out."""

    return {path: value for path, value in leaves(data) if path and not is_antiforgery_name(_leaf_key(path))}


def _set(data: Any, path: tuple[str | int, ...], value: Any) -> None:
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value


class _Inputs:
    """The command's parameters, named after where the request puts them."""

    def __init__(self) -> None:
        self.params: dict[str, Param] = {}
        self.refs: dict[str, list[Any]] = {}
        self.names: set[str] = set()

    def add(self, key: str, param: Mapping[str, Any], ref: Any) -> str:
        name = next((n for n, p in self.params.items() if p.description == param.get("description")), None)
        if name is None:
            name = _param_name(key, self.names)
            self.params[name] = Param(name=name, **param)
            self.refs[name] = []
        self.refs[name].append(ref)
        return name

    def built(self) -> tuple[Param, ...]:
        return tuple(p.evolve(maps_to=tuple(dict.fromkeys(self.refs[n]))) for n, p in self.params.items())


def compile_press(found: Pressed, *, record: Mapping[str, Any], noun: str, read_name: str,
                  inputs: Mapping[str, Any], verbs: Sequence[str], page_url: str, site: str, at: datetime,
                  classifier: SideEffectClassifier) -> Capability | None:
    """A candidate write from a held press; None when its request does not name the record pressed for."""

    request = found.request
    method = request.method.upper()
    parsed = _body(request)
    record_id = str(record.get("id", ""))
    verb = next((v for v in (fold(w).split()[0] for w in verbs if fold(w)) if v.isalpha()), "submit")
    said = re.compile(rf"\b({_SAYS.get(verb, verb)})\b")
    pressed = [fold(s.target.name) for s in found.steps if s.verb is Verb.CLICK and s.target is not None]
    if method not in _WRITE_METHODS or parsed is None or not record_id or not any(map(said.search, pressed)):
        return None  # not the act the goal asks for
    body, content_type = parsed
    made = _Inputs()
    named = dict(ty={"type": "string"}, required=True, source_policy=SourcePolicy.PAGE_OPTION,
                 description=f"which {noun}: the id of a row of the {read_name} results")
    typed = {s.value.name for s in found.steps if s.verb is Verb.TYPE and isinstance(s.value, ParamRef)}
    fields: dict[str, str] = {}  # input key typed or held -> param name

    def given(key: str, value: Any, ref: Any) -> str | None:
        """A parameter for a value the person or a page field gave; None for the site's own constant."""

        text = str(value)
        if isinstance(value, bool) or len(text) < 3:
            return None
        field_ = next((d for d, held in found.fields if held == text), None)
        input_ = next((k for k, v in inputs.items() if not isinstance(v, (Mapping, list)) and str(v) == text), None)
        if field_ is None and input_ is None:
            return None
        label = safe_label(field_.name, 200) if field_ is not None else key.replace("_", " ")
        refs = (ref,) if field_ is None else (ref, ElementRef(descriptor=field_.evolve(near=(), name_vec=None)))
        name = made.add(key, dict(ty={"type": "string"}, description=label,
                                             required=field_ is None or input_ in typed,
                                             source_policy=SourcePolicy.GOAL), refs[0])
        made.refs[name].extend(refs[1:])
        if input_ is not None:
            fields[input_] = name
        return name

    parts = urlsplit(request.url)
    segments = []
    for index, segment in enumerate(parts.path.split("/")):
        if unquote(segment) == record_id:
            name = made.add(f"{noun}_id", named, UrlToken(position=TokenPos(index=max(index - 1, 0))))
            segment = "{" + name + "}"
        segments.append(segment)
    query = []
    for key, value in _pairs(parts.query):
        if value == record_id:
            query.append(f"{quote(key)}={{{made.add(f'{noun}_id', named, QueryParam(key=key))}}}")
        elif (slot := given(key, value, QueryParam(key=key))) is not None:
            query.append(f"{quote(key)}={{{slot}}}")
        else:
            query.append(f"{quote(key)}={quote(value, safe=',:')}")
    template: Any = _copy(body)
    for path, value in _leaves(body).items():
        key = _leaf_key(path)
        if _is_record(key, value, record_id):
            name = made.add(key if key != "id" else f"{noun}_id", named, BodyPath(path=show_path(path)))
            _set(template, path, "{" + name + "}")
        elif (found_name := given(key, value, BodyPath(path=show_path(path)))) is not None:
            _set(template, path, "{" + found_name + "}")
    if not any(p.source_policy is SourcePolicy.PAGE_OPTION for p in made.params.values()):
        return None  # it does not act on the record it was pressed for
    url = f"{parts.scheme}://{parts.netloc}{'/'.join(segments)}" + (f"?{'&'.join(query)}" if query else "")
    binding = HttpBinding(method=Method(method), url=url,
                          headers={"Content-Type": content_type} if content_type else {},
                          body=BodyTemplate(content_type=content_type or "application/json", template=template)
                          if request.request_body else None)

    personal = any(_PERSONAL.search(fold(p.description)) for p in made.params.values()
                   if p.source_policy is SourcePolicy.GOAL)
    effects = [SideEffect.REVERSIBLE, classifier.classify(method=method, url=request.url)]
    effects += [classifier.classify(label=s.target.name, role=s.target.role) for s in found.steps
                if s.verb is Verb.CLICK and s.target is not None]
    if personal:
        effects.append(SideEffect.SEND)  # it is sent in the person's name (§16.4)
    effect = stricter(*effects)
    operation, entity = _MAKES.get(verb, (OperationVerb.SUBMIT, noun))
    record_name = _RECORD_NAMES.get(entity, "reference")
    schema = {"type": "object", "properties": {record_name: {"type": "string"}, "status": {"type": "string"}}}
    expected = Expectation(response=ShapePredicate(status=(200, 201, 204)))
    steps = tuple(_renamed(s, fields) for s in found.steps)
    guided = _guided(steps, expected)
    record_ = ValidationRecord(state=DescriptorState.CANDIDATE, kind=ValidationKind.LEARNED_ACT, unvalidated_since=at)
    elements = _fingerprints(steps)
    drift = DriftFingerprint(
        requests=(RequestFingerprint(method=Method(method), url=url, status=0),), elements=elements, recorded_at=at)
    pause = PauseKind.for_side_effect(effect)
    sends = f"{method} {urlsplit(url).path}"
    return Capability.build(
        op_key=OperationKey(site=site, side_effect=effect, verb=operation, entity=entity),
        name=f"{verb}_{noun}"[:64], namespace=noun,
        description=f"Press the site's buttons to {verb} one {noun}: it sends {sends} for the {noun} you "
                    f"name, from {read_name}. Shown to the person before it is sent",
        intent_tags=tuple(dict.fromkeys((verb, entity, noun))), kind=Kind.ACT, rung=Rung.L3,
        source=Source.OBSERVED_REQUEST, params=made.built(),
        output=OutputSchema(schema_=schema, classes=field_classes(schema)), binding=binding, steps=guided,
        expected=expected, post=(Condition(kind=ConditionKind.EXPECT, expect=expected),),
        layouts=(LayoutBinding(layout=found.layout, validation=record_, drift=drift,
                               binding=PageBinding(steps=steps)),),
        pause=PausePoint(kind=pause) if pause else None, auth=AuthRequirement.NONE,
        identity=IdentityMode.PERSON_SESSION, trust=Trust.LEARNED, validation=record_, drift=drift,
        provenance=Provenance(
            discovered_by=Source.DOM, discovered_at=at, interface=page_url[:2000],
            origins=tuple(dict.fromkeys((origin_of(page_url), origin_of(request.url)))),
            history=(ChangeEntry(kind="version", reason="learned by pressing the page's buttons; nothing was sent",
                                 at=at),)))


def _pairs(query: str) -> list[tuple[str, str]]:
    """The query's fields but its anti-forgery tokens, which the page supplies each time."""

    return [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if not is_antiforgery_name(k)]


def _copy(data: Any) -> Any:
    """``data`` without its anti-forgery fields: the page supplies them each time, nothing stores them."""

    if isinstance(data, Mapping):
        return {k: _copy(v) for k, v in data.items() if not is_antiforgery_name(str(k))}
    if isinstance(data, (list, tuple)):
        return [_copy(v) for v in data]
    return data


def _renamed(step: HumanStep, fields: Mapping[str, str]) -> HumanStep:
    """A typed step refers to the command's parameter, not to the goal value it came from."""

    if step.verb is Verb.TYPE and isinstance(step.value, ParamRef) and step.value.name in fields:
        return step.evolve(value=ParamRef(name=fields[step.value.name]))
    return step


def _guided(steps: Sequence[HumanStep], expected: Expectation) -> tuple[GuidedStep, ...]:
    out = []
    for index, step in enumerate(steps):
        assert step.target is not None
        label = safe_label(step.target.name, 200) or step.target.role
        if step.verb is Verb.TYPE and isinstance(step.value, ParamRef):
            say = f'type {{{step.value.name}}} into "{label}"'
            expect = Expectation(element=step.target, value=ValuePredicate(op=PredicateOp.NOT_EMPTY))
        elif index == len(steps) - 1:
            say, expect = f'press "{label}"; this sends it', expected
        else:
            say, expect = f'press "{label}"', Expectation(element=steps[index + 1].target)
        out.append(GuidedStep(say=say[:2000], human=step, expect=expect))
    return tuple(out)


def _fingerprints(steps: Sequence[HumanStep]) -> tuple[ElementFingerprint, ...]:
    return tuple(ElementFingerprint(descriptor=s.target, score=1.0, write=s.verb is Verb.CLICK)
                 for s in steps if s.target is not None)


def _same(wanted: Any, sent: Any) -> bool:
    if isinstance(wanted, bool) or isinstance(sent, bool):
        return wanted is sent
    return str(wanted) == str(sent)


def _slot(template: Any) -> str | None:
    match = re.fullmatch(r"\{([\w.]+)\}", template) if isinstance(template, str) else None
    return match[1] if match else None


def expected_of(capability: Capability, args: Mapping[str, Any], request: CapturedRequest) -> GuardedRequest | None:
    """The one request the gate may let through, when ``request`` is this command with these inputs; else None."""

    binding = capability.binding
    parsed = _body(request)
    if not isinstance(binding, HttpBinding) or request.method.upper() != binding.method.value or parsed is None:
        return None
    wanted, actual = urlsplit(binding.url), urlsplit(request.url)
    ours, theirs = wanted.path.split("/"), actual.path.split("/")
    if (wanted.scheme, wanted.netloc) != (actual.scheme, actual.netloc) or len(ours) != len(theirs):
        return None
    pairs = [(a, unquote(b)) for a, b in zip(ours, theirs, strict=True)]
    sent_query = dict(_pairs(actual.query))
    template_query = dict(_pairs(wanted.query))
    if set(sent_query) != set(template_query):
        return None
    pairs += [(template_query[k], sent_query[k]) for k in template_query]
    for template, value in pairs:
        name = _slot(template)
        if name is None:
            if template != value:
                return None
        elif name in args and not _same(args[name], value):
            return None
    template_body = binding.body.template if binding.body is not None else {}
    shape, sent = _leaves(template_body), _leaves(parsed[0])
    if set(shape) != set(sent):
        return None
    bound: dict[str, Any] = {}
    fixed: dict[str, Any] = {}
    for path, template in shape.items():
        name = _slot(template)
        if name is None:
            fixed[show_path(path)] = sent[path]
        elif name in args and not _same(args[name], sent[path]):
            return None
        else:
            bound[show_path(path)] = sent[path]
    return GuardedRequest(method=binding.method.value, url_pattern=request.url, body_fields=bound, constants=fixed)


def _signature(steps: Sequence[HumanStep]) -> tuple[str, ...]:
    """What kind of presses a path makes, whatever record they were for and however far it had to page."""

    words = [((s.target.name or "").split() or [""])[0].casefold() for s in steps
             if s.verb is Verb.CLICK and s.target is not None]
    return tuple(w for i, w in enumerate(words) if i == 0 or words[i - 1] != w)


def relearned(capability: Capability, found: Pressed, *, at: datetime) -> Capability | None:
    """``capability`` with the path a confirmed run used, when its layout did not hold that path.

    A layout without a path learns one; a changed path on the same layout is a repair and a new version
    (LRN-58, 59). The request, so what is sent, never changes here.
    """

    held = [e for e in capability.layouts if isinstance(e.binding, PageBinding)
            and e.layout.form_factor == found.layout.form_factor and e.layout.same_page_as(found.layout)]
    names = {p.name for p in capability.params}
    steps = tuple(s for s in found.steps if not (isinstance(s.value, ParamRef) and s.value.name not in names))
    if held and _signature(held[0].binding.steps) == _signature(steps):  # type: ignore[union-attr]
        return None
    record = capability.validation
    drift = capability.drift.evolve(elements=_fingerprints(steps), recorded_at=at)
    entry = LayoutBinding(layout=found.layout, binding=PageBinding(steps=steps), validation=record, drift=drift)
    layouts = [e for e in capability.layouts if e not in held] + [entry]
    reason = "repaired: the page's controls changed" if held else "learned the path on this layout"
    history = capability.provenance.history + (
        ChangeEntry(kind="repair" if held else "version", reason=reason, at=at),)
    return capability.evolve(layouts=tuple(layouts), provenance=capability.provenance.evolve(history=history),
                             version=capability.version + 1 if held else capability.version)
