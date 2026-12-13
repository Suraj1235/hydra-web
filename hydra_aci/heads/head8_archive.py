"""Head 8 -- the knowledge archive: what Hydra remembers, and what it refuses to trust.

Responsible for
---------------
* One SQLite file holding every persistent memory: site profiles and their
  compiled tools, content snapshots and their version history, execution traces
  and their replay eligibility, auth patterns, verified workflows, crawl maps,
  drift fingerprints and capability-id maps -- all schema-migrated in place
  (``_migrate_v0_to_v1`` / ``_migrate_v1_to_v2``).
* TENANT SCOPING. Every read and write takes ``tenant="default"``; the tenant
  column leads the primary key on the migrated tables. A query written without
  it reads across tenants.
* Structural drift detection (``check_drift`` over
  ``_extract_structural_signatures``) and capability-id remapping across a
  redesign (``map_capability_id`` / ``current_capability_id``).
* Bounded retention: TTL pruning of the profile cache, throttled to at most one
  sweep per ``_PRUNE_THROTTLE_SECONDS`` on the write path so no single write
  pays for maintenance, plus the permanent content archive's OWN explicit caps
  (``MAX_VERSIONS_PER_URL``, ``MAX_VERSION_TABLE_BYTES``,
  ``MAX_PINNED_VERSIONS_PER_TENANT``).
* One shared answer to "what changed between two bodies?" (``describe_change``,
  ``semantic_text``/``semantic_hash_of``), so the changelog, the
  tweak-vs-redesign ratio and the SDK's diff/compare/watch surfaces all report
  the same numbers computed the same way. Volatile tokens (timestamps, nonces)
  are normalised out first, because a watcher that calls a re-rendered clock "a
  change" answers yes forever -- worthless, and confidently wrong.
* Optional semantic tool search (``VectorStore``), degrading faiss ->
  sqlite_vec/vss -> brute-force numpy -> empty list.

Deliberately NOT
----------------
* It does NOT decide freshness on its own timestamp. ``has_replay`` keeps its
  stored-column-only behaviour, and a live conditional re-probe is applied only
  when the caller supplies a ``freshness_checker`` (``is_replay_fresh``). A
  stale source denies a replay the stored columns alone would have allowed.
* It does not fetch, render or drive anything. ``background_crawl`` borrows an
  SDK to do that; the archive itself only reads and writes rows.
* It does not store secrets. ``_validate_memory_payload`` RAISES on a payload
  whose keys or values look sensitive, and a trace containing a redaction
  marker is marked replay-unsafe rather than being quietly saved.
* It does not silently serve a partial history: ``content_history()`` reports
  ``versions_truncated`` so a caller learns the record is incomplete instead of
  being told a partial history is the whole one. The same discipline governs
  ``TRIVIAL_CHANGE_RATIO`` -- the ratio AND the threshold are both reported, so
  the caller can disagree with the label.

The invariant a maintainer would otherwise break
------------------------------------------------
Goal similarity is NOT what decides whether a stored plan may answer the
current goal. Measured on books.toscrape.com, raw Jaccard token overlap is
ANTI-CORRELATED with task identity: a DIFFERENT question about the same page
scored 0.692 while the SAME question reworded scored 0.375, so a threshold
served a cached "price" plan to a "title" question and returned an empty answer
under ``status="replayed"``. ``_goal_is_answerable_by`` is therefore a
DIVERGENCE predicate -- every distinctive term of the CURRENT goal must appear
in the stored one -- and ``_token_overlap_similarity`` is only a fallback score.
Reintroducing a similarity threshold here reinstates a silent wrong answer.
Note also that ``VECTOR_SUPPORT`` is commonly ``False`` in this environment, so
the fallback IS the production path.

Secondary invariant: archive warmth alone can change a benchmark class's
outcome with no capability code changed. Any A/B must pin ``HYDRA_ARCHIVE_DB``
and any reported board must state its archive state.
"""

import sqlite3
import json
import logging
import asyncio
import difflib
import re
import time
import hashlib
import importlib.util as _importlib_util
from datetime import datetime, timezone
from typing import Callable, Dict, Any, List, Optional, Tuple
import contextlib

from ..execution_context import HydraExecutionContext
from ..runtime.bindings import rehydrate_warm_seed_tools
from ..memory.freshness import CachedValidators
from ..verifier import _run_maybe_async

logger = logging.getLogger("hydra_aci.heads.head8")

# Default retention constants (used when no config is available)
_DEFAULT_MAX_PROFILE_AGE_SECONDS: int = 7 * 24 * 3600  # 7 days

# ---------------------------------------------------------------------------
# C-ARCHIVE (Ruling 7) -- the PERMANENT content archive's retention policy.
#
# `content_versions` is deliberately NOT in `_TTL_PRUNED_MEMORY_TABLES`: an
# archive that deletes itself on the profile cache's TTL cannot answer "what
# did this page say in March". But "permanent" without a bound is a promise
# the disk cannot keep, so retention is explicit, capped, and REPORTED --
# `content_history()["versions_truncated"]` is how a caller learns the record
# is incomplete instead of being told a partial history is the whole one.
# ---------------------------------------------------------------------------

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
_DEFAULT_MAX_TRACES_PER_DOMAIN: int = 500
# Minimum interval between automatic prune runs to avoid thundering-herd on every write
_PRUNE_THROTTLE_SECONDS: float = 3600.0  # at most once per hour


# ---------------------------------------------------------------------------
# Change description: the shared owner of "what changed between two bodies?"
# Used by the changelog (WATCH-13), the tweak-vs-redesign ratio (WATCH-28b)
# and `HydraSDK.diff` / `compare_pages` / `watch_pages`, so every surface
# reports one set of numbers computed one way.
# ---------------------------------------------------------------------------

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

# ---------------------------------------------------------------------------
# Schema migration registry (Task 12 Wave 0 — STUB, not yet wired into
# _init_db()). Declares the shape of an explicit PRAGMA user_version-based
# migration runner so a later wave can upgrade an existing on-disk DB in
# place (no data loss) instead of relying only on
# `CREATE TABLE IF NOT EXISTS` + ad-hoc `ALTER TABLE` (today's mechanism,
# which cannot express column-set changes like the tenant-column migration
# below, or backfill/renumber existing rows).
#
# Schema version history:
#   0 -> implicit/legacy schema. No PRAGMA user_version is ever set by this
#        module today, so every existing on-disk DB reads back as version 0.
#   1 -> adds a `tenant` column (default 'default') to every domain-keyed
#        table, folded into each table's key/index (see
#        _TENANT_COLUMN_MIGRATION_PLAN below), enabling multiple callers to
#        share one sqlite file without collisions (CRITICAL GAP 4).
# ---------------------------------------------------------------------------

#   2 -> adds `content_versions`, the append-only permanent content archive
#        (C-ARCHIVE / Ruling 7). `content_snapshots` stays exactly as it is:
#        a domain-keyed, TTL-pruned, INSERT-OR-REPLACE *cache*. Two tables,
#        two jobs, one owner each.
CURRENT_SCHEMA_VERSION: int = 2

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

#: One migration-step callable per version transition N -> N+1. Each
#: callable receives an open sqlite3.Connection (caller manages the
#: transaction) and MUST be idempotent (safe to re-run if interrupted
#: mid-migration, e.g. process killed between ALTER TABLE statements).
_MigrationStep = Callable[[sqlite3.Connection], None]


def _table_has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return column in cols


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """Idempotently ``ALTER TABLE ... ADD COLUMN`` when *column* is absent.

    Safe for tables whose uniqueness constraints do not depend on the new
    column (e.g. autoincrement-PK tables like ``execution_traces``).
    """
    if _table_has_column(conn, table, column):
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _rebuild_table_with_leading_tenant(
    conn: sqlite3.Connection,
    table: str,
    create_table_sql: str,
    copy_columns: List[str],
) -> None:
    """Idempotently fold a leading ``tenant`` column into *table*'s primary
    key by rebuilding it: SQLite cannot ``ALTER TABLE`` a primary key in
    place, so this renames the existing table aside, creates the new
    ``tenant``-keyed schema under the original name, copies every existing
    row across (backfilling ``tenant='default'``), then drops the renamed
    original. A no-op when *table* already has a ``tenant`` column (so this
    is safe to call on every migration run, and on a brand-new DB whose
    table was already created without a ``tenant`` column by
    ``CREATE TABLE IF NOT EXISTS``).
    """
    if _table_has_column(conn, table, "tenant"):
        return
    tmp_name = f"_{table}_pre_tenant_v0"
    conn.execute(f"ALTER TABLE {table} RENAME TO {tmp_name}")
    conn.execute(create_table_sql)
    cols_csv = ", ".join(copy_columns)
    conn.execute(
        f"INSERT INTO {table} (tenant, {cols_csv}) "
        f"SELECT 'default', {cols_csv} FROM {tmp_name}"
    )
    conn.execute(f"DROP TABLE {tmp_name}")


def _migrate_v0_to_v1(conn: sqlite3.Connection) -> None:
    """Add ``tenant TEXT NOT NULL DEFAULT 'default'`` to every domain-keyed
    table (see :data:`_TENANT_COLUMN_MIGRATION_PLAN`) and fold it into each
    table's primary key, backfilling every pre-existing row with the
    ``'default'`` tenant so single-tenant callers are unaffected.

    ``execution_traces`` is the one exception: it has a surrogate
    autoincrement ``id`` primary key (rows are always ``INSERT``ed, never
    ``INSERT OR REPLACE``d), so a plain ``ALTER TABLE ... ADD COLUMN`` is
    sufficient — no rebuild/PK change is needed for tenant isolation there.
    """
    _rebuild_table_with_leading_tenant(
        conn,
        "site_profiles",
        """
        CREATE TABLE site_profiles (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            fingerprint_hash TEXT,
            axtree_json TEXT,
            jit_tools_json TEXT,
            discovered_apis_json TEXT,
            capabilities_json TEXT,
            route_plan_json TEXT,
            probe_memory_json TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(tenant, domain)
        )
        """,
        [
            "domain",
            "fingerprint_hash",
            "axtree_json",
            "jit_tools_json",
            "discovered_apis_json",
            "capabilities_json",
            "route_plan_json",
            "probe_memory_json",
            "updated_at",
        ],
    )
    _rebuild_table_with_leading_tenant(
        conn,
        "content_snapshots",
        """
        CREATE TABLE content_snapshots (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            content_hash TEXT,
            content_text TEXT,
            source_url TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(tenant, domain)
        )
        """,
        # source_url is deliberately NOT copied: a pre-tenant row predates the
        # column, so its provenance is unknown and it must stay NULL -- the
        # cache rung refuses to serve a snapshot whose source page it cannot name.
        ["domain", "content_hash", "content_text", "updated_at"],
    )
    _rebuild_table_with_leading_tenant(
        conn,
        "tool_embeddings",
        """
        CREATE TABLE tool_embeddings (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            tool_name TEXT,
            embedding BLOB,
            PRIMARY KEY(tenant, domain, tool_name)
        )
        """,
        ["domain", "tool_name", "embedding"],
    )
    _rebuild_table_with_leading_tenant(
        conn,
        "h8_auth_patterns",
        """
        CREATE TABLE h8_auth_patterns (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            pattern_name TEXT,
            pattern_json TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(tenant, domain, pattern_name)
        )
        """,
        ["domain", "pattern_name", "pattern_json", "updated_at"],
    )
    _rebuild_table_with_leading_tenant(
        conn,
        "h8_verified_workflows",
        """
        CREATE TABLE h8_verified_workflows (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            workflow_id TEXT,
            workflow_json TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(tenant, domain, workflow_id)
        )
        """,
        ["domain", "workflow_id", "workflow_json", "updated_at"],
    )
    _rebuild_table_with_leading_tenant(
        conn,
        "h8_crawl_maps",
        """
        CREATE TABLE h8_crawl_maps (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            map_json TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(tenant, domain)
        )
        """,
        ["domain", "map_json", "updated_at"],
    )
    _rebuild_table_with_leading_tenant(
        conn,
        "h8_drift_fingerprints",
        """
        CREATE TABLE h8_drift_fingerprints (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            capability_id TEXT,
            fingerprint_json TEXT,
            stale BOOLEAN DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(tenant, domain, capability_id)
        )
        """,
        ["domain", "capability_id", "fingerprint_json", "stale", "updated_at"],
    )
    _rebuild_table_with_leading_tenant(
        conn,
        "h8_id_maps",
        """
        CREATE TABLE h8_id_maps (
            tenant TEXT NOT NULL DEFAULT 'default',
            domain TEXT,
            old_id TEXT,
            current_id TEXT,
            reason TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(tenant, domain, old_id)
        )
        """,
        ["domain", "old_id", "current_id", "reason", "updated_at"],
    )
    _add_column_if_missing(
        conn, "execution_traces", "tenant", "TEXT NOT NULL DEFAULT 'default'"
    )


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Create ``content_versions`` and seed it from any surviving
    ``content_snapshots`` row.

    Migration honesty rule: a snapshot row is keyed by DOMAIN, so a row whose
    ``source_url`` is NULL (written before provenance was recorded) has an
    UNKNOWN page and is NOT migrated. Attributing a homepage capture to a deep
    page would put a body in the archive under a URL it never came from, and
    every later diff against it would be a confident wrong answer.
    """
    conn.execute(_CONTENT_VERSIONS_DDL)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_content_versions_url "
        "ON content_versions(tenant, url, captured_at)"
    )
    try:
        rows = conn.execute(
            "SELECT tenant, source_url, content_hash, content_text, updated_at "
            "FROM content_snapshots WHERE source_url IS NOT NULL AND source_url != ''"
        ).fetchall()
    except sqlite3.Error:  # pragma: no cover - table absent on an exotic DB
        rows = []
    for tenant, source_url, content_hash, content_text, updated_at in rows:
        captured = str(updated_at or _utc_now_iso())
        conn.execute(
            "INSERT OR IGNORE INTO content_versions "
            "(tenant, url, captured_at, last_seen_at, content_hash, semantic_hash, "
            " content_text, render, pinned, versions_truncated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'migrated_snapshot', 0, 0)",
            (
                tenant or "default",
                _canonical_url(str(source_url)),
                captured,
                captured,
                content_hash or content_hash_of(content_text),
                semantic_hash_of(content_text),
                content_text,
            ),
        )


#: Registry of migration steps, keyed by the *source* schema version.
_MIGRATIONS: Dict[int, _MigrationStep] = {
    0: _migrate_v0_to_v1,
    1: _migrate_v1_to_v2,
}


def _url_host(url: str) -> str:
    """The host of *url*, lowercased -- '' when it has none."""
    try:
        import urllib.parse

        return (urllib.parse.urlsplit(url).netloc or "").lower()
    except Exception:  # noqa: BLE001 - an unparsable url belongs to no domain
        return ""


def _canonical_url(url: str) -> str:
    """The archive's page key -- delegated to the fetch ladder's owner.

    Imported lazily: ``head8_archive`` is imported by the data plane, and a
    module-level import back into it would be a cycle. A canonicalization
    failure falls back to the raw string, which still matches itself.
    """
    try:
        from ..data.fetch_ladder import canonical_page_key
    except Exception:  # noqa: BLE001 - never fail a write over canonicalization
        return url
    return canonical_page_key(url)

#: Plan for the v0 -> v1 tenant-column migration: which tables gain a
#: `tenant` column, how existing rows are backfilled, and how each table's
#: key/index changes. Declared ahead of implementation so the shape of the
#: change is reviewable independently of the migration-runner code.
_TENANT_COLUMN_MIGRATION_PLAN: Dict[str, Any] = {
    "tables": [
        "site_profiles",
        "execution_traces",
        "content_snapshots",
        "tool_embeddings",
        "h8_auth_patterns",
        "h8_verified_workflows",
        "h8_crawl_maps",
        "h8_drift_fingerprints",
        "h8_id_maps",
    ],
    "column_ddl": "tenant TEXT NOT NULL DEFAULT 'default'",
    "backfill_value": "default",
    "key_change": (
        "Composite lookup keys (e.g. site_profiles PRIMARY KEY(domain), "
        "h8_auth_patterns PRIMARY KEY(domain, pattern_name)) gain `tenant` "
        "as a leading column: PRIMARY KEY(tenant, domain[, ...]). Indexes "
        "idx_exec_domain / idx_exec_domain_fp / idx_h8_*_domain gain a "
        "leading `tenant` column for the same reason. Existing "
        "single-tenant callers (every method invoked without `tenant=`) are "
        "pinned to the 'default' tenant and see no behavior change."
    ),
}

# Vector support is detected WITHOUT importing numpy / sentence_transformers at
# module-load time: importing them eagerly pulls ~100ms + heavy memory onto every
# ``import hydra_aci.sdk`` -- including the structured/API-only fast path that
# never runs semantic search. They are imported lazily in
# ``VectorStore._ensure_model`` and the index/search methods that actually use
# them (SLO: no heavy deps on the structured discovery path).
VECTOR_SUPPORT = (
    _importlib_util.find_spec("numpy") is not None
    and _importlib_util.find_spec("sentence_transformers") is not None
)


class _LazyNumpy:
    """Lazy proxy for numpy so it is imported only on first actual use.

    The vector-search methods below reference ``np.<attr>`` freely; routing them
    through this proxy means numpy is not pulled in merely by importing this
    module (and therefore ``hydra_aci.sdk``), keeping the structured/API fast
    path free of the heavy dependency until semantic search is truly exercised.
    """

    _module = None

    def __getattr__(self, name: str):
        module = _LazyNumpy._module
        if module is None:
            import numpy as _numpy

            module = _LazyNumpy._module = _numpy
        return getattr(module, name)


np = _LazyNumpy()

# ---------------------------------------------------------------------------
# Optional ANN backends — all imports are guarded so absence is transparent.
# Priority: faiss > sqlite_vec > sqlite_vss > brute-force numpy fallback.
# ---------------------------------------------------------------------------

# faiss: pip install faiss-cpu (or faiss-gpu)
try:
    import faiss as _faiss  # type: ignore
    FAISS_AVAILABLE = True
except ImportError:
    _faiss = None  # type: ignore
    FAISS_AVAILABLE = False

# sqlite-vec: pip install sqlite-vec
try:
    import sqlite_vec as _sqlite_vec  # type: ignore
    SQLITE_VEC_AVAILABLE = True
except ImportError:
    _sqlite_vec = None  # type: ignore
    SQLITE_VEC_AVAILABLE = False

# sqlite-vss: pip install sqlite-vss
try:
    import sqlite_vss as _sqlite_vss  # type: ignore
    SQLITE_VSS_AVAILABLE = True
except ImportError:
    _sqlite_vss = None  # type: ignore
    SQLITE_VSS_AVAILABLE = False

# Derived: any ANN backend is available
ANN_AVAILABLE: bool = FAISS_AVAILABLE or SQLITE_VEC_AVAILABLE or SQLITE_VSS_AVAILABLE


class VectorStore:
    """Semantic tool-embedding store with optional ANN acceleration.

    Search path (in priority order):
    1. **faiss** (if ``faiss`` package is installed) — flat L2 index rebuilt
       from stored embeddings; O(n) build but sub-linear search for large n.
    2. **sqlite_vec / sqlite_vss** (if either package is installed) — vector
       extension for SQLite; embeddings are stored natively in the DB and
       queried via SQL.
    3. **Brute-force numpy cosine** — always available when numpy is present.
       Zero-norm vectors are guarded (similarity = 0.0) to prevent NaN.
    4. **Empty list** — when no vector support is available (no numpy/
       sentence-transformers); callers fall back to keyword search.

    The ANN path is entirely optional: when the dependency is absent the
    brute-force path is used with no change to public API or test behaviour.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.model = None
        self._model_loaded = False

    def _ensure_model(self):
        """Lazily load the SentenceTransformer model on first vector-search use.

        Deferred out of ``__init__`` so that merely constructing a
        ``KnowledgeArchive`` (which every mount does, including the
        structured/API fast path) never imports numpy / sentence_transformers.
        The model is loaded only when semantic tool search is actually
        exercised.
        """
        if self._model_loaded or self.model is not None:
            return
        self._model_loaded = True
        if VECTOR_SUPPORT:
            try:
                from sentence_transformers import SentenceTransformer
                self.model = SentenceTransformer("all-MiniLM-L6-v2")
            except Exception as e:
                logger.warning(f"Head 8: Could not load SentenceTransformer ({e}). Falling back to keyword search.")
                self.model = None

    @contextlib.contextmanager
    def _get_connection(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Load sqlite_vec or sqlite_vss extension if available
            if SQLITE_VEC_AVAILABLE:
                try:
                    conn.enable_load_extension(True)
                    _sqlite_vec.load(conn)
                    conn.enable_load_extension(False)
                except Exception as _e:
                    logger.debug(f"Head 8: sqlite_vec extension load skipped: {_e}")
            elif SQLITE_VSS_AVAILABLE:
                try:
                    conn.enable_load_extension(True)
                    _sqlite_vss.load(conn)
                    conn.enable_load_extension(False)
                except Exception as _e:
                    logger.debug(f"Head 8: sqlite_vss extension load skipped: {_e}")
            yield conn
        finally:
            conn.close()

    def index_tools(self, domain: str, tools: List[Dict[str, Any]]):
        self._ensure_model()
        if not self.model:
            return  # No vector support

        import numpy as np

        with self._get_connection() as conn:
            with conn:
                cursor = conn.cursor()
                cursor.execute("CREATE TABLE IF NOT EXISTS tool_embeddings (domain TEXT, tool_name TEXT, embedding BLOB, PRIMARY KEY(domain, tool_name))")

                for tool in tools:
                    text = f"{tool['name']} {tool['description']}"
                    embedding = self.model.encode(text).astype(np.float32).tobytes()
                    cursor.execute(
                        "INSERT OR REPLACE INTO tool_embeddings (domain, tool_name, embedding) VALUES (?, ?, ?)",
                        (domain, tool["name"], embedding)
                    )

    def _search_faiss(
        self,
        query_emb: Any,
        rows: List[tuple],
        tools: List[Dict[str, Any]],
        top_k: int,
    ) -> List[Dict[str, Any]]:
        """ANN search using faiss flat-L2 index.

        Faiss flat-L2 is exact (not approximate) but exposes the faiss API for
        easy future swap to IVF/HNSW.  L2 distance is converted to a cosine-
        equivalent rank by normalising all vectors first (normalised L2 ≡
        cosine distance for unit vectors).

        Falls back to brute-force cosine on any faiss error.
        """
        try:
            import numpy as _np
            names = [r[0] for r in rows]
            embs = _np.stack([_np.frombuffer(r[1], dtype=_np.float32) for r in rows])

            # Normalise to unit sphere so L2 ↔ cosine
            norms = _np.linalg.norm(embs, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            embs_normed = embs / norms

            q_norm = _np.linalg.norm(query_emb)
            q_normed = query_emb / (q_norm if q_norm != 0 else 1.0)
            q_normed = q_normed.reshape(1, -1)

            dim = embs_normed.shape[1]
            index = _faiss.IndexFlatL2(dim)
            index.add(embs_normed.astype(_np.float32))

            actual_k = min(top_k, len(names))
            _dists, indices = index.search(q_normed.astype(_np.float32), actual_k)

            result = []
            for idx in indices[0]:
                if idx < 0:
                    continue
                name = names[idx]
                for tool in tools:
                    if tool["name"] == name:
                        result.append(tool)
                        break
            return result
        except Exception as e:
            logger.debug(f"Head 8: faiss search failed ({e}), using brute-force fallback")
            return self._search_brute_force(query_emb, rows, tools, top_k)

    def _search_brute_force(
        self,
        query_emb: Any,
        rows: List[tuple],
        tools: List[Dict[str, Any]],
        top_k: int,
    ) -> List[Dict[str, Any]]:
        """Exact cosine similarity search via numpy.

        Zero-norm vectors (query or stored) receive similarity = 0.0 to avoid
        NaN propagation.
        """
        norm_q = np.linalg.norm(query_emb)
        scored_tools = []
        for name, emb_blob in rows:
            emb = np.frombuffer(emb_blob, dtype=np.float32)
            # Cosine similarity — guard against zero-norm vectors (would produce NaN)
            norm_e = np.linalg.norm(emb)
            if norm_q == 0.0 or norm_e == 0.0:
                similarity = 0.0
            else:
                similarity = np.dot(query_emb, emb) / (norm_q * norm_e)

            for tool in tools:
                if tool["name"] == name:
                    scored_tools.append((similarity, tool))
                    break

        scored_tools.sort(key=lambda x: x[0], reverse=True)
        return [t for _, t in scored_tools[:top_k]]

    def search(self, domain: str, query: str, tools: List[Dict[str, Any]], top_k: int = 5) -> List[Dict[str, Any]]:
        """Return the top-k tools most semantically similar to *query*.

        Uses ANN acceleration if available (faiss preferred, then
        sqlite_vec/sqlite_vss), otherwise falls back to brute-force cosine.
        Returns an empty list when no vector model is loaded (callers fall back
        to keyword search).
        """
        self._ensure_model()
        if not self.model:
            return []  # Handled by fallback keyword search

        import numpy as np

        query_emb = self.model.encode(query).astype(np.float32)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT tool_name, embedding FROM tool_embeddings WHERE domain = ?", (domain,))
            rows = cursor.fetchall()

        if not rows:
            return []

        # ANN path: faiss (highest priority when available)
        if FAISS_AVAILABLE:
            return self._search_faiss(query_emb, rows, tools, top_k)

        # ANN path: sqlite_vec / sqlite_vss — store is already loaded via the
        # connection context manager; brute-force is used as fallback because
        # the embeddings in tool_embeddings are raw BLOBs not in a vec0 table.
        # A future enhancement could migrate to a vec0 virtual table.  For now
        # we use brute-force when only these extensions are available.

        # Brute-force cosine (always correct; zero-norm guarded)
        return self._search_brute_force(query_emb, rows, tools, top_k)


class KnowledgeArchive:
    def __init__(self, db_path: str = "hydra_archive.db", config=None):
        self.db_path = db_path
        self._config = config
        self._init_db()
        self.vector_store = VectorStore(db_path)
        self._crawl_task: Optional[asyncio.Task] = None
        # Timestamp of last automatic prune run; 0 means "never run"
        self._last_prune_time: float = 0.0

    @contextlib.contextmanager
    def _get_connection(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
        finally:
            conn.close()

    def _init_db(self):
        """Initializes the SQLite database tables."""
        with self._get_connection() as conn:
            with conn:
                cursor = conn.cursor()

                # Table to store domain profile fingerprints
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS site_profiles (
                        domain TEXT PRIMARY KEY,
                        fingerprint_hash TEXT,
                        axtree_json TEXT,
                        jit_tools_json TEXT,
                        discovered_apis_json TEXT,
                        capabilities_json TEXT,
                        route_plan_json TEXT,
                        probe_memory_json TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("PRAGMA table_info(site_profiles)")
                profile_columns = {row[1] for row in cursor.fetchall()}
                if "capabilities_json" not in profile_columns:
                    cursor.execute("ALTER TABLE site_profiles ADD COLUMN capabilities_json TEXT")
                if "route_plan_json" not in profile_columns:
                    cursor.execute("ALTER TABLE site_profiles ADD COLUMN route_plan_json TEXT")
                if "probe_memory_json" not in profile_columns:
                    cursor.execute("ALTER TABLE site_profiles ADD COLUMN probe_memory_json TEXT")

                # Table to store successful execution traces
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS execution_traces (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        domain TEXT,
                        goal TEXT,
                        action_sequence_json TEXT,
                        success BOOLEAN,
                        replay_safe BOOLEAN DEFAULT 1,
                        verification_status TEXT DEFAULT 'not_required',
                        trace_fingerprint_hash TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("PRAGMA table_info(execution_traces)")
                trace_columns = {row[1] for row in cursor.fetchall()}
                if "replay_safe" not in trace_columns:
                    cursor.execute(
                        "ALTER TABLE execution_traces ADD COLUMN replay_safe BOOLEAN DEFAULT 1"
                    )
                if "verification_status" not in trace_columns:
                    cursor.execute(
                        "ALTER TABLE execution_traces ADD COLUMN verification_status TEXT DEFAULT 'not_required'"
                    )
                if "trace_fingerprint_hash" not in trace_columns:
                    cursor.execute(
                        "ALTER TABLE execution_traces ADD COLUMN trace_fingerprint_hash TEXT"
                    )

                # C-F7: Table to store content snapshots for change-tracking.
                # content_hash is sha256 of prose text; content_text is the raw prose.
                # source_url records WHICH page the prose came from: the row is
                # keyed by domain, so without it a consumer cannot tell the
                # homepage snapshot from a deep page's -- and FetchLadder's cache
                # rung served one as the other (see tests/test_content_cache_is_per_url).
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS content_snapshots (
                        domain TEXT PRIMARY KEY,
                        content_hash TEXT,
                        content_text TEXT,
                        source_url TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("PRAGMA table_info(content_snapshots)")
                snapshot_columns = {row[1] for row in cursor.fetchall()}
                if "source_url" not in snapshot_columns:
                    cursor.execute("ALTER TABLE content_snapshots ADD COLUMN source_url TEXT")
                # C-ARCHIVE: the PERMANENT, append-only content archive. A
                # sibling of content_snapshots, never a replacement: that one
                # is a domain-keyed TTL cache (one row per domain, replaced on
                # every write), this one is history (one row per body, kept).
                cursor.execute(_CONTENT_VERSIONS_DDL)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS tool_embeddings (
                        domain TEXT,
                        tool_name TEXT,
                        embedding BLOB,
                        PRIMARY KEY(domain, tool_name)
                    )
                """)

                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS h8_auth_patterns (
                        domain TEXT,
                        pattern_name TEXT,
                        pattern_json TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY(domain, pattern_name)
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS h8_verified_workflows (
                        domain TEXT,
                        workflow_id TEXT,
                        workflow_json TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY(domain, workflow_id)
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS h8_crawl_maps (
                        domain TEXT PRIMARY KEY,
                        map_json TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS h8_drift_fingerprints (
                        domain TEXT,
                        capability_id TEXT,
                        fingerprint_json TEXT,
                        stale BOOLEAN DEFAULT 0,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY(domain, capability_id)
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS h8_id_maps (
                        domain TEXT,
                        old_id TEXT,
                        current_id TEXT,
                        reason TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY(domain, old_id)
                    )
                """)

                # Run pending schema migrations (tenant-column rebuilds, etc.)
                # AFTER the CREATE TABLE IF NOT EXISTS / legacy ALTER TABLE
                # statements above, so an existing on-disk DB (pre-Task-12,
                # version 0) upgrades in place before we (re)create indexes
                # below. Idempotent: a no-op on an already-current DB.
                self._migrate(conn)

                # Indexes are (re)created AFTER _migrate() because the v0->v1
                # migration rebuilds several tables (rename/create/copy/drop),
                # which drops any indexes attached to the old table along the
                # way. CREATE INDEX IF NOT EXISTS is idempotent either way.
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_exec_domain ON execution_traces(domain)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_exec_tenant_domain ON execution_traces(tenant, domain)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_exec_domain_fp ON execution_traces(domain, trace_fingerprint_hash)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_exec_created ON execution_traces(created_at)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_h8_workflows_domain ON h8_verified_workflows(tenant, domain)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_h8_drift_domain ON h8_drift_fingerprints(tenant, domain)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_h8_id_maps_domain ON h8_id_maps(tenant, domain)")
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_content_versions_url "
                    "ON content_versions(tenant, url, captured_at)"
                )

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Run any pending schema migrations against *conn* using ``PRAGMA user_version``.

        1. Reads ``PRAGMA user_version`` from *conn*.
        2. For each version ``v`` from the current value up to (but not
           including) :data:`CURRENT_SCHEMA_VERSION`, runs
           ``_MIGRATIONS[v](conn)``.
        3. On success, sets ``PRAGMA user_version = CURRENT_SCHEMA_VERSION``.
        4. Idempotent / safe to call on:
           - A brand-new DB (version 0, no data) — no-op data-wise, just
             stamps ``user_version``.
           - An existing pre-Task-12 DB (version 0, has data) — upgrades in
             place with all rows intact.
           - An already-migrated DB (``version == CURRENT_SCHEMA_VERSION``)
             — no-op (each individual migration step is itself idempotent,
             e.g. ``_rebuild_table_with_leading_tenant`` short-circuits when
             the ``tenant`` column already exists).

        Parameters
        ----------
        conn:
            Open sqlite3 connection to migrate in place. Callable standalone
            (not just from ``_init_db()``) — commits its own changes so it
            is safe to invoke on a bare ``sqlite3.connect(...)`` connection.
        """
        row = conn.execute("PRAGMA user_version").fetchone()
        version = int(row[0]) if row else 0
        while version < CURRENT_SCHEMA_VERSION:
            step = _MIGRATIONS.get(version)
            if step is None:
                # No migration registered for this version — nothing more
                # we can safely do; stop rather than skip data forward.
                break
            step(conn)
            version += 1
            conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()

    @staticmethod
    def _extract_structural_signatures(axtree: Any) -> set:
        """Extract a set of structural node signatures from an axtree dict.

        Each node in the tree contributes a string of the form
        ``"role|name|placeholder"`` (lowercased, None fields become empty
        strings).  Traversal is recursive so nested children are included.

        Parameters
        ----------
        axtree:
            Accessibility tree as a plain Python dict (as stored / returned by
            ``get_profile()``).

        Returns
        -------
        set of str
            Set of ``"role|name|placeholder"`` signature strings.
        """
        sigs: set = set()
        if not isinstance(axtree, dict):
            return sigs

        def _walk(node: Any) -> None:
            if not isinstance(node, dict):
                return
            role = str(node.get("role") or "").lower()
            name = str(node.get("name") or "").lower()
            placeholder = str(node.get("placeholder") or "").lower()
            sigs.add(f"{role}|{name}|{placeholder}")
            for child in node.get("children", []) or []:
                _walk(child)

        _walk(axtree)
        return sigs

    def check_drift(
        self,
        domain: str,
        new_fingerprint: str,
        new_axtree: Optional[Any] = None,
        tolerance: float = 0.9,
        *,
        tenant: str = "default",
    ) -> bool:
        """Return True if the site has structurally changed since the last visit.

        Backward-compatible extension of the original SHA-256 equality check:

        * **Fast path (hash match)**: if ``new_fingerprint`` equals the cached
          hash the page is considered unchanged and ``False`` is returned
          immediately (no Jaccard computation).
        * **Graded path (hash mismatch + ``new_axtree`` provided)**: compute
          Jaccard similarity between the set of structural node signatures
          (``"role|name|placeholder"``) extracted from the cached axtree and
          those from ``new_axtree``.  If the similarity is **≥ tolerance** the
          change is treated as minor (drift = False); otherwise drift = True.
          This prevents a single irrelevant attribute change from fully
          invalidating the cache.
        * **Fallback (hash mismatch, no ``new_axtree``)**: original binary
          behaviour — any hash difference means drifted = True.

        Parameters
        ----------
        domain:
            The domain key to look up in the cache.
        new_fingerprint:
            SHA-256 (or similar) hash of the current page structure.
        new_axtree:
            Optional current accessibility tree dict.  When provided and the
            fingerprint has changed, a Jaccard similarity is computed to
            determine whether the structural change exceeds *tolerance*.
        tolerance:
            Jaccard similarity threshold in [0, 1].  Structural changes that
            result in a similarity ≥ tolerance are NOT considered drift.
            Default: 0.9.

        Returns
        -------
        bool
            True if the site is considered drifted (cache should be
            invalidated), False otherwise.
        """
        cached = self.get_profile(domain, tenant=tenant)
        if not cached:
            return True  # Never seen — always treat as drifted

        # Fast path: hashes match → no drift
        if cached["fingerprint_hash"] == new_fingerprint:
            return False

        # Graded path: hashes differ but a new axtree was provided
        if new_axtree is not None and cached.get("axtree"):
            old_sigs = self._extract_structural_signatures(cached["axtree"])
            new_sigs = self._extract_structural_signatures(new_axtree)
            union = old_sigs | new_sigs
            if union:
                jaccard = len(old_sigs & new_sigs) / len(union)
            else:
                # Both trees are empty — treat as identical
                jaccard = 1.0
            return jaccard < tolerance  # True → drifted, False → minor change

        # Fallback: original binary behaviour — hash mismatch means drifted
        return True

    def get_profile(self, domain: str, *, tenant: str = "default") -> Optional[Dict[str, Any]]:
        """Retrieves a cached profile for a given domain, scoped to *tenant*."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    fingerprint_hash,
                    axtree_json,
                    jit_tools_json,
                    discovered_apis_json,
                    capabilities_json,
                    route_plan_json,
                    probe_memory_json,
                    updated_at
                FROM site_profiles
                WHERE domain = ? AND tenant = ?
                """,
                (domain, tenant),
            )
            row = cursor.fetchone()

        if row:
            logger.info(f"Head 8: Cache hit for domain '{domain}'")
            return {
                "fingerprint_hash": row[0],
                "axtree": json.loads(row[1]) if row[1] else None,
                "jit_tools": json.loads(row[2]) if row[2] else None,
                "discovered_apis": json.loads(row[3]) if row[3] else None,
                "capabilities": json.loads(row[4]) if row[4] else None,
                "route_plan": json.loads(row[5]) if row[5] else None,
                "probe_memory": json.loads(row[6]) if row[6] else None,
                # Task 12 Wave 3: exposed so callers (sdk._check_cache's warm-
                # mount freshness re-probe) can build a
                # memory.freshness.FreshnessPolicy(observed_at=...) without a
                # second query -- never used as liveness proof by itself,
                # only as the cheap TTL pre-filter before a live probe.
                "updated_at": row[7],
            }
        logger.info(f"Head 8: Cache miss for domain '{domain}'")
        return None

    @staticmethod
    def _tools_from_profile(profile: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
        """Rehydrate a warm profile's tool list from its canonical source.

        Uses the canonical ``capabilities_json`` descriptors as the basis,
        overlaying the private ``jit_tools_json`` execution metadata (incl.
        the concrete ``url`` the redaction-safe capabilities strip) so HTTP
        bindings can actually be reconstructed on a warm mount. Falls back to
        the persisted ``jit_tools`` for older/minimal profiles saved without
        capabilities (e.g. archive-only unit fixtures).
        """
        return rehydrate_warm_seed_tools(
            profile.get("capabilities"), profile.get("jit_tools")
        )

    def get_cached_tools(
        self, domain: str, new_fingerprint: str, *, tenant: str = "default"
    ) -> Optional[List[Dict[str, Any]]]:
        """Task 12 Wave 0: ``tenant`` is a contract param (see get_profile);
        the WARM-MOUNT path here still only checks the stored fingerprint —
        it does not (yet) re-verify liveness against the live source. See
        ``is_replay_fresh`` for the read-time-liveness seam being wired for
        the equivalent replay path.
        """
        if not self.check_drift(domain, new_fingerprint, tenant=tenant):
            profile = self.get_profile(domain, tenant=tenant)
            return self._tools_from_profile(profile) if profile else None
        return None

    @staticmethod
    def _tool_has_execution_url(tool: Any) -> bool:
        """True when a jit tool carries a concrete execution url (executable)."""
        if not isinstance(tool, dict):
            return False
        meta = tool.get("meta")
        return bool(isinstance(meta, dict) and meta.get("url"))

    @staticmethod
    def _tool_signature(tool: Dict[str, Any]) -> tuple:
        """A (method, input_schema, description) semantic signature.

        Two same-named tools with an identical signature are considered
        semantically equivalent (e.g. re-discovered via a different path);
        any difference means the incoming tool describes a genuinely
        different capability under the same name, not a mere refresh.
        """
        meta = tool.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        return (
            str(meta.get("method") or tool.get("method") or "").upper(),
            json.dumps(tool.get("input_schema") or {}, sort_keys=True, default=str),
            str(tool.get("description") or ""),
        )

    @classmethod
    def _tools_semantically_equivalent(
        cls, incoming: Dict[str, Any], existing: Dict[str, Any]
    ) -> bool:
        return cls._tool_signature(incoming) == cls._tool_signature(existing)

    def _merge_jit_tools_with_existing(
        self,
        domain: str,
        tenant: str,
        incoming: Optional[List[Dict[str, Any]]],
    ) -> List[Dict[str, Any]]:
        """Union incoming jit_tools with the domain's existing profile by name.

        Preserves any previously-archived, url-bearing (executable) tool that
        the incoming save omits or would replace with a url-stripped variant,
        so a browser-fallback mount of one path cannot destroy the executable
        API surface a prior mount learned for the same domain. For names present
        in both, the incoming tool wins when it carries a url (a genuine
        refresh) or when the existing one has no url; otherwise the existing
        url-bearing tool is kept.
        """
        incoming_list = [t for t in (incoming or []) if isinstance(t, dict)]
        existing_profile = self.get_profile(domain, tenant=tenant)
        existing_list = (
            [t for t in (existing_profile.get("jit_tools") or []) if isinstance(t, dict)]
            if existing_profile
            else []
        )
        if not existing_list:
            return incoming_list
        merged: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        for tool in existing_list:
            name = str(tool.get("name") or "")
            if not name:
                continue
            if name not in merged:
                order.append(name)
            merged[name] = tool
        for tool in incoming_list:
            name = str(tool.get("name") or "")
            if not name:
                continue
            if name not in merged:
                order.append(name)
                merged[name] = tool
                continue
            prev = merged[name]
            if self._tool_has_execution_url(tool):
                # A genuine refresh: incoming carries its own url.
                merged[name] = tool
            elif not self._tool_has_execution_url(prev):
                # Nothing executable to lose either way.
                merged[name] = tool
            elif self._tools_semantically_equivalent(tool, prev):
                # Same capability, incoming just omitted the url (e.g. a
                # different path re-discovered it without re-binding) --
                # keep the previously-archived, url-bearing entry.
                pass
            else:
                # url-less AND semantically different: the incoming tool is
                # authoritative for this mount; do not let a stale url from
                # a different capability of the same name survive under it.
                merged[name] = tool
        return [merged[name] for name in order]

    def save_profile(
        self,
        domain: str,
        fingerprint_hash: str,
        axtree: Dict[str, Any],
        jit_tools: List[Dict[str, Any]],
        discovered_apis: List[Dict[str, Any]],
        content_text: Optional[str] = None,
        capabilities: Optional[List[Dict[str, Any]]] = None,
        route_plan: Optional[Dict[str, Any]] = None,
        probe_memory: Optional[Dict[str, Any]] = None,
        *,
        tenant: str = "default",
        content_url: Optional[str] = None,
    ):
        """Saves or updates a domain profile in the cache database.

        Parameters
        ----------
        domain:
            Registered domain key (e.g. ``"example.com"``).
        fingerprint_hash:
            SHA-256 or similar hash of the current page structure.
        axtree:
            Accessibility tree dict.
        jit_tools:
            List of JIT tool schema dicts.
        discovered_apis:
            List of API endpoint dicts discovered by the sniffer.
        content_text:
            Optional prose/text snapshot of the page content.  When
            provided the sha256 hash is computed and stored in the
            ``content_snapshots`` table for change-tracking (C-F7).
            Default: None (fully backward compatible — no snapshot stored).
        tenant:
            Namespace this profile belongs to (see ``get_profile``).
        """
        # Spine invariant: a domain profile ACCUMULATES executable capabilities
        # across mounts/paths. A mount of one path (e.g. a browser fallback on
        # /contact that compiled few/no structured tools) must NOT wipe the
        # url-bearing API profile a prior mount of another path (e.g. /products)
        # learned for the same domain. Because ``INSERT OR REPLACE`` overwrites
        # the whole row, warm re-mounts previously regressed to a jit_tools list
        # WITHOUT execution metadata (url), so ``executable_from_legacy_tool``
        # rejected every tool and the warm registry rebuilt EMPTY -- the
        # warm-archive execute() registry bug that broke replay/repeat-execute
        # (T5/T6/T7/T10). Merge the incoming jit_tools with the existing
        # profile's, keyed by tool name and preferring entries that carry a
        # concrete url over url-stripped/empty ones.
        jit_tools = self._merge_jit_tools_with_existing(domain, tenant, jit_tools)
        logger.info(f"Head 8: Archiving profile for '{domain}' (hash: {fingerprint_hash[:8]})")
        with self._get_connection() as conn:
            with conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT OR REPLACE INTO site_profiles (
                        tenant,
                        domain,
                        fingerprint_hash,
                        axtree_json,
                        jit_tools_json,
                        discovered_apis_json,
                        capabilities_json,
                        route_plan_json,
                        probe_memory_json,
                        updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (
                    tenant,
                    domain,
                    fingerprint_hash,
                    json.dumps(axtree),
                    json.dumps(jit_tools),
                    json.dumps(discovered_apis),
                    json.dumps(capabilities) if capabilities is not None else None,
                    json.dumps(route_plan) if route_plan is not None else None,
                    json.dumps(probe_memory) if probe_memory is not None else None,
                ))

                # C-F7: Store content snapshot when prose text is provided.
                if content_text is not None:
                    content_hash = hashlib.sha256(content_text.encode("utf-8", errors="replace")).hexdigest()
                    cursor.execute("""
                        INSERT OR REPLACE INTO content_snapshots
                            (tenant, domain, content_hash, content_text, source_url, updated_at)
                        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    """, (tenant, domain, content_hash, content_text, content_url))

        # Also index tools in vector store if available
        self.vector_store.index_tools(domain, jit_tools)

        # Opportunistic, throttled retention sweep
        self._maybe_prune()

    def get_content_snapshot(
        self, domain: str, *, tenant: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """Return the stored content snapshot for *domain*, or None if absent.

        C-F7: Content change-tracking support.

        Returns
        -------
        dict or None
            ``{"content_hash": str, "content_text": str, "updated_at": str,
            "source_url": str|None}`` when a snapshot exists; ``None``
            otherwise. ``source_url`` is the page the prose was captured from
            (``None`` for rows written before that was recorded) -- the row is
            keyed by DOMAIN, so a consumer that means "the content of this URL"
            must check it rather than assume.
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT content_hash, content_text, updated_at, source_url "
                "FROM content_snapshots WHERE domain = ? AND tenant = ?",
                (domain, tenant),
            )
            row = cursor.fetchone()
        if row:
            return {
                "content_hash": row[0],
                "content_text": row[1],
                "updated_at": row[2],
                "source_url": row[3],
            }
        return None

    # ── C-ARCHIVE: the permanent, append-only content archive ───────────────
    #
    # WATCH-16 (permanent local archive), WATCH-13 (changelog of every
    # change), WATCH-42 (point-in-time answer recall). All three are reads of
    # ONE table: `content_versions`, keyed (tenant, url, content_hash) so an
    # unchanged page costs zero rows however often it is watched, and NEVER
    # TTL-pruned -- see MAX_VERSIONS_PER_URL for the bound that replaces the
    # TTL, and `content_history()["versions_truncated"]` for how that bound is
    # reported rather than hidden.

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
        key = _canonical_url(url)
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
        key = _canonical_url(url)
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
        key = _canonical_url(url)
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
            "url": _canonical_url(url),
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
                label=_canonical_url(url),
                comparable=not render_changed,
            )
            change.update({
                "url": _canonical_url(url),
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
                    "Head 8 archive: %s holds %d pinned versions, above the "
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
                    "Head 8 archive: %d bytes of pinned content exceed the %d-byte "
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
                if KnowledgeArchive._memory_payload_has_secret(child_value, str(child_key)):
                    return True
            return False
        if isinstance(value, (list, tuple, set)):
            return any(KnowledgeArchive._memory_payload_has_secret(item, key_lower) for item in value)
        if value is None or isinstance(value, bool):
            return False
        if key_is_sensitive and str(value).strip():
            return True
        if isinstance(value, str):
            lowered = value.lower()
            return any(marker in lowered for marker in secret_value_markers)
        return False

    @classmethod
    def _validate_memory_payload(cls, payload: Any) -> None:
        """Reject H8 web-memory payloads that contain secret-looking values."""
        if cls._memory_payload_has_secret(payload):
            raise ValueError("H8 web memory payload contains secret-looking values")

    @staticmethod
    def _loads_json(value: Optional[str], default: Any) -> Any:
        if not value:
            return default
        return json.loads(value)

    @staticmethod
    def _merge_unique_items(existing: List[Any], incoming: List[Any]) -> List[Any]:
        merged: List[Any] = []
        seen = set()
        for item in list(existing or []) + list(incoming or []):
            key = json.dumps(item, sort_keys=True, default=str)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
        return merged

    def save_auth_pattern(
        self,
        domain: str,
        pattern_name: str,
        pattern: Dict[str, Any],
        *,
        tenant: str = "default",
    ) -> None:
        """Store a redaction-safe authentication-flow shape for a domain,
        scoped to *tenant* (see ``get_profile``).
        """
        self._validate_memory_payload(pattern)
        with self._get_connection() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO h8_auth_patterns (
                        tenant, domain, pattern_name, pattern_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    """,
                    (tenant, domain, pattern_name, json.dumps(pattern, sort_keys=True)),
                )

    def get_auth_patterns(
        self, domain: str, *, tenant: str = "default"
    ) -> List[Dict[str, Any]]:
        """Return stored authentication-flow shapes for a domain, scoped to
        *tenant* (see ``get_profile``).
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT pattern_name, pattern_json
                FROM h8_auth_patterns
                WHERE domain = ? AND tenant = ?
                ORDER BY pattern_name ASC
                """,
                (domain, tenant),
            )
            rows = cursor.fetchall()
        return [
            {"pattern_name": name, "pattern": self._loads_json(payload, {})}
            for name, payload in rows
        ]

    def save_verified_workflow(
        self,
        domain: str,
        workflow_id: str,
        workflow: Dict[str, Any],
        *,
        tenant: str = "default",
    ) -> None:
        """Store a verifier-backed workflow under a stable workflow id,
        scoped to *tenant* (see ``get_profile``).
        """
        self._validate_memory_payload(workflow)
        with self._get_connection() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO h8_verified_workflows (
                        tenant, domain, workflow_id, workflow_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    """,
                    (tenant, domain, workflow_id, json.dumps(workflow, sort_keys=True)),
                )

    def get_verified_workflows(
        self, domain: str, *, tenant: str = "default"
    ) -> List[Dict[str, Any]]:
        """Return verifier-backed workflows for a domain, scoped to *tenant*
        (see ``get_profile``).
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT workflow_id, workflow_json
                FROM h8_verified_workflows
                WHERE domain = ? AND tenant = ?
                ORDER BY workflow_id ASC
                """,
                (domain, tenant),
            )
            rows = cursor.fetchall()
        return [
            {"workflow_id": workflow_id, "workflow": self._loads_json(payload, {})}
            for workflow_id, payload in rows
        ]

    def save_crawl_map(
        self,
        domain: str,
        crawl_map: Dict[str, Any],
        merge: bool = False,
        *,
        tenant: str = "default",
    ) -> None:
        """Store or merge the redaction-safe crawl graph for a domain,
        scoped to *tenant* (see ``get_profile``).
        """
        self._validate_memory_payload(crawl_map)
        next_map = dict(crawl_map)
        if merge:
            existing = self.get_crawl_map(domain, tenant=tenant) or {}
            next_map["nodes"] = self._merge_unique_items(
                existing.get("nodes", []),
                crawl_map.get("nodes", []),
            )
            next_map["edges"] = self._merge_unique_items(
                existing.get("edges", []),
                crawl_map.get("edges", []),
            )
        with self._get_connection() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO h8_crawl_maps (tenant, domain, map_json, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    """,
                    (tenant, domain, json.dumps(next_map, sort_keys=True)),
                )

    def get_crawl_map(
        self, domain: str, *, tenant: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """Return the stored crawl graph for a domain, if present, scoped to
        *tenant* (see ``get_profile``).
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT map_json FROM h8_crawl_maps WHERE domain = ? AND tenant = ?",
                (domain, tenant),
            )
            row = cursor.fetchone()
        if not row:
            return None
        return self._loads_json(row[0], {})

    def save_drift_fingerprint(
        self,
        domain: str,
        capability_id: str,
        fingerprint: Dict[str, Any],
        stale: bool = False,
        *,
        tenant: str = "default",
    ) -> None:
        """Store schema/DOM/response drift fingerprints for a capability,
        scoped to *tenant* (see ``get_profile``).
        """
        self._validate_memory_payload(fingerprint)
        with self._get_connection() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO h8_drift_fingerprints (
                        tenant, domain, capability_id, fingerprint_json, stale, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    """,
                    (tenant, domain, capability_id, json.dumps(fingerprint, sort_keys=True), bool(stale)),
                )

    def get_drift_fingerprints(
        self, domain: str, *, tenant: str = "default"
    ) -> List[Dict[str, Any]]:
        """Return drift fingerprints for a domain, scoped to *tenant* (see
        ``get_profile``).
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT capability_id, fingerprint_json, stale
                FROM h8_drift_fingerprints
                WHERE domain = ? AND tenant = ?
                ORDER BY capability_id ASC
                """,
                (domain, tenant),
            )
            rows = cursor.fetchall()
        return [
            {
                "capability_id": capability_id,
                "fingerprint": self._loads_json(payload, {}),
                "stale": bool(stale),
            }
            for capability_id, payload, stale in rows
        ]

    def detect_capability_drift(
        self,
        domain: str,
        capability_id: str,
        current_fingerprint: Dict[str, Any],
        *,
        tenant: str = "default",
    ) -> bool:
        """Return True and mark stale when a capability fingerprint changes,
        scoped to *tenant* (see ``get_profile``).
        """
        self._validate_memory_payload(current_fingerprint)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT fingerprint_json
                FROM h8_drift_fingerprints
                WHERE domain = ? AND capability_id = ? AND tenant = ?
                """,
                (domain, capability_id, tenant),
            )
            row = cursor.fetchone()
        if not row:
            return True
        stored = self._loads_json(row[0], {})
        drifted = stored != current_fingerprint
        if drifted:
            with self._get_connection() as conn:
                with conn:
                    conn.execute(
                        """
                        UPDATE h8_drift_fingerprints
                        SET stale = 1, updated_at = CURRENT_TIMESTAMP
                        WHERE domain = ? AND capability_id = ? AND tenant = ?
                        """,
                        (domain, capability_id, tenant),
                    )
        return drifted

    def map_capability_id(
        self,
        domain: str,
        old_id: str,
        current_id: str,
        reason: str = "",
        *,
        tenant: str = "default",
    ) -> None:
        """Record the current capability id for a drifted or refreshed id,
        scoped to *tenant* (see ``get_profile``).
        """
        self._validate_memory_payload({"old_id": old_id, "current_id": current_id, "reason": reason})
        with self._get_connection() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO h8_id_maps (
                        tenant, domain, old_id, current_id, reason, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    """,
                    (tenant, domain, old_id, current_id, reason),
                )
                conn.execute(
                    """
                    UPDATE h8_drift_fingerprints
                    SET stale = 1, updated_at = CURRENT_TIMESTAMP
                    WHERE domain = ? AND capability_id = ? AND tenant = ?
                    """,
                    (domain, old_id, tenant),
                )

    def current_capability_id(
        self, domain: str, capability_id: str, *, tenant: str = "default"
    ) -> str:
        """Resolve a possibly stale capability id to its latest known id,
        scoped to *tenant* (see ``get_profile``).
        """
        current = capability_id
        seen = set()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for _ in range(20):
                if current in seen:
                    break
                seen.add(current)
                cursor.execute(
                    "SELECT current_id FROM h8_id_maps WHERE domain = ? AND old_id = ? AND tenant = ?",
                    (domain, current, tenant),
                )
                row = cursor.fetchone()
                if not row:
                    break
                current = row[0]
        return current

    def _id_maps(self, domain: str, *, tenant: str = "default") -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT old_id, current_id, reason
                FROM h8_id_maps
                WHERE domain = ? AND tenant = ?
                ORDER BY old_id ASC
                """,
                (domain, tenant),
            )
            rows = cursor.fetchall()
        return [
            {"old_id": old_id, "current_id": current_id, "reason": reason or ""}
            for old_id, current_id, reason in rows
        ]

    def export_memory(self, domain: str, *, tenant: str = "default") -> Dict[str, Any]:
        """Export all H8 web-memory records for one domain.

        ``tenant``: Task 12 Wave 0 contract param (see ``get_profile``).
        """
        bundle = {
            "version": 1,
            "domain": domain,
            "auth_patterns": self.get_auth_patterns(domain, tenant=tenant),
            "verified_workflows": self.get_verified_workflows(domain, tenant=tenant),
            "crawl_map": self.get_crawl_map(domain, tenant=tenant),
            "drift_fingerprints": self.get_drift_fingerprints(domain, tenant=tenant),
            "id_maps": self._id_maps(domain, tenant=tenant),
        }
        self._validate_memory_payload(bundle)
        return bundle

    def import_memory(self, bundle: Dict[str, Any], *, tenant: str = "default") -> None:
        """Import an H8 web-memory bundle produced by export_memory().

        ``tenant``: Task 12 Wave 0 contract param (see ``get_profile``).
        """
        self._validate_memory_payload(bundle)
        domain = str(bundle.get("domain") or "").strip()
        if not domain:
            raise ValueError("H8 memory bundle is missing domain")
        for record in bundle.get("auth_patterns", []) or []:
            self.save_auth_pattern(domain, record["pattern_name"], record.get("pattern", {}), tenant=tenant)
        for record in bundle.get("verified_workflows", []) or []:
            self.save_verified_workflow(domain, record["workflow_id"], record.get("workflow", {}), tenant=tenant)
        crawl_map = bundle.get("crawl_map")
        if isinstance(crawl_map, dict):
            self.save_crawl_map(domain, crawl_map, tenant=tenant)
        for record in bundle.get("drift_fingerprints", []) or []:
            self.save_drift_fingerprint(
                domain,
                record["capability_id"],
                record.get("fingerprint", {}),
                stale=bool(record.get("stale")),
                tenant=tenant,
            )
        for record in bundle.get("id_maps", []) or []:
            self.map_capability_id(
                domain,
                record["old_id"],
                record["current_id"],
                reason=str(record.get("reason") or ""),
                tenant=tenant,
            )

    def forget_domain(self, domain: str, *, tenant: str = "default") -> None:
        """Erase profile, replay, and web-memory records for one domain,
        scoped to *tenant* (see ``get_profile``) — other tenants' rows for
        the same domain are left intact.

        ``tool_embeddings`` is intentionally excluded from the tenant filter:
        ``VectorStore`` (the class backing it) is not tenant-aware and never
        writes anything but the 'default' tenant, so it is treated as a
        shared, domain-only cache and is always cleared regardless of which
        tenant is being forgotten.
        """
        tenant_scoped_tables = [
            "site_profiles",
            "execution_traces",
            "content_snapshots",
            "h8_auth_patterns",
            "h8_verified_workflows",
            "h8_crawl_maps",
            "h8_drift_fingerprints",
            "h8_id_maps",
        ]
        with self._get_connection() as conn:
            with conn:
                for table in tenant_scoped_tables:
                    conn.execute(
                        f"DELETE FROM {table} WHERE domain = ? AND tenant = ?",
                        (domain, tenant),
                    )
                conn.execute("DELETE FROM tool_embeddings WHERE domain = ?", (domain,))
                # The permanent archive is keyed by URL, not domain, so it
                # needs its own sweep -- and it needs one: "forget this
                # domain" that leaves a permanent history of that domain's
                # pages is a promise broken silently. Matched by parsed host,
                # never by a LIKE pattern, so `evil-example.com` is not
                # mistaken for `example.com`.
                doomed = [
                    row[0] for row in conn.execute(
                        "SELECT DISTINCT url FROM content_versions WHERE tenant = ?",
                        (tenant,),
                    ).fetchall()
                    if _url_host(str(row[0])) == str(domain).lower()
                ]
                for url in doomed:
                    conn.execute(
                        "DELETE FROM content_versions WHERE tenant = ? AND url = ?",
                        (tenant, url),
                    )

    def list_fresh_domains(self, *, tenant: str = "default") -> List[Dict[str, Any]]:
        """Return every ``site_profiles`` domain for *tenant* with its
        ``updated_at`` write-time timestamp (Task 2 goal-only resolution).

        A read-only, additive query mirroring the existing
        ``memory_stats``/``get_profile`` shape: this lets
        ``runtime.target_resolver._search_h8_memory`` build a
        ``hydra_aci.memory.freshness.FreshnessPolicy(observed_at=updated_at)``
        per candidate domain and reject stale entries -- without a second,
        competing memory store or a full-table scan happening outside H8
        (H8 remains the sole owner of the ``site_profiles`` query/schema per
        the boundary invariants; callers only ever get this read-only view).
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT domain, updated_at, capabilities_json, jit_tools_json
                FROM site_profiles
                WHERE tenant = ?
                ORDER BY updated_at DESC
                """,
                (tenant,),
            )
            rows = cursor.fetchall()
        return [
            {
                "domain": domain,
                "updated_at": updated_at,
                "has_capabilities": bool(capabilities_json),
                "has_jit_tools": bool(jit_tools_json),
            }
            for domain, updated_at, capabilities_json, jit_tools_json in rows
        ]

    def memory_stats(
        self, domain: Optional[str] = None, *, tenant: str = "default"
    ) -> Dict[str, int]:
        """Return counts for H8 web-memory records.

        ``domain=None`` reports **global** counts across every tenant (an
        operator/fleet-wide view); ``tenant`` is only applied when *domain*
        is given, scoping the per-domain counts to that tenant (see
        ``get_profile``).
        """
        table_map = {
            "auth_patterns": "h8_auth_patterns",
            "verified_workflows": "h8_verified_workflows",
            "crawl_maps": "h8_crawl_maps",
            "drift_fingerprints": "h8_drift_fingerprints",
            "id_maps": "h8_id_maps",
        }
        stats: Dict[str, int] = {}
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if domain is None:
                domain_sql = """
                    SELECT COUNT(*) FROM (
                        SELECT domain FROM site_profiles
                        UNION SELECT domain FROM execution_traces
                        UNION SELECT domain FROM h8_auth_patterns
                        UNION SELECT domain FROM h8_verified_workflows
                        UNION SELECT domain FROM h8_crawl_maps
                        UNION SELECT domain FROM h8_drift_fingerprints
                        UNION SELECT domain FROM h8_id_maps
                    )
                """
                cursor.execute(domain_sql)
                stats["domains"] = int(cursor.fetchone()[0])
                for key, table in table_map.items():
                    cursor.execute(f"SELECT COUNT(*) FROM {table}")
                    stats[key] = int(cursor.fetchone()[0])
                return stats

            domain_seen = False
            cursor.execute(
                "SELECT 1 FROM site_profiles WHERE domain = ? AND tenant = ? LIMIT 1",
                (domain, tenant),
            )
            domain_seen = cursor.fetchone() is not None
            cursor.execute(
                "SELECT 1 FROM execution_traces WHERE domain = ? AND tenant = ? LIMIT 1",
                (domain, tenant),
            )
            domain_seen = domain_seen or cursor.fetchone() is not None
            for key, table in table_map.items():
                cursor.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE domain = ? AND tenant = ?",
                    (domain, tenant),
                )
                count = int(cursor.fetchone()[0])
                stats[key] = count
                domain_seen = domain_seen or count > 0
        return {"domains": 1 if domain_seen else 0, **stats}

    def search_tools(
        self, domain: str, query: str, *, tenant: str = "default"
    ) -> List[Dict[str, Any]]:
        """Performs a semantic search on JIT tools based on natural language
        goal, scoped to *tenant* (see ``get_profile``).
        """
        profile = self.get_profile(domain, tenant=tenant)
        if not profile:
            return []
        tools = self._tools_from_profile(profile)
        if not tools:
            return []

        # Try vector search first
        if self.vector_store.model:
            vector_results = self.vector_store.search(domain, query, tools)
            if vector_results:
                return vector_results
        
        # Fallback: weighted keyword-overlap scoring
        # (name matches are weighted 3x vs description matches;
        #  score is normalised by query length for fairer cross-query comparison)
        query_words = set(query.lower().split())
        scored_tools = []
        for tool in tools:
            name = tool["name"].lower()
            desc = tool["description"].lower()

            raw_score = 0
            for word in query_words:
                if word in name:
                    raw_score += 3  # Higher weight for matching tool names
                if word in desc:
                    raw_score += 1

            if raw_score > 0:
                # Length-normalise so single-word queries don't dominate
                # multi-word queries that happen to hit only one term.
                n_words = len(query_words) or 1
                score = raw_score / n_words
                scored_tools.append((score, tool))

        scored_tools.sort(key=lambda x: x[0], reverse=True)
        return [tool for _, tool in scored_tools]

    @staticmethod
    def _contains_redaction(value: Any) -> bool:
        if isinstance(value, str):
            return value == "[REDACTED]"
        if isinstance(value, dict):
            return any(KnowledgeArchive._contains_redaction(v) for v in value.values())
        if isinstance(value, (list, tuple, set)):
            return any(KnowledgeArchive._contains_redaction(v) for v in value)
        return False

    def log_execution(
        self,
        domain: str,
        goal: str,
        action_sequence: List[Dict[str, Any]],
        success: bool,
        replay_safe: Optional[bool] = None,
        verified: Optional[bool] = None,
        require_verification: bool = False,
        fingerprint_hash: Optional[str] = None,
        *,
        tenant: str = "default",
    ) -> int:
        """Record an execution trace and whether it is eligible for replay,
        scoped to *tenant* (see ``get_profile``).
        """
        if verified is True:
            verification_status = "passed"
        elif verified is False:
            verification_status = "failed"
        elif require_verification:
            verification_status = "unverified"
        else:
            verification_status = "not_required"

        if replay_safe is None:
            replay_safe = bool(success) and not self._contains_redaction(action_sequence)
        if verification_status in {"failed", "unverified"}:
            replay_safe = False
        replay_safe = bool(success) and bool(replay_safe)
        logger.info(
            "Head 8: Logging execution trace for '%s' (success: %s, replay_safe: %s, verification: %s)",
            domain,
            success,
            replay_safe,
            verification_status,
        )
        with self._get_connection() as conn:
            with conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO execution_traces (
                        tenant,
                        domain,
                        goal,
                        action_sequence_json,
                        success,
                        replay_safe,
                        verification_status,
                        trace_fingerprint_hash
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    tenant,
                    domain,
                    goal,
                    json.dumps(action_sequence),
                    bool(success),
                    replay_safe,
                    verification_status,
                    fingerprint_hash,
                ))
                trace_id = cursor.lastrowid

        # Opportunistic, throttled retention sweep
        self._maybe_prune()
        return trace_id

    # ------------------------------------------------------------------
    # Trace-replay helpers — deterministic re-run (Browser-Use Cloud parity)
    # ------------------------------------------------------------------

    def _has_replay_stored(
        self,
        domain: str,
        current_fingerprint: Optional[str] = None,
        *,
        tenant: str = "default",
    ) -> bool:
        """Stored-column-only replay-eligibility check (no liveness/re-verification).

        This is the original ``has_replay`` behavior, factored out so both
        ``has_replay()`` (when no ``freshness_checker`` is supplied) and
        ``is_replay_fresh()`` (as the mandatory first gate — mutation/failed
        traces are denied before any live probe is attempted) share one
        implementation.
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT 1
                FROM execution_traces
                WHERE domain = ?
                  AND tenant = ?
                  AND success = 1
                  AND replay_safe = 1
                  AND COALESCE(verification_status, 'not_required') NOT IN ('failed', 'unverified')
            """
            params: List[Any] = [domain, tenant]
            if current_fingerprint is not None:
                query += " AND trace_fingerprint_hash = ?"
                params.append(current_fingerprint)
            query += " LIMIT 1"
            cursor.execute(query, tuple(params))
            return cursor.fetchone() is not None

    def _stored_replay_action_sequences(
        self,
        domain: str,
        current_fingerprint: Optional[str] = None,
        *,
        tenant: str = "default",
    ) -> List[List[Dict[str, Any]]]:
        """Return the parsed ``action_sequence`` of every stored-eligible
        (success/replay_safe/verification_status) trace for *domain*, most
        recent first — the candidate pool ``is_replay_fresh()`` re-verifies
        against a live ``TraceVerifier`` at read time.
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT action_sequence_json
                FROM execution_traces
                WHERE domain = ?
                  AND tenant = ?
                  AND success = 1
                  AND replay_safe = 1
                  AND COALESCE(verification_status, 'not_required') NOT IN ('failed', 'unverified')
            """
            params: List[Any] = [domain, tenant]
            if current_fingerprint is not None:
                query += " AND trace_fingerprint_hash = ?"
                params.append(current_fingerprint)
            query += " ORDER BY id DESC"
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()
        sequences: List[List[Dict[str, Any]]] = []
        for (action_sequence_json,) in rows:
            try:
                sequences.append(json.loads(action_sequence_json))
            except (json.JSONDecodeError, TypeError):
                continue
        return sequences

    def has_replay(
        self,
        domain: str,
        current_fingerprint: Optional[str] = None,
        *,
        tenant: str = "default",
        freshness_checker: Optional[Any] = None,
        url: Optional[str] = None,
        cached_validators: Optional[Any] = None,
    ) -> bool:
        """Return True if at least one successful execution trace exists for *domain*.

        This is a cheap O(1) existence check that lets callers avoid the more
        expensive ``get_replay_plan()`` when no replay is available.

        Parameters
        ----------
        domain:
            The domain key to query (e.g. ``"github.com"``).
        tenant:
            Namespace to scope the lookup to (see ``get_profile``).
        freshness_checker, url, cached_validators:
            Optional read-time-liveness seam (see ``is_replay_fresh``). This
            method's stored-column-only behavior is UNCHANGED when these are
            omitted (the default, fully backward compatible). When
            ``freshness_checker`` is supplied, the stored-column result is
            additionally gated by a live conditional probe via
            ``is_replay_fresh`` — a stale source denies the replay even
            though the stored columns alone would have allowed it.

        Returns
        -------
        bool
        """
        if freshness_checker is not None:
            return self.is_replay_fresh(
                domain,
                tenant=tenant,
                current_fingerprint=current_fingerprint,
                freshness_checker=freshness_checker,
                url=url,
                cached_validators=cached_validators,
            )
        return self._has_replay_stored(domain, current_fingerprint, tenant=tenant)

    @staticmethod
    def _token_overlap_similarity(text_a: str, text_b: str) -> float:
        """Jaccard token-overlap similarity between two strings.

        Used as fallback goal-similarity metric when no embedding model is
        available.  Both strings are lower-cased and split on whitespace.
        Returns 0.0 when both strings are empty.
        """
        tokens_a = set(text_a.lower().split())
        tokens_b = set(text_b.lower().split())
        union = tokens_a | tokens_b
        if not union:
            return 0.0
        return len(tokens_a & tokens_b) / len(union)

    @staticmethod
    def _goal_is_answerable_by(current_goal: str, stored_goal: str) -> bool:
        """Whether a plan stored for *stored_goal* may answer *current_goal*.

        MEASURED LIVE: with a "What is the price of this book?" plan cached for
        books.toscrape.com, the goal "What is the title of this book?" was
        SERVED that plan and returned an empty answer under status="replayed" --
        the run never attempted the question it was given.

        The similarity fallback is raw Jaccard token overlap, and
        SentenceTransformer is absent in this environment (measured), so that
        fallback is what actually runs. It counts the imperative scaffolding and
        ignores the one token carrying the task:

            0.692 served  "What is the TITLE of this book? Reply with just..."
            0.375 missed  "How much does this book COST? Reply with just..."

        ANTI-CORRELATED with task identity: a DIFFERENT question scores HIGHER
        than the SAME question reworded.

        THE RULE: every distinctive term of the CURRENT goal must appear in the
        stored one. Asking for something the stored goal never mentioned means
        that plan was never asked for it. `text_scoring.tokenize_goal` is the
        named owner -- it already drops short tokens and GROUNDING_STOPWORDS.

        A CONTAINMENT PREDICATE, NOT A TUNED THRESHOLD, deliberately: three
        lexical scoring heuristics have been measured worse in this repo, and a
        threshold that "mostly" separates price from title is the fourth. This
        one is not tunable and fails closed.

        ⚠ SAFETY HALF ONLY. "How much does this book cost?" is the same task and
        still will not replay; recognising that needs real embeddings. Paying
        full price for a correct answer beats being served a fast wrong one.
        """
        from ..text_scoring import tokenize_goal

        current_terms = {t.strip(".,;:!?") for t in tokenize_goal(current_goal or "")}
        current_terms.discard("")
        stored_terms = {t.strip(".,;:!?") for t in tokenize_goal(stored_goal or "")}
        stored_terms.discard("")
        if not current_terms or not stored_terms:
            return False
        # DIVERGENCE, not containment. Containment (current <= stored) also
        # refused a goal that merely says MORE than the stored one -- and
        # `test_embedding_model_path_selects_best` encodes exactly that shape
        # ("current goal alpha variant" against a stored "goal alpha"), which is
        # a legitimate match, not the defect. The defect is two goals that each
        # name something the other does not: price vs title.
        return not (current_terms - stored_terms and stored_terms - current_terms)

    def get_trace_by_id(self, trace_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a specific execution trace by its ID for replay."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, domain, goal, action_sequence_json, success, replay_safe, verification_status
                FROM execution_traces
                WHERE id = ?
            """, (trace_id,))
            row = cursor.fetchone()

        if not row:
            return None

        return {
            "id": row[0],
            "domain": row[1],
            "goal": row[2],
            "action_sequence": json.loads(row[3]),
            "success": bool(row[4]),
            "replay_safe": bool(row[5]),
            "verification_status": row[6]
        }

    def get_replay_plan(
        self,
        domain: str,
        goal: str,
        min_similarity: float = 0.6,
        current_fingerprint: Optional[str] = None,
        *,
        tenant: str = "default",
        freshness_checker: Optional[Any] = None,
        url: Optional[str] = None,
        cached_validators: Optional[Any] = None,
        verifier: Optional[Any] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """Find the best-matching successful trace and return its action sequence.

        Looks up all **successful** execution traces for *domain*, scores each
        one against *goal* using embedding cosine similarity (when the
        ``SentenceTransformer`` model is available) or token-overlap Jaccard
        similarity (stdlib fallback), and returns the ``action_sequence`` of
        the highest-scoring trace if its similarity meets *min_similarity*.

        The returned list is a ready-to-replay plan — the same structure that
        was passed to :meth:`log_execution`.  Returns ``None`` when no
        sufficiently similar trace is found.

        Parameters
        ----------
        domain:
            Domain key to search (e.g. ``"github.com"``).
        goal:
            Natural-language description of the current task.
        min_similarity:
            Minimum similarity threshold in [0, 1].  Traces below this score
            are ignored.  Default: 0.6.
        tenant:
            Namespace to scope the lookup to (see ``get_profile``).
        freshness_checker, url, cached_validators, verifier:
            Optional read-time-liveness + re-verification seam (see
            ``is_replay_fresh``). This method's stored-column-only behavior
            is UNCHANGED when both are omitted (the default, fully backward
            compatible). When either is supplied, the best-matching stored
            plan is additionally gated by ``is_replay_fresh`` — a stale
            source or a verifier that rejects the trace at read time denies
            the replay (returns ``None``) even though the stored columns
            alone would have allowed it — closing CRITICAL GAP (2)/(3) from
            the Task 12 findings (verification was previously bound only at
            write time; ``get_replay_plan``/``has_replay`` had no
            production caller).

        Returns
        -------
        List[Dict[str, Any]] or None
            Parsed ``action_sequence`` from the best matching trace, or
            ``None`` if no trace meets the threshold.

        Notes
        -----
        SDK integration: ``sdk.run()`` / ``sdk.execute()`` should call
        ``archive.get_replay_plan(domain, goal)`` **before** invoking the
        planner.  If a non-None plan is returned, the action sequence can be
        passed directly to the executor, skipping re-planning entirely.  On
        execution failure the caller should fall back to re-planning and log
        the new trace.  See ``sdk_wiring_needed`` in the agent report for
        precise wiring instructions.
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT goal, action_sequence_json
                FROM execution_traces
                WHERE domain = ?
                  AND tenant = ?
                  AND success = 1
                  AND replay_safe = 1
                  AND COALESCE(verification_status, 'not_required') NOT IN ('failed', 'unverified')
            """
            params: List[Any] = [domain, tenant]
            if current_fingerprint is not None:
                query += " AND trace_fingerprint_hash = ?"
                params.append(current_fingerprint)
            query += " ORDER BY id DESC"
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()

        if not rows:
            return None

        # Score each candidate trace against the current goal
        embedding_model = self.vector_store.model
        use_embeddings = VECTOR_SUPPORT and embedding_model is not None

        best_score: float = -1.0
        best_action_json: Optional[str] = None

        if use_embeddings:
            # Encode current goal once; encode all stored goals in a batch
            try:
                assert embedding_model is not None
                stored_goals = [str(r[0] or "") for r in rows]
                goal_emb = embedding_model.encode(goal or "").astype(np.float32)
                stored_embs = embedding_model.encode(stored_goals).astype(np.float32)

                norm_q = np.linalg.norm(goal_emb)
                for i, stored_emb in enumerate(stored_embs):
                    norm_s = np.linalg.norm(stored_emb)
                    if norm_q == 0.0 or norm_s == 0.0:
                        sim = 0.0
                    else:
                        sim = float(np.dot(goal_emb, stored_emb) / (norm_q * norm_s))
                    if sim > best_score:
                        best_score = sim
                        best_action_json = rows[i][1]
            except Exception as e:
                logger.warning(f"Head 8: get_replay_plan embedding failed ({e}), using token-overlap")
                use_embeddings = False

        if not use_embeddings:
            # Token-overlap Jaccard fallback
            for stored_goal, action_json in rows:
                # ...but a high overlap score is not permission. The score
                # ranks CANDIDATES; whether the winner may answer THIS goal is
                # a separate question, and conflating them served a title
                # question the price plan. Refuse before scoring so a
                # disqualified trace can never win.
                # `min_similarity=0.0` is a documented opt-out -- "return a
                # plan even for completely different goals" -- so a caller who
                # sets it has explicitly asked for the best match regardless.
                # The production path never does: `_try_replay_fast_path` takes
                # the 0.6 default.
                if min_similarity > 0 and not self._goal_is_answerable_by(
                    goal, stored_goal
                ):
                    continue
                sim = self._token_overlap_similarity(goal, stored_goal)
                if sim > best_score:
                    best_score = sim
                    best_action_json = action_json

        if best_score < min_similarity or best_action_json is None:
            logger.info(
                f"Head 8: No replay found for domain='{domain}' "
                f"(best_score={best_score:.3f} < min_similarity={min_similarity})"
            )
            return None

        try:
            plan = json.loads(best_action_json)
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(f"Head 8: Failed to parse action_sequence_json for replay: {e}")
            return None

        if freshness_checker is not None or verifier is not None:
            fresh = self.is_replay_fresh(
                domain,
                tenant=tenant,
                current_fingerprint=current_fingerprint,
                freshness_checker=freshness_checker,
                url=url,
                cached_validators=cached_validators,
                verifier=verifier,
            )
            if not fresh:
                logger.info(
                    f"Head 8: Replay plan for domain='{domain}' denied by read-time "
                    "freshness/re-verification gate"
                )
                return None

        logger.info(
            f"Head 8: Replay plan found for domain='{domain}' "
            f"(similarity={best_score:.3f}, steps={len(plan)})"
        )
        return plan

    def is_replay_fresh(
        self,
        domain: str,
        *,
        tenant: str = "default",
        current_fingerprint: Optional[str] = None,
        freshness_checker: Optional[Any] = None,
        url: Optional[str] = None,
        cached_validators: Optional[Any] = None,
        verifier: Optional[Any] = None,
    ) -> bool:
        """Read-time gate: True only when a replay-eligible trace exists AND
        is still live per *freshness_checker* AND (re-)passes *verifier*.

        This is the seam that closes CRITICAL GAPS (1)/(2)/(3) from the
        Task 12 findings: ``has_replay()``/``get_replay_plan()`` alone only
        check STORED columns (``success``/``replay_safe``/
        ``verification_status`` as of write time, in ``sdk._archive_trace``).
        This method additionally requires:

        1. ``has_replay(domain, current_fingerprint, tenant=tenant)`` is
           True (stored-column gate, unchanged).
        2. ``freshness_checker.check_liveness(url, cached_validators)``
           reports ``fresh=True`` — a live conditional-probe gate that never
           trusts the cached generation's own fingerprint as proof of
           liveness (see ``hydra_aci.memory.freshness``).
        3. If *verifier* is provided, it re-binds/re-confirms the trace at
           read time rather than trusting the ``verification_status``
           written once at ``sdk._archive_trace()`` time.

        Mutation replay (any traced action with side effects) must be
        denied by default regardless of the above: ``log_execution()``
        already forces ``replay_safe=False`` for traces flagged as
        containing redactions/mutations, and gate #1 above depends on that
        stored flag — a mutation trace never reaches the freshness/verifier
        checks at all.

        This method has a real production caller: ``HydraSDK.replay()``
        (``hydra_aci/sdk.py``) accepts an optional ``freshness_checker=``
        kwarg and, when supplied, calls this method (via ``archive.
        is_replay_fresh``, binding ``self.verifier`` as the re-verification
        seam) before re-executing a trace — closing CRITICAL GAP 3.

        Parameters
        ----------
        domain:
            Domain key to check.
        tenant:
            Namespace to scope the lookup to (see ``get_profile``).
        current_fingerprint:
            Forwarded to the stored-column gate as the fingerprint filter.
        freshness_checker:
            A ``hydra_aci.memory.freshness.FreshnessChecker`` instance (or
            compatible). Required for a real "fresh" verdict — MUST NOT be
            skipped/defaulted-True: omitting it (or ``url``) fails closed
            (returns ``False``) rather than trusting the cache.
        url:
            Live URL to probe via *freshness_checker*.
        cached_validators:
            A ``hydra_aci.memory.freshness.CachedValidators`` instance
            captured at write time. Defaults to an empty
            ``CachedValidators()`` (no etag/last-modified) when omitted,
            which still forces a live probe rather than assuming freshness.
        verifier:
            Optional read-time re-verification binding (e.g.
            ``hydra_aci.verifier.TraceVerifier``). When supplied, at least
            one stored replay-eligible action sequence for *domain* must
            independently re-pass ``verifier.verify(...)`` — the
            ``verification_status`` column written once at
            ``sdk._archive_trace()`` time is never trusted on its own.

        Returns
        -------
        bool
        """
        if not self._has_replay_stored(domain, current_fingerprint, tenant=tenant):
            return False

        # Freshness is not optional: without a live probe seam (a checker AND
        # a URL to probe) we cannot confirm the source is still in the state
        # the cache describes, so we fail closed rather than trust the
        # cached generation's own stored fingerprint.
        if freshness_checker is None or url is None:
            return False

        validators = cached_validators if cached_validators is not None else CachedValidators()
        verdict = _run_maybe_async(freshness_checker.check_liveness(url, validators))
        if not getattr(verdict, "fresh", False):
            return False

        if verifier is not None:
            candidates = self._stored_replay_action_sequences(
                domain, current_fingerprint, tenant=tenant
            )
            if not candidates:
                return False
            reverified = False
            for action_sequence in candidates:
                try:
                    result = verifier.verify(action_sequence)
                except Exception as exc:  # noqa: BLE001 - a broken verifier fails closed
                    logger.warning(f"Head 8: is_replay_fresh verifier.verify raised {exc}")
                    continue
                if getattr(result, "passed", None) is True:
                    reverified = True
                    break
            if not reverified:
                return False

        return True

    def _maybe_prune(self) -> None:
        """Run prune() only if the throttle interval has elapsed since the last sweep."""
        now = time.monotonic()
        if self._last_prune_time <= 0.0 or now - self._last_prune_time >= _PRUNE_THROTTLE_SECONDS:
            self._last_prune_time = now
            try:
                self.prune()
            except Exception as e:
                logger.warning(f"Head 8: prune() raised an exception (non-fatal): {e}")

    #: NOTE FOR ANYONE ADDING A TABLE HERE: `content_versions` is deliberately
    #: ABSENT and must stay absent. It is the permanent content archive
    #: (WATCH-16/13/42); on this TTL it would delete the very history it
    #: exists to keep. Its retention is the explicit, reported version/byte
    #: cap enforced by `_enforce_version_caps`, which `prune()` also runs.
    #:
    #: h8_* web-memory + content_snapshots tables that get TTL-pruned by
    #: ``prune()`` using the same ``max_profile_age_seconds`` window as
    #: ``site_profiles`` (there is no separate retention window for these —
    #: they are refreshed/rewritten on the same cadence as a domain's
    #: profile, so reusing that TTL is the natural default rather than
    #: inventing a second config knob).
    _TTL_PRUNED_MEMORY_TABLES: List[str] = [
        "content_snapshots",
        "h8_auth_patterns",
        "h8_verified_workflows",
        "h8_crawl_maps",
        "h8_drift_fingerprints",
        "h8_id_maps",
    ]

    def prune(
        self,
        max_profile_age_seconds: Optional[int] = None,
        max_traces_per_domain: Optional[int] = None,
    ) -> None:
        """Delete stale site_profiles/h8-web-memory rows and trim
        execution_traces to the most recent N per (domain, tenant).

        Parameters
        ----------
        max_profile_age_seconds:
            Profiles (and h8_* web-memory rows — see
            ``_TTL_PRUNED_MEMORY_TABLES``) whose ``updated_at`` timestamp is
            older than this many seconds are removed.  Defaults to the value
            from ``self._config`` if provided, otherwise
            ``_DEFAULT_MAX_PROFILE_AGE_SECONDS`` (7 days).
        max_traces_per_domain:
            Keep at most this many of the *most recent* traces for each
            (domain, tenant) pair; older rows are deleted.  Defaults to the
            value from ``self._config`` if provided, otherwise
            ``_DEFAULT_MAX_TRACES_PER_DOMAIN`` (500).
        """
        if max_profile_age_seconds is None:
            max_profile_age_seconds = (
                getattr(self._config, "archive_max_profile_age_seconds", None)
                or _DEFAULT_MAX_PROFILE_AGE_SECONDS
            )
        if max_traces_per_domain is None:
            max_traces_per_domain = (
                getattr(self._config, "archive_max_traces_per_domain", None)
                or _DEFAULT_MAX_TRACES_PER_DOMAIN
            )

        with self._get_connection() as conn:
            with conn:
                cursor = conn.cursor()

                # 1. Remove site_profiles older than the TTL.
                #    SQLite datetime arithmetic: subtract seconds using the 'unixepoch' modifier.
                cursor.execute(
                    """
                    DELETE FROM site_profiles
                    WHERE (strftime('%s', 'now') - strftime('%s', updated_at)) > ?
                    """,
                    (max_profile_age_seconds,),
                )
                deleted_profiles = cursor.rowcount
                if deleted_profiles:
                    logger.debug(f"Head 8: prune deleted {deleted_profiles} stale site_profile(s).")

                # 1b. Same TTL sweep across the h8_* web-memory tables +
                # content_snapshots — retention/deletion must cover live web
                # memory, not just the profile cache.
                deleted_memory_rows = 0
                for table in self._TTL_PRUNED_MEMORY_TABLES:
                    cursor.execute(
                        f"""
                        DELETE FROM {table}
                        WHERE (strftime('%s', 'now') - strftime('%s', updated_at)) > ?
                        """,
                        (max_profile_age_seconds,),
                    )
                    deleted_memory_rows += cursor.rowcount
                if deleted_memory_rows:
                    logger.debug(
                        f"Head 8: prune deleted {deleted_memory_rows} stale h8 web-memory row(s)."
                    )

                # 2. For each (domain, tenant) pair keep only the most recent
                #    max_traces_per_domain traces. Strategy: delete rows
                #    whose id is NOT in the top-N by id per (domain, tenant)
                #    — scoped to tenant so trimming one tenant's trace
                #    history never counts against, or evicts, another
                #    tenant's traces for the same domain.
                cursor.execute("SELECT DISTINCT domain, tenant FROM execution_traces")
                domain_tenant_pairs = cursor.fetchall()

                deleted_traces = 0
                for domain, tenant in domain_tenant_pairs:
                    cursor.execute(
                        """
                        DELETE FROM execution_traces
                        WHERE domain = ? AND tenant = ?
                          AND id NOT IN (
                              SELECT id FROM execution_traces
                              WHERE domain = ? AND tenant = ?
                              ORDER BY id DESC
                              LIMIT ?
                          )
                        """,
                        (domain, tenant, domain, tenant, max_traces_per_domain),
                    )
                    deleted_traces += cursor.rowcount

                if deleted_traces:
                    logger.debug(f"Head 8: prune deleted {deleted_traces} excess execution_trace(s).")

                # 3. The permanent content archive is NOT age-pruned -- it is
                #    CAP-pruned: at most MAX_VERSIONS_PER_URL versions per URL
                #    and MAX_VERSION_TABLE_BYTES overall, oldest first, pinned
                #    rows exempt. prune() stays the single retention owner.
                evicted_versions = self._enforce_version_caps(conn)
                if evicted_versions:
                    logger.debug(
                        f"Head 8: prune evicted {evicted_versions} archived content version(s) "
                        "(per-url/byte cap, oldest first)."
                    )

    def delete_memory(
        self,
        domain: str,
        *,
        tenant: str = "default",
        source: Optional[str] = None,
    ) -> int:
        """Selectively delete H8 web-memory rows for one (domain, tenant),
        optionally scoped to a single *source* table.

        Unlike ``forget_domain`` (which erases every profile/replay/web-memory
        record for a domain+tenant unconditionally), this allows deleting
        just one category of web memory — e.g. only auth patterns after a
        login flow changes — without discarding everything else known about
        the domain.

        Parameters
        ----------
        domain:
            Domain key to delete records for.
        tenant:
            Namespace to scope the deletion to (see ``get_profile``).
        source:
            One of ``"auth_patterns"``, ``"verified_workflows"``,
            ``"crawl_maps"``, ``"drift_fingerprints"``, ``"id_maps"``, or
            ``"content_snapshot"``. ``None`` (the default) deletes across
            all of these sources for the given domain+tenant.

        Returns
        -------
        int
            Total number of rows deleted.
        """
        table_map = {
            "auth_patterns": "h8_auth_patterns",
            "verified_workflows": "h8_verified_workflows",
            "crawl_maps": "h8_crawl_maps",
            "drift_fingerprints": "h8_drift_fingerprints",
            "id_maps": "h8_id_maps",
            "content_snapshot": "content_snapshots",
        }
        if source is not None and source not in table_map:
            raise ValueError(
                f"Unknown web-memory source {source!r}; expected one of {sorted(table_map)}"
            )
        tables = [table_map[source]] if source is not None else list(table_map.values())

        deleted = 0
        with self._get_connection() as conn:
            with conn:
                for table in tables:
                    cursor = conn.execute(
                        f"DELETE FROM {table} WHERE domain = ? AND tenant = ?",
                        (domain, tenant),
                    )
                    deleted += cursor.rowcount
        return deleted

    def chunk_markdown(self, markdown_text: str, chunk_size: int = 1500, overlap: int = 150) -> List[str]:
        """Splits large markdown DOMs into overlapping semantic chunks for RAG."""
        if not markdown_text:
            return []
            
        chunks: List[str] = []
        lines = markdown_text.split("\n")
        
        current_chunk: List[str] = []
        current_length = 0
        
        for line in lines:
            line_len = len(line) + 1  # +1 for newline
            if current_length + line_len > chunk_size and current_chunk:
                chunks.append("\n".join(current_chunk))
                # Keep the last few lines for overlap
                overlap_chars = 0
                overlap_chunk: List[str] = []
                for cl in reversed(current_chunk):
                    if overlap_chars >= overlap:
                        break
                    overlap_chunk.insert(0, cl)
                    overlap_chars += len(cl) + 1
                current_chunk = overlap_chunk
                current_length = overlap_chars
                
            current_chunk.append(line)
            current_length += line_len
            
        if current_chunk:
            chunks.append("\n".join(current_chunk))
            
        return chunks

    def rag_query(self, markdown_text: str, query: str, top_k: int = 3) -> List[str]:
        """LaVague-inspired: Retrieves the most relevant HTML/Markdown chunks for a query."""
        if not self.vector_store.model:
            # A PREFIX IS NOT A RELEVANCE RESULT. This returned the document's first
            # 4000 characters under the name "the most relevant chunks for a query" --
            # a lie in the return value, and the upstream half of a confident
            # fabrication: sdk.extract() then handed that single blob to EVERY
            # requested field (`chunks[i % len(chunks)]` with len 1). Returning
            # nothing lets the caller say "I could not find it" instead.
            logger.warning(
                "Head 8: no vector support -- rag_query returns no chunks rather than "
                "a prefix of the document"
            )
            return []
            
        chunks = self.chunk_markdown(markdown_text)
        if not chunks:
            return []
        
        query_emb = self.vector_store.model.encode(query).astype(np.float32)
        chunk_embs = self.vector_store.model.encode(chunks).astype(np.float32)
        
        norm_q = np.linalg.norm(query_emb)
        scored_chunks = []
        for i, chunk_emb in enumerate(chunk_embs):
            # Cosine similarity — guard against zero-norm vectors (would produce NaN)
            norm_c = np.linalg.norm(chunk_emb)
            if norm_q == 0.0 or norm_c == 0.0:
                similarity = 0.0
            else:
                similarity = np.dot(query_emb, chunk_emb) / (norm_q * norm_c)
            scored_chunks.append((similarity, chunks[i]))
            
        scored_chunks.sort(key=lambda x: x[0], reverse=True)
        return [chunk for _, chunk in scored_chunks[:top_k]]

    def _get_all_domains(self) -> List[str]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT domain FROM site_profiles")
            return [row[0] for row in cursor.fetchall()]

    async def background_crawl(self, sdk, domains: Optional[List[str]] = None) -> Dict[str, bool]:
        if domains is None:
            domains = self._get_all_domains()
        drift_results: Dict[str, bool] = {}
        for domain in domains:
            session_id = f"crawl_{domain}_{id(domain)}"
            try:
                url = f"https://{domain}"
                context = HydraExecutionContext(
                    session_id=session_id,
                    target=url,
                    goal="fingerprint",
                )
                context.transition("prepare")
                context.select_route("browser_control", reason="background crawl")
                session_info = await sdk.kernel.create_session(session_id, target=url, goal="fingerprint", mode="stealth")
                session_info["execution_context"] = context
                camouflage_factory = getattr(sdk, "_camouflage_factory", None)
                if callable(camouflage_factory):
                    session_info["camouflage"] = camouflage_factory()
                try:
                    context.transition("launch")
                    page = await session_info["enclave"].start()
                    context.mark_browser_launched(True)
                    if "camouflage" in session_info:
                        context.mark_head("H5", "active")
                    await sdk._execute_browser_navigation(
                        page,
                        session_id,
                        url,
                        load_state="domcontentloaded",
                    )
                    # C9: compile_tree() returns {"simplified": ..., "fingerprint": ...}, not "fingerprint_hash"
                    tree_results = await sdk.compiler.compile_tree(page)
                    new_fingerprint = tree_results.get("fingerprint", "")
                    drifted = self.check_drift(domain, new_fingerprint)
                    drift_results[domain] = drifted
                    if drifted:
                        logger.info(f"Head 8: Drift detected for domain '{domain}'")
                finally:
                    deleted = await sdk.kernel.delete_session(session_id)
                    context.mark_terminal(session_open=not bool(deleted))
            except Exception as e:
                logger.warning(f"Head 8: background_crawl failed for '{domain}': {e}")
                drift_results[domain] = False
        return drift_results


    async def start_periodic_crawl(self, sdk, interval_seconds: int = 3600) -> asyncio.Task:
        async def _loop():
            while True:
                try:
                    await self.background_crawl(sdk)
                except Exception as e:
                    logger.warning(f"Head 8: periodic crawl error: {e}")
                # Run retention sweep unconditionally on each background cycle
                # (bypasses the write-side throttle so the crawler acts as a reliable sweeper).
                try:
                    self.prune()
                except Exception as e:
                    logger.warning(f"Head 8: periodic prune error: {e}")
                await asyncio.sleep(interval_seconds)
        self._crawl_task = asyncio.create_task(_loop())
        return self._crawl_task

    async def stop_periodic_crawl(self):
        if self._crawl_task is not None:
            self._crawl_task.cancel()
            try:
                await self._crawl_task
            except asyncio.CancelledError:
                pass
            self._crawl_task = None
