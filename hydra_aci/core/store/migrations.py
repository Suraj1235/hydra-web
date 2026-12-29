"""Table layouts by ``user_version`` (§11.9: migrations run when the store opens).

Why one chain for the store and the kernel: they share one file, so one version
says what every table in it means. A step is applied inside one transaction with
its version bump, so a crash leaves the old layout or the new, never a mix.
Add a layout by appending a step; never edit a released one.
"""

from __future__ import annotations

import sqlite3
from typing import Final

from .errors import StoreError, StoreVersionError

APPLICATION_ID: Final = 0x48594452  # "HYDR": marks the file as a Hydra core store

_APPEND_ONLY = """
CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table}
BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END
"""
_NO_DELETE_UNLESS_PRUNING = """
CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
WHEN (SELECT pruning FROM maintenance) = 0
BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END
"""

_LAYOUT_1: Final[tuple[str, ...]] = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE maintenance (id INTEGER PRIMARY KEY CHECK (id = 1), pruning INTEGER NOT NULL)",
    "INSERT INTO maintenance VALUES (1, 0)",
    # -- commands (§11, §15.8)
    """CREATE TABLE capabilities (
        id TEXT PRIMARY KEY, site TEXT NOT NULL, op_class TEXT NOT NULL, schema_version TEXT NOT NULL,
        definition TEXT NOT NULL, record TEXT NOT NULL, written_at TEXT NOT NULL, checked_at TEXT)""",
    "CREATE INDEX capabilities_site ON capabilities (site)",
    "CREATE INDEX capabilities_class ON capabilities (op_class)",
    """CREATE TABLE capability_history (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, record TEXT NOT NULL, replaced_at TEXT NOT NULL)""",
    "CREATE INDEX capability_history_id ON capability_history (id, seq)",
    "CREATE TABLE id_aliases (old TEXT PRIMARY KEY, new TEXT NOT NULL, at TEXT NOT NULL)",
    """CREATE TABLE quarantine (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, id TEXT NOT NULL, reason TEXT NOT NULL,
        record TEXT NOT NULL, at TEXT NOT NULL)""",
    """CREATE TABLE mappings (
        site TEXT NOT NULL, label TEXT NOT NULL, canonical TEXT NOT NULL, at TEXT NOT NULL,
        PRIMARY KEY (site, label))""",
    "CREATE TABLE profiles (site TEXT PRIMARY KEY, record TEXT NOT NULL, written_at TEXT NOT NULL)",
    # -- tasks, evidence, ledgers (§13, §14.11, §17.1)
    "CREATE TABLE tasks (id TEXT PRIMARY KEY, record TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL)",
    "CREATE TABLE task_sites (task_id TEXT NOT NULL, site TEXT NOT NULL, PRIMARY KEY (task_id, site))",
    "CREATE TABLE nodes (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL, record TEXT NOT NULL)",
    "CREATE INDEX nodes_task ON nodes (task_id)",
    """CREATE TABLE evidence (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL, node TEXT NOT NULL,
        record TEXT NOT NULL)""",
    "CREATE INDEX evidence_task ON evidence (task_id, node)",
    _APPEND_ONLY.format(table="evidence"),
    _NO_DELETE_UNLESS_PRUNING.format(table="evidence"),
    """CREATE TABLE effects (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, intent_id TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL,
        site TEXT NOT NULL, operation TEXT NOT NULL, state TEXT NOT NULL, at REAL NOT NULL, record TEXT NOT NULL)""",
    "CREATE INDEX effects_task ON effects (task_id, state)",
    "CREATE INDEX effects_operation ON effects (operation, at)",
    """CREATE TABLE effect_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, intent_id TEXT NOT NULL, task_id TEXT NOT NULL, state TEXT NOT NULL,
        record TEXT NOT NULL, written_at TEXT NOT NULL)""",
    _APPEND_ONLY.format(table="effect_log"),
    _NO_DELETE_UNLESS_PRUNING.format(table="effect_log"),
    "CREATE TABLE constraint_ledgers (task_id TEXT PRIMARY KEY, record TEXT NOT NULL)",
    """CREATE TABLE checkpoints (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, node TEXT NOT NULL, record TEXT NOT NULL,
        UNIQUE (task_id, node))""",
    """CREATE TABLE pauses (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL,
        version INTEGER NOT NULL, expires_at REAL NOT NULL, consumed_at TEXT, record TEXT NOT NULL)""",
    "CREATE INDEX pauses_task ON pauses (task_id)",
    "CREATE TABLE results (task_id TEXT PRIMARY KEY, record TEXT NOT NULL, written_at TEXT NOT NULL)",
    # -- the person's one store (§14.6.4)
    """CREATE TABLE rows (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, account_id TEXT NOT NULL, tbl TEXT NOT NULL,
        row_key TEXT NOT NULL, digest TEXT NOT NULL, record TEXT NOT NULL,
        first_read_at REAL NOT NULL, last_read_at REAL NOT NULL, gone_at REAL, write_by TEXT)""",
    "CREATE INDEX rows_key ON rows (site, account_id, tbl, row_key, seq)",
    # A deletion is remembered (never its rows), so a paired device can apply it too.
    "CREATE TABLE row_deletions (seq INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, at TEXT NOT NULL)",
    "CREATE TABLE pins (evidence_id TEXT NOT NULL, holder TEXT NOT NULL, PRIMARY KEY (evidence_id, holder))",
    "CREATE TABLE pruned_tasks (task_id TEXT PRIMARY KEY, at TEXT NOT NULL)",
    # -- callers and admitted servers (§20.5.6, §12.1.3)
    """CREATE TABLE callers (
        caller_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, caller TEXT NOT NULL, grant_json TEXT NOT NULL,
        paired_at TEXT NOT NULL, revoked_at TEXT)""",
    "CREATE TABLE servers (id TEXT PRIMARY KEY, record TEXT NOT NULL)",
    # -- kernel (§13.8)
    """CREATE TABLE unit_states (
        unit TEXT NOT NULL, id TEXT NOT NULL, task_id TEXT NOT NULL, state TEXT NOT NULL, owner TEXT NOT NULL,
        updated_at REAL NOT NULL, PRIMARY KEY (unit, id))""",
    "CREATE INDEX unit_states_task ON unit_states (task_id)",
    """CREATE TABLE defects (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, unit TEXT NOT NULL, unit_id TEXT NOT NULL,
        state TEXT NOT NULL, event TEXT NOT NULL, target TEXT, caller TEXT NOT NULL, owner TEXT NOT NULL)""",
    """CREATE TABLE leases (
        account TEXT PRIMARY KEY, site TEXT NOT NULL, account_id TEXT NOT NULL, identity TEXT NOT NULL,
        task_id TEXT NOT NULL, state TEXT NOT NULL, attended INTEGER NOT NULL, suspended INTEGER NOT NULL,
        collecting INTEGER NOT NULL, fence INTEGER NOT NULL, acquired_at REAL NOT NULL, renewed_at REAL NOT NULL,
        expires_at REAL NOT NULL, owner TEXT NOT NULL)""",
    "CREATE INDEX leases_task ON leases (task_id)",
    "CREATE TABLE fences (account TEXT PRIMARY KEY, fence INTEGER NOT NULL)",
    # What each node has spent, so a resume after a restart keeps the remaining budget.
    "CREATE TABLE meters (task_id TEXT NOT NULL, node_id TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY (task_id, node_id))",
    """CREATE TABLE lease_waiters (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, task_id TEXT NOT NULL,
        attended INTEGER NOT NULL, collecting INTEGER NOT NULL, passed_over INTEGER NOT NULL,
        since REAL NOT NULL, seen_at REAL NOT NULL, owner TEXT NOT NULL, UNIQUE (account, task_id))""",
    "CREATE TABLE lease_yields (task_id TEXT NOT NULL, account TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY (task_id, account))",
    """CREATE TABLE buckets (
        key TEXT PRIMARY KEY, tat REAL NOT NULL, slowed_until REAL NOT NULL, blocked_until REAL NOT NULL,
        observed_rps REAL, strikes INTEGER NOT NULL, limited_at REAL NOT NULL)""",
    """CREATE TABLE slots (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL, holder TEXT NOT NULL,
        priority INTEGER NOT NULL, yield_requested INTEGER NOT NULL, owner TEXT NOT NULL)""",
    """CREATE TABLE slot_waiters (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, key TEXT NOT NULL, holder TEXT NOT NULL,
        priority INTEGER NOT NULL, seen_at REAL NOT NULL, owner TEXT NOT NULL, UNIQUE (kind, key, holder))""",
    """CREATE TABLE contexts (
        id TEXT PRIMARY KEY, profile_key TEXT NOT NULL, identity TEXT NOT NULL, site TEXT NOT NULL,
        state TEXT NOT NULL, task_id TEXT, node_id TEXT, lease TEXT, priority INTEGER NOT NULL,
        yield_requested INTEGER NOT NULL,
        pid INTEGER, pid_token TEXT, owner TEXT NOT NULL, released_at REAL, created_at REAL NOT NULL)""",
    "CREATE INDEX contexts_profile ON contexts (profile_key)",
)

STEPS: Final[tuple[tuple[str, ...], ...]] = (_LAYOUT_1,)
"""``STEPS[n]`` takes layout ``n`` to ``n + 1``."""

LAYOUT_VERSION: Final = len(STEPS)


def _pragma(conn: sqlite3.Connection, name: str) -> int:
    return int(conn.execute(f"PRAGMA {name}").fetchone()[0])


def check_ownership(conn: sqlite3.Connection) -> None:
    """Refuse a foreign or newer file before anything in it is changed."""

    application = _pragma(conn, "application_id")
    tables = conn.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
    if application != APPLICATION_ID and (application or tables):
        raise StoreError("this SQLite file is not a Hydra core store; refusing to change it")
    version = _pragma(conn, "user_version")
    if version > LAYOUT_VERSION:
        raise StoreVersionError(f"store layout {version} is newer than {LAYOUT_VERSION}; refusing to guess")


def migrate_layout(conn: sqlite3.Connection) -> None:
    """Bring the layout up to date; call inside one write transaction."""

    for version in range(_pragma(conn, "user_version"), LAYOUT_VERSION):
        for statement in STEPS[version]:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version + 1:d}")
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID:d}")
