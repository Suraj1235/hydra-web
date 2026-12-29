"""Put a compiled command into the store without giving a new binding old trust.

Why not a plain write: recompiling a command that is already there must add a
validation run to it, not reset or overwrite it; a changed request or new
inputs must not inherit "validated"; a published contract and a learned one
become one command (§11.10.2, the registrar); and a retired command's key may
be learned afresh.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from ..ports import CommandStore
from ..schema import (Availability, Capability, ChangeEntry, DescriptorState, GraphQlBinding, HttpBinding,
                      McpBinding, Trust, UcpBinding, ValidationRun, WebMcpBinding, constants, thaw_json)
from .lifecycle import add_run, validation_kind
from .protocols import Registrar, default_register


def _leaf_keys(value: Any, path: str = "$") -> list[str]:
    if isinstance(value, dict):
        return [k for key, child in value.items() for k in _leaf_keys(child, f"{path}.{key}")]
    return [path]


def _template_path(url: str) -> tuple[str, tuple[str, ...]]:
    parts = urlsplit(url)
    path = re.sub(r"\{[^{}]*\}", "{}", parts.path)
    keys = tuple(sorted(k for k, _ in parse_qsl(parts.query, keep_blank_values=True)))
    return path, keys


def operation_of(capability: Capability) -> tuple[Any, ...]:
    """How a command calls the site, without the parts that differ between runs (host, values)."""

    binding = capability.binding
    if isinstance(binding, HttpBinding):
        body = () if binding.body is None else tuple(sorted(_leaf_keys(thaw_json(binding.body.template))))
        producers = tuple(sorted(_template_path(v.request.url)[0] for v in binding.derived if v.request is not None))
        return ("http", binding.method, *_template_path(binding.url), body, producers)
    if isinstance(binding, GraphQlBinding):
        return ("graphql", urlsplit(binding.endpoint).path, " ".join(binding.document.split()))
    if isinstance(binding, McpBinding):
        return ("mcp", binding.server, binding.tool)
    if isinstance(binding, (WebMcpBinding, UcpBinding)):
        return (binding.type, getattr(binding, "tool", None) or getattr(binding, "capability", None))
    steps = tuple((s.human.verb, s.human.target.role, s.human.target.name) for s in capability.steps
                  if s.human is not None and s.human.target is not None and s.human.verb.value != "open")
    return ("page", steps)


def inputs_of(capability: Capability) -> frozenset[tuple[str, str]]:
    return frozenset((p.name, str(thaw_json(p.ty).get("type", ""))) for p in capability.params)


def _declared(capability: Capability) -> bool:
    return capability.trust in (Trust.PUBLISHED, Trust.ADMITTED)


class Admitter:
    def __init__(self, store: CommandStore, *, registrar: Registrar = default_register) -> None:
        self.store = store
        self.registrar = registrar

    async def admit(self, candidate: Capability, *, at: datetime, run: ValidationRun | None = None) -> Capability:
        """Store ``candidate``; ``run`` is what the compiling run itself showed."""

        existing = await self._existing(candidate)
        if existing is None:
            return await self.registrar(_with(candidate, run), store=self.store, at=at)
        if existing.availability is Availability.RETIRED or existing.validation.is_retired(at):
            fresh = _with(candidate, run).evolve(version=existing.version + 1)
            await self.store.put_capability(fresh)
            return fresh
        if _declared(existing) and not _declared(candidate):
            return await self.registrar(candidate, store=self.store, at=at)  # the publisher's contract leads
        if inputs_of(existing) != inputs_of(candidate):
            return await self.registrar(_with(candidate, run), store=self.store, at=at)  # a new version
        if operation_of(existing) == operation_of(candidate):
            updated = _add_layouts(existing, candidate)
            seen = {e for earlier in existing.validation.runs for e in earlier.evidence}
            if run is not None and not seen & set(run.evidence):  # the same run is counted once
                # A later run than the one that taught it: none of that run's warm state (LRN-47).
                updated = add_run(updated, run.evolve(fresh_session=True))
            await self.store.put_capability(updated)
            return updated
        return await self._changed_binding(existing, candidate, at=at, run=run)

    async def _existing(self, candidate: Capability) -> Capability | None:
        found = await self.store.get_capability(candidate.id)
        if found is not None:
            return found
        siblings = [c for c in await self.store.capabilities_for_site(candidate.site, include_retired=True)
                    if c.op_key.merge_key == candidate.op_key.merge_key]
        return siblings[0] if siblings else None

    async def _changed_binding(self, existing: Capability, candidate: Capability, *, at: datetime,
                               run: ValidationRun | None) -> Capability:
        """The same operation and inputs, reached another way."""

        record = existing.validation
        healthy = record.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED) and not record.demoted \
            and record.health >= constants.HEALTH_OFFERED
        if candidate.binding is None and existing.binding is not None:
            updated = _add_layouts(existing, candidate)  # a page path beside the request, for this layout
            await self.store.put_capability(updated)
            return updated
        if existing.binding is not None and healthy:
            return existing  # a healthy verified request is not replaced by an unverified one
        # Lifting (no request before) or replacing a broken request: unvalidated until it is checked.
        adopted = _with(candidate, run).evolve(
            version=existing.version + 1 if existing.version + 1 < 2**32 else existing.version,
            layouts=_add_layouts(existing, candidate).layouts,
            provenance=candidate.provenance.evolve(history=existing.provenance.history + (
                ChangeEntry(kind="version", reason="a new request for this operation", at=at),)),
        )
        await self.store.put_capability(adopted)
        return adopted


def _with(candidate: Capability, run: ValidationRun | None) -> Capability:
    if candidate.validation.kind is None:
        candidate = candidate.evolve(validation=candidate.validation.evolve(kind=validation_kind(candidate)))
    return add_run(candidate, run) if run is not None else candidate


def _add_layouts(existing: Capability, candidate: Capability) -> Capability:
    """Keep what is there; a layout with no binding yet learns one (LRN-59)."""

    known = {(e.layout.form_factor, e.layout.variant.host, e.layout.variant.landmarks) for e in existing.layouts}
    added = [e for e in candidate.layouts
             if (e.layout.form_factor, e.layout.variant.host, e.layout.variant.landmarks) not in known]
    if not added:
        return existing
    layouts: Sequence[Any] = (*existing.layouts, *added)
    updated = existing.evolve(layouts=tuple(layouts))
    if existing.side_effect.is_write:  # the first write through a new layout pauses for the person (LRN-57)
        updated = updated.evolve(validation=updated.validation.evolve(
            health=min(updated.validation.health, constants.HEALTH_OFFERED - 0.01)))
    return updated
