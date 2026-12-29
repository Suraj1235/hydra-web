"""Rejected transitions, logged as defects with unit, state, event and caller (§13.8.1).

Why persisted: a refused step is a bug in the caller, and the record must
survive to be fixed. The row is written in the same transaction that refused,
and the transaction commits before the error is raised.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime

logger = logging.getLogger("hydra_aci.core.kernel")


@dataclass(frozen=True)
class Defect:
    at: datetime
    unit: str
    unit_id: str
    state: str
    event: str
    target: str | None
    caller: str


def caller_name() -> str:
    """The function that asked for the transition (two frames up from here)."""

    try:
        return sys._getframe(2).f_code.co_qualname
    except ValueError:
        return "unknown"


def record(conn: sqlite3.Connection, *, unit: str, unit_id: str, state: str, event: str, target: str | None,
           caller: str, owner: str, at: datetime) -> None:
    logger.error("rejected %s transition: %s%s from %s (unit %s, caller %s)", unit, event,
                 f" -> {target}" if target else "", state, unit_id, caller)
    conn.execute("INSERT INTO defects (at, unit, unit_id, state, event, target, caller, owner) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (at.isoformat(), unit, unit_id, state, event, target, caller, owner))


def recent(conn: sqlite3.Connection, limit: int) -> list[Defect]:
    """Newest first."""

    rows = conn.execute("SELECT at, unit, unit_id, state, event, target, caller FROM defects "
                        "ORDER BY seq DESC LIMIT ?", (limit,))
    return [Defect(datetime.fromisoformat(r[0]), r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows]
