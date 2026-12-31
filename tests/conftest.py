"""Project-wide pytest configuration: every test starts without a model or a shared page archive."""

import socket
import sys

import pytest

# GitHub's macOS runners take about 35 s to reverse-resolve a loopback alias, and every HTTP server asks
# for its own name when it binds: a testbed world is 28 servers. No test needs the name.
if sys.platform == "darwin":
    _getfqdn = socket.getfqdn
    socket.getfqdn = lambda name="": name if name.startswith("127.") else _getfqdn(name)


@pytest.fixture(autouse=True)
def _hermetic_archive(tmp_path, monkeypatch):
    """The page archive of ``hydra mcp --compat`` goes to this test's own folder, never the user's."""

    monkeypatch.setenv("HYDRA_ARCHIVE_DB", str(tmp_path / "hydra_test_archive.db"))


@pytest.fixture(autouse=True)
def _hermetic_llm_drivers(monkeypatch):
    """No test reaches a model the developer's environment happens to name; a test that wants one sets it."""

    for name in ("HYDRA_LLM_BASE_URL", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
