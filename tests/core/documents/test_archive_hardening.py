"""The page archive closes its connections and sweeps its caps at most once per interval."""
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import platformdirs
import pytest

from hydra_aci.core.documents.archive import (ContentArchive as KnowledgeArchive, _PRUNE_THROTTLE_SECONDS,
                                              default_archive_path)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: str) -> str:
    """Return a fresh database path inside *tmp_path*."""
    return os.path.join(tmp_path, "test_archive.db")


def _make_archive(db_path: str) -> KnowledgeArchive:
    return KnowledgeArchive(db_path=db_path)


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

        with patch("hydra_aci.core.documents.archive.sqlite3.connect", side_effect=factory):
            with pytest.raises(ValueError):
                with archive._get_connection():
                    raise ValueError("boom")

        assert trackers, "Should have created at least one connection"
        assert trackers[-1].close_call_count >= 1, (
            "Connection must be closed even when exception is raised"
        )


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
# Where the archive lives: never the folder the process was started from.
# ---------------------------------------------------------------------------

def test_the_default_archive_is_in_the_users_data_folder(monkeypatch):
    monkeypatch.delenv("HYDRA_ARCHIVE_DB", raising=False)
    path = default_archive_path()
    assert path == Path(platformdirs.user_data_dir("hydra-aci", appauthor=False)) / "archive.db"
    assert Path.cwd().resolve() not in path.resolve().parents


def test_the_environment_names_the_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_ARCHIVE_DB", str(tmp_path / "custom.db"))
    assert default_archive_path() == tmp_path / "custom.db"
