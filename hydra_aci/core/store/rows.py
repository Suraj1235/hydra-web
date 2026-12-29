"""The person's one store of typed rows (§14.6.4): versioned, keyed, never silently lost.

Why: "how did my bills change this year" is answered from earlier versions, so a
re-read of a row (same key) appends a version when a value changed and is folded
into the last one when only the read time did. A row the site no longer shows is
marked gone, not deleted, and a row read while another task was writing on the
account says so (§13.8.3).
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from ..schema import TimedValue, canonical_json, thaw_json
from .codec import Codec


@dataclass(frozen=True)
class RowRecord:
    """One version of a row with what the store knows about its reads."""

    values: Mapping[str, TimedValue]
    first_read_at: datetime
    last_read_at: datetime  # the read that last saw it
    gone_at: datetime | None = None  # a later complete read no longer showed it
    write_in_progress: str | None = None  # the task writing on the account at the read


@dataclass(frozen=True)
class PreparedRow:
    """A row checked and encoded before the write lock is taken."""

    identity: str
    digest: str
    text: str
    read_at: float
    cited: tuple[str, ...]


def _instant(seconds: float | None) -> datetime | None:
    return None if seconds is None else datetime.fromtimestamp(seconds, tz=timezone.utc)


def prepare(codec: Codec, row: Mapping[str, TimedValue], key: Sequence[str], *, now: datetime) -> PreparedRow:
    text = codec.encode("row", {name: value.to_dict() for name, value in row.items()})
    content = {name: [thaw_json(v.value), v.class_.value] for name, v in row.items()}
    digest = hashlib.sha256(canonical_json(content)).hexdigest()
    identity = digest
    if key:
        missing = [name for name in key if name not in row]
        if missing:
            raise ValueError(f"a row lacks its key field(s) {missing}")
        identity = canonical_json([thaw_json(row[name].value) for name in key]).decode()
    read_at = max((v.read_at for v in row.values()), default=now).timestamp()
    cited = sorted({e for v in row.values() for e in (v.evidence, *v.derived_from)})
    return PreparedRow(codec.lookup(identity), codec.lookup(digest), text, read_at, tuple(cited))


def save(conn: sqlite3.Connection, site: str, account: str, table: str, rows: Sequence[PreparedRow], *,
         complete: bool, write_by: str | None, now: datetime) -> None:
    for row in rows:
        latest = conn.execute(
            "SELECT seq, digest, last_read_at FROM rows WHERE site = ? AND account_id = ? AND tbl = ? "
            "AND row_key = ? ORDER BY last_read_at DESC, seq DESC LIMIT 1",
            (site, account, table, row.identity)).fetchone()
        if latest is not None and latest["digest"] == row.digest:
            if row.read_at < latest["last_read_at"]:
                continue  # an older read of the same values adds nothing
            seq = latest["seq"]
            conn.execute("UPDATE rows SET record = ?, last_read_at = ?, gone_at = NULL, write_by = ? "
                         "WHERE seq = ?", (row.text, row.read_at, write_by, seq))
            conn.execute("DELETE FROM pins WHERE holder = ?", (f"row:{seq}",))
        else:
            seq = conn.execute(
                "INSERT INTO rows (site, account_id, tbl, row_key, digest, record, first_read_at, last_read_at, "
                "write_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (site, account, table, row.identity, row.digest, row.text, row.read_at, row.read_at,
                 write_by)).lastrowid
        conn.executemany("INSERT OR IGNORE INTO pins (evidence_id, holder) VALUES (?, ?)",
                         [(evidence, f"row:{seq}") for evidence in row.cited])
    if not complete:
        return
    listed = max((row.read_at for row in rows), default=now.timestamp())
    shown = {row.identity for row in rows}
    for found in _latest(conn.execute(
            "SELECT seq, row_key, last_read_at, gone_at FROM rows WHERE site = ? AND account_id = ? AND tbl = ? "
            "ORDER BY last_read_at, seq", (site, account, table)).fetchall()):
        if found["row_key"] not in shown and found["gone_at"] is None and found["last_read_at"] <= listed:
            conn.execute("UPDATE rows SET gone_at = ? WHERE seq = ?", (listed, found["seq"]))


def _latest(found: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    """The newest version of each row key, from rows ordered oldest first."""

    latest = {r["row_key"]: r for r in found}
    return [r for r in found if latest[r["row_key"]] is r]


def read(conn: sqlite3.Connection, codec: Codec, site: str, account: str, table: str, *, versions: bool,
         include_gone: bool) -> list[RowRecord]:
    found = conn.execute(
        "SELECT row_key, record, first_read_at, last_read_at, gone_at, write_by FROM rows "
        "WHERE site = ? AND account_id = ? AND tbl = ? ORDER BY last_read_at, seq", (site, account, table)).fetchall()
    if not versions:
        found = [r for r in _latest(found) if include_gone or r["gone_at"] is None]
    return [RowRecord(
        values={name: TimedValue.model_validate(value) for name, value in codec.json("row", r["record"]).items()},
        first_read_at=datetime.fromtimestamp(r["first_read_at"], tz=timezone.utc),
        last_read_at=datetime.fromtimestamp(r["last_read_at"], tz=timezone.utc),
        gone_at=_instant(r["gone_at"]), write_in_progress=r["write_by"]) for r in found]


def delete_site(conn: sqlite3.Connection, site: str, *, now: datetime) -> int:
    """Delete every version of one site's rows, keeping only the fact of the deletion."""

    conn.execute("DELETE FROM pins WHERE holder IN (SELECT 'row:' || seq FROM rows WHERE site = ?)", (site,))
    removed = conn.execute("DELETE FROM rows WHERE site = ?", (site,)).rowcount
    conn.execute("INSERT INTO row_deletions (site, at) VALUES (?, ?)", (site, now.isoformat()))
    return removed
