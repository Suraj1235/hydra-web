"""Retention and pruning (Appendix B): at most once an hour, never per write.

Why these rules: traces are bounded at 500 per site and rows at 24 months, but
pruning never drops what safety or evidence still depends on: a running task, a
commit that is in flight or unconfirmed, an open pause, or evidence that a kept
ledger entry or stored row cites. Commands are not pruned by age; drift retires
them.
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from ..schema import constants

ROW_RETENTION: Final = timedelta(days=round(constants.STORE_ROW_RETENTION_MONTHS * 365.25 / 12))
DEFECTS_KEPT: Final = 10_000
_UNSETTLED = ("attempting", "unconfirmed")
_FINISHED = ("done", "partial", "failed", "cancelled")


@dataclass(frozen=True)
class PruneReport:
    tasks: int = 0
    rows: int = 0
    effects: int = 0
    evidence: int = 0


def due(conn: sqlite3.Connection, *, now: datetime) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key = 'pruned_at'").fetchone()
    return row is None or now.timestamp() - float(row[0]) >= constants.PRUNE_MIN_INTERVAL_S


def _excess_tasks(conn: sqlite3.Connection, *, now: datetime) -> list[str]:
    """Tasks beyond the newest 500 of every site they touched, and safe to drop."""

    sites: dict[str, list[str]] = defaultdict(list)
    for task_id, site in conn.execute("SELECT task_id, site FROM task_sites"):
        sites[task_id].append(site)
    seen: Counter[str] = Counter()
    excess = []
    for task_id, state in conn.execute("SELECT id, state FROM tasks ORDER BY created_at DESC, id DESC"):
        keys = sites.get(task_id) or [""]
        seen.update(keys)
        if min(seen[key] for key in keys) <= constants.TRACES_PER_SITE or state not in _FINISHED:
            continue
        unsettled = conn.execute("SELECT 1 FROM effects WHERE task_id = ? AND state IN (?, ?)",
                                 (task_id, *_UNSETTLED)).fetchone()
        waiting = conn.execute("SELECT 1 FROM pauses WHERE task_id = ? AND consumed_at IS NULL AND expires_at > ?",
                               (task_id, now.timestamp())).fetchone()
        if unsettled is None and waiting is None:
            excess.append(task_id)
    return excess


def prune(conn: sqlite3.Connection, *, now: datetime, row_retention: timedelta = ROW_RETENTION) -> PruneReport:
    """Apply every retention rule; call inside one write transaction."""

    conn.execute("UPDATE maintenance SET pruning = 1")  # lifts the append-only delete guards
    cutoff = (now - row_retention).timestamp()
    evidence_before = conn.execute("SELECT count(*) FROM evidence").fetchone()[0]

    excess = _excess_tasks(conn, now=now)
    for task_id in excess:
        for table in ("nodes", "checkpoints", "results", "pauses", "constraint_ledgers", "task_sites",
                      "lease_yields", "meters"):
            conn.execute(f"DELETE FROM {table} WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM unit_states WHERE task_id = ? AND unit IN ('task', 'node')", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.execute("INSERT OR REPLACE INTO pruned_tasks (task_id, at) VALUES (?, ?)", (task_id, now.isoformat()))

    old_rows = [seq for (seq,) in conn.execute("SELECT seq FROM rows WHERE last_read_at < ?", (cutoff,))]
    for seq in old_rows:
        conn.execute("DELETE FROM pins WHERE holder = ?", (f"row:{seq}",))
        conn.execute("DELETE FROM rows WHERE seq = ?", (seq,))

    old_effects = [intent for (intent,) in conn.execute(
        "SELECT intent_id FROM effects WHERE at < ? AND state NOT IN (?, ?) "
        "AND task_id NOT IN (SELECT id FROM tasks)", (cutoff, *_UNSETTLED))]
    for intent in old_effects:
        conn.execute("DELETE FROM pins WHERE holder = ?", (f"effect:{intent}",))
        conn.execute("DELETE FROM effects WHERE intent_id = ?", (intent,))
        conn.execute("DELETE FROM effect_log WHERE intent_id = ?", (intent,))

    conn.execute("DELETE FROM evidence WHERE task_id IN (SELECT task_id FROM pruned_tasks) "
                 "AND id NOT IN (SELECT evidence_id FROM pins)")
    conn.execute("DELETE FROM defects WHERE seq <= (SELECT coalesce(max(seq), 0) FROM defects) - ?",
                 (DEFECTS_KEPT,))
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('pruned_at', ?)", (repr(now.timestamp()),))
    conn.execute("UPDATE maintenance SET pruning = 0")
    evidence_after = conn.execute("SELECT count(*) FROM evidence").fetchone()[0]
    return PruneReport(tasks=len(excess), rows=len(old_rows), effects=len(old_effects),
                       evidence=evidence_before - evidence_after)
