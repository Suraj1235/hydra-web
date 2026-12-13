"""Kernel-owned durable run journal (plan.md Task 6, L1652-1682).

``RunStore`` is a sqlite-backed journal keyed by ``run_id`` (== ``session_id``,
matching ``merge_legacy_run_result``'s ``run_id=session_id`` convention in
``runtime/run_contract.py``). It gives every run an inspectable, cross-process
ID so a killed/restarted CLI/SDK/MCP process can answer "what's outstanding"
and resume without repeating a mutation, and so a diagnostics bundle can be
exported without ever leaking a secret or URL query/fragment to disk.

This module is intentionally dependency-light (stdlib ``sqlite3`` + ``json``
only) so importing it never pulls in Playwright/NumPy/etc.

RunStore is NOT a second memory system: H8's ``KnowledgeArchive``
(``heads/head8_archive.py``) remains the sole owner of capability/selector/
freshness memory. RunStore only journals lifecycle/resume/diagnostics.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .. import config
from ..audit.redaction import redact_sensitive

_DEFAULT_MAX_EVENTS_PER_RUN = 256
_DEFAULT_MAX_TOTAL_EVENTS = 100_000


def _safe_url(value: str | None) -> str | None:
    """Strip credentials/query/fragment from a URL (mirrors session.py's _safe_url)."""

    if value is None:
        return None
    parsed = urlsplit(str(value))
    hostname = parsed.hostname or ""
    if parsed.port is not None:
        hostname = f"{hostname}:{parsed.port}"
    if parsed.scheme and hostname:
        return urlunsplit((parsed.scheme, hostname, parsed.path, "", ""))
    return str(value).split("?", 1)[0].split("#", 1)[0]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_run_store_path() -> Path:
    """Return the default RunStore DB path inside :func:`config.default_data_dir`."""

    return config.default_data_dir() / "runs.db"


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    workspace_id: str | None
    tenant_id: str | None
    goal_redacted: str | None
    target_redacted: str | None
    status: str | None
    resume_token: str | None
    pending_kind: str | None
    pending_record_json: dict[str, Any] | None
    created_at: str | None
    updated_at: str | None
    deadline_at: str | None
    resumable: bool
    closed: bool
    orphaned: bool
    failure_class: str | None
    dependency_mode: str | None
    hydra_version: str | None
    route_summary_json: dict[str, Any] | None
    telemetry_json: dict[str, Any] | None
    budgets_json: dict[str, Any] | None
    answer_redacted: str | None
    error_json: dict[str, Any] | None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    workspace_id TEXT,
    tenant_id TEXT,
    goal_redacted TEXT,
    target_redacted TEXT,
    status TEXT,
    resume_token TEXT,
    pending_kind TEXT,
    pending_record_json TEXT,
    route_summary_json TEXT,
    telemetry_json TEXT,
    budgets_json TEXT,
    answer_redacted TEXT,
    error_json TEXT,
    created_at TEXT,
    updated_at TEXT,
    deadline_at TEXT,
    resumable INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0,
    orphaned INTEGER NOT NULL DEFAULT 0,
    failure_class TEXT,
    dependency_mode TEXT,
    hydra_version TEXT
);

CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT,
    PRIMARY KEY (run_id, seq)
);
"""


class RunStore:
    """Sqlite-backed, redaction-safe durable journal keyed by run_id.

    Safe for concurrent access from independent CLI/daemon/MCP processes via
    sqlite WAL mode; each :class:`RunStore` instance holds its own connection
    (sqlite3 handles cross-process/file-based coordination, not a new
    in-memory registry).
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        max_events_per_run: int = _DEFAULT_MAX_EVENTS_PER_RUN,
        max_total_events: int = _DEFAULT_MAX_TOTAL_EVENTS,
    ) -> None:
        if db_path is None:
            db_path = Path(os.environ.get("HYDRA_RUN_STORE_DB", str(default_run_store_path())))
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._max_events_per_run = max_events_per_run
        self._max_total_events = max_total_events
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._conn:
            self._conn.executescript(_SCHEMA)

    # -- lifecycle -----------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "RunStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- internal helpers ------------------------------------------------

    def _redact_json(self, value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        return redact_sensitive(value)

    def _dumps(self, value: Any) -> str | None:
        if value is None:
            return None
        return json.dumps(self._redact_json(value), default=str)

    def _loads(self, raw: str | None) -> Any:
        if raw is None:
            return None
        return json.loads(raw)

    def _next_seq(self, run_id: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), -1) FROM run_events WHERE run_id = ?", (run_id,)
        ).fetchone()
        return int(row[0]) + 1

    def _record_event(self, run_id: str, event_type: str, payload: Any) -> None:
        seq = self._next_seq(run_id)
        self._conn.execute(
            "INSERT INTO run_events (run_id, seq, timestamp, event_type, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (run_id, seq, _utcnow_iso(), event_type, self._dumps(payload)),
        )
        # bound events per-run
        self._conn.execute(
            "DELETE FROM run_events WHERE run_id = ? AND seq NOT IN ("
            "SELECT seq FROM run_events WHERE run_id = ? ORDER BY seq DESC LIMIT ?)",
            (run_id, run_id, self._max_events_per_run),
        )
        # bound total events across all runs
        total = self._conn.execute("SELECT COUNT(*) FROM run_events").fetchone()[0]
        if total > self._max_total_events:
            overflow = total - self._max_total_events
            self._conn.execute(
                "DELETE FROM run_events WHERE rowid IN ("
                "SELECT rowid FROM run_events ORDER BY timestamp ASC LIMIT ?)",
                (overflow,),
            )

    # -- public API --------------------------------------------------------

    def record_run_started(
        self,
        *,
        run_id: str,
        workspace_id: str | None,
        tenant_id: str | None,
        goal: str | None,
        target: str | None,
        deadline_at: str | datetime | None,
    ) -> None:
        now = _utcnow_iso()
        deadline = deadline_at.isoformat() if isinstance(deadline_at, datetime) else deadline_at
        goal_redacted = None
        if goal is not None:
            redacted_goal = self._redact_json({"goal": goal})
            goal_redacted = redacted_goal["goal"] if redacted_goal else None
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO runs (run_id, workspace_id, tenant_id, goal_redacted, "
                "target_redacted, status, created_at, updated_at, deadline_at, resumable, "
                "closed, orphaned) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0) "
                "ON CONFLICT(run_id) DO UPDATE SET "
                "workspace_id=excluded.workspace_id, tenant_id=excluded.tenant_id, "
                "goal_redacted=excluded.goal_redacted, target_redacted=excluded.target_redacted, "
                "updated_at=excluded.updated_at, deadline_at=excluded.deadline_at",
                (
                    run_id,
                    workspace_id,
                    tenant_id,
                    goal_redacted,
                    _safe_url(target),
                    "started",
                    now,
                    now,
                    deadline,
                ),
            )
            self._record_event(run_id, "run_started", {"goal": goal_redacted, "target": _safe_url(target)})

    def record_run_update(
        self,
        *,
        run_id: str,
        status: str,
        route_summary: dict[str, Any] | None = None,
        telemetry: dict[str, Any] | None = None,
        budgets_snapshot: dict[str, Any] | None = None,
    ) -> None:
        now = _utcnow_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE runs SET status=?, route_summary_json=?, telemetry_json=?, "
                "budgets_json=?, updated_at=? WHERE run_id=?",
                (
                    status,
                    self._dumps(route_summary),
                    self._dumps(telemetry),
                    self._dumps(budgets_snapshot),
                    now,
                    run_id,
                ),
            )
            self._record_event(
                run_id,
                "run_update",
                {"status": status, "route_summary": route_summary},
            )

    def record_pending(
        self,
        *,
        run_id: str,
        resume_token: str | None,
        kind: str | None,
        tool_meta: dict[str, Any] | None,
        arguments: dict[str, Any] | None,
        expires_at: str | datetime | None,
    ) -> None:
        expires = expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at
        pending_record = {
            "tool_meta": tool_meta or {},
            "arguments": arguments or {},
            "expires_at": expires,
        }
        redacted_record = self._redact_json(pending_record)
        now = _utcnow_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE runs SET resume_token=?, pending_kind=?, pending_record_json=?, "
                "resumable=1, updated_at=? WHERE run_id=?",
                (resume_token, kind, json.dumps(redacted_record, default=str), now, run_id),
            )
            self._record_event(run_id, "pending_recorded", {"kind": kind, "resume_token": resume_token})

    def clear_pending(self, run_id: str) -> bool:
        """Mark the pending record consumed. Single-use: a second call is a no-op returning False."""

        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT pending_kind, resume_token FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None or (row[0] is None and row[1] is None):
                return False
            self._conn.execute(
                "UPDATE runs SET pending_kind=NULL, resume_token=NULL, "
                "pending_record_json=NULL, resumable=0, updated_at=? WHERE run_id=?",
                (_utcnow_iso(), run_id),
            )
            self._record_event(run_id, "pending_cleared", {})
            return True

    def record_terminal(
        self,
        *,
        run_id: str,
        status: str,
        answer_redacted: str | None,
        error: dict[str, Any] | None,
    ) -> None:
        now = _utcnow_iso()
        failure_class = None
        if isinstance(error, dict):
            failure_class = error.get("failure_class")
        redacted_answer = None
        if answer_redacted is not None:
            redacted_answer_payload = self._redact_json({"answer": answer_redacted})
            redacted_answer = redacted_answer_payload["answer"] if redacted_answer_payload else None
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE runs SET status=?, answer_redacted=?, error_json=?, "
                "failure_class=?, resumable=0, updated_at=? WHERE run_id=?",
                (
                    status,
                    redacted_answer,
                    self._dumps(error),
                    failure_class,
                    now,
                    run_id,
                ),
            )
            self._record_event(run_id, "run_terminal", {"status": status, "failure_class": failure_class})

    def record_cleanup(
        self,
        *,
        run_id: str,
        leases_released: int = 0,
        tasks_cancelled: int = 0,
        closed: bool = False,
        orphaned: bool = False,
    ) -> None:
        now = _utcnow_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE runs SET closed=?, orphaned=?, updated_at=? WHERE run_id=?",
                (int(bool(closed)), int(bool(orphaned)), now, run_id),
            )
            self._record_event(
                run_id,
                "cleanup",
                {
                    "leases_released": leases_released,
                    "tasks_cancelled": tasks_cancelled,
                    "closed": closed,
                    "orphaned": orphaned,
                },
            )

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, workspace_id, tenant_id, goal_redacted, target_redacted, "
                "status, resume_token, pending_kind, pending_record_json, created_at, "
                "updated_at, deadline_at, resumable, closed, orphaned, failure_class, "
                "dependency_mode, hydra_version, route_summary_json, telemetry_json, "
                "budgets_json, answer_redacted, error_json "
                "FROM runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return RunRecord(
            run_id=row[0],
            workspace_id=row[1],
            tenant_id=row[2],
            goal_redacted=row[3],
            target_redacted=row[4],
            status=row[5],
            resume_token=row[6],
            pending_kind=row[7],
            pending_record_json=self._loads(row[8]),
            created_at=row[9],
            updated_at=row[10],
            deadline_at=row[11],
            resumable=bool(row[12]),
            closed=bool(row[13]),
            orphaned=bool(row[14]),
            failure_class=row[15],
            dependency_mode=row[16],
            hydra_version=row[17],
            route_summary_json=self._loads(row[18]),
            telemetry_json=self._loads(row[19]),
            budgets_json=self._loads(row[20]),
            answer_redacted=row[21],
            error_json=self._loads(row[22]),
        )

    def list_runs(
        self,
        *,
        status: str | None = None,
        resumable_only: bool = False,
        limit: int = 50,
    ) -> list[RunRecord]:
        query = "SELECT run_id FROM runs WHERE 1=1"
        params: list[Any] = []
        if status is not None:
            query += " AND status=?"
            params.append(status)
        if resumable_only:
            query += " AND resumable=1"
        query += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        records = []
        for (run_id,) in rows:
            record = self.get_run(run_id)
            if record is not None:
                records.append(record)
        return records

    def export_diagnostics(self, run_id: str) -> dict[str, Any]:
        record = self.get_run(run_id)
        if record is None:
            return {}

        try:
            from .. import _version

            hydra_version = getattr(_version, "__version__", None)
        except Exception:
            hydra_version = None

        try:
            from .dependency_mode import resolve_mode

            dependency_mode = resolve_mode(None).value
        except Exception:
            dependency_mode = None

        with self._lock:
            events = self._conn.execute(
                "SELECT event_type, payload_json, timestamp FROM run_events "
                "WHERE run_id=? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()

        route_choices = []
        for event_type, payload_json, ts in events:
            if event_type == "run_update":
                payload = self._loads(payload_json) or {}
                route_summary = payload.get("route_summary") or {}
                if route_summary:
                    route_choices.append({"timestamp": ts, **route_summary})

        bundle = {
            "run_id": record.run_id,
            "status": record.status,
            "route_choices": route_choices,
            "timings": {
                "created_at": record.created_at,
                "updated_at": record.updated_at,
                "deadline_at": record.deadline_at,
            },
            "versions": {
                "hydra_version": hydra_version,
                "dependency_mode": dependency_mode,
            },
            "failure_class": record.failure_class,
            "cleanup": {
                "closed": record.closed,
                "orphaned": record.orphaned,
            },
        }
        # Defensive belt-and-suspenders redaction pass (matches audit/redaction.py's
        # own defensive re-redaction pattern) before this bundle ever reaches stdout.
        return redact_sensitive(bundle)


_default_store: RunStore | None = None
_default_store_lock = threading.Lock()


def get_default_run_store() -> RunStore:
    """Return a process-wide lazily constructed :class:`RunStore` singleton."""

    global _default_store
    with _default_store_lock:
        if _default_store is None:
            _default_store = RunStore()
        return _default_store


def close_default_run_store() -> None:
    """Close and clear the process-wide default :class:`RunStore` singleton, if any."""

    global _default_store
    with _default_store_lock:
        if _default_store is not None:
            _default_store.close()
            _default_store = None
