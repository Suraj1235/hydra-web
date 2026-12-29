"""Write the evidence of one step (§11.7, §17.1): what was done, seen, where and when.

Why here: every rung records the same way, so a value in a result always opens
to the request or element it was read from, and nothing secret is kept.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from ..ports import BoundArg, Clock, Event, EventSink, EventType, EvidenceSink, ExecutionContext, IdSource
from ..schema import (ActionSummary, ArgSource, CheckOutcome, Evidence, FreshnessClass, Observation, Rung, SourceRef,
                      Span, Validator, freeze_json, jsonable)

__all__ = ["Recorder", "action_summary", "chunk_rows", "clip", "fit_json"]

logger = logging.getLogger("hydra_aci.core.execute")

_HANDLE = re.compile(r"^(?:secret|vault|h6):[A-Za-z0-9_./-]{1,200}$")


def clip(text: str, limit: int = 2_000) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def fit_json(value: Any) -> Any:
    """``value`` as record data; too large a value is named as omitted, never silently cut."""

    value = jsonable(value)
    try:
        freeze_json(value)
    except ValueError:
        return {"omitted": "too large to keep in one record"}
    return value


def _nodes(value: Any) -> int:
    if isinstance(value, Mapping):
        return 1 + sum(_nodes(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return 1 + sum(_nodes(v) for v in value)
    return 1


def chunk_rows(rows: Sequence[Any], *, max_bytes: int = 160_000, max_nodes: int = 12_000) -> list[tuple[int, int]]:
    """``(start, stop)`` slices of rows, each small enough for one stored evidence record (256 KiB)."""

    slices: list[tuple[int, int]] = []
    start = size = nodes = 0
    for index, row in enumerate(rows):
        row_size = len(json.dumps(row, default=str, ensure_ascii=False).encode())
        row_nodes = _nodes(row)
        if index > start and (size + row_size > max_bytes or nodes + row_nodes > max_nodes):
            slices.append((start, index))
            start, size, nodes = index, 0, 0
        size += row_size
        nodes += row_nodes
    if rows:
        slices.append((start, len(rows)))
    return slices


def action_summary(verb: str, description: str, args: Mapping[str, BoundArg] | None = None) -> ActionSummary:
    """Each argument with its source; a secret is kept only as its handle."""

    listed = []
    for name, arg in (args or {}).items():
        handle = arg.handle if arg.handle and _HANDLE.match(arg.handle) else None
        value = None if arg.handle is not None else fit_json(arg.value)
        listed.append(ArgSource(name=name, source=arg.source, value=value, evidence=arg.evidence, handle=handle))
    return ActionSummary(verb=verb, description=clip(description), args=tuple(listed))


class Recorder:
    def __init__(self, ids: IdSource, clock: Clock, sink: EvidenceSink, events: EventSink | None = None) -> None:
        self.ids = ids
        self.clock = clock
        self.sink = sink
        self.events = events

    def new_id(self) -> str:
        return self.ids.new_id("ev")

    async def record(self, context: ExecutionContext, *, rung: Rung, action: ActionSummary,
                     observed: Observation | None = None, source: SourceRef | None = None,
                     check: CheckOutcome | None = None, capability: str | None = None,
                     read_at: datetime | None = None, cls: FreshnessClass | None = None,
                     validator: Validator | None = None, verbatim: str | None = None,
                     at: datetime | None = None, evidence_id: str | None = None) -> Evidence:
        fields: dict[str, Any] = {
            "id": evidence_id or self.new_id(), "node": context.node_id, "step": context.step,
            "at": at or self.clock.now(), "read_at": read_at, "class_": cls if read_at is not None else None,
            "validator": validator, "rung": rung, "capability": capability, "action": action,
            "observed": observed or Observation(), "source": source or SourceRef(),
            "verbatim": Span(text=clip(verbatim, 65_536)) if verbatim else None, "check": check or CheckOutcome()}
        evidence = Evidence(**fields)
        try:
            await self.sink.append_evidence(context.task_id, evidence)
        except ValueError as error:  # the store refused something that looks secret or is too large
            logger.warning("evidence payload refused (%s); kept without its payload", type(error).__name__)
            evidence = self._bare(evidence)
            await self.sink.append_evidence(context.task_id, evidence)
        return evidence

    @staticmethod
    def _bare(evidence: Evidence) -> Evidence:
        """The record without values, elements or text: what happened and when still stands.

        Why element ids go too: a 64-bit element digest written as digits can
        read as a card number, and a store that refuses secrets refuses it.
        """

        source = evidence.source
        return evidence.evolve(
            action=ActionSummary(verb=evidence.action.verb, description=evidence.action.description),
            observed=Observation(kind=evidence.observed.kind, status=evidence.observed.status,
                                 page_state=evidence.observed.page_state),
            source=SourceRef(url=source.url, request_id=source.request_id, archived_at=source.archived_at),
            check=CheckOutcome(pre=evidence.check.pre, post=evidence.check.post), verbatim=None, redacted=True)

    async def emit(self, context: ExecutionContext, kind: EventType, line: str, **data: Any) -> None:
        if self.events is None:
            return
        await self.events.emit(Event(type=kind, at=self.clock.now(), task=context.task_id, node=context.node_id,
                                     line=clip(line, 300), data=data))
