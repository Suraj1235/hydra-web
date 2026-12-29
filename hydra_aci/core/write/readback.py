"""The site's current state, read before a commit (duplicates) and after it (confirm).

Why: §14.7 makes the re-read a rule of every write rather than a habit of a
model. A listing is the site's own record (an order list, a sent folder), read
through the highest rung; the difference between two listings is what a commit
did.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol

from ..execute.types import CredentialProvider
from ..ports import BoundArg, BrowserHost, CommandStore, ExecutionContext, Executor, StepResult
from ..schema import (AuthRequirement, Capability, Evidence, FailureClass, FormBinding, GraphQlBinding, HttpBinding, IdentityMode,
                      Kind, OperationVerb, TimedValue, Verdict, WebMcpBinding, canonical_json, jsonable)
from .intents import digest

__all__ = ["CapabilityReadBack", "Listing", "ReadBack", "Record", "record_from_row", "record_key"]

logger = logging.getLogger("hydra_aci.core.write")

_KEY_FIELDS = ("id", "order_id", "booking_id", "reservation_id", "message_id", "reference", "ref", "number",
               "confirmation", "code", "uid", "uuid")


#: What a write's own verb creates: the list that shows it, whatever entity the write names.
_CREATES = {"book": ("booking", "reservation"), "reserve": ("reservation", "booking"), "order": ("order",),
            "buy": ("order", "booking"), "checkout": ("order",), "send": ("message",), "post": ("message",),
            "pay": ("payment",), "hold": ("hold",), "subscribe": ("subscription",)}


def records_made(capability: Capability) -> tuple[str, ...]:
    words = {w.lower() for w in re.findall(r"[A-Z]?[a-z]+", capability.name)}
    return tuple(dict.fromkeys(kind for word in words if word in _CREATES for kind in _CREATES[word]))


@dataclass(frozen=True)
class Record:
    key: str
    fields: Mapping[str, Any]


@dataclass(frozen=True)
class Listing:
    ok: bool
    records: tuple[Record, ...] = ()
    complete: bool = True  # every record was read (no page cut short)
    evidence: tuple[Evidence, ...] = ()
    detail: str = ""

    def keys(self) -> frozenset[str]:
        return frozenset(r.key for r in self.records)


class ReadBack(Protocol):
    async def listing(self, capability: Capability, args: Mapping[str, BoundArg],
                      context: ExecutionContext) -> Listing | None:
        """The records a commit of ``capability`` would change; None when the site shows none."""
        ...


def record_key(fields: Mapping[str, Any], entity: str = "") -> str:
    """The site's id for a record, else a digest of its values."""

    lowered = {str(k).lower().replace("-", "_"): v for k, v in fields.items()}
    for name in (f"{entity.lower()}_id", *_KEY_FIELDS):
        value = lowered.get(name)
        if value not in (None, "") and not isinstance(value, (Mapping, list, tuple)):
            return str(value)
    return "row_" + digest(jsonable(dict(fields)))[:24]


def record_from_row(row: Mapping[str, TimedValue], entity: str = "") -> Record:
    """A step result's row (``orders[3].id``) as a record with plain field names."""

    fields = {re.sub(r"^.*\[\d+\]\.", "", name): jsonable(value.value) for name, value in row.items()}
    return Record(record_key(fields, entity), fields)


class CapabilityReadBack:
    """Run the site's own list (or get) command for the write's entity.

    For a page write the read gets its own tab (``browser``), so it never
    navigates the filled form away between preparing and clicking.
    """

    def __init__(self, commands: CommandStore, executor: Executor, *, browser: BrowserHost | None = None,
                 credentials: CredentialProvider | None = None, forms: ReadBack | None = None) -> None:
        self.commands, self.executor, self.browser = commands, executor, browser
        self.credentials, self.forms = credentials, forms

    async def reader_for(self, capability: Capability,
                         args: Mapping[str, BoundArg]) -> tuple[Capability, dict[str, BoundArg]] | None:
        if isinstance(capability.binding, FormBinding):  # its own pages show the result
            return None
        entity, made = capability.op_key.entity.lower(), records_made(capability)
        order = {OperationVerb.LIST: 0, OperationVerb.SEARCH: 1, OperationVerb.GET: 2}
        found: list[tuple[int, int, int, str, Capability, dict[str, BoundArg]]] = []
        page_tool = isinstance(capability.binding, WebMcpBinding)
        for candidate in await self.commands.capabilities_for_site(capability.site):
            if page_tool and isinstance(candidate.binding, WebMcpBinding):
                continue  # the site's page code cannot vouch for its own write (SCH-43)
            verb = candidate.op_key.verb
            named = f"{candidate.name} {candidate.op_key.entity}".lower()
            lists_made = any(kind in named for kind in made)
            if candidate.kind is not Kind.READ or verb not in order \
                    or not (lists_made or candidate.op_key.entity.lower() == entity):
                continue
            required = [p.name for p in candidate.params if p.required]
            if any(name not in args for name in required):
                continue  # it needs something this write does not have
            given = {name: args[name] for name in required}
            found.append((0 if lists_made else 1, order[verb], len(required), candidate.id, candidate, given))
        if not found:
            return None
        *_, reader, given = min(found, key=lambda item: item[:4])
        return reader, given

    async def listing(self, capability: Capability, args: Mapping[str, BoundArg],
                      context: ExecutionContext) -> Listing | None:
        if isinstance(capability.binding, FormBinding):
            return await self.forms.listing(capability, args, context) if self.forms is not None else None
        picked = await self.reader_for(capability, args)
        if picked is None:
            shown = getattr(self.forms, "site_records", None)
            if isinstance(capability.binding, WebMcpBinding) and shown is not None:
                return await shown(capability, args, context)  # the site's own pages, at the human face (L1)
            return None
        reader, given = picked
        if (self.credentials is not None and reader.identity is IdentityMode.PERSON_SESSION
                and capability.auth is AuthRequirement.NONE
                and isinstance(capability.binding, (HttpBinding, GraphQlBinding))
                and self.credentials.handle_for(capability) is None):
            # The write needs no sign-in and goes out with no session: read it back the same way.
            reader = reader.evolve(identity=IdentityMode.AGENT)
        result = await self._run(capability, reader, given, context)
        entity = capability.op_key.entity
        records = [record_from_row(row, entity) for row in result.rows]
        if not records and result.values:
            records = [record_from_row(result.values, entity)]
        cut = result.failure is FailureClass.PARTIAL_COMPLETION
        ok = result.wall is None and result.verdict is not Verdict.FAILED
        unique = {canonical_json([r.key, jsonable(dict(r.fields))]): r for r in records}
        return Listing(ok=ok, records=tuple(unique.values()), complete=not cut, evidence=result.evidence,
                       detail=result.detail)

    async def _run(self, write: Capability, reader: Capability, args: Mapping[str, BoundArg],
                   context: ExecutionContext) -> StepResult:
        if write.binding is not None or context.page is None:
            return await self.executor.run(reader, args, context)
        if self.browser is None:  # leave the write's page alone; a page-only list cannot then be read
            return await self.executor.run(reader, args, replace(context, page=None))
        page = await self.browser.open_page(identity=reader.identity, site=reader.site, gate=context.gate)
        try:
            return await self.executor.run(reader, args, replace(context, page=page))
        finally:
            await page.close()
