"""One SQLite file behind every store port (§11.9, §14.11, §15.8, §17.1, §20.5.6).

Why one implementation: the rules every record obeys (no secrets, bounded size,
append-only evidence and effects, one consumption per pause, no lost answers,
no blind re-send of a commit) are enforced at the disk, so no caller can skip
them. The kernel shares the file, and the stored state of a task or node is the
kernel's, never a stale copy a caller writes back.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Final

import platformdirs

from ..ports import Clock
from ..schema import (AdmittedServer, Caller, Capability, Checkpoint, ConstraintLedger, EffectEntry, EffectState,
                      Evidence, Grant, NodeStatus, OperationClass, OperationKey, PauseRecord, PauseState,
                      RunResult, SiteProfile, TaskNode, TaskRecord, TaskState, TimedValue, canonical_json,
                      site_key, jsonable)
from . import records, retention
from . import rows as row_store
from .clock import SystemClock
from .codec import Codec
from .crypto import RecordCipher
from .db import Database
from .errors import StoreConflict, StoreError, StoreKeyError

logger = logging.getLogger("hydra_aci.core.store")

_E = EffectState
EFFECT_NEXT: Final[Mapping[EffectState, frozenset[EffectState]]] = MappingProxyType({
    # A second ATTEMPTING is a second send: only a read-back showing the first
    # did not land (FAILED) may lead back to it.
    _E.ATTEMPTING: frozenset({_E.CONFIRMED, _E.MISMATCH, _E.UNCONFIRMED, _E.FAILED, _E.UNDONE}),
    _E.UNCONFIRMED: frozenset({_E.UNCONFIRMED, _E.CONFIRMED, _E.MISMATCH, _E.FAILED, _E.UNDONE}),
    _E.CONFIRMED: frozenset({_E.CONFIRMED, _E.MISMATCH, _E.UNDONE}),
    _E.MISMATCH: frozenset({_E.MISMATCH, _E.CONFIRMED, _E.UNDONE}),
    # FAILED may still turn out to have landed late.
    _E.FAILED: frozenset({_E.FAILED, _E.ATTEMPTING, _E.CONFIRMED, _E.MISMATCH, _E.UNCONFIRMED}),
    _E.UNDONE: frozenset({_E.UNDONE}),
})


_SENDING_STATES: Final = ("running", "waiting")
LOADED_KEPT: Final = 4096  # checked command records held in memory


def default_store_path() -> Path:
    """``HYDRA_CORE_STORE``, else ``<user data>/hydra-aci/core/store.db``."""

    override = os.environ.get("HYDRA_CORE_STORE")
    if override:
        return Path(override)
    return Path(platformdirs.user_data_dir("hydra-aci", appauthor=False)) / "core" / "store.db"


def _site_of(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return site_key(url)
    except ValueError:
        return None


def _resolve(conn: sqlite3.Connection, capability_id: str) -> str:
    seen = {capability_id}
    while True:
        row = conn.execute("SELECT new FROM id_aliases WHERE old = ?", (capability_id,)).fetchone()
        if row is None or row[0] in seen:
            return capability_id
        capability_id = row[0]
        seen.add(capability_id)


def _kernel_state(conn: sqlite3.Connection, unit: str, unit_id: str) -> str | None:
    row = conn.execute("SELECT state FROM unit_states WHERE unit = ? AND id = ?", (unit, unit_id)).fetchone()
    return None if row is None else str(row[0])


class SqliteStore:
    """:class:`~hydra_aci.core.ports.Store` on one crash-safe SQLite file.

    ``key`` (32 bytes from the vault or keychain) seals every record payload at
    rest; a store keeps the key it was created with.
    """

    def __init__(self, path: Path | str | None = None, *, clock: Clock | None = None,
                 busy_timeout_s: float = 30.0, key: bytes | None = None,
                 row_retention: timedelta = retention.ROW_RETENTION) -> None:
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.codec = Codec(None if key is None else RecordCipher(key))
        self.row_retention = row_retention
        # Checking one record costs milliseconds, and registering a site's commands lists them all once per command.
        # A record's text fully decides the command (models are frozen), so each text is checked once.
        self._loaded: dict[str, Capability] = {}
        self.db = Database(path if path is not None else default_store_path(),
                           busy_timeout_s=busy_timeout_s, on_open=self._on_open)

    def _on_open(self, conn: sqlite3.Connection) -> None:
        self._check_key(conn)  # before anything reads a record
        now = self.clock.now()
        records.upgrade_records(conn, self.codec, now=now)
        if retention.due(conn, now=now):
            retention.prune(conn, now=now, row_retention=self.row_retention)

    def _check_key(self, conn: sqlite3.Connection) -> None:
        wanted = self.codec.cipher.key_id if self.codec.cipher else "none"
        row = conn.execute("SELECT value FROM meta WHERE key = 'encryption'").fetchone()
        if row is None:
            conn.execute("INSERT INTO meta (key, value) VALUES ('encryption', ?)", (wanted,))
        elif row[0] != wanted:
            problem = ("this store is encrypted; open it with its key" if wanted == "none" else
                       "this store is not encrypted" if row[0] == "none" else "this is not the store's key")
            logger.error("refused to open the store: %s", problem)
            raise StoreKeyError(problem)

    async def close(self) -> None:
        await self.db.close()

    async def __aenter__(self) -> SqliteStore:
        return self

    async def __aexit__(self, kind: type[BaseException] | None, error: BaseException | None,
                        trace: TracebackType | None) -> None:
        await self.close()

    async def prune(self, *, force: bool = False) -> retention.PruneReport | None:
        """Apply retention if it is due (at most hourly across processes), or when forced."""

        now = self.clock.now()

        def job(conn: sqlite3.Connection) -> retention.PruneReport | None:
            if not force and not retention.due(conn, now=now):
                return None
            return retention.prune(conn, now=now, row_retention=self.row_retention)

        return await self.db.write(job)

    async def quarantined(self) -> list[tuple[str, str, str]]:
        """``(kind, id, reason)`` of records that were kept but cannot be served."""

        def job(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
            return [(r[0], r[1], r[2]) for r in conn.execute("SELECT kind, id, reason FROM quarantine ORDER BY seq")]

        return await self.db.read(job)

    # -- commands -------------------------------------------------------------

    async def put_capability(self, capability: Capability) -> None:
        now = self.clock.now()
        self.codec.encode("capability", capability)  # refuse before taking the write lock
        await self.db.write(lambda c: records.upsert_capability(c, self.codec, capability, now=now))

    async def update_capability(self, capability_id: str,
                                change: Callable[[Capability], Capability]) -> Capability | None:
        """Read, change and write a command in one transaction, so two tasks' health updates both count.

        ``change`` runs on the store's thread: keep it pure and quick. None if unknown.
        """

        now = self.clock.now()

        def job(conn: sqlite3.Connection) -> Capability | None:
            row = conn.execute("SELECT record FROM capabilities WHERE id = ?",
                               (_resolve(conn, capability_id),)).fetchone()
            current = None if row is None else records.load_capability(self.codec, row[0], now=now)
            if current is None:
                return None
            changed = change(current)
            if changed.id != current.id:
                raise StoreConflict("an update keeps the command's identity")
            records.upsert_capability(conn, self.codec, changed, now=now)
            return changed

        return await self.db.write(job)

    async def get_capability(self, capability_id: str) -> Capability | None:
        now = self.clock.now()

        def job(conn: sqlite3.Connection) -> Capability | None:
            row = conn.execute("SELECT record FROM capabilities WHERE id = ?",
                               (_resolve(conn, capability_id),)).fetchone()
            return records.load_capability(self.codec, row[0], now=now) if row else None

        return await self.db.read(job)

    def _load(self, stored: str, now: datetime) -> Capability | None:
        found = self._loaded.get(stored)
        if found is None:
            found = records.load_capability(self.codec, stored, now=now)
            if found is not None:
                if len(self._loaded) >= LOADED_KEPT:
                    self._loaded.clear()
                self._loaded[stored] = found
        return found

    async def _listed(self, column: str, value: str) -> list[Capability]:
        now = self.clock.now()
        query = {"site": "SELECT record FROM capabilities WHERE site = ?",
                 "op_class": "SELECT record FROM capabilities WHERE op_class = ?"}[column]
        query += " AND id NOT IN (SELECT old FROM id_aliases) ORDER BY rowid"

        def job(conn: sqlite3.Connection) -> list[Capability]:
            found = conn.execute(query, (value,)).fetchall()
            loaded = (self._load(r[0], now) for r in found)
            return [c for c in loaded if c is not None]

        return await self.db.read(job)

    async def capabilities_for_site(self, site: str, *, include_retired: bool = False) -> list[Capability]:
        found = await self._listed("site", site)
        now = self.clock.now()
        return found if include_retired else [c for c in found if not c.validation.is_retired(now)]

    async def capabilities_of_class(self, op_class: OperationClass) -> list[Capability]:
        return await self._listed("op_class", canonical_json(op_class).decode())

    async def find_command(self, site: str, name: str) -> Capability | None:
        found = await self._listed("site", site)
        now = self.clock.now()
        named = [c for c in found if c.name == name] or [
            c for c in found
            if any(a.old == name and a.kind in ("name", "tool") and a.expires > now for a in c.provenance.aliases)]
        return next((c for c in named if not c.validation.is_retired(now)), named[0] if named else None)

    async def alias_capability(self, old_id: str, new_id: str) -> None:
        now = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> None:
            if old_id == new_id or _resolve(conn, new_id) == old_id:
                raise StoreConflict("an alias cycle would hide the command")
            row = conn.execute("SELECT record FROM capabilities WHERE id = ?", (old_id,)).fetchone()
            if row is not None:
                conn.execute("INSERT INTO capability_history (id, record, replaced_at) VALUES (?, ?, ?)",
                             (old_id, row[0], now))
                conn.execute("DELETE FROM capabilities WHERE id = ?", (old_id,))
            conn.execute("INSERT OR REPLACE INTO id_aliases (old, new, at) VALUES (?, ?, ?)", (old_id, new_id, now))

        await self.db.write(job)

    async def delete_capability(self, capability_id: str) -> None:
        def job(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM capabilities WHERE id = ?", (capability_id,))
            conn.execute("DELETE FROM capability_history WHERE id = ?", (capability_id,))
            conn.execute("DELETE FROM id_aliases WHERE old = ? OR new = ?", (capability_id, capability_id))

        await self.db.write(job)

    async def capability_versions(self, capability_id: str) -> list[Capability]:
        """Previous definitions (oldest first), then the current record."""

        now = self.clock.now()

        def job(conn: sqlite3.Connection) -> list[Capability]:
            resolved = _resolve(conn, capability_id)
            texts = [r[0] for r in conn.execute(
                "SELECT record FROM capability_history WHERE id = ? ORDER BY seq", (resolved,))]
            texts += [r[0] for r in conn.execute("SELECT record FROM capabilities WHERE id = ?", (resolved,))]
            loaded = (records.load_capability(self.codec, t, now=now) for t in texts)
            return [c for c in loaded if c is not None]

        return await self.db.read(job)

    async def sites(self) -> list[str]:
        def job(conn: sqlite3.Connection) -> list[str]:
            return sorted(r[0] for r in conn.execute(
                "SELECT site FROM capabilities WHERE id NOT IN (SELECT old FROM id_aliases) "
                "UNION SELECT site FROM profiles"))

        return await self.db.read(job)

    # -- mappings and profiles ----------------------------------------------

    async def pinned_name(self, site: str, label: str) -> str | None:
        def job(conn: sqlite3.Connection) -> str | None:
            row = conn.execute("SELECT canonical FROM mappings WHERE site = ? AND label = ?", (site, label)).fetchone()
            return None if row is None else str(row[0])

        return await self.db.read(job)

    async def pin_name(self, site: str, label: str, canonical: str) -> str:
        self.codec.encode("mapping", {"site": site, "label": label, "canonical": canonical})
        now = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> str:
            conn.execute("INSERT OR IGNORE INTO mappings (site, label, canonical, at) VALUES (?, ?, ?, ?)",
                         (site, label, canonical, now))
            return str(conn.execute("SELECT canonical FROM mappings WHERE site = ? AND label = ?",
                                    (site, label)).fetchone()[0])

        return await self.db.write(job)

    async def get_profile(self, site: str) -> SiteProfile | None:
        def job(conn: sqlite3.Connection) -> SiteProfile | None:
            row = conn.execute("SELECT record FROM profiles WHERE site = ?", (site,)).fetchone()
            return self.codec.decode(SiteProfile, "profile", row[0]) if row else None

        return await self.db.read(job)

    async def put_profile(self, profile: SiteProfile) -> None:
        text = self.codec.encode("profile", profile)
        now = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT OR REPLACE INTO profiles (site, record, written_at) VALUES (?, ?, ?)",
                         (profile.site, text, now))

        await self.db.write(job)

    # -- tasks and nodes ------------------------------------------------------

    async def put_task(self, task: TaskRecord) -> None:
        def job(conn: sqlite3.Connection) -> None:
            state = _kernel_state(conn, "task", task.id)  # the kernel owns the state
            record = task if state is None or state == task.state else task.evolve(state=TaskState(state))
            conn.execute(
                "INSERT INTO tasks (id, record, state, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET record = excluded.record, state = excluded.state",
                (record.id, self.codec.encode("task", record), record.state.value, record.created_at.timestamp()))

        await self.db.write(job)

    async def get_task(self, task_id: str) -> TaskRecord | None:
        def job(conn: sqlite3.Connection) -> TaskRecord | None:
            row = conn.execute("SELECT record FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self.codec.decode(TaskRecord, "task", row[0]) if row else None

        return await self.db.read(job)

    # -- saved routines (kept in the key-value table) ---------------------------

    async def get_routine(self, key: str) -> dict[str, Any] | None:
        def job(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

        return await self.db.read(job)

    async def put_routine(self, key: str, record: Mapping[str, Any]) -> None:
        text = json.dumps(jsonable(record), sort_keys=True)

        def job(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, text))

        await self.db.write(job)

    async def list_records(self, prefix: str) -> list[dict[str, Any]]:
        """The key-value records whose key starts with ``prefix``, in key order."""

        def job(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute("SELECT value FROM meta WHERE substr(key, 1, ?) = ? ORDER BY key",
                                (len(prefix), prefix)).fetchall()
            return [json.loads(row[0]) for row in rows]

        return await self.db.read(job)

    async def drop_routine(self, key: str) -> None:
        def job(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM meta WHERE key = ?", (key,))

        await self.db.write(job)

    async def suspended_tasks(self) -> list[TaskRecord]:
        """Tasks a stop left unfinished, newest first."""

        def job(conn: sqlite3.Connection) -> list[TaskRecord]:
            rows = conn.execute("SELECT t.record FROM tasks t JOIN unit_states u ON u.unit = 'task' AND u.id = t.id "
                                "WHERE u.state = ? ORDER BY t.created_at DESC", (TaskState.SUSPENDED.value,))
            return [self.codec.decode(TaskRecord, "task", row[0]) for row in rows]

        return await self.db.read(job)

    async def tasks(self, limit: int = 50) -> list[TaskRecord]:
        """The newest tasks first, for the person's history."""

        def job(conn: sqlite3.Connection) -> list[TaskRecord]:
            rows = conn.execute("SELECT record FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
            return [self.codec.decode(TaskRecord, "task", row[0]) for row in rows]

        return await self.db.read(job)

    async def put_node(self, task_id: str, node: TaskNode) -> None:
        def job(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT task_id FROM nodes WHERE id = ? UNION ALL "
                               "SELECT task_id FROM unit_states WHERE unit = 'node' AND id = ?",
                               (node.id, node.id)).fetchall()
            if any(found[0] != task_id for found in row):
                raise StoreConflict(f"node {node.id} belongs to another task")
            state = _kernel_state(conn, "node", node.id)
            record = node if state is None or state == node.status else node.evolve(status=NodeStatus(state))
            conn.execute("INSERT INTO nodes (id, task_id, record) VALUES (?, ?, ?) "
                         "ON CONFLICT (id) DO UPDATE SET record = excluded.record",
                         (node.id, task_id, self.codec.encode("node", record)))

        await self.db.write(job)

    async def get_node(self, node_id: str) -> TaskNode | None:
        def job(conn: sqlite3.Connection) -> TaskNode | None:
            row = conn.execute("SELECT record FROM nodes WHERE id = ?", (node_id,)).fetchone()
            return self.codec.decode(TaskNode, "node", row[0]) if row else None

        return await self.db.read(job)

    async def task_nodes(self, task_id: str) -> list[TaskNode]:
        def job(conn: sqlite3.Connection) -> list[TaskNode]:
            return [self.codec.decode(TaskNode, "node", r[0]) for r in
                    conn.execute("SELECT record FROM nodes WHERE task_id = ? ORDER BY seq", (task_id,))]

        return await self.db.read(job)

    # -- evidence -------------------------------------------------------------

    async def append_evidence(self, task_id: str, evidence: Evidence) -> None:
        text = self.codec.encode("evidence", evidence)
        site = _site_of(evidence.source.url)

        def job(conn: sqlite3.Connection) -> None:
            try:
                conn.execute("INSERT INTO evidence (id, task_id, node, record) VALUES (?, ?, ?, ?)",
                             (evidence.id, task_id, evidence.node, text))
            except sqlite3.IntegrityError:
                raise StoreConflict(f"evidence {evidence.id} already recorded (append only)") from None
            if site:
                conn.execute("INSERT OR IGNORE INTO task_sites (task_id, site) VALUES (?, ?)", (task_id, site))

        await self.db.write(job)

    async def get_evidence(self, evidence_id: str) -> Evidence | None:
        def job(conn: sqlite3.Connection) -> Evidence | None:
            row = conn.execute("SELECT record FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
            return self.codec.decode(Evidence, "evidence", row[0]) if row else None

        return await self.db.read(job)

    async def evidence_for_task(self, task_id: str, *, node: str | None = None) -> list[Evidence]:
        def job(conn: sqlite3.Connection) -> list[Evidence]:
            rows = conn.execute("SELECT record FROM evidence WHERE task_id = ? AND (? IS NULL OR node = ?) "
                                "ORDER BY seq", (task_id, node, node))
            return [self.codec.decode(Evidence, "evidence", r[0]) for r in rows]

        return await self.db.read(job)

    # -- the effect and constraint ledgers ------------------------------------

    async def put_effect(self, task_id: str, entry: EffectEntry) -> None:
        """Write-ahead: returns only once durable, so call it before the commit is sent.

        A new send (``attempting``) is refused for a task the kernel holds as not
        running: cancelled, finished, suspended for the person or not started.
        """

        await self.db.write(self.effect_writer(task_id, entry))

    def effect_writer(self, task_id: str, entry: EffectEntry) -> Callable[[sqlite3.Connection], None]:
        """The ledger write as one job, so the kernel can join it to its own checks (:meth:`begin_commit`).

        The entry is checked and encoded here, before any lock is taken.
        """

        text = self.codec.encode("effect", entry)
        operation = canonical_json(entry.operation).decode()
        now = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> None:
            if entry.state is EffectState.ATTEMPTING:
                state = _kernel_state(conn, "task", task_id)
                if state is not None and state not in _SENDING_STATES:
                    logger.error("refused to ledger a send by task %s (%s)", task_id, state)
                    raise StoreConflict(f"task {task_id} is {state}; it sends nothing")
            row = conn.execute("SELECT task_id, record FROM effects WHERE intent_id = ?",
                               (entry.intent_id,)).fetchone()
            if row is not None:
                previous = self.codec.decode(EffectEntry, "effect", row["record"])
                if row["task_id"] != task_id:
                    raise StoreConflict(f"intent {entry.intent_id} belongs to another task")
                if previous.operation != entry.operation or previous.site != entry.site:
                    raise StoreConflict(f"intent {entry.intent_id} keeps its operation and site")
                if entry.state not in EFFECT_NEXT[previous.state]:
                    logger.error("refused effect %s: %s -> %s", entry.intent_id, previous.state, entry.state)
                    raise StoreConflict(f"effect {previous.state} -> {entry.state}: "
                                        "a commit is never re-sent before the site is read back")
            conn.execute(
                "INSERT INTO effects (intent_id, task_id, site, operation, state, at, record) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (intent_id) DO UPDATE SET "
                "state = excluded.state, at = excluded.at, record = excluded.record",
                (entry.intent_id, task_id, entry.site, operation, entry.state.value, entry.at.timestamp(), text))
            conn.execute("INSERT INTO effect_log (intent_id, task_id, state, record, written_at) "
                         "VALUES (?, ?, ?, ?, ?)", (entry.intent_id, task_id, entry.state.value, text, now))
            if entry.read_back:
                conn.execute("INSERT OR IGNORE INTO pins (evidence_id, holder) VALUES (?, ?)",
                             (entry.read_back, f"effect:{entry.intent_id}"))
            conn.execute("INSERT OR IGNORE INTO task_sites (task_id, site) VALUES (?, ?)", (task_id, entry.site))

        return job

    async def _effects(self, query: str, args: Sequence[object]) -> list[EffectEntry]:
        def job(conn: sqlite3.Connection) -> list[EffectEntry]:
            return [self.codec.decode(EffectEntry, "effect", r[0]) for r in conn.execute(query, tuple(args))]

        return await self.db.read(job)

    async def effects(self, task_id: str) -> list[EffectEntry]:
        return await self._effects("SELECT record FROM effects WHERE task_id = ? ORDER BY seq", (task_id,))

    async def effect_by_intent(self, intent_id: str) -> EffectEntry | None:
        found = await self._effects("SELECT record FROM effects WHERE intent_id = ?", (intent_id,))
        return found[0] if found else None

    async def effects_for_operation(self, operation: OperationKey, *, since: datetime) -> list[EffectEntry]:
        return await self._effects("SELECT record FROM effects WHERE operation = ? AND at >= ? ORDER BY seq",
                                   (canonical_json(operation).decode(), since.timestamp()))

    async def unreconciled_effects(self) -> list[tuple[str, EffectEntry]]:
        """``(task_id, entry)`` of every commit sent or possibly sent and not read back.

        Run after a restart: read each back before writing anything else. While
        one is ``attempting`` the kernel keeps its account's write lease.
        """

        def job(conn: sqlite3.Connection) -> list[tuple[str, EffectEntry]]:
            rows = conn.execute("SELECT task_id, record FROM effects WHERE state IN ('attempting', 'unconfirmed') "
                                "ORDER BY seq")
            return [(r[0], self.codec.decode(EffectEntry, "effect", r[1])) for r in rows]

        return await self.db.read(job)

    async def effect_history(self, intent_id: str) -> list[EffectEntry]:
        """Every recorded state of one commit, oldest first (the append-only log)."""

        return await self._effects("SELECT record FROM effect_log WHERE intent_id = ? ORDER BY seq", (intent_id,))

    async def put_constraints(self, task_id: str, ledger: ConstraintLedger) -> None:
        text = self.codec.encode("constraints", ledger)

        def job(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT record FROM constraint_ledgers WHERE task_id = ?", (task_id,)).fetchone()
            if row is not None:
                kept = self.codec.decode(ConstraintLedger, "constraints", row[0]).constraints
                if ledger.constraints[: len(kept)] != kept:
                    raise StoreConflict("the person's limits are never dropped or rewritten, only added to")
            conn.execute("INSERT OR REPLACE INTO constraint_ledgers (task_id, record) VALUES (?, ?)", (task_id, text))

        await self.db.write(job)

    async def constraints(self, task_id: str) -> ConstraintLedger:
        def job(conn: sqlite3.Connection) -> ConstraintLedger:
            row = conn.execute("SELECT record FROM constraint_ledgers WHERE task_id = ?", (task_id,)).fetchone()
            return self.codec.decode(ConstraintLedger, "constraints", row[0]) if row else ConstraintLedger()

        return await self.db.read(job)

    # -- checkpoints ------------------------------------------------------------

    async def save_checkpoint(self, checkpoint: Checkpoint) -> None:
        text = self.codec.encode("checkpoint", checkpoint)

        def job(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT OR REPLACE INTO checkpoints (task_id, node, record) VALUES (?, ?, ?)",
                         (checkpoint.task, checkpoint.node, text))

        await self.db.write(job)

    async def latest_checkpoint(self, task_id: str) -> Checkpoint | None:
        def job(conn: sqlite3.Connection) -> Checkpoint | None:
            row = conn.execute("SELECT record FROM checkpoints WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
                               (task_id,)).fetchone()
            return self.codec.decode(Checkpoint, "checkpoint", row[0]) if row else None

        return await self.db.read(job)

    # -- pauses -----------------------------------------------------------------

    async def put_pause(self, record: PauseRecord) -> None:
        """Record a new pause; a recorded one changes only through :meth:`update_pause`."""

        text = self.codec.encode("pause", record)

        def job(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT record FROM pauses WHERE id = ?", (record.id,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO pauses (id, task_id, version, expires_at, record) VALUES (?, ?, ?, ?, ?)",
                             (record.id, record.task, record.version, record.expires_at.timestamp(), text))
            elif self.codec.decode(PauseRecord, "pause", row[0]) != record:
                raise StoreConflict(f"pause {record.id} exists; change it with update_pause")

        await self.db.write(job)

    async def get_pause(self, pause_id: str) -> PauseRecord | None:
        def job(conn: sqlite3.Connection) -> PauseRecord | None:
            row = conn.execute("SELECT record FROM pauses WHERE id = ?", (pause_id,)).fetchone()
            return self.codec.decode(PauseRecord, "pause", row[0]) if row else None

        return await self.db.read(job)

    async def update_pause(self, record: PauseRecord, *, expected_version: int) -> bool:
        """Compare-and-set on the version; an update only appends answers to the same card."""

        text = self.codec.encode("pause", record)

        def job(conn: sqlite3.Connection) -> bool:
            row = conn.execute("SELECT record, version FROM pauses WHERE id = ?", (record.id,)).fetchone()
            if row is None or row["version"] != expected_version:
                return False
            old = self.codec.decode(PauseRecord, "pause", row["record"])
            if old == record:
                return True
            fixed = ("task", "node", "card", "created_at", "expires_at")
            if (any(getattr(record, f) != getattr(old, f) for f in fixed) or record.version <= old.version
                    or record.answers[: len(old.answers)] != old.answers):
                raise StoreConflict(f"pause {record.id}: an update only adds answers under a newer version")
            conn.execute("UPDATE pauses SET record = ?, version = ? WHERE id = ?", (text, record.version, record.id))
            return True

        return await self.db.write(job)

    async def open_pauses(self, task_id: str | None = None) -> list[PauseRecord]:
        """Unconsumed pauses still within their hour (an expired card can never be answered)."""

        now = self.clock.now().timestamp()

        def job(conn: sqlite3.Connection) -> list[PauseRecord]:
            rows = conn.execute("SELECT record FROM pauses WHERE consumed_at IS NULL AND expires_at > ? "
                                "AND (? IS NULL OR task_id = ?) ORDER BY seq", (now, task_id, task_id))
            return [self.codec.decode(PauseRecord, "pause", r[0]) for r in rows]

        return await self.db.read(job)

    async def consume_pause(self, pause_id: str, *, expected_version: int | None = None) -> bool:
        """Use a pause's settled yes (or value) exactly once.

        False unless it resolves to approved or answered right now: not when it
        was used already, has no answer, was declined, has expired or holds
        disagreeing answers, so a commit guarded by this call can never run on
        anything but a yes. Pass the version you resolved to refuse when a later
        answer arrived in between (§13.8.1).
        """

        at = self.clock.now()

        def job(conn: sqlite3.Connection) -> bool:
            row = conn.execute("SELECT record, version, consumed_at FROM pauses WHERE id = ?", (pause_id,)).fetchone()
            if row is None or row["consumed_at"] is not None:
                return False
            if expected_version is not None and row["version"] != expected_version:
                return False
            state = self.codec.decode(PauseRecord, "pause", row["record"]).resolve(at).state
            if state not in (PauseState.APPROVED, PauseState.ANSWERED):
                logger.warning("refused to consume pause %s: %s", pause_id, state.value)
                return False
            conn.execute("UPDATE pauses SET consumed_at = ? WHERE id = ?", (at.isoformat(), pause_id))
            return True

        return await self.db.write(job)

    async def close_pause(self, pause_id: str) -> bool:
        """Retire a card without using it (declined, withdrawn or abandoned).

        It authorises nothing and can never be consumed afterwards.
        """

        at = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> bool:
            done = conn.execute("UPDATE pauses SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                                (at, pause_id))
            return done.rowcount == 1

        return await self.db.write(job)

    # -- results and the person's one store -----------------------------------

    async def put_result(self, task_id: str, result: RunResult) -> None:
        text = self.codec.encode("result", result)
        now = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT OR REPLACE INTO results (task_id, record, written_at) VALUES (?, ?, ?)",
                         (task_id, text, now))

        await self.db.write(job)
        try:  # a finished run is the natural, infrequent point for maintenance
            await self.prune()
        except (sqlite3.Error, StoreError):
            logger.exception("pruning failed; the result is stored")

    async def get_result(self, task_id: str) -> RunResult | None:
        def job(conn: sqlite3.Connection) -> RunResult | None:
            row = conn.execute("SELECT record FROM results WHERE task_id = ?", (task_id,)).fetchone()
            return self.codec.decode(RunResult, "result", row[0]) if row else None

        return await self.db.read(job)

    async def put_rows(self, site: str, account_id: str | None, rows: Sequence[Mapping[str, TimedValue]], *,
                       table: str = "", key: Sequence[str] = (), complete: bool = False,
                       write_in_progress: str | None = None) -> None:
        """Versioned typed rows (§14.6.4); any secret refuses the whole batch.

        ``key`` names the row's identity fields (an order id, a booking
        reference): a re-read with new values appends a version, one that
        differs only in read time is folded into the last. Without a key a row
        is identified by its values. ``complete`` says the batch is all the site
        now shows for the table, so rows it no longer shows are marked gone.
        ``write_in_progress`` names the task that held the account's write lease
        during the read (:meth:`SqliteLeases.write_in_progress`, SPN-97).
        """

        if complete and not key:
            raise ValueError("marking rows gone needs the table's key")
        now = self.clock.now()
        prepared = [row_store.prepare(self.codec, row, key, now=now) for row in rows]
        account = self.codec.lookup(account_id or "")

        def job(conn: sqlite3.Connection) -> None:
            row_store.save(conn, site, account, table, prepared, complete=complete, write_by=write_in_progress,
                           now=now)

        await self.db.write(job)

    async def row_records(self, site: str, account_id: str | None = None, *, table: str = "",
                          versions: bool = False, include_gone: bool = False) -> list[row_store.RowRecord]:
        """Rows with when they were first and last read, whether gone, and any concurrent write.

        The newest version of each row, or every version (oldest first) with ``versions``.
        """

        account = self.codec.lookup(account_id or "")

        def job(conn: sqlite3.Connection) -> list[row_store.RowRecord]:
            return row_store.read(conn, self.codec, site, account, table, versions=versions,
                                  include_gone=include_gone)

        return await self.db.read(job)

    async def get_rows(self, site: str, account_id: str | None = None, *, table: str = "",
                       versions: bool = False, include_gone: bool = False) -> list[dict[str, TimedValue]]:
        """The values of :meth:`row_records`."""

        found = await self.row_records(site, account_id, table=table, versions=versions, include_gone=include_gone)
        return [dict(record.values) for record in found]

    async def delete_rows(self, site: str) -> int:
        """Delete every version of one site's rows (the person may at any time)."""

        now = self.clock.now()
        removed = await self.db.write(lambda c: row_store.delete_site(c, site, now=now))
        await self.db.flush_deleted()
        return removed

    async def row_deletions(self) -> list[tuple[str, datetime]]:
        """``(site, when)`` of every deletion, for paired devices to apply (§14.6.4)."""

        def job(conn: sqlite3.Connection) -> list[tuple[str, datetime]]:
            return [(r[0], datetime.fromisoformat(r[1]))
                    for r in conn.execute("SELECT site, at FROM row_deletions ORDER BY seq")]

        return await self.db.read(job)

    # -- callers and admitted servers -----------------------------------------

    async def put_caller(self, caller: Caller, grant: Grant, *, token_hash: str) -> None:
        if caller.is_person or not caller.caller_id:
            raise ValueError("only a paired outside caller, with a caller_id, holds a token")
        if not token_hash:
            raise ValueError("a caller is stored with its token's hash")
        caller_text = self.codec.encode("caller", caller)
        grant_text = self.codec.encode("caller", grant)
        now = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> None:
            other = conn.execute("SELECT caller_id FROM callers WHERE token_hash = ?", (token_hash,)).fetchone()
            if other is not None and other[0] != caller.caller_id:
                raise StoreConflict("a token belongs to one caller")
            conn.execute(
                "INSERT INTO callers (caller_id, token_hash, caller, grant_json, paired_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (caller_id) DO UPDATE SET token_hash = excluded.token_hash, caller = excluded.caller, "
                "grant_json = excluded.grant_json, paired_at = excluded.paired_at, revoked_at = NULL",
                (caller.caller_id, token_hash, caller_text, grant_text, now))

        await self.db.write(job)

    async def _callers(self, where: str, args: tuple[str, ...]) -> list[tuple[Caller, Grant]]:
        def job(conn: sqlite3.Connection) -> list[tuple[Caller, Grant]]:
            rows = conn.execute(f"SELECT caller, grant_json FROM callers WHERE revoked_at IS NULL {where} "
                                "ORDER BY rowid", args)
            return [(self.codec.decode(Caller, "caller", r[0]), self.codec.decode(Grant, "caller", r[1]))
                    for r in rows]

        return await self.db.read(job)

    async def find_caller(self, token_hash: str) -> tuple[Caller, Grant] | None:
        found = await self._callers("AND token_hash = ?", (token_hash,))
        return found[0] if found else None

    async def list_callers(self) -> list[tuple[Caller, Grant]]:
        return await self._callers("", ())

    async def revoke_caller(self, caller_id: str) -> None:
        now = self.clock.now().isoformat()

        def job(conn: sqlite3.Connection) -> None:
            conn.execute("UPDATE callers SET revoked_at = ? WHERE caller_id = ? AND revoked_at IS NULL",
                         (now, caller_id))

        await self.db.write(job)

    async def put_server(self, server: AdmittedServer) -> None:
        text = self.codec.encode("server", server)

        def job(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT OR REPLACE INTO servers (id, record) VALUES (?, ?)", (server.id, text))

        await self.db.write(job)

    async def get_server(self, server_id: str) -> AdmittedServer | None:
        def job(conn: sqlite3.Connection) -> AdmittedServer | None:
            row = conn.execute("SELECT record FROM servers WHERE id = ?", (server_id,)).fetchone()
            return self.codec.decode(AdmittedServer, "server", row[0]) if row else None

        return await self.db.read(job)

    async def list_servers(self) -> list[AdmittedServer]:
        def job(conn: sqlite3.Connection) -> list[AdmittedServer]:
            return [self.codec.decode(AdmittedServer, "server", r[0]) for r in
                    conn.execute("SELECT record FROM servers ORDER BY rowid")]

        return await self.db.read(job)


if TYPE_CHECKING:
    from ..ports import Store

    def _conforms(store: SqliteStore) -> Store:
        return store
