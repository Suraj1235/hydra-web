"""
Project-wide pytest configuration.

Ensures that each test starts with a clean hydra logger state so that
``caplog`` fixtures work regardless of test execution order.

Background
----------
``hydra_aci.structured_logging.setup_structured_logging()`` deliberately sets
``hydra_logger.propagate = False`` to prevent double-emission in production.
When ``test_v2_features.py::TestStructuredLogging::test_setup_structured_logging``
calls this function it leaves ``propagate = False`` on the ``hydra`` logger for
the rest of the pytest session, causing every subsequent test that uses
``caplog`` on a ``hydra_aci.*`` logger to see an empty record list (the log
records are emitted to a StreamHandler that bypasses the root logger which
caplog intercepts).

The autouse fixture below resets the ``hydra`` logger's ``propagate`` flag to
``True`` before each test so that ``caplog`` can always capture ``hydra_aci.*``
log records, while leaving the production behaviour of
``setup_structured_logging()`` unchanged.
"""

import logging
import os
import shutil
import socket
import sys
import tempfile

import pytest

# GitHub's macOS runners take about 35 s to reverse-resolve a loopback alias, and every HTTP server asks
# for its own name when it binds: a testbed world is 28 servers. No test needs the name.
if sys.platform == "darwin":
    _getfqdn = socket.getfqdn
    socket.getfqdn = lambda name="": name if name.startswith("127.") else _getfqdn(name)


@pytest.fixture(autouse=True)
def _hermetic_archive(tmp_path, monkeypatch):
    """Pin the H8 archive DB to a unique per-test temp path.

    ``HydraConfig`` defaults ``archive_db_path`` to ``hydra_archive.db`` in the
    CWD. Task 13b made ``scrape()`` populate the H8 content cache, so without
    this a default ``HydraSDK()`` in any test writes ``hydra_archive.db`` into
    the repo root, and concurrent pytest-xdist workers share one SQLite file →
    WAL contention and ``gw node down`` worker crashes. Pinning
    ``HYDRA_ARCHIVE_DB`` to a per-test temp path keeps every test hermetic (no
    CWD writes, no cross-worker collision). This also neutralizes
    ``benchmarks.harness.runner.run()``'s ``HYDRA_ARCHIVE_DB`` /
    ``HYDRA_HEADLESS`` ``setdefault`` leak that previously caused order-dependent
    archive-test failures. ``monkeypatch`` auto-restores at teardown; the
    ``HYDRA_HEADLESS`` snapshot/restore below undoes any in-test leak of that
    key without forcing a value. (Production behaviour is unaffected — this is
    test-only pinning.)
    """
    monkeypatch.setenv("HYDRA_ARCHIVE_DB", str(tmp_path / "hydra_test_archive.db"))
    monkeypatch.setenv("HYDRA_RUN_STORE_DB", str(tmp_path / "hydra_test_runs.db"))
    # Isolate the persisted settings file (stealth-mode opt-in etc.) to a
    # per-test temp so the suite never reads/writes the global user settings.
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "hydra_test_settings.json"))
    monkeypatch.delenv("HYDRA_STEALTH_MODE", raising=False)
    from hydra_aci.runtime.run_store import close_default_run_store

    close_default_run_store()
    headless_before = os.environ.get("HYDRA_HEADLESS")
    yield
    close_default_run_store()
    if headless_before is None:
        os.environ.pop("HYDRA_HEADLESS", None)
    else:
        os.environ["HYDRA_HEADLESS"] = headless_before


@pytest.fixture(autouse=True)
def _hermetic_authorization(tmp_path, monkeypatch):
    """Pin gated-capability authorization to a clean, non-existent grant file.

    ``hydra_aci.authorization.is_authorized()`` reads ``~/.hydra/auth.json`` by
    default. Point it at a fresh temp path and clear the env override so the
    test suite is hermetic regardless of whether the developer's machine has
    accepted authorization. Tests that need authorization enable it explicitly
    (env, config.authorized_use, or authorization.grant_authorization()).
    """
    # An EXPLICIT refusal, not an absent file. `is_authorized()` now defaults to
    # True when nothing is set (gated capability was silently downgrading stealth to
    # plain Chromium on any machine that never ran --authorize), so "absent" no longer
    # means "unauthorized". Writing the refusal keeps every test that relies on an
    # unauthorized baseline testing what it always tested, rather than accidentally
    # asserting the default.
    # Kept OUTSIDE tmp_path entirely, in its own temp dir. Several tests enumerate
    # tmp_path and assert on what they find -- test_redaction_audit scans it
    # RECURSIVELY for text artifacts -- so a file anywhere under it, at any depth,
    # silently changes their counts. An env-var baseline is not an option either: env
    # takes precedence over the persisted state, which would make
    # grant_authorization() untestable.
    auth_dir = tempfile.mkdtemp(prefix="hydra-auth-")
    auth_file = os.path.join(auth_dir, "no-auth.json")
    with open(auth_file, "w", encoding="utf-8") as fh:
        fh.write('{"authorized": false}')
    monkeypatch.setenv("HYDRA_AUTH_FILE", auth_file)
    monkeypatch.delenv("HYDRA_AUTHORIZED_USE", raising=False)
    yield
    shutil.rmtree(auth_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def _hermetic_budget_memory():
    """Forget any learned completion budget between tests.

    `llm_policy` remembers, per model and per PROCESS, that a reasoning model keeps
    truncating so later turns can skip the wasted first send. That state is global by
    design, which makes it leak across tests: a test that truncates twice silently
    raises the initial budget for every later test, and six llm_policy tests failed
    that way before this fixture existed.
    """
    from hydra_aci import llm_policy

    llm_policy.reset_budget_memory()
    yield
    llm_policy.reset_budget_memory()


@pytest.fixture(autouse=True)
def _hermetic_llm_drivers(monkeypatch):
    """Keep the suite hermetic w.r.t. EVERY way an LLM driver gets configured.

    The ``claude-code`` backend is selected EXPLICITLY via
    ``HYDRA_LLM_PROVIDER=claude-code`` (never silently on CLI presence). Clear
    that env var so a developer's ambient setting can't make ``has_llm_key()``
    True or spawn a real ``claude`` process mid-suite; the WS5a tests set it back
    explicitly for their own case.

    THE SAME RULE, THE OTHER TWO CHANNELS. That guarantee had a hole the size of
    every key-holding machine: `_gemini_key()` is a plain ``os.environ.get`` and
    ``GEMINI_API_KEY`` is a Windows USER variable, so pytest inherited it and
    ``has_llm_key()`` was True for the WHOLE SUITE. Every test driving
    ``sdk.execute()`` therefore ran the real agent loop against a real model.

    MEASURED: `test_sdk_mock_execute` and
    `test_execute_passes_credentials_to_api_first_before_browser_launch` passed
    twice in one session, then failed 3/3 at an unchanged HEAD, because the live
    model repeated a tool call and tripped the loop's progress guard. Nothing in
    the repository had changed. This repo grades every claim on the gate, so a
    verdict that depends on a third party's sampling cannot support that -- and a
    red it produces is indistinguishable from a regression. It also spent real
    quota on every gate run.

    A test that WANTS a driver sets one itself; ``monkeypatch`` inside the test
    wins over this fixture, which is the contract the claude-code case already
    relied on.
    """
    for name in (
        "HYDRA_LLM_PROVIDER",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        # Second route into the openai provider (see llm_policy._openai_key):
        # a base-url override plus its own key. Clearing only the vendor names
        # would leave a working driver configured.
        "HYDRA_LLM_BASE_URL",
        "HYDRA_LLM_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture(autouse=True)
def _reset_hydra_logger_propagation():
    """Reset the hydra logger's propagation flag around every test.

    This prevents test_v2_features.py::test_setup_structured_logging (which
    calls setup_structured_logging() and sets propagate=False as a side effect)
    from breaking caplog-based assertions in subsequently-run tests.
    """
    # "hydra_aci", not "hydra": setup_structured_logging used to configure the
    # unused "hydra" hierarchy, so this guard reset a logger nothing touched while
    # the real `hydra_aci.*` loggers were never at risk. Now that the function
    # configures the hierarchy the modules actually use, this must guard THAT one
    # or propagate=False leaks into every later caplog-based assertion.
    hydra_logger = logging.getLogger("hydra_aci")
    original_propagate = hydra_logger.propagate
    original_handlers = list(hydra_logger.handlers)
    # Restore before test so caplog works regardless of prior test state.
    hydra_logger.propagate = True
    yield
    # Restore to whatever the test set (no-op for most tests; cleans up for
    # tests that intentionally call setup_structured_logging()).
    hydra_logger.propagate = original_propagate
    hydra_logger.handlers = original_handlers
