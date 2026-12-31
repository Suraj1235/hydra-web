"""The permanent content archive: every version of a page's text that was read, kept on this machine.

Why here: the old MCP tool names (:mod:`hydra_aci.core.surfaces.compat`) diff,
archive, pin, list and recall page versions. The rows are the ``content_versions``
table the first Hydra wrote, in the same file, so an existing archive stays readable.

Moved from the first Hydra's archive and SDK. An unchanged page costs no row,
nothing is pruned by age, and eviction by the version and byte caps is reported
as ``versions_truncated``. Volatile tokens (timestamps, nonces) are masked
before "did the page change?" is answered.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import platformdirs

from .html import canonical_page_key

__all__ = ["ContentArchive", "content_hash_of", "default_archive_path", "describe_change", "semantic_hash_of"]

logger = logging.getLogger("hydra_aci.core.documents.archive")


def default_archive_path() -> Path:
    """``HYDRA_ARCHIVE_DB``, or ``archive.db`` in the user's data folder."""

    named = os.environ.get("HYDRA_ARCHIVE_DB")
    return Path(named) if named else Path(platformdirs.user_data_dir("hydra-aci", appauthor=False)) / "archive.db"


#: At most this many versions are kept per (tenant, url). Oldest-first
#: eviction; pinned rows are exempt.
MAX_VERSIONS_PER_URL: int = 50

#: Whole-table byte cap for `content_versions.content_text`. Storage is the
#: runaway risk of a permanent archive, so the sweep runs oldest-first across
#: every URL until the table fits.
MAX_VERSION_TABLE_BYTES: int = 200 * 1024 * 1024  # 200 MB

#: A tenant may pin this many versions against eviction. Beyond it, pinning
#: is REFUSED loudly rather than silently ignored -- a pin that did not take
#: is worse than no pin, because the caller believes the body is safe.
MAX_PINNED_VERSIONS_PER_TENANT: int = 1000

#: WATCH-28b: changed-lines / total-lines at or below this is a "trivial"
#: tweak; above it is a "redesign". The ratio AND this threshold are always
#: reported, so the caller can disagree with the label -- the judgement is
#: never made silently on its behalf.
TRIVIAL_CHANGE_RATIO: float = 0.10

# Minimum interval between automatic prune runs to avoid thundering-herd on every write
_PRUNE_THROTTLE_SECONDS: float = 3600.0  # at most once per hour

#: Tokens that change on their own, without the page changing. A watcher that
#: calls a re-rendered timestamp or a cache-buster nonce "a change" answers
#: "yes, it changed" forever -- which is worthless, and confidently wrong.
_VOLATILE_PATTERNS: List[Tuple["re.Pattern[str]", str]] = [
    # ISO-8601 date-times (with or without seconds / fractional / offset)
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"),
     "<TIMESTAMP>"),
    # RFC-1123-ish "Mon, 01 Jan 2026 00:00:00 GMT"
    (re.compile(r"\b[A-Z][a-z]{2},\s+\d{1,2}\s+[A-Z][a-z]{2}\s+\d{4}\s+\d{2}:\d{2}:\d{2}\s*(?:GMT|UTC)?"),
     "<TIMESTAMP>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<DATE>"),
    (re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:[AaPp]\.?[Mm]\.?)?\b"), "<TIME>"),
    # uuid
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
     "<UUID>"),
    # named volatiles: nonce=..., csrf_token: ..., build-id=...
    (re.compile(r"(?i)\b(nonce|csrf[_-]?token|xsrf|request[_-]?id|trace[_-]?id|session[_-]?id|"
                r"build[_-]?id|cache[_-]?bust\w*|_ts|cb)\s*[=:]\s*[\"']?[\w.:-]+"),
     "<VOLATILE>"),
    # long hex blobs (etags, digests, nonces) and long digit runs (epochs, ids)
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "<HEX>"),
    (re.compile(r"\b\d{10,}\b"), "<NUM>"),
]


def semantic_text(text: Optional[str]) -> str:
    """*text* with self-changing tokens masked and whitespace normalized.

    This is what "did the page really change?" is decided on. The raw bytes
    are still hashed and stored separately -- masking decides the *verdict*,
    it never decides what is archived.
    """
    out = text or ""
    for pattern, replacement in _VOLATILE_PATTERNS:
        out = pattern.sub(replacement, out)
    return "\n".join(line.strip() for line in out.split("\n") if line.strip())


def content_hash_of(text: Optional[str]) -> str:
    """sha256 of the raw body -- the archive's identity for a version."""
    return hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()


def semantic_hash_of(text: Optional[str]) -> str:
    """sha256 of :func:`semantic_text` -- the archive's identity for MEANING."""
    return hashlib.sha256(semantic_text(text).encode("utf-8", errors="replace")).hexdigest()


def describe_change(
    old_text: Optional[str],
    new_text: Optional[str],
    *,
    label: str,
    old_label: Optional[str] = None,
    new_label: Optional[str] = None,
    comparable: bool = True,
) -> Dict[str, Any]:
    """Everything one comparison of two bodies can honestly report.

    Returns ``changed`` (raw bytes), ``semantic_changed`` (meaning, after
    volatile tokens are masked), ``volatile_only`` (the trap: raw moved,
    meaning did not), the labelled unified ``diff``, and the WATCH-28b
    ``change_ratio`` / ``change_class`` with the threshold that produced the
    label alongside it.

    *comparable* is False when the two bodies were captured through different
    renderers: the diff is then a diff of two renderings, not of a page, and
    saying "redesign" would be a confident wrong answer.
    """
    old_text = old_text or ""
    new_text = new_text or ""
    changed = content_hash_of(old_text) != content_hash_of(new_text)
    semantic_changed = semantic_hash_of(old_text) != semantic_hash_of(new_text)

    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    # Both sides are labelled with the URL they came from. A diff header that
    # names the same page twice cannot tell a reader which body is which --
    # and for a two-URL comparison (WATCH-12) that is the whole answer.
    # lineterm="\n" (the default), NOT "": the content lines were split with
    # keepends=True, so with an empty lineterm the `---`/`+++`/`@@` markers
    # carry no newline of their own and the header runs into the first line
    # of the diff. MEASURED on a live Wayback comparison, whose first output
    # line read `--- <url>+++ <url>`.
    diff_lines = list(difflib.unified_diff(
        old_lines, new_lines,
        fromfile=old_label or f"{label} (older)",
        tofile=new_label or f"{label} (newer)",
    ))
    diff_str = "".join(diff_lines) if changed else ""

    changed_line_count = sum(
        1 for line in diff_lines
        if (line.startswith("+") or line.startswith("-"))
        and not line.startswith("+++") and not line.startswith("---")
    )
    total_lines = max(len(old_lines), len(new_lines), 1)
    ratio = min(1.0, changed_line_count / (2.0 * total_lines)) if changed else 0.0

    if not changed:
        change_class = "unchanged"
    elif not semantic_changed:
        change_class = "volatile"
    elif ratio <= TRIVIAL_CHANGE_RATIO:
        change_class = "trivial"
    else:
        change_class = "redesign"

    return {
        "changed": changed,
        "semantic_changed": semantic_changed,
        "volatile_only": bool(changed and not semantic_changed),
        "diff": diff_str,
        "changed_lines": changed_line_count,
        "total_lines": total_lines,
        "change_ratio": round(ratio, 4),
        "change_class": change_class,
        "change_ratio_threshold": TRIVIAL_CHANGE_RATIO,
        "comparable": bool(comparable),
    }


def _utc_now_iso() -> str:
    """A sortable, microsecond-resolution capture timestamp.

    ``CURRENT_TIMESTAMP`` has one-second resolution, which is not enough to
    order two captures taken in the same second -- and an archive whose rows
    cannot be ordered cannot answer "what did it say before that".
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _parse_archive_time(value: Any) -> Optional[float]:
    """Epoch seconds for an ISO-8601 string / epoch number, or None.

    Accepts what this module writes (``...T..:..:...ffffff+00:00``), what
    SQLite's ``CURRENT_TIMESTAMP`` writes (``YYYY-MM-DD HH:MM:SS``, UTC), a
    trailing ``Z``, and a bare epoch float.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.replace(".", "", 1).isdigit():
        return float(text)
    return _parse_iso(text)


def _parse_iso(text: str) -> Optional[float]:
    candidate = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # SQLite's CURRENT_TIMESTAMP is UTC without an offset.
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


#: DDL for the permanent archive. Declared once and used by BOTH `_init_db`
#: (fresh DB) and the v1->v2 migration (existing DB, possibly migrated by a
#: standalone `_migrate(conn)` call that never runs `_init_db`).
_CONTENT_VERSIONS_DDL = """
CREATE TABLE IF NOT EXISTS content_versions (
    tenant TEXT NOT NULL DEFAULT 'default',
    url TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    semantic_hash TEXT,
    content_text TEXT,
    render TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    versions_truncated INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(tenant, url, content_hash)
)
"""


class ContentArchive:
    """One SQLite file of page versions, keyed (tenant, url, content hash)."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        path = Path(db_path) if db_path is not None else default_archive_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = str(path)
        # Timestamp of last automatic prune run; 0 means "never run"
        self._last_prune_time: float = 0.0
        with self._get_connection() as conn:
            with conn:
                conn.execute(_CONTENT_VERSIONS_DDL)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_content_versions_url "
                             "ON content_versions(tenant, url, captured_at)")

    def prune(self) -> None:
        """Apply the per-url and whole-table caps across every URL."""
        with self._get_connection() as conn:
            with conn:
                self._enforce_version_caps(conn)

    @contextlib.contextmanager
    def _get_connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
        finally:
            conn.close()

    def record_content_version(
        self,
        url: str,
        content_text: Optional[str],
        *,
        tenant: str = "default",
        render: Optional[str] = None,
        pinned: bool = False,
        captured_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Archive one observation of *url*'s body. Returns what it did.

        ``recorded`` is True when this body is new for this URL (a row was
        appended) and False when the page was unchanged -- in which case the
        existing row's ``last_seen_at`` is advanced, so "checked, no change"
        stays distinguishable from "never checked".

        ``semantic_changed`` compares against the previous version with
        volatile tokens masked, so a re-rendered timestamp does not get
        reported as a page change.
        """
        key = canonical_page_key(url)
        text = content_text or ""
        now = captured_at or _utc_now_iso()
        digest = content_hash_of(text)
        semantic = semantic_hash_of(text)

        with self._get_connection() as conn:
            with conn:
                previous = conn.execute(
                    "SELECT content_hash, semantic_hash, render FROM content_versions "
                    "WHERE tenant = ? AND url = ? ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                    (tenant, key),
                ).fetchone()
                existing = conn.execute(
                    "SELECT captured_at FROM content_versions "
                    "WHERE tenant = ? AND url = ? AND content_hash = ?",
                    (tenant, key, digest),
                ).fetchone()

                if existing is None:
                    if pinned:
                        self._assert_pin_budget(conn, tenant)
                    conn.execute(
                        "INSERT INTO content_versions "
                        "(tenant, url, captured_at, last_seen_at, content_hash, semantic_hash, "
                        " content_text, render, pinned, versions_truncated) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                        (tenant, key, now, now, digest, semantic, text, render,
                         1 if pinned else 0),
                    )
                    recorded = True
                else:
                    conn.execute(
                        "UPDATE content_versions SET last_seen_at = ? "
                        "WHERE tenant = ? AND url = ? AND content_hash = ?",
                        (now, tenant, key, digest),
                    )
                    if pinned:
                        self._assert_pin_budget(conn, tenant)
                        conn.execute(
                            "UPDATE content_versions SET pinned = 1 "
                            "WHERE tenant = ? AND url = ? AND content_hash = ?",
                            (tenant, key, digest),
                        )
                    recorded = False

                evicted = self._enforce_version_caps(conn, tenant=tenant, url=key)

        # Throttled full sweep (the table byte cap lives there, not on this
        # write's hot path) -- the same opportunistic idiom `save_profile` uses.
        self._maybe_prune()

        return {
            "url": key,
            "content_hash": digest,
            "semantic_hash": semantic,
            "captured_at": now,
            "recorded": recorded,
            "pinned": bool(pinned),
            "render": render,
            "changed": bool(previous is not None and previous[0] != digest),
            "semantic_changed": bool(previous is not None and previous[1] != semantic),
            "render_changed": bool(previous is not None and previous[2] != render),
            "first_capture": previous is None,
            "evicted": evicted,
        }

    def _assert_pin_budget(self, conn: sqlite3.Connection, tenant: str) -> None:
        """Refuse a pin past the per-tenant cap, loudly.

        Silently ignoring the pin is the one unacceptable option: the caller
        would believe a body is protected while eviction is still free to
        take it.
        """
        pinned = conn.execute(
            "SELECT COUNT(*) FROM content_versions WHERE tenant = ? AND pinned = 1",
            (tenant,),
        ).fetchone()[0]
        if pinned >= MAX_PINNED_VERSIONS_PER_TENANT:
            raise ValueError(
                f"content archive: tenant {tenant!r} already holds {pinned} pinned "
                f"versions (cap {MAX_PINNED_VERSIONS_PER_TENANT}); unpin something "
                "before pinning more -- refusing rather than pinning nothing"
            )

    def pin_content_version(
        self, url: str, content_hash: str, *, tenant: str = "default", pinned: bool = True
    ) -> bool:
        """Exempt one archived version from eviction (or release it).

        Returns True when a row changed. Raises ``ValueError`` when the
        tenant's pin budget is exhausted.
        """
        key = canonical_page_key(url)
        with self._get_connection() as conn:
            with conn:
                if pinned:
                    self._assert_pin_budget(conn, tenant)
                cursor = conn.execute(
                    "UPDATE content_versions SET pinned = ? "
                    "WHERE tenant = ? AND url = ? AND content_hash = ?",
                    (1 if pinned else 0, tenant, key, content_hash),
                )
                return cursor.rowcount > 0

    def list_content_versions(
        self,
        url: str,
        *,
        tenant: str = "default",
        limit: Optional[int] = None,
        include_text: bool = True,
    ) -> List[Dict[str, Any]]:
        """Every archived version of *url*, NEWEST FIRST."""
        key = canonical_page_key(url)
        sql = (
            "SELECT captured_at, last_seen_at, content_hash, semantic_hash, content_text, "
            "render, pinned, versions_truncated FROM content_versions "
            "WHERE tenant = ? AND url = ? ORDER BY captured_at DESC, rowid DESC"
        )
        params: List[Any] = [tenant, key]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "url": key,
                "captured_at": row[0],
                "last_seen_at": row[1],
                "content_hash": row[2],
                "semantic_hash": row[3],
                "content_text": row[4] if include_text else None,
                "render": row[5],
                "pinned": bool(row[6]),
                "versions_truncated": int(row[7] or 0),
            }
            for row in rows
        ]

    def content_version_at(
        self, url: str, at: Any, *, tenant: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """WATCH-42: the version that was live at *at* -- or None.

        *at* is an ISO-8601 timestamp or epoch seconds. Returns the most
        recent capture at or before that moment; ``None`` when the archive
        holds nothing that old, because "we do not know what it said then" is
        the honest answer and the newest body would be a wrong one.

        Caveat, stated because it is real: identity is the body hash, so a
        page that reverts to an EARLIER body re-uses that body's original
        row. Recall then reports the reverted-to version's first capture
        time. ``last_seen_at`` on the returned row is how a caller sees that
        the same body was observed again later.
        """
        moment = _parse_archive_time(at)
        if moment is None:
            return None
        for version in self.list_content_versions(url, tenant=tenant):
            captured = _parse_archive_time(version["captured_at"])
            if captured is not None and captured <= moment:
                return version
        return None

    def content_history(self, url: str, *, tenant: str = "default") -> Dict[str, Any]:
        """WATCH-16: what the archive holds for *url*, including what it LOST.

        ``complete`` is False whenever eviction has ever taken a version of
        this URL: a permanent archive that quietly dropped its oldest rows and
        still reports a complete history is exactly the confident wrong answer
        the whole capability exists to avoid.
        """
        versions = self.list_content_versions(url, tenant=tenant, include_text=False)
        truncated = sum(v["versions_truncated"] for v in versions)
        return {
            "url": canonical_page_key(url),
            "versions": len(versions),
            "versions_truncated": truncated,
            "complete": truncated == 0,
            "first_captured_at": versions[-1]["captured_at"] if versions else None,
            "last_captured_at": versions[0]["captured_at"] if versions else None,
            "last_seen_at": versions[0]["last_seen_at"] if versions else None,
            "pinned": sum(1 for v in versions if v["pinned"]),
            "max_versions_per_url": MAX_VERSIONS_PER_URL,
        }

    def content_changelog(
        self, url: str, *, tenant: str = "default", limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """WATCH-13: one entry per recorded change, OLDEST FIRST.

        Each entry is :func:`describe_change` between consecutive archived
        versions, plus the two capture times. Two versions captured through
        different renderers are reported ``comparable=False``: the diff is
        then between two renderings, not between two states of the page.
        """
        versions = list(reversed(self.list_content_versions(url, tenant=tenant)))
        entries: List[Dict[str, Any]] = []
        for older, newer in zip(versions, versions[1:]):
            render_changed = older["render"] != newer["render"]
            change = describe_change(
                older["content_text"],
                newer["content_text"],
                label=canonical_page_key(url),
                comparable=not render_changed,
            )
            change.update({
                "url": canonical_page_key(url),
                "from_captured_at": older["captured_at"],
                "to_captured_at": newer["captured_at"],
                "from_hash": older["content_hash"],
                "to_hash": newer["content_hash"],
                "from_render": older["render"],
                "to_render": newer["render"],
                "render_changed": render_changed,
            })
            entries.append(change)
        if limit is not None:
            entries = entries[-int(limit):]
        return entries

    def _enforce_version_caps(
        self,
        conn: sqlite3.Connection,
        *,
        tenant: Optional[str] = None,
        url: Optional[str] = None,
    ) -> int:
        """Evict oldest-first until the archive fits its declared caps.

        One implementation, two triggers: ``record_content_version`` calls it
        for the URL it just wrote (bounded work on the hot path), ``prune()``
        calls it across the whole table (the retention owner). Pinned rows are
        never evicted; whatever is evicted is CHARGED to the oldest surviving
        version of that URL as ``versions_truncated`` so the loss is
        reportable instead of invisible.
        """
        evicted = 0

        if url is not None:
            scopes = [(tenant or "default", url)]
        else:
            scopes = [
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT tenant, url, COUNT(*) c FROM content_versions "
                    "GROUP BY tenant, url HAVING c > ?", (MAX_VERSIONS_PER_URL,)
                ).fetchall()
            ]

        for scope_tenant, scope_url in scopes:
            rows = conn.execute(
                "SELECT rowid, pinned FROM content_versions WHERE tenant = ? AND url = ? "
                "ORDER BY captured_at ASC, rowid ASC",
                (scope_tenant, scope_url),
            ).fetchall()
            excess = len(rows) - MAX_VERSIONS_PER_URL
            if excess <= 0:
                continue
            doomed = [rowid for rowid, pinned in rows if not pinned][:excess]
            if len(doomed) < excess:
                logger.warning(
                    "content archive: %s holds %d pinned versions, above the "
                    "per-url cap of %d -- keeping them, the cap yields to a pin.",
                    scope_url, len(rows) - len(doomed), MAX_VERSIONS_PER_URL,
                )
            if doomed:
                evicted += self._evict_versions(conn, doomed, scope_tenant, scope_url)

        # Whole-table byte cap: oldest-first across every URL. SWEEP ONLY --
        # `LENGTH()` over every stored body is a scan of the whole archive,
        # and paying that on each capture would make the hot path cost grow
        # with the history it is trying to keep. The per-url cap above bounds
        # any single page; this bounds the table, and `prune()` runs it.
        if url is not None:
            return evicted
        total = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(COALESCE(content_text, ''))), 0) FROM content_versions"
        ).fetchone()[0]
        if total > MAX_VERSION_TABLE_BYTES:
            for rowid, row_tenant, row_url, size in conn.execute(
                "SELECT rowid, tenant, url, LENGTH(COALESCE(content_text, '')) "
                "FROM content_versions WHERE pinned = 0 ORDER BY captured_at ASC, rowid ASC"
            ).fetchall():
                if total <= MAX_VERSION_TABLE_BYTES:
                    break
                evicted += self._evict_versions(conn, [rowid], row_tenant, row_url)
                total -= int(size or 0)
            if total > MAX_VERSION_TABLE_BYTES:
                logger.warning(
                    "content archive: %d bytes of pinned content exceed the %d-byte "
                    "table cap; refusing to evict pinned versions.",
                    total, MAX_VERSION_TABLE_BYTES,
                )
        return evicted

    @staticmethod
    def _evict_versions(
        conn: sqlite3.Connection, rowids: List[int], tenant: str, url: str
    ) -> int:
        """Delete *rowids* and charge the loss to the oldest survivor of *url*."""
        if not rowids:
            return 0
        placeholders = ", ".join("?" for _ in rowids)
        # A doomed row may itself be carrying an earlier eviction's tally.
        # Carry it forward, or the archive forgets that it forgot.
        inherited = conn.execute(
            f"SELECT COALESCE(SUM(versions_truncated), 0) FROM content_versions "
            f"WHERE rowid IN ({placeholders})", rowids
        ).fetchone()[0]
        cursor = conn.execute(
            f"DELETE FROM content_versions WHERE rowid IN ({placeholders})", rowids
        )
        removed = cursor.rowcount or 0
        if removed:
            survivor = conn.execute(
                "SELECT rowid FROM content_versions WHERE tenant = ? AND url = ? "
                "ORDER BY captured_at ASC, rowid ASC LIMIT 1",
                (tenant, url),
            ).fetchone()
            if survivor is not None:
                conn.execute(
                    "UPDATE content_versions SET versions_truncated = versions_truncated + ? "
                    "WHERE rowid = ?",
                    (removed + int(inherited or 0), survivor[0]),
                )
        return removed

    @staticmethod
    def _memory_payload_has_secret(value: Any, key_hint: str = "") -> bool:
        """Return True when a web-memory payload appears to contain a secret."""
        safe_descriptor_keys = {
            "field_type",
            "type",
            "role",
            "name",
            "name_hash",
            "url_hash",
            "title_hash",
            "redirect_chain_hashes",
            "cookie_names",
            "cookie_name_hashes",
            "token_endpoint_hash",
        }
        sensitive_key_fragments = (
            "authorization",
            "api_key",
            "apikey",
            "x-api-key",
            "secret",
            "token",
            "password",
            "cookie",
        )
        secret_value_markers = (
            "[redacted]",
            "hydra_canary_secret",
            "super-secret",
            "bearer ",
            "sk_live_",
            "sk-test-",
        )

        key_lower = str(key_hint or "").lower()
        key_is_safe_descriptor = (
            key_lower in safe_descriptor_keys
            or key_lower.endswith("_names")
            or key_lower.endswith("_hash")
            or key_lower.endswith("_hashes")
        )
        key_is_sensitive = (
            bool(key_lower)
            and not key_is_safe_descriptor
            and any(fragment in key_lower for fragment in sensitive_key_fragments)
        )

        if isinstance(value, dict):
            for child_key, child_value in value.items():
                if ContentArchive._memory_payload_has_secret(child_value, str(child_key)):
                    return True
            return False
        if isinstance(value, (list, tuple, set)):
            return any(ContentArchive._memory_payload_has_secret(item, key_lower) for item in value)
        if value is None or isinstance(value, bool):
            return False
        if key_is_sensitive and str(value).strip():
            return True
        if isinstance(value, str):
            lowered = value.lower()
            return any(marker in lowered for marker in secret_value_markers)
        return False

    def _maybe_prune(self) -> None:
        """Run prune() only if the throttle interval has elapsed since the last sweep."""
        now = time.monotonic()
        if self._last_prune_time <= 0.0 or now - self._last_prune_time >= _PRUNE_THROTTLE_SECONDS:
            self._last_prune_time = now
            try:
                self.prune()
            except Exception as e:
                logger.warning(f"content archive: prune() raised an exception (non-fatal): {e}")

    def archive_text(
        self, url: str, text: Optional[str], *, render: str = "unknown", pinned: bool = False,
    ) -> Dict[str, Any]:
        """Append one observation to the permanent archive. Never raises.

        An EMPTY body is never archived: a failed fetch stored as a version
        would read, forever after, as the day the page went blank -- and every
        later diff would report a fabricated redesign against it.

        Secret-looking content is never archived either: the archive keeps
        what it is given. The refusal is REPORTED (`reason`), never silent -- a caller who thinks a
        page is archived and finds nothing later has been misled twice.
        """
        if not (text or "").strip():
            return {"recorded": False, "reason": "empty_capture"}
        try:
            if self._memory_payload_has_secret(text):
                logger.debug("archive: refusing to archive secret-looking content from %s", url)
                return {"recorded": False, "reason": "secret_looking_content"}
        except Exception as exc:  # noqa: BLE001 - a guard that raises must not archive
            return {"recorded": False, "reason": f"secret_guard_failed: {type(exc).__name__}: {exc}"}
        try:
            return self.record_content_version(
                url, text, tenant="default", render=render, pinned=pinned,
            )
        except Exception as exc:  # noqa: BLE001 - archiving is never the caller's failure
            logger.debug("archive: could not record a version of %s: %s", url, exc)
            return {"recorded": False, "reason": f"{type(exc).__name__}: {exc}"}

    def pin_version(
        self,
        target: str,
        content_hash: Optional[str] = None,
        *,
        pinned: bool = True,
    ) -> Dict[str, Any]:
        """Exempt an archived version of *target* from eviction, or release it.

        Without *content_hash* this acts on the newest archived version. This
        is the other half of the pin budget: the cap's refusal says "unpin
        something before pinning more", and a refusal whose remedy has no
        route is a dead end, not an error message.
        """
        tenant = "default"
        digest = content_hash
        if not digest:
            newest = self.list_content_versions(
                target, tenant=tenant, limit=1, include_text=False,
            )
            if not newest:
                return {"url": target, "pinned": False, "changed": False,
                        "error": "this url has never been archived"}
            digest = newest[0]["content_hash"]
        try:
            changed = self.pin_content_version(
                target, digest, tenant=tenant, pinned=pinned,
            )
        except ValueError as exc:
            return {"url": target, "content_hash": digest, "pinned": False,
                    "changed": False, "error": str(exc)}
        history = self.content_history(target, tenant=tenant)
        # History spread FIRST: it carries its own `pinned` (a COUNT), and
        # letting that overwrite this call's `pinned` (a state) made the
        # result say `pinned: 1` where the caller reads a boolean.
        return {
            **history,
            "url": target,
            "content_hash": digest,
            "pinned": pinned,
            "pinned_versions": history["pinned"],
            "changed": changed,
        }

    def changelog(self, target: str, *, limit: Optional[int] = None) -> Dict[str, Any]:
        """WATCH-13: every recorded change to *target*, oldest first."""
        tenant = "default"
        history = self.content_history(target, tenant=tenant)
        return {
            **history,
            "changes": self.content_changelog(target, tenant=tenant, limit=limit),
        }

    def recall(self, target: str, at: Any) -> Dict[str, Any]:
        """WATCH-42: what *target* said at a past moment -- or an honest miss.

        ``found`` is False when the archive holds nothing captured at or
        before *at*; the current body is NOT substituted, because "here is
        what it says now" is not an answer to "what did it say then".
        """
        tenant = "default"
        version = self.content_version_at(target, at, tenant=tenant)
        history = self.content_history(target, tenant=tenant)
        if version is None:
            return {
                "url": history["url"], "asked_for": at, "found": False,
                "content_text": None,
                "reason": (
                    "nothing archived at or before that moment"
                    if history["versions"]
                    else "this url has never been archived"
                ),
                **history,
            }
        return {
            "url": history["url"], "asked_for": at, "found": True,
            "captured_at": version["captured_at"],
            "last_seen_at": version["last_seen_at"],
            "content_hash": version["content_hash"],
            "content_text": version["content_text"],
            "render": version["render"],
            **{k: v for k, v in history.items() if k != "url"},
        }
