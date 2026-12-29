"""The verified path of a run: acts with their values, dead ends dropped (§15.2.1 step 1).

Why its own shape: the compiler takes the same input from a finished run's
evidence, from the compile lane watching a live run and from a demonstration.
Failed steps, a navigation undone by ``back``, a field retyped, consent banners
and pure looking (scroll, find, wait) are not part of the path.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

from ..ports import CapturedRequest, RunTrace
from ..schema import (ElementDescriptor, Evidence, Expectation, Layout, NodeStatus, PlanProgram, SourcePolicy,
                      TaskState, Verb, Verdict, site_key)
from .text import fold

# Clicks that answer a consent banner: the page runtime handles these itself (§14.10).
_CONSENT = re.compile(r"^(reject all|reject|decline|decline all|accept all|accept|i agree|agree|got it|allow all|"
                      r"only necessary|necessary cookies only|continue without accepting)$")
_DROPPED = frozenset({Verb.SCROLL, Verb.FIND, Verb.WAIT})
_VALUE_VERBS = frozenset({Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD})


@dataclass(frozen=True)
class Act:
    """One verb over one element, with the value it used and what it caused."""

    verb: Verb
    target: ElementDescriptor | None = None
    name: str | None = None  # the input it filled
    value: Any = None
    source: SourcePolicy | None = None
    secret: bool = False  # a vault handle or password: never recorded, never compiled
    url_before: str = ""
    url_after: str = ""
    verdict: Verdict = Verdict.PASSED
    expect: Expectation | None = None
    requests: tuple[CapturedRequest, ...] = ()
    layout: Layout | None = None

    @property
    def site(self) -> str | None:
        for url in (self.url_after, self.url_before):
            if url.startswith(("http://", "https://")):
                return site_key(url)
        return None


@dataclass(frozen=True)
class VerifiedPath:
    node: str
    goal: str
    inputs: Mapping[str, Any]
    acts: tuple[Act, ...]
    requests: tuple[CapturedRequest, ...] = ()
    calls: tuple[Evidence, ...] = ()  # commands the plan called, in order
    confirmed: bool = False  # a write on this path was read back
    plan: PlanProgram | None = None
    evidence: tuple[str, ...] = field(default=())
    options: Mapping[str, Sequence[tuple[str, str]]] = field(default_factory=dict)  # select name -> (value, label)


def _consent(act: Act) -> bool:
    if act.verb is not Verb.CLICK or act.target is None:
        return False
    region = fold(act.target.region)
    return bool(_CONSENT.fullmatch(fold(act.target.name))) and (
        not region or any(w in region for w in ("dialog", "banner", "region", "cookie", "consent")))


def _element(act: Act) -> tuple[Any, ...] | None:
    target = act.target
    return None if target is None else (target.role, target.name, target.region, target.row_key)


def clean(acts: Sequence[Act]) -> tuple[Act, ...]:
    """The path without its dead ends."""

    kept: list[Act] = []
    for act in acts:
        if act.verdict is Verdict.FAILED or act.verb in _DROPPED or _consent(act):
            continue
        if act.verb is Verb.BACK:
            # Undo back to the act that left the page we returned to.
            for index in range(len(kept) - 1, -1, -1):
                if kept[index].url_before == act.url_after and kept[index].url_after != act.url_after:
                    del kept[index:]
                    break
            continue
        if act.verb in _VALUE_VERBS:  # a field filled twice keeps only the last value
            kept = [k for k in kept if not (k.verb in _VALUE_VERBS and _element(k) == _element(act))]
        kept.append(act)
    return tuple(kept)


def _attach_requests(acts: list[Act], requests: Sequence[CapturedRequest]) -> list[Act]:
    """Requests grouped by the step that caused them (``verb:n`` tags), matched from the end.

    Why from the end: evidence does not record the step tag, and the click that
    searches or commits is usually the last of its kind, so it claims its
    requests before an earlier click that caused none.
    """

    groups: list[tuple[str, list[CapturedRequest]]] = []
    for request in requests:
        tag = request.initiator_step or ""
        if not groups or groups[-1][0] != tag:
            groups.append((tag, []))
        groups[-1][1].append(request)
    pointer = len(groups)
    out: list[Act] = []
    for act in reversed(acts):
        found: list[CapturedRequest] = []
        for index in range(pointer - 1, -1, -1):
            tag, group = groups[index]
            if tag.partition(":")[0] == act.verb.value:
                found, pointer = group, index
                break
        out.append(replace(act, requests=tuple(found)))
    return out[::-1]


def _act_of(evidence: Evidence) -> Act | None:
    try:
        verb = Verb(evidence.action.verb)
    except ValueError:
        return None
    arg = evidence.action.args[0] if evidence.action.args else None
    secret = arg is not None and (arg.handle is not None or arg.value == "[REDACTED]")
    check = evidence.check
    return Act(verb=verb, target=evidence.observed.element, name=arg.name if arg else None,
               value=None if arg is None or secret else arg.value, source=arg.source if arg else None,
               secret=secret, url_after=evidence.source.url or "",
               verdict=Verdict.FAILED if check.pre is Verdict.FAILED else check.post or Verdict.UNSURE,
               expect=check.expected)


def _confirmed(evidence: Sequence[Evidence]) -> bool:
    """A write read back as found: the write protocol records a ``confirm`` only then."""

    return any(e.action.verb == "confirm" and e.check.post is not Verdict.FAILED for e in evidence)


def verified_paths(trace: RunTrace) -> list[VerifiedPath]:
    """One path per node that finished ``done``; nothing from a failed or unsure node."""

    by_node: dict[str, list[Evidence]] = {}
    for record in trace.evidence:
        by_node.setdefault(record.node, []).append(record)
    nodes: list[tuple[str, str, dict[str, Any], PlanProgram | None]] = []
    if trace.nodes:
        for node in trace.nodes:
            if node.status is NodeStatus.DONE:
                inputs = {name: value.value for name, value in node.inputs.items()}
                nodes.append((node.id, node.goal, inputs, node.plan))
    elif trace.task.state is TaskState.DONE:
        nodes = [(node_id, trace.task.goal, {}, None) for node_id in by_node]
    paths = []
    for node_id, goal, inputs, plan in nodes:
        evidence = sorted(by_node.get(node_id, ()), key=lambda e: (e.step, e.at))
        acts: list[Act] = []
        previous = ""
        for item in evidence:
            act = _act_of(item)
            if act is None:
                continue
            act = replace(act, url_before=previous or act.url_after)
            previous = act.url_after or previous
            acts.append(act)
        acts = _attach_requests(acts, trace.requests)
        calls = tuple(e for e in evidence if e.action.verb == "call" and e.capability and e.check.post is Verdict.PASSED)
        for act in acts:
            if act.name and act.value is not None:
                inputs.setdefault(act.name, act.value)
        paths.append(VerifiedPath(node=node_id, goal=goal, inputs=inputs, acts=clean(acts), requests=trace.requests,
                                  calls=calls, confirmed=_confirmed(evidence), plan=plan,
                                  evidence=tuple(e.id for e in evidence)))
    return paths


def split_by_site(acts: Sequence[Act]) -> list[tuple[Act, ...]]:
    """Consecutive acts on one site."""

    runs: list[list[Act]] = []
    site: str | None = None
    for act in acts:
        here = act.site
        if not runs or (here is not None and site is not None and here != site):
            runs.append([])
        site = here or site
        runs[-1].append(act)
    return [tuple(run) for run in runs]


def writes(requests: Sequence[CapturedRequest]) -> tuple[CapturedRequest, ...]:
    """The state-changing requests that actually left (a held one did not)."""

    return tuple(r for r in requests if r.method.upper() not in ("GET", "HEAD", "OPTIONS") and not r.held
                 and not (r.method.upper() == "POST" and urlsplit(r.url).path.rstrip("/").endswith("graphql")
                          and (r.request_body or b"").lstrip().startswith(b'{"query":"query')))
