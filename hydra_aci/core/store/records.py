"""Capability records on disk: history, and old or damaged ones without extra trust.

Why (§11.9): migrations run when the store opens; a record that cannot be
migrated without information it never held is kept, marked Learned again with
its validation cleared. A record nothing can read is quarantined (redacted),
never served and never silently dropped. Health updates replace a command in
place; only a changed definition pushes the previous one into the 50-version
history, so ordinary use cannot flush the version a rollback needs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ..schema import (SCHEMA_VERSION, Capability, MigrationError, canonical_json, constants, migrate,
                      redact)
from .codec import Codec
from .errors import StoreVersionError

logger = logging.getLogger("hydra_aci.core.store")

_VOLATILE = ("validation", "cost")


def definition_digest(capability: Capability) -> str:
    """What a command is, without what running it changes (health, validation, cost)."""

    data = capability.to_dict()
    for name in _VOLATILE:
        data.pop(name, None)
    for name in ("layouts", "alternate_bindings"):
        for entry in data.get(name) or ():
            entry.pop("validation", None)
    return hashlib.sha256(canonical_json(data)).hexdigest()


def revive(data: Mapping[str, Any], *, now: datetime) -> Capability | None:
    """A record the current schema rejects, kept as Learned and unvalidated, or None."""

    demoted: dict[str, Any] = {
        **data,
        "schema_version": SCHEMA_VERSION,
        "trust": "untrusted" if data.get("trust") == "untrusted" else "learned",
        "validation": {"state": "candidate", "unvalidated_since": now.isoformat()},
    }
    for name in ("layouts", "alternate_bindings"):
        entries = demoted.get(name)
        if isinstance(entries, list):
            demoted[name] = [{**e, "validation": {"state": "candidate"}} if isinstance(e, Mapping) else e
                             for e in entries]
    try:
        return Capability.model_validate(demoted)
    except ValueError:
        return None


def load_capability(codec: Codec, stored: str, *, now: datetime) -> Capability | None:
    data = codec.json("capability", stored)
    try:
        return Capability.model_validate(data)
    except ValueError as error:
        revived = revive(data, now=now)
        logger.warning("stored command %s no longer validates (%s); %s", data.get("id"),
                       type(error).__name__, "served only as unvalidated" if revived else "not served")
        return revived


def quarantine(conn: sqlite3.Connection, codec: Codec, kind: str, record_id: str, reason: str,
               data: Mapping[str, Any], *, now: datetime) -> None:
    conn.execute("INSERT INTO quarantine (kind, id, reason, record, at) VALUES (?, ?, ?, ?, ?)",
                 (kind, record_id, reason, codec.seal("quarantine", json.dumps(redact(data))), now.isoformat()))
    logger.warning("quarantined %s %s: %s", kind, record_id, reason)


def upsert_capability(conn: sqlite3.Connection, codec: Codec, capability: Capability, *, now: datetime) -> None:
    text = codec.encode("capability", capability)
    digest = definition_digest(capability)
    row = conn.execute("SELECT record, definition FROM capabilities WHERE id = ?", (capability.id,)).fetchone()
    if row is not None and row["definition"] != digest:
        conn.execute("INSERT INTO capability_history (id, record, replaced_at) VALUES (?, ?, ?)",
                     (capability.id, row["record"], now.isoformat()))
        conn.execute(
            "DELETE FROM capability_history WHERE id = ? AND seq NOT IN "
            "(SELECT seq FROM capability_history WHERE id = ? ORDER BY seq DESC LIMIT ?)",
            (capability.id, capability.id, constants.VERSIONS_PER_DESCRIPTOR))
    checked = capability.validation.last_verified_at
    conn.execute(
        "INSERT INTO capabilities (id, site, op_class, schema_version, definition, record, written_at, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET site = excluded.site, "
        "op_class = excluded.op_class, schema_version = excluded.schema_version, definition = excluded.definition, "
        "record = excluded.record, written_at = excluded.written_at, checked_at = excluded.checked_at",
        (capability.id, capability.site, canonical_json(capability.op_class).decode(), capability.schema_version,
         digest, text, now.isoformat(), checked.isoformat() if checked else None))


def upgrade_records(conn: sqlite3.Connection, codec: Codec, *, now: datetime) -> None:
    """Run record migrations on open; refuse a schema major newer than this code."""

    current = int(SCHEMA_VERSION.split(".")[0])
    for (version,) in conn.execute("SELECT DISTINCT schema_version FROM capabilities").fetchall():
        major = str(version).split(".")[0]
        if major.isdigit() and int(major) > current:
            raise StoreVersionError(f"the store holds schema {version}, newer than {SCHEMA_VERSION}")
    stale = conn.execute("SELECT id, record FROM capabilities WHERE schema_version != ?", (SCHEMA_VERSION,)).fetchall()
    for row in stale:
        data = codec.json("capability", row["record"])
        try:
            capability: Capability | None = migrate(data, at=now)
        except (MigrationError, ValueError):
            capability = revive(data, now=now)
        conn.execute("DELETE FROM capabilities WHERE id = ?", (row["id"],))
        reason = "no migration keeps it"
        if capability is not None:
            if conn.execute("SELECT 1 FROM capabilities WHERE id = ?", (capability.id,)).fetchone() is None:
                upsert_capability(conn, codec, capability, now=now)
                continue
            reason = "another record already holds its operation key"
        quarantine(conn, codec, "capability", row["id"], reason, data, now=now)
