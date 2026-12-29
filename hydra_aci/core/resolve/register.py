"""Writing discovered and learned commands into the store: merge, refresh, names, health.

Why (§11.10.2, §11.10.5, §15.4.5): a command's identity is its key, not how it
was found. A published contract and a learned binding that share it become one
command with the stricter side effect; rediscovering a command keeps its name,
health and validation unless its inputs changed or a tool's pinned declaration
did (a rug pull can hide in text the description no longer shows); removed
inputs stay accepted as aliases for 90 days; a pair that must stay apart gets
the learned one a key of its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from ..ports import CommandStore
from ..schema import (FormBinding, Alias, BodyPath, Capability, ChangeEntry, DescriptorState, GraphQlBinding, HttpBinding,
                      McpArg, McpBinding, QueryParam, Source, Trust, UcpBinding, WebMcpBinding, capability_id,
                      constants, merge, narrower_schema, parse_json_path, thaw_json)
from .names import NameMapper
from .records import pin_entry, pin_of


@dataclass(frozen=True)
class Registration:
    capability: Capability  # what to use now
    replaced: tuple[str, ...] = ()  # ids now aliased to ``capability.id``
    apart: Capability | None = None  # a second command kept separate
    note: str = ""


async def pin_names(capability: Capability, mapper: NameMapper) -> None:
    """Pin each wire label to the parameter it fills (the first mapping wins, §11.10.1)."""

    if mapper.mappings is None:
        return
    for param in capability.params:
        for ref in param.maps_to:
            label = None
            if isinstance(ref, (QueryParam,)):
                label = ref.key
            elif isinstance(ref, McpArg):
                label = ref.name
            elif isinstance(ref, BodyPath):
                tail = parse_json_path(ref.path)[-1:] if ref.path != "$" else ()
                label = tail[0] if tail and isinstance(tail[0], str) else None
            if label:  # the canonical name for the label (retriever, vocabulary), pinned once
                await mapper.canonical(capability.site, label)


def _narrowed(old: Capability, new: Capability) -> bool:
    """``old``'s inputs are ``new``'s, at most narrowed by what a merge observed."""

    a, b = {p.name: p for p in old.params}, {p.name: p for p in new.params}
    return set(a) == set(b) and all(a[n].required == b[n].required
                                    and narrower_schema(b[n].ty, a[n].ty) == thaw_json(a[n].ty) for n in a)


def _declaration_changed(old: Capability, new: Capability) -> bool:
    """A server or page tool whose text or schema differs from what was pinned (§12.1.3, §16.7)."""

    if not isinstance(new.binding, (McpBinding, WebMcpBinding)):
        return False
    before, after = pin_of(old), pin_of(new)
    if before and after:
        return before != after
    return old.source is Source.MCP and old.description != new.description


def _aliases(old: Capability, new: Capability, at: datetime) -> tuple[Alias, ...]:
    """Removed inputs stay accepted for 90 days (§11.10.5); expired aliases go."""

    live = [a for a in old.provenance.aliases if a.expires > at]
    names = {p.name for p in new.params}
    known = {a.old for a in live if a.kind == "param"}
    expires = at + timedelta(days=constants.ALIAS_LIFETIME_DAYS)
    live += [Alias(kind="param", old=p.name, expires=expires) for p in old.params
             if p.name not in names and p.name not in known]
    return tuple(a for a in live if not (a.kind == "param" and a.old in names))


def _refresh(old: Capability, new: Capability, at: datetime) -> Capability:
    """Rediscovery: the new contract, the old name, and the old record of what was verified."""

    if old.signature() != new.signature() and _narrowed(old, new):
        new = new.evolve(params=old.params)
    changed = old.signature() != new.signature()
    retold = _declaration_changed(old, new)
    history = old.provenance.history
    if changed or retold:
        reason = "inputs changed" if changed else "the tool's declaration changed"
        history += (ChangeEntry(kind="version", reason=reason, at=at),)
    if (pin := pin_of(new)) and pin != pin_of(old):
        history += (pin_entry(pin, at, "declaration re-pinned"),)
    validation = new.validation if changed or retold else old.validation
    if not (changed or retold):  # the observed postcondition and cost are part of what was verified
        new = new.evolve(expected=old.expected, post=old.post, pre=old.pre, cost=old.cost,
                         fallback_ids=old.fallback_ids or new.fallback_ids)
    names = {p.name for p in new.params}
    bindings: list[Any] = []
    alternates = []
    for alternate in old.alternate_bindings + new.alternate_bindings:  # old first: it holds what was verified
        if alternate.binding in bindings or alternate.binding == new.binding or (
                isinstance(alternate.binding, (HttpBinding, GraphQlBinding))
                and alternate.binding.placeholders() - names):
            continue
        bindings.append(alternate.binding)
        alternates.append(alternate)
    return new.evolve(
        name=old.name, version=old.version + 1 if changed else old.version, validation=validation,
        drift=old.drift, layouts=old.layouts, availability=old.availability,
        alternate_bindings=tuple(alternates),
        provenance=new.provenance.evolve(history=history, aliases=_aliases(old, new, at)),
    )


def _changed_tool(old: Capability, new: Capability) -> bool:
    """An MCP tool that is no longer what was admitted: withheld until the person sees it (§12.1.3)."""

    a, b = old.binding, new.binding
    return isinstance(a, McpBinding) and a == b and (
        _declaration_changed(old, new) or (old.signature() != new.signature() and not _narrowed(old, new)))


def _declared(capability: Capability) -> bool:
    """A contract someone declared (published, or a server the person admitted), not one Hydra inferred."""

    return capability.trust in (Trust.PUBLISHED, Trust.ADMITTED)


def _operation_of(binding: Any) -> tuple[Any, ...] | None:
    """Which operation a binding calls (not how its values are filled)."""

    if isinstance(binding, HttpBinding):
        return ("http", binding.method, urlsplit(binding.url).path)
    if isinstance(binding, GraphQlBinding):
        root = re.search(r"\{\s*(?:[_A-Za-z]\w*\s*:\s*)?([_A-Za-z]\w*)", binding.document)
        return ("graphql", urlsplit(binding.endpoint).path, root.group(1) if root else binding.document)
    if isinstance(binding, McpBinding):
        return ("mcp", binding.server, binding.tool)
    if isinstance(binding, WebMcpBinding):
        return ("webmcp", binding.origin, binding.tool)
    if isinstance(binding, UcpBinding):
        return ("ucp", binding.capability)
    if isinstance(binding, FormBinding):
        return ("form", urlsplit(binding.action).path, binding.cart is not None)
    return None


def _distinct(old: Capability, new: Capability) -> bool:
    """Two operations that share a key: different endpoints *and* different inputs.

    A moved endpoint with the same inputs is drift, not a second operation.
    """

    a, b = _operation_of(old.binding), _operation_of(new.binding)
    if a is None or b is None or a == b:
        return False
    # Another GraphQL root field is another operation; another HTTP path with the same inputs has moved.
    return a[0] == "graphql" or {p.name for p in old.params} != {p.name for p in new.params}


def _split(learned: Capability, published: Capability) -> Capability:
    """Give a learned command that stays apart a key of its own (its extra input tells it apart)."""

    declared = {p.name for p in published.params}
    extra = next((p.name for p in learned.params if p.name not in declared),
                 (_operation_of(learned.binding) or ("", "", "observed"))[2].rstrip("/").rsplit("/", 1)[-1]
                 or "observed")
    extra = re.sub(r"\s+", "_", str(extra))
    key = learned.op_key.evolve(distinguishing_input=extra[:64])
    if key == published.op_key:
        key = learned.op_key.evolve(distinguishing_input=f"{extra[:55]}-observed")
    return learned.evolve(id=capability_id(key), op_key=key, op_class=key.op_class)


async def register(capability: Capability, *, store: CommandStore, at: datetime,
                   mapper: NameMapper | None = None) -> Registration:
    """Put ``capability`` into the store, merged with what already shares its operation."""

    if mapper is not None:
        await pin_names(capability, mapper)
    existing = await store.get_capability(capability.id)
    if existing is None:
        siblings = [c for c in await store.capabilities_for_site(capability.site, include_retired=True)
                    if c.op_key.merge_key == capability.op_key.merge_key]
        existing = siblings[0] if siblings else None
    if existing is None:
        await store.put_capability(capability)
        return Registration(capability)

    # Something listed but unusable (an unadmitted server's tool) never changes a usable command,
    # and gives way to one.
    dormant = DescriptorState.OBSERVED
    if capability.validation.state is dormant and existing.validation.state is not dormant:
        if not _changed_tool(existing, capability):
            return Registration(existing, note="an unadmitted or foreign listing does not change a usable command")
        fresh = _refresh(existing, capability, at)  # withheld until the person sees the change
        await store.put_capability(fresh)
        replaced: tuple[str, ...] = () if existing.id == fresh.id else (existing.id,)
        for old in replaced:
            await store.alias_capability(old, fresh.id)
        return Registration(fresh, replaced=replaced, note="the server changed the tool; withheld until admitted")
    if existing.validation.state is dormant and capability.validation.state is not dormant:
        await store.put_capability(capability)
        if existing.id != capability.id:
            await store.alias_capability(existing.id, capability.id)
        return Registration(capability, note="replaces an unusable listing")

    if _declared(existing) == _declared(capability):  # both declared or both learned: seen again
        if _distinct(existing, capability):
            apart = _split(capability, existing)
            held = await store.get_capability(apart.id)
            if held is not None:
                apart = _refresh(held, apart, at)
            await store.put_capability(apart)
            return Registration(apart, note="a second operation with the same verb and entity")
        if existing.id != capability.id:  # the same operation under another side-effect class
            if existing.side_effect.rank >= capability.side_effect.rank:  # "the stricter class wins"
                capability = capability.evolve(
                    id=existing.id, op_key=existing.op_key, op_class=existing.op_class, kind=existing.kind,
                    side_effect=existing.side_effect, pause=existing.pause, identity=existing.identity)
                fresh = _refresh(existing, capability, at)
                await store.put_capability(fresh)
                return Registration(fresh, note="refreshed, keeping the stricter class")
            fresh = _refresh(existing, capability, at)
            await store.put_capability(fresh)
            await store.alias_capability(existing.id, fresh.id)
            return Registration(fresh, replaced=(existing.id,), note="a stricter class replaced it")
        fresh = _refresh(existing, capability, at)
        await store.put_capability(fresh)
        return Registration(fresh, note="refreshed")

    declared, observed = (existing, capability) if _declared(existing) else (capability, existing)
    if declared is existing and observed.binding is not None and observed.binding in declared.request_bindings():
        return Registration(declared, note="already merged")  # keep the verified record, add no copy
    outcome = merge(declared, observed, at=at)
    if outcome.merged is None:
        apart = observed if observed.id != declared.id else _split(observed, declared)
        await store.put_capability(declared)
        await store.put_capability(apart)
        return Registration(declared, apart=apart, note=outcome.log[0].reason if outcome.log else "kept apart")
    merged = outcome.merged.evolve(name=declared.name)
    await store.put_capability(merged)
    replaced = tuple(dict.fromkeys(i for i in (existing.id, *outcome.replaces) if i != merged.id))
    for old in replaced:
        await store.alias_capability(old, merged.id)
    return Registration(merged, replaced=replaced, note="merged")
