"""Red tests for Task 12 (H8 live web memory) schema migrations.

Covers the ``_migrate()`` / ``PRAGMA user_version`` contract declared in
``hydra_aci/heads/head8_archive.py`` (``CURRENT_SCHEMA_VERSION``,
``_MIGRATIONS`` registry, ``_TENANT_COLUMN_MIGRATION_PLAN``):

- A brand-new DB ends up stamped at CURRENT_SCHEMA_VERSION.
- An existing pre-Task-12 DB (version 0, has data) upgrades in place with
  every row intact (no data loss) — the hard constraint from the task brief.
- Migration is idempotent: running it twice is a no-op the second time.
- The v0->v1 step adds a `tenant` column to every table declared in
  _TENANT_COLUMN_MIGRATION_PLAN, backfilling 'default' for existing rows.

Skip-marked per Task 12 Wave 0 — unskip and implement in the wave that lands
_migrate()'s real body.
"""
import os
import sqlite3


from hydra_aci.heads.head8_archive import (
    CURRENT_SCHEMA_VERSION,
    KnowledgeArchive,
    _MIGRATIONS,
    _TENANT_COLUMN_MIGRATION_PLAN,
)


def _make_db(tmp_path: str) -> str:
    return os.path.join(tmp_path, "migrations_test.db")


def test_current_schema_version_is_a_positive_int():
    assert isinstance(CURRENT_SCHEMA_VERSION, int)
    assert CURRENT_SCHEMA_VERSION >= 1


def test_migrations_registry_covers_every_version_below_current():
    for version in range(CURRENT_SCHEMA_VERSION):
        assert version in _MIGRATIONS


def test_tenant_column_migration_plan_lists_every_domain_keyed_table():
    expected_tables = {
        "site_profiles",
        "execution_traces",
        "content_snapshots",
        "tool_embeddings",
        "h8_auth_patterns",
        "h8_verified_workflows",
        "h8_crawl_maps",
        "h8_drift_fingerprints",
        "h8_id_maps",
    }
    assert expected_tables.issubset(set(_TENANT_COLUMN_MIGRATION_PLAN["tables"]))
    assert _TENANT_COLUMN_MIGRATION_PLAN["backfill_value"] == "default"


def test_new_db_is_stamped_at_current_schema_version(tmp_path):
    db_path = _make_db(str(tmp_path))
    KnowledgeArchive(db_path=db_path)
    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    assert version == CURRENT_SCHEMA_VERSION


def test_pre_existing_v0_db_upgrades_in_place_without_data_loss(tmp_path):
    db_path = _make_db(str(tmp_path))

    # Hand-build a pre-Task-12 (version 0) DB directly with sqlite3 — no
    # `tenant` column, no `PRAGMA user_version` ever stamped — exactly the
    # shape KnowledgeArchive._init_db() produced before this task. Real rows
    # are inserted the same way the legacy code path would have written
    # them, entirely independent of the (already-migrating) KnowledgeArchive
    # class under test.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE site_profiles (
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
            """
        )
        conn.execute(
            """
            CREATE TABLE execution_traces (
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
            """
        )
        conn.execute(
            """
            CREATE TABLE h8_auth_patterns (
                domain TEXT,
                pattern_name TEXT,
                pattern_json TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(domain, pattern_name)
            )
            """
        )
        conn.execute(
            "INSERT INTO site_profiles (domain, fingerprint_hash, axtree_json, jit_tools_json, discovered_apis_json) "
            "VALUES ('legacy.example.com', 'deadbeef', '{\"role\": \"root\"}', '[{\"name\": \"t1\"}]', '[]')"
        )
        conn.execute(
            "INSERT INTO execution_traces (domain, goal, action_sequence_json, success) "
            "VALUES ('legacy.example.com', 'do the thing', '[{\"action\": \"click\"}]', 1)"
        )
        conn.execute(
            "INSERT INTO h8_auth_patterns (domain, pattern_name, pattern_json) "
            "VALUES ('legacy.example.com', 'login_flow', '{\"fields\": [\"username\"]}')"
        )
        conn.commit()

        pre_version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert pre_version == 0  # legacy DBs never had this stamped
    finally:
        conn.close()

    # Constructing KnowledgeArchive over the existing file must upgrade it
    # in place (CREATE TABLE IF NOT EXISTS is a no-op for tables that
    # already exist; _migrate() then runs against the real, pre-existing
    # schema).
    KnowledgeArchive(db_path=db_path)

    conn = sqlite3.connect(db_path)
    try:
        post_version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert post_version == CURRENT_SCHEMA_VERSION

        # No data loss: every previously-written row is still present.
        profile_count = conn.execute("SELECT COUNT(*) FROM site_profiles").fetchone()[0]
        trace_count = conn.execute("SELECT COUNT(*) FROM execution_traces").fetchone()[0]
        auth_count = conn.execute("SELECT COUNT(*) FROM h8_auth_patterns").fetchone()[0]
        assert profile_count == 1
        assert trace_count == 1
        assert auth_count == 1

        # New tenant column exists and backfilled rows read as 'default'.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(site_profiles)").fetchall()}
        assert "tenant" in cols
        tenant_value = conn.execute(
            "SELECT tenant FROM site_profiles WHERE domain = ?", ("legacy.example.com",)
        ).fetchone()[0]
        assert tenant_value == "default"
    finally:
        conn.close()


def test_migration_is_idempotent(tmp_path):
    db_path = _make_db(str(tmp_path))
    archive = KnowledgeArchive(db_path=db_path)
    conn = sqlite3.connect(db_path)
    try:
        archive._migrate(conn)
        first_version = conn.execute("PRAGMA user_version").fetchone()[0]
        archive._migrate(conn)  # second call must be a no-op, not an error
        second_version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert first_version == second_version == CURRENT_SCHEMA_VERSION
    finally:
        conn.close()
