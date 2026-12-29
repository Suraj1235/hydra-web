"""Intelligent collection: ``collect(hydra, what, url)`` over an open :class:`~hydra_aci.core.api.Hydra`."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Mapping
from typing import Any

from ..store.clock import SystemClock
from .engine import MAX_PAGES, Collection, Collector

__all__ = ["Collection", "Collector", "collect", "to_csv", "to_json"]


async def collect(hydra: Any, what: str, url: str, *, schema: Mapping[str, Any] | None = None,
                  limit: int | None = None, max_pages: int = MAX_PAGES, page_only: bool = False,
                  interval_s: float = 1.0) -> Collection:
    """Every record ``what`` names at ``url``, over ``hydra``'s egress, store, sign-ins and model."""

    hydra.egress.crawl, was = True, hydra.egress.crawl  # robots rules and AI preferences bind the walk
    try:
        collector = Collector(egress=hydra.egress, store=hydra.store, clock=SystemClock(), model=hydra.model,
                              sessions=hydra.sessions, browser=hydra.browser, interval_s=interval_s,
                              explore=hydra.explore)
        return await collector.collect(what, url, schema=schema, limit=limit, max_pages=max_pages,
                                       page_only=page_only)
    finally:
        hydra.egress.crawl = was


def to_json(found: Collection) -> str:
    return json.dumps(found.to_dict(), ensure_ascii=False, indent=1, default=str)


def to_csv(found: Collection) -> str:
    """One line per record: its fields, then the page and time its first value was read."""

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow([*found.fields, "source", "read_at"])
    for row in found.rows:
        cells = []
        for name in found.fields:
            value = row["values"].get(name)
            text = "" if value is None else "; ".join(map(str, value)) if isinstance(value, list) else str(value)
            # a spreadsheet would run a cell that starts like a formula; page text is not trusted
            cells.append("'" + text if isinstance(value, (str, list)) and text[:1] in ("=", "+", "@", "\t") else text)
        writer.writerow([*cells, next(iter(row["sources"].values()), ""), next(iter(row["read_at"].values()), "")])
    return out.getvalue()
