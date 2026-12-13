"""Tests for head8_archive.py hardening changes (P2-2 + P2-4).

Covers:
- VectorStore._get_connection is a proper context manager that closes the
  underlying sqlite3 connection in its finally block even when an exception
  is raised inside the with-block.
- KnowledgeArchive.prune() removes site_profiles older than the configured
  TTL and caps execution_traces to the most recent N per domain.
"""
import os
import sqlite3
import tempfile
import time
from unittest.mock import MagicMock, patch

import pytest

from hydra_aci.heads.head8_archive import (
    KnowledgeArchive,
    VectorStore,
    _PRUNE_THROTTLE_SECONDS,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: str) -> str:
    """Return a fresh database path inside *tmp_path*."""
    return os.path.join(tmp_path, "test_archive.db")


def _make_archive(db_path: str) -> KnowledgeArchive:
    return KnowledgeArchive(db_path=db_path)


def _count_profiles(db_path: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) FROM site_profiles").fetchone()
        return row[0]
    finally:
        conn.close()


def _count_traces(db_path: str, domain: str = None) -> int:
    conn = sqlite3.connect(db_path)
    try:
        if domain:
            row = conn.execute(
                "SELECT COUNT(*) FROM execution_traces WHERE domain = ?", (domain,)
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM execution_traces").fetchone()
        return row[0]
    finally:
        conn.close()


def _insert_old_profile(db_path: str, domain: str, age_seconds: int):
    """Insert a site_profile row with updated_at older than age_seconds."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO site_profiles
                (domain, fingerprint_hash, axtree_json, jit_tools_json,
                 discovered_apis_json, updated_at)
            VALUES (?, 'hash', '{}', '[]', '[]',
                    datetime('now', ? || ' seconds'))
            """,
            (domain, f"-{age_seconds}"),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_traces(db_path: str, domain: str, count: int):
    """Insert *count* execution_trace rows for the given domain."""
    conn = sqlite3.connect(db_path)
    try:
        for i in range(count):
            conn.execute(
                """
                INSERT INTO execution_traces (domain, goal, action_sequence_json, success)
                VALUES (?, ?, '[]', 1)
                """,
                (domain, f"goal_{i}"),
            )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# VectorStore connection management tests
# ---------------------------------------------------------------------------

class _TrackingConnection:
    """Thin wrapper around a real sqlite3.Connection that records close() calls.

    We cannot monkey-patch sqlite3.Connection.close directly in CPython ≥ 3.12
    because it is a read-only C slot.  Wrapping is the portable alternative.
    """

    def __init__(self, real_conn: sqlite3.Connection):
        self._real = real_conn
        self.close_call_count = 0

    def close(self):
        self.close_call_count += 1
        self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


class TestVectorStoreConnectionManager:
    """Verify that VectorStore._get_connection closes the connection on exit."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = os.path.join(self._tmpdir, "vs_test.db")

    def teardown_method(self):
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _make_tracking_factory(self):
        """Return (factory, tracker_list) where factory wraps each new connection."""
        original_connect = sqlite3.connect
        trackers = []

        def tracking_connect(path, **kwargs):
            real_conn = original_connect(path, **kwargs)
            wrapper = _TrackingConnection(real_conn)
            trackers.append(wrapper)
            return wrapper

        return tracking_connect, trackers

    def test_connection_closed_after_normal_exit(self):
        """The sqlite3 connection must be closed once the with-block exits normally."""
        vs = VectorStore(self._db_path)
        factory, trackers = self._make_tracking_factory()

        with patch("hydra_aci.heads.head8_archive.sqlite3.connect", side_effect=factory):
            with vs._get_connection():
                pass  # Normal exit

        assert len(trackers) == 1
        assert trackers[0].close_call_count == 1, (
            f"Expected exactly 1 close() call, got {trackers[0].close_call_count}"
        )

    def test_connection_closed_after_exception(self):
        """The sqlite3 connection must be closed even when an exception occurs inside
        the with-block (i.e., the contextmanager's finally clause fires)."""
        vs = VectorStore(self._db_path)
        factory, trackers = self._make_tracking_factory()

        with patch("hydra_aci.heads.head8_archive.sqlite3.connect", side_effect=factory):
            with pytest.raises(RuntimeError):
                with vs._get_connection():
                    raise RuntimeError("simulated error inside with-block")

        assert len(trackers) == 1
        assert trackers[0].close_call_count == 1, (
            f"Expected exactly 1 close() even after exception, got {trackers[0].close_call_count}"
        )

    def test_is_context_manager(self):
        """_get_connection must be decorated with @contextmanager so it is usable
        as a with-statement (not a plain function returning a connection object)."""
        vs = VectorStore(self._db_path)

        cm = vs._get_connection()
        # A contextmanager-decorated function returns a _GeneratorContextManager
        assert hasattr(cm, "__enter__") and hasattr(cm, "__exit__"), (
            "_get_connection() must return a context manager object"
        )
        # Clean up
        with cm:
            pass


# ---------------------------------------------------------------------------
# KnowledgeArchive connection management tests
# ---------------------------------------------------------------------------

class TestKnowledgeArchiveConnectionManager:
    """Verify KnowledgeArchive._get_connection closes its connection correctly."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)

    def teardown_method(self):
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_archive_connection_closed_on_exception(self):
        archive = _make_archive(self._db_path)
        trackers = []

        def tracking_connect(path, **kwargs):
            real_conn = sqlite3.connect.__wrapped__(path, **kwargs) if hasattr(sqlite3.connect, "__wrapped__") else _real_connect(path, **kwargs)
            wrapper = _TrackingConnection(real_conn)
            trackers.append(wrapper)
            return wrapper

        _real_connect = sqlite3.connect

        def factory(path, **kwargs):
            real_conn = _real_connect(path, **kwargs)
            wrapper = _TrackingConnection(real_conn)
            trackers.append(wrapper)
            return wrapper

        with patch("hydra_aci.heads.head8_archive.sqlite3.connect", side_effect=factory):
            with pytest.raises(ValueError):
                with archive._get_connection():
                    raise ValueError("boom")

        assert trackers, "Should have created at least one connection"
        assert trackers[-1].close_call_count >= 1, (
            "Connection must be closed even when exception is raised"
        )


# ---------------------------------------------------------------------------
# KnowledgeArchive.prune() — stale profiles
# ---------------------------------------------------------------------------

class TestPruneStaleProfiles:
    """prune() must delete site_profiles whose updated_at is older than TTL."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        # Create tables without triggering prune side-effects.
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_prune_removes_old_profile(self):
        """A profile older than max_profile_age_seconds is deleted after prune()."""
        ttl = 100  # 100 seconds TTL for the test
        # Insert a profile that is 200 seconds old (well past TTL)
        _insert_old_profile(self._db_path, "stale.example.com", age_seconds=200)
        assert _count_profiles(self._db_path) == 1

        self._archive.prune(max_profile_age_seconds=ttl, max_traces_per_domain=500)

        assert _count_profiles(self._db_path) == 0, (
            "Stale profile should have been deleted by prune()"
        )

    def test_prune_keeps_fresh_profile(self):
        """A profile saved moments ago (updated_at=now) must NOT be removed."""
        ttl = 100
        # Use save_profile (updated_at=CURRENT_TIMESTAMP = now)
        self._archive.save_profile(
            "fresh.example.com", "hash123",
            {"role": "Root"}, [{"name": "t", "description": "d"}], []
        )
        # Override last prune time so the opportunistic call already fired;
        # then call prune explicitly with a very short TTL = 100 s.
        self._archive._last_prune_time = time.monotonic()

        self._archive.prune(max_profile_age_seconds=ttl, max_traces_per_domain=500)

        assert _count_profiles(self._db_path) == 1, (
            "Fresh profile should NOT be deleted by prune()"
        )

    def test_prune_mixed_profiles(self):
        """Only profiles older than TTL are removed; fresh ones survive."""
        ttl = 50
        _insert_old_profile(self._db_path, "old.example.com", age_seconds=200)
        # Fresh profile via normal save_profile
        # Block opportunistic prune by setting _last_prune_time to just-now.
        self._archive._last_prune_time = time.monotonic()
        self._archive.save_profile(
            "new.example.com", "hash456",
            {}, [], []
        )
        assert _count_profiles(self._db_path) == 2

        self._archive.prune(max_profile_age_seconds=ttl, max_traces_per_domain=500)

        assert _count_profiles(self._db_path) == 1
        remaining = self._archive.get_profile("new.example.com")
        assert remaining is not None, "Fresh profile must survive pruning"
        gone = self._archive.get_profile("old.example.com")
        assert gone is None, "Old profile must be removed by pruning"


# ---------------------------------------------------------------------------
# KnowledgeArchive.prune() — trace capping
# ---------------------------------------------------------------------------

class TestPruneTraceCapping:
    """prune() must trim execution_traces to the most recent N per domain."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_traces_capped_to_max(self):
        """After prune(max_traces_per_domain=5) with 10 rows, only 5 remain."""
        domain = "traces.example.com"
        _insert_traces(self._db_path, domain, count=10)
        assert _count_traces(self._db_path, domain) == 10

        self._archive.prune(max_profile_age_seconds=9999999, max_traces_per_domain=5)

        assert _count_traces(self._db_path, domain) == 5, (
            "prune() should cap execution_traces to max_traces_per_domain"
        )

    def test_most_recent_traces_kept(self):
        """The most recent rows (highest id) are preserved, not the oldest."""
        domain = "traces.example.com"
        _insert_traces(self._db_path, domain, count=10)

        conn = sqlite3.connect(self._db_path)
        try:
            all_ids = [r[0] for r in conn.execute(
                "SELECT id FROM execution_traces WHERE domain = ? ORDER BY id", (domain,)
            ).fetchall()]
        finally:
            conn.close()

        self._archive.prune(max_profile_age_seconds=9999999, max_traces_per_domain=3)

        conn = sqlite3.connect(self._db_path)
        try:
            kept_ids = [r[0] for r in conn.execute(
                "SELECT id FROM execution_traces WHERE domain = ? ORDER BY id", (domain,)
            ).fetchall()]
        finally:
            conn.close()

        assert kept_ids == all_ids[-3:], (
            "The 3 most-recently-inserted rows (by id) should be kept"
        )

    def test_traces_below_max_untouched(self):
        """If a domain has fewer traces than the cap, nothing is deleted."""
        domain = "small.example.com"
        _insert_traces(self._db_path, domain, count=3)

        self._archive.prune(max_profile_age_seconds=9999999, max_traces_per_domain=10)

        assert _count_traces(self._db_path, domain) == 3, (
            "Trace count below cap must not be modified"
        )

    def test_traces_across_domains_capped_independently(self):
        """Each domain's traces are capped independently."""
        _insert_traces(self._db_path, "a.com", count=10)
        _insert_traces(self._db_path, "b.com", count=7)

        self._archive.prune(max_profile_age_seconds=9999999, max_traces_per_domain=4)

        assert _count_traces(self._db_path, "a.com") == 4
        assert _count_traces(self._db_path, "b.com") == 4


# ---------------------------------------------------------------------------
# _maybe_prune throttle
# ---------------------------------------------------------------------------

class TestMaybePruneThrottle:
    """_maybe_prune() must not call prune() more often than _PRUNE_THROTTLE_SECONDS."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_prune_called_on_first_invoke(self):
        """First call to _maybe_prune (last_prune_time == 0) must call prune()."""
        self._archive._last_prune_time = 0.0
        with patch.object(self._archive, "prune") as mock_prune:
            self._archive._maybe_prune()
        mock_prune.assert_called_once()

    def test_prune_not_called_when_throttled(self):
        """Second call within throttle window must NOT call prune()."""
        # Simulate that a prune just ran
        self._archive._last_prune_time = time.monotonic()
        with patch.object(self._archive, "prune") as mock_prune:
            self._archive._maybe_prune()
        mock_prune.assert_not_called()

    def test_prune_called_after_throttle_expires(self):
        """After the throttle interval has passed, prune() is called again."""
        # Simulate that the last prune happened longer ago than the throttle
        self._archive._last_prune_time = time.monotonic() - _PRUNE_THROTTLE_SECONDS - 1
        with patch.object(self._archive, "prune") as mock_prune:
            self._archive._maybe_prune()
        mock_prune.assert_called_once()


# ---------------------------------------------------------------------------
# prune() uses config defaults when available
# ---------------------------------------------------------------------------

class TestPruneConfigDefaults:
    """prune() should fall back to config attributes when explicit args are None."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)

    def teardown_method(self):
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_prune_reads_config_age(self):
        """archive_max_profile_age_seconds on config is used as TTL."""
        mock_config = MagicMock()
        mock_config.archive_max_profile_age_seconds = 10
        mock_config.archive_max_traces_per_domain = 500

        archive = KnowledgeArchive(db_path=self._db_path, config=mock_config)
        _insert_old_profile(self._db_path, "old.example.com", age_seconds=20)

        archive.prune()  # Should use TTL = 10 from config

        assert _count_profiles(self._db_path) == 0

    def test_prune_explicit_args_override_config(self):
        """Explicit arguments to prune() override config values."""
        mock_config = MagicMock()
        mock_config.archive_max_profile_age_seconds = 9999999  # Would keep the profile
        mock_config.archive_max_traces_per_domain = 500

        archive = KnowledgeArchive(db_path=self._db_path, config=mock_config)
        _insert_old_profile(self._db_path, "old.example.com", age_seconds=200)

        # Explicit TTL overrides the permissive config value
        archive.prune(max_profile_age_seconds=100, max_traces_per_domain=500)

        assert _count_profiles(self._db_path) == 0


# ---------------------------------------------------------------------------
# C-F7: save_profile content_text + get_content_snapshot
# ---------------------------------------------------------------------------

class TestContentSnapshot:
    """C-F7: save_profile stores content hash; get_content_snapshot retrieves it."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        import shutil
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_save_profile_without_content_text_is_backward_compatible(self):
        """Calling save_profile without content_text must not raise."""
        self._archive.save_profile(
            "example.com", "hash1", {}, [], []
        )
        # No snapshot should be stored
        snap = self._archive.get_content_snapshot("example.com")
        assert snap is None

    def test_save_profile_with_content_text_stores_snapshot(self):
        """When content_text is provided, a snapshot row must be stored."""
        self._archive.save_profile(
            "example.com", "hash1", {}, [], [],
            content_text="Hello world"
        )
        snap = self._archive.get_content_snapshot("example.com")
        assert snap is not None
        assert snap["content_text"] == "Hello world"
        assert snap["content_hash"] is not None
        assert len(snap["content_hash"]) == 64  # sha256 hex

    def test_snapshot_hash_is_sha256_of_content(self):
        """The stored hash must equal sha256(content_text)."""
        import hashlib
        text = "The quick brown fox"
        expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self._archive.save_profile(
            "example.com", "hash1", {}, [], [],
            content_text=text
        )
        snap = self._archive.get_content_snapshot("example.com")
        assert snap["content_hash"] == expected

    def test_snapshot_updated_on_second_call(self):
        """save_profile with updated content_text must overwrite the snapshot."""
        self._archive.save_profile(
            "example.com", "hash1", {}, [], [],
            content_text="old content"
        )
        self._archive.save_profile(
            "example.com", "hash2", {}, [], [],
            content_text="new content"
        )
        snap = self._archive.get_content_snapshot("example.com")
        assert snap["content_text"] == "new content"

    def test_get_content_snapshot_returns_none_for_unknown_domain(self):
        """get_content_snapshot for an unseen domain must return None."""
        result = self._archive.get_content_snapshot("never.seen.com")
        assert result is None


# ---------------------------------------------------------------------------
# C-F7: sdk.diff() — content change-tracking
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sdk_diff_no_previous_snapshot_returns_not_changed_or_first_capture():
    """On first call with no stored snapshot, diff() must not crash and must
    return changed=True (first capture) with 'new_hash' set."""
    import tempfile
    import shutil
    from unittest.mock import patch
    from hydra_aci.sdk import HydraSDK
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    tmpdir = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmpdir, "diff_first.db")
        sdk = HydraSDK()
        # Isolate archive so no prior snapshot exists for this domain
        sdk.archive = KnowledgeArchive(db_path=db_path)

        async def fake_scrape(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "Hello world", "cache_hit": False}

        with patch.object(sdk, "scrape", side_effect=fake_scrape):
            result = await sdk.diff("https://example.com")

        assert "changed" in result
        assert "diff" in result
        assert "new_hash" in result
        assert "url" in result
        # First capture must signal change (no prior snapshot)
        assert result["changed"] is True
        assert len(result["new_hash"]) == 64
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_sdk_diff_unchanged_content():
    """If content hasn't changed since last snapshot, changed must be False."""
    import tempfile
    import shutil
    from unittest.mock import patch
    from hydra_aci.sdk import HydraSDK
    from hydra_aci.config import HydraConfig
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    tmpdir = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmpdir, "test.db")
        config = HydraConfig()
        config.archive_db_path = db_path  # type: ignore[attr-defined]
        sdk = HydraSDK(config)
        # Replace archive with a fresh one pointing to our temp db
        sdk.archive = KnowledgeArchive(db_path=db_path)

        prose = "Stable page content that never changes"

        async def fake_scrape(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": prose, "cache_hit": False}

        # First call: stores snapshot
        with patch.object(sdk, "scrape", side_effect=fake_scrape):
            await sdk.diff("https://example.com")

        # Second call: same content → changed=False
        with patch.object(sdk, "scrape", side_effect=fake_scrape):
            second = await sdk.diff("https://example.com")

        assert second["changed"] is False
        assert second["diff"] == ""
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_sdk_diff_changed_content_returns_unified_diff():
    """When content changes, diff() must return changed=True and a non-empty diff."""
    import tempfile
    import shutil
    from unittest.mock import patch
    from hydra_aci.sdk import HydraSDK
    from hydra_aci.config import HydraConfig
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    tmpdir = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmpdir, "test.db")
        config = HydraConfig()
        sdk = HydraSDK(config)
        sdk.archive = KnowledgeArchive(db_path=db_path)

        prose_v1 = "Page version one content"
        prose_v2 = "Page version two content CHANGED"

        async def fake_scrape_v1(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": prose_v1, "cache_hit": False}

        async def fake_scrape_v2(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": prose_v2, "cache_hit": False}

        with patch.object(sdk, "scrape", side_effect=fake_scrape_v1):
            await sdk.diff("https://example.com")

        with patch.object(sdk, "scrape", side_effect=fake_scrape_v2):
            result = await sdk.diff("https://example.com")

        assert result["changed"] is True
        assert len(result["diff"]) > 0
        assert "CHANGED" in result["diff"]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_sdk_diff_does_not_compare_two_different_pages():
    """The snapshot row is keyed by DOMAIN, and `get_content_snapshot`'s own
    docstring warns that a consumer meaning "the content of this URL" must
    check `source_url`. diff() did not -- so watching /pricing right after
    watching /careers reported the two pages' difference as a CHANGE to
    /pricing, complete with a unified diff of one page against the other.

    Reproduced live by the capability census.
    """
    import shutil
    import tempfile
    from unittest.mock import patch

    from hydra_aci.heads.head8_archive import KnowledgeArchive
    from hydra_aci.sdk import HydraSDK

    tmpdir = tempfile.mkdtemp()
    try:
        sdk = HydraSDK()
        sdk.archive = KnowledgeArchive(db_path=os.path.join(tmpdir, "d.db"))

        async def careers(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "We are hiring engineers", "cache_hit": False}

        async def pricing(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "Plans start at $10", "cache_hit": False}

        with patch.object(sdk, "scrape", side_effect=careers):
            await sdk.diff("https://example.com/careers")

        with patch.object(sdk, "scrape", side_effect=pricing):
            result = await sdk.diff("https://example.com/pricing")

        assert "hiring engineers" not in result["diff"], (
            "the careers page was diffed against the pricing page"
        )
        assert result["diff"] == "(no previous snapshot -- this is the first capture)"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_sdk_diff_labels_name_the_url_not_the_domain():
    """The unified-diff header said `example.com (stored)` for both sides, so
    even a reader looking straight at the output could not see that two
    different pages had been compared."""
    import shutil
    import tempfile
    from unittest.mock import patch

    from hydra_aci.heads.head8_archive import KnowledgeArchive
    from hydra_aci.sdk import HydraSDK

    tmpdir = tempfile.mkdtemp()
    try:
        sdk = HydraSDK()
        sdk.archive = KnowledgeArchive(db_path=os.path.join(tmpdir, "d2.db"))

        async def v1(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "one", "cache_hit": False}

        async def v2(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "two", "cache_hit": False}

        with patch.object(sdk, "scrape", side_effect=v1):
            await sdk.diff("https://example.com/docs")
        with patch.object(sdk, "scrape", side_effect=v2):
            result = await sdk.diff("https://example.com/docs")

        assert "https://example.com/docs (stored)" in result["diff"]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_sdk_diff_does_not_diff_a_page_against_its_own_scrape():
    """"Has this changed since I last checked" must not answer "yes" forever.

    MEASURED LIVE on quotes.toscrape.com (an unchanging page): two consecutive
    ``diff()`` calls both returned ``changed=True`` with the SAME old_hash and
    the SAME new_hash -- proof that the "previous" snapshot was not the
    previous check at all.

    The cause is an ordering one. ``scrape()`` persists a Head-8 content
    snapshot of every successful static fetch (``_cache_scrape_snapshot``, the
    Task 13b cache-populate), and ``diff()`` read the stored snapshot AFTER
    calling ``scrape()`` -- so it compared this second's markdown rendering
    against this second's prose rendering of the SAME fetch. Two renderings of
    one page never match, so the answer was permanently "changed", with a
    unified diff of a page against itself.

    Every existing diff test patches ``scrape`` with a double that writes no
    snapshot, which is exactly why the defect survived them: the double
    modelled a contract production does not have. This one populates the cache
    the way the real scrape does.
    """
    import shutil
    import tempfile
    from unittest.mock import patch

    from hydra_aci.heads.head8_archive import KnowledgeArchive
    from hydra_aci.sdk import HydraSDK

    tmpdir = tempfile.mkdtemp()
    try:
        sdk = HydraSDK()
        sdk.archive = KnowledgeArchive(db_path=os.path.join(tmpdir, "self_diff.db"))

        target = "https://example.com/stable"
        markdown = "# Stable page\n\nThe markdown rendering of the very same page."
        prose = "Stable page. The prose rendering of the very same page."

        async def scrape_like_production(url, formats=("prose",), cdp_url=None):
            # What the real scrape() does on a static hit, in the same order.
            sdk._cache_scrape_snapshot(url, markdown, authenticated=False)
            return {"url": url, "prose": prose, "cache_hit": False}

        with patch.object(sdk, "scrape", side_effect=scrape_like_production):
            first = await sdk.diff(target)
            second = await sdk.diff(target)

        assert first["changed"] is True, "the first check has nothing to compare against"
        assert first["diff"] == "(no previous snapshot -- this is the first capture)"
        assert second["changed"] is False, (
            "an unchanged page reported as changed: old_hash="
            f"{second['old_hash']} new_hash={second['new_hash']}"
        )
        assert second["diff"] == ""
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
