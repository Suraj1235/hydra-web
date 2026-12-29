"""Turning discovered operations into Capability records (§11.10, discovery path).

Why: every published source normalises into one descriptor. A :class:`Draft` is
what a translator saw; :func:`build_capabilities` gives it a key, resolves two
operations that would share one, keeps a second published binding of the same
operation as an alternate, takes the strictest side effect and starts its
health. Nothing here makes a command trusted beyond ``Published``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from ..schema import (AlternateBinding, AuthRequirement, Binding, Capability, ChangeEntry, Condition,
                      ConditionKind, DescriptorState, DisclosureClass, Expectation, GraphQlBinding, GuidedStep,
                      HttpBinding, IdentityMode, Kind, OperationKey, OperationVerb, OutputSchema, Param, PauseKind,
                      PausePoint, Provenance, RedactionRules, Rung, ShapePredicate, SideEffect, Source, Trust,
                      ValidationKind, ValidationRecord, canonical_name, command_name, constants, disclosure_class,
                      is_credential_name, normalize_label, origin_of, stricter)
from .text import DESCRIPTION_MAX, NAME_MAX, clean

# Which published description runs when two describe one operation.
_PRIORITY = (Source.MCP, Source.WEBMCP, Source.UCP, Source.OPENAPI, Source.GRAPHQL, Source.A2A, Source.FILE,
             Source.FEED, Source.SITEMAP)
_LABEL = {Source.MCP: "MCP tool", Source.WEBMCP: "page tool", Source.UCP: "commerce capability",
          Source.OPENAPI: "API operation", Source.GRAPHQL: "GraphQL field", Source.A2A: "agent skill",
          Source.FILE: "published document", Source.FEED: "feed", Source.SITEMAP: "sitemap"}


@dataclass(frozen=True)
class Draft:
    """One operation as a translator saw it, before it has a key."""

    source: Source
    name: str
    verb: OperationVerb
    entity: str
    side_effect: SideEffect
    location: str  # spec URL, server endpoint, page
    description: str = ""
    params: tuple[Param, ...] = ()
    output: OutputSchema = field(default_factory=OutputSchema)
    binding: Binding | None = None
    identity: IdentityMode = IdentityMode.AGENT
    auth: AuthRequirement = AuthRequirement.NONE
    state: DescriptorState = DescriptorState.CANDIDATE
    trust: Trust = Trust.PUBLISHED
    rung: Rung = Rung.L4
    origins: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    variant: str | None = None
    pin: str = ""  # tool_pin of the raw declaration, kept in the changelog to catch a changed tool
    publisher_named: bool = True  # False: the name is ours, so the key names the command (BUILD)


PIN_KEY = "tool_pin"  # not "pin": the secret scanner treats a field called "pin" as a PIN code


def pin_entry(pin: str, at: datetime | None, reason: str) -> ChangeEntry:
    return ChangeEntry(kind="version", reason=reason, at=at, detail={PIN_KEY: pin})


def pin_of(capability: Capability) -> str:
    """The latest pinned hash of the declaration this command came from, or ``""``."""

    for entry in reversed(capability.provenance.history):
        if entry.detail and PIN_KEY in entry.detail:
            return str(entry.detail[PIN_KEY])
    return ""


def _keys(params: Sequence[Param], *, required: bool = False) -> set[str]:
    return {canonical_name(p.name) or normalize_label(p.name) for p in params if p.required or not required}


def _compatible(a: Draft, b: Draft) -> bool:
    """Two sources describing one operation: each one's required inputs are known to the other."""

    return a.source is not b.source and _keys(a.params, required=True) <= _keys(b.params) \
        and _keys(b.params, required=True) <= _keys(a.params)


def _dormant(draft: Draft) -> bool:
    """Listed but unusable (an unadmitted server, another owner's API, another agent)."""

    return draft.state is DescriptorState.OBSERVED


def _distinguishing(group: list[tuple[Draft, list[Draft]]]) -> list[str | None]:
    """The one input (or literal path part) that tells same-verb operations apart.

    The most general operation (no required input of its own, no literal path
    part) keeps the plain key; the others add what sets them apart.
    """

    if len(group) == 1:
        return [None]
    common = set.intersection(*[{p.name for p in d.params} for d, _ in group])
    own = [[p.name for p in d.params if p.required and p.name not in common] for d, _ in group]
    plain = next((i for i, (d, _) in enumerate(group) if not own[i] and not d.variant), None)
    used: set[str] = set()
    chosen: list[str | None] = []
    for index, (draft, _) in enumerate(group):
        if index == plain:
            chosen.append(None)
            continue
        options = own[index] + [draft.variant or ""] + [p.name for p in draft.params
                                                        if not p.required and p.name not in common]
        options.append(normalize_label(draft.name))
        pick = next((o[:64] for o in options if o and o[:64] not in used), f"variant_{index}")
        used.add(pick)
        chosen.append(pick)
    return chosen


def _sensitive(params: Sequence[Param]) -> tuple[str, ...]:
    found = []
    for param in params:
        canonical = canonical_name(param.name)
        if is_credential_name(param.name) or (canonical and disclosure_class(canonical) is DisclosureClass.IDENTIFYING):
            found.append(param.name)
    return tuple(found)


def _origins(draft: Draft) -> tuple[str, ...]:
    found: list[str] = []
    for url in draft.origins:
        try:
            origin = origin_of(url)
        except ValueError:
            continue
        if origin not in found:
            found.append(origin)
    return tuple(found)


def make_capability(draft: Draft, *, site: str, distinguishing: str | None, at: datetime,
                    alternates: Sequence[Draft] = (), name: str | None = None) -> Capability:
    """One descriptor from a draft; raises ``ValueError`` for unsafe or malformed input."""

    effect = stricter(draft.side_effect, *(a.side_effect for a in alternates))
    key = OperationKey(site=site, side_effect=effect, verb=draft.verb, entity=draft.entity[:80],
                       distinguishing_input=distinguishing)
    write = effect.is_write
    label = _LABEL.get(draft.source, "interface")
    description = clean(draft.description, DESCRIPTION_MAX)
    say = f"Call the site's {label} {draft.name}" + (f": {description[:300]}" if description else "")
    expected = Expectation(response=ShapePredicate(status=(200,)), text=f"the {draft.name} {label} succeeds")
    pause = PauseKind.for_side_effect(effect)
    extra = []
    primary_params = {p.name for p in draft.params}
    for other in alternates:
        binding = other.binding
        if binding is None or (isinstance(binding, (HttpBinding, GraphQlBinding))
                               and binding.placeholders() - primary_params):
            continue
        extra.append(AlternateBinding(binding=binding, rung=other.rung, source=other.source))
    tags = tuple(dict.fromkeys([draft.verb.value, draft.entity.lower(), *draft.tags]))
    return Capability.build(
        op_key=key,
        name=clean(name or (draft.name if draft.publisher_named else ""), NAME_MAX) or command_name(key),
        namespace=normalize_label(draft.entity),
        description=description or f"{draft.verb.value} {draft.entity} ({label})",
        intent_tags=tags,
        kind=Kind.ACT if write else Kind.READ,
        rung=draft.rung,
        source=draft.source,
        params=draft.params,
        output=draft.output,
        binding=draft.binding,
        alternate_bindings=tuple(extra),
        steps=(GuidedStep(say=clean(say, 2000), observe=True),),
        expected=expected,
        post=(Condition(kind=ConditionKind.EXPECT, expect=expected),),
        pause=PausePoint(kind=pause) if pause else None,
        auth=draft.auth,
        identity=draft.identity,
        trust=draft.trust,
        validation=ValidationRecord(
            state=draft.state,
            kind=ValidationKind.PUBLISHED_READ if not write and draft.trust is Trust.PUBLISHED else None,
            health=constants.HEALTH_INITIAL,
            unvalidated_since=at,
        ),
        provenance=Provenance(discovered_by=draft.source, discovered_at=at, interface=draft.location[:2000],
                              origins=_origins(draft),
                              history=(pin_entry(draft.pin, at, "declaration pinned at first sight"),)
                              if draft.pin else ()),
        redaction=RedactionRules(sensitive_params=_sensitive(draft.params)),
    )


def build_capabilities(drafts: Sequence[Draft], *, site: str, at: datetime) -> tuple[list[Capability], list[str]]:
    """Keyed descriptors, plus one line per draft that could not become one."""

    grouped: dict[tuple[OperationVerb, str], list[Draft]] = {}
    for draft in drafts:
        grouped.setdefault((draft.verb, draft.entity.lower()), []).append(draft)

    built: list[Capability] = []
    problems: list[str] = []
    ids: set[str] = set()
    names: set[str] = set()
    for group in grouped.values():
        ordered = sorted(group, key=lambda d: (_dormant(d), _PRIORITY.index(d.source) if d.source in _PRIORITY
                                               else len(_PRIORITY)))
        primaries: list[tuple[Draft, list[Draft]]] = []
        for draft in ordered:
            match = next((entry for entry in primaries if _compatible(entry[0], draft)
                          and all(o.source is not draft.source for o in entry[1])), None)
            if match is None:
                primaries.append((draft, []))
            elif _dormant(draft) and not _dormant(match[0]):
                # never an alternate: a fallback must not reach something the person has not admitted
                problems.append(f"{draft.source}:{clean(draft.name, 80)}: duplicates {clean(match[0].name, 80)}; "
                                "listed only until admitted")
            else:
                match[1].append(draft)
        by_effect: dict[SideEffect, list[tuple[Draft, list[Draft]]]] = {}
        for primary, others in primaries:
            effect = stricter(primary.side_effect, *(o.side_effect for o in others))
            by_effect.setdefault(effect, []).append((replace(primary, side_effect=effect), others))
        for same in by_effect.values():
            for (draft, others), distinguishing in zip(same, _distinguishing(same)):
                try:
                    capability = make_capability(draft, site=site, distinguishing=distinguishing, at=at,
                                                 alternates=others)
                    if capability.name in names:
                        capability = capability.evolve(name=command_name(capability.op_key))
                    if capability.name in names:
                        suffix = hashlib.sha256(draft.name.encode()).hexdigest()[:6]
                        capability = capability.evolve(name=f"{capability.name}-{suffix}")
                except ValueError as error:  # includes validation and secret refusals
                    problems.append(f"{draft.source}:{clean(draft.name, 80)}: {clean(error, 200)}")
                    continue
                if capability.id in ids:
                    problems.append(f"{draft.source}:{clean(draft.name, 80)}: same operation as another command")
                    continue
                ids.add(capability.id)
                names.add(capability.name)
                built.append(capability)
    return built, problems
