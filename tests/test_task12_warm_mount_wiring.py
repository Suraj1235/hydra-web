"""Tests for Task 12 (H8 live web memory) Wave 3: warm-mount freshness
re-probe + read-time-verified replay fast path wiring in ``hydra_aci.sdk``.

Covers the three concrete wiring requirements:

1. WARM MOUNT: ``HydraSDK._check_cache`` (the profile-restore path consulted
   by both ``runtime.orchestrator.HydraOrchestrator.mount`` and the legacy
   ``_export_dynamic_tools_legacy`` path) must run a cheap read-time
   liveness re-probe via ``hydra_aci.memory.freshness.FreshnessChecker``
   before trusting a cache hit -- a stale live source forces a cache miss
   (``None``), never a silently-served stale tool list.
2. REPLAY FAST PATH: ``HydraSDK.execute()`` is the first production caller
   that lets a warm execute consult ``archive.get_replay_plan`` (fresh +
   read-time re-verified) BEFORE falling back to full discovery via
   ``self.orchestrator.execute``.
3. TENANT DEFAULTS: ``HydraConfig.archive_default_tenant`` flows into the
   new sdk.py wiring via ``HydraSDK._archive_tenant()``, defaulting to
   ``"default"`` (KnowledgeArchive's own default) so single-tenant callers
   see zero behavior change.

All three gates are strictly opt-in (a ``freshness_checker`` must be passed
explicitly, or ``sdk.freshness_checker`` / ``config.archive_warm_mount_revalidate``
must be set) -- omitting them is byte-for-byte the prior behavior, which is
covered by the pre-existing ``tests/test_critical_fixes.py`` /
``tests/test_sdk_slice8.py`` suites that must stay green alongside these.
"""
import uuid
from unittest import mock

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.memory.freshness import FreshnessChecker
from hydra_aci.sdk import HydraSDK


@pytest.fixture(autouse=True)
def _isolate_from_leaked_archive_db_env(monkeypatch):
    """``benchmarks/harness/runner.py`` self-isolates a benchmark run via
    ``os.environ.setdefault("HYDRA_ARCHIVE_DB", tempfile.mktemp(...))`` --
    that mutation is NOT test-scoped, so once any benchmark test runs
    earlier in the same pytest-xdist worker process, the env var stays set
    for the rest of that worker's lifetime. ``HydraConfig.__post_init__``
    prefers ``HYDRA_ARCHIVE_DB`` over an explicit ``archive_db_path=``
    constructor argument, which would silently redirect every
    ``HydraConfig(archive_db_path=...)`` in this file onto that shared temp
    file instead of each test's own isolated db. Clearing it here (any
    pre-existing value is restored by ``monkeypatch`` at teardown) makes
    every test in this file hermetic regardless of worker history.
    """
    monkeypatch.delenv("HYDRA_ARCHIVE_DB", raising=False)


def _base_config(tmp_path, **overrides) -> HydraConfig:
    # A per-call UUID (not just the pytest ``tmp_path`` fixture) guarantees a
    # brand-new sqlite file even on the rare occasion pytest-xdist workers
    # truncate two long, similarly-prefixed test names to the same tmp_path
    # directory -- each test still gets its own db file within it.
    return HydraConfig(
        archive_db_path=tmp_path / f"warm_mount_wiring_{uuid.uuid4().hex}.db", **overrides
    )


class _StatusProbe:
    """Minimal `_HttpProbe`-shaped test double returning a fixed response."""

    def __init__(self, status: int, etag=None, last_modified=None):
        self._response = {"status": status, "etag": etag, "last_modified": last_modified}
        self.calls = []

    async def conditional_get(self, url, *, etag=None, last_modified=None):
        self.calls.append({"url": url, "etag": etag, "last_modified": last_modified})
        return self._response


def _seed_profile(sdk: HydraSDK, domain: str = "example.com") -> None:
    sdk.archive.save_profile(
        domain,
        "hash_v1",
        {},
        [
            {
                "name": "click_login",
                "description": "Click login",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {"action": "click"},
            }
        ],
        [],
    )


# ---------------------------------------------------------------------------
# 1. Warm mount: stale re-probe forces re-discovery; fresh re-probe serves cache.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_cache_without_freshness_checker_is_unchanged(tmp_path):
    """Backward compatibility: omitting freshness_checker (the default,
    every existing caller) is byte-for-byte the prior behavior -- no probe
    is even constructed."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    _seed_profile(sdk)
    result = await sdk._check_cache("example.com")
    assert result is not None


@pytest.mark.asyncio
async def test_check_cache_stale_live_source_forces_rediscovery(tmp_path):
    """CRITICAL GAP (1): a warm-mount cache hit must never be trusted just
    because the stored fingerprint still matches -- a live conditional
    probe reporting a changed source must force a cache miss (None)."""
    config = _base_config(tmp_path, archive_freshness_ttl_overrides={"dom": 0})
    sdk = HydraSDK(config=config)
    _seed_profile(sdk)

    probe = _StatusProbe(status=200, etag='"changed"')
    checker = FreshnessChecker(http_probe=probe)

    result = await sdk._check_cache(
        "example.com", freshness_checker=checker, url="https://example.com/"
    )
    assert result is None
    # The probe really was contacted (TTL override forces the live check).
    assert len(probe.calls) == 1


@pytest.mark.asyncio
async def test_check_cache_fresh_live_source_serves_cached_tools(tmp_path):
    """A live 304/matching probe confirms freshness -- the cache hit is
    served, proving the gate doesn't just always fail closed."""
    config = _base_config(tmp_path, archive_freshness_ttl_overrides={"dom": 0})
    sdk = HydraSDK(config=config)
    _seed_profile(sdk)

    probe = _StatusProbe(status=304)
    checker = FreshnessChecker(http_probe=probe)

    result = await sdk._check_cache(
        "example.com", freshness_checker=checker, url="https://example.com/"
    )
    assert result is not None
    assert len(probe.calls) == 1


@pytest.mark.asyncio
async def test_check_cache_never_treats_cached_fingerprint_as_liveness(tmp_path):
    """Hard invariant: passing back the exact validators the cache itself
    would have stored (empty/default) must never by itself grant freshness
    without a live probe actually running -- a no-probe-configured checker
    must fail closed and force re-discovery."""
    config = _base_config(tmp_path, archive_freshness_ttl_overrides={"dom": 0})
    sdk = HydraSDK(config=config)
    _seed_profile(sdk)

    checker = FreshnessChecker(http_probe=None)  # no live transport wired
    result = await sdk._check_cache(
        "example.com", freshness_checker=checker, url="https://example.com/"
    )
    assert result is None


@pytest.mark.asyncio
async def test_sdk_instance_freshness_checker_auto_wires_orchestrator_mount_call(tmp_path):
    """The real production seam: ``orchestrator.mount`` calls
    ``self.sdk._check_cache(domain, cached_profile)`` with NO freshness
    kwargs. Setting ``sdk.freshness_checker`` (e.g. once, at construction,
    via ``config.archive_warm_mount_revalidate``) must still activate the
    gate for that bare call -- no orchestrator-side change required."""
    config = _base_config(tmp_path, archive_freshness_ttl_overrides={"dom": 0})
    sdk = HydraSDK(config=config)
    _seed_profile(sdk)
    sdk.freshness_checker = FreshnessChecker(http_probe=_StatusProbe(status=200, etag='"changed"'))

    # Exactly the call shape orchestrator.mount uses today.
    result = await sdk._check_cache("example.com", sdk.archive.get_profile("example.com"))
    assert result is None


def test_archive_warm_mount_revalidate_config_auto_constructs_real_probe(tmp_path):
    """``config.archive_warm_mount_revalidate=True`` auto-wires a real
    ``HttpxConditionalProbe``-backed checker with zero manual wiring."""
    config = _base_config(tmp_path, archive_warm_mount_revalidate=True)
    sdk = HydraSDK(config=config)
    assert sdk.freshness_checker is not None


def test_archive_warm_mount_revalidate_defaults_off(tmp_path):
    """Default False: no auto-wiring, no behavior change, no network calls
    added to any existing warm-mount path."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    assert sdk.freshness_checker is None


def test_archive_warm_mount_revalidate_ignores_mock_config_truthiness(tmp_path):
    """A bare ``unittest.mock.MagicMock()`` config (used throughout
    ``tests/test_critical_fixes.py``) auto-creates a truthy attribute for
    ``archive_warm_mount_revalidate`` -- the strict ``is True`` check must
    NOT be fooled by that, or every mock-config test would silently start
    making (or attempting) real network calls."""
    from unittest.mock import MagicMock

    config = MagicMock()
    config.archive_db_path = str(tmp_path / "mock_config.db")
    config.session_ttl_seconds = 3600
    config.screenshots_dir = tmp_path
    config.vault_key = None
    config.hitl_interactive = False
    config.sniffer_max_calls = 1000
    config.capsolver_api_key = None
    config.twocaptcha_api_key = None

    sdk = HydraSDK(config=config)
    assert sdk.freshness_checker is None


# ---------------------------------------------------------------------------
# 2. Replay fast path: fresh+verified warm execute skips full discovery.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_attempts_stored_column_replay_then_delegates_on_miss(tmp_path):
    """Amortized-replay USP: with ``enable_replay`` (the default) execute()
    ALWAYS attempts the replay fast path first -- decoupled from whether a
    freshness re-probe is wired (that only adds an optional read-time liveness
    gate). On a miss (empty archive) it delegates to the orchestrator."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    with mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock(return_value={"status": "completed"})
    ) as orch_mock, mock.patch.object(
        sdk, "_try_replay_fast_path", mock.AsyncMock(return_value=None)
    ) as fast_path_mock:
        result = await sdk.execute("https://example.com", "log in")
    fast_path_mock.assert_called_once()
    orch_mock.assert_called_once()
    assert result == {"status": "completed"}


@pytest.mark.asyncio
async def test_execute_skips_replay_when_disabled(tmp_path):
    """With ``enable_replay=False`` the fast path is never attempted."""
    cfg = _base_config(tmp_path)
    object.__setattr__(cfg, "enable_replay", False)
    sdk = HydraSDK(config=cfg)
    with mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock(return_value={"status": "completed"})
    ) as orch_mock, mock.patch.object(
        sdk, "_try_replay_fast_path", mock.AsyncMock()
    ) as fast_path_mock:
        result = await sdk.execute("https://example.com", "log in")
    fast_path_mock.assert_not_called()
    orch_mock.assert_called_once()
    assert result == {"status": "completed"}


@pytest.mark.asyncio
async def test_execute_hits_replay_fast_path_when_fresh_and_verified(tmp_path):
    """CRITICAL GAP (3): a fresh + read-time re-verified stored trace must
    be replayed directly by execute() -- the orchestrator's full
    mount/discovery/routing pipeline must never run in that case."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    sdk.archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"tool": "click_login", "args": {}, "status": "success", "verified": True}],
        success=True,
    )
    sdk.freshness_checker = FreshnessChecker(http_probe=_StatusProbe(status=304))

    with mock.patch.object(
        sdk,
        "_replay_action_sequence",
        mock.AsyncMock(return_value={"success": True, "steps": [{"success": True}]}),
    ) as replay_mock, mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock()
    ) as orch_mock:
        result = await sdk.execute("https://example.com", "log in")

    replay_mock.assert_called_once()
    orch_mock.assert_not_called()
    assert result["success"] is True
    assert result["route"] == "replay_fast_path"
    # A replay is signalled distinctly so callers can tell it from a live run.
    assert result["status"] == "replayed"
    assert result["cache_hit"] is True
    assert result["replayed"] is True


@pytest.mark.asyncio
async def test_execute_falls_back_to_full_discovery_when_replay_is_stale(tmp_path):
    """A stale live source must deny the fast path and fall through to full
    discovery -- never silently replay a possibly-stale trace, and never
    simply fail the whole execute() call."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    sdk.archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"tool": "click_login", "args": {}, "status": "success", "verified": True}],
        success=True,
    )
    sdk.freshness_checker = FreshnessChecker(
        http_probe=_StatusProbe(status=200, etag='"changed"')
    )

    with mock.patch.object(
        sdk, "_replay_action_sequence", mock.AsyncMock()
    ) as replay_mock, mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock(return_value={"status": "completed"})
    ) as orch_mock:
        result = await sdk.execute("https://example.com", "log in")

    replay_mock.assert_not_called()
    orch_mock.assert_called_once()
    assert result == {"status": "completed"}


@pytest.mark.asyncio
async def test_execute_falls_back_to_full_discovery_when_no_stored_trace(tmp_path):
    """No stored trace at all for (domain, goal): the fast path is a clean
    miss (None) and execute() proceeds to full discovery."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    sdk.freshness_checker = FreshnessChecker(http_probe=_StatusProbe(status=304))

    with mock.patch.object(
        sdk, "_replay_action_sequence", mock.AsyncMock()
    ) as replay_mock, mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock(return_value={"status": "completed"})
    ) as orch_mock:
        result = await sdk.execute("https://example.com", "log in")

    replay_mock.assert_not_called()
    orch_mock.assert_called_once()
    assert result == {"status": "completed"}


@pytest.mark.asyncio
async def test_execute_falls_back_when_replay_execution_fails(tmp_path):
    """A fresh+verified plan that then fails during actual replay execution
    (e.g. the registry has drifted) must fall back to full discovery rather
    than surface a bare failure."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    sdk.archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"tool": "click_login", "args": {}, "status": "success", "verified": True}],
        success=True,
    )
    sdk.freshness_checker = FreshnessChecker(http_probe=_StatusProbe(status=304))

    with mock.patch.object(
        sdk,
        "_replay_action_sequence",
        mock.AsyncMock(return_value={"success": False, "steps": [{"success": False}]}),
    ) as replay_mock, mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock(return_value={"status": "completed"})
    ) as orch_mock:
        result = await sdk.execute("https://example.com", "log in")

    replay_mock.assert_called_once()
    orch_mock.assert_called_once()
    assert result == {"status": "completed"}


@pytest.mark.asyncio
async def test_execute_fast_path_passes_explicit_freshness_checker_over_instance_default(tmp_path):
    """A per-call ``freshness_checker=`` kwarg takes precedence over
    ``sdk.freshness_checker``."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    sdk.archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"tool": "click_login", "args": {}, "status": "success", "verified": True}],
        success=True,
    )
    # Instance default would deny (stale); the explicit per-call checker is fresh.
    sdk.freshness_checker = FreshnessChecker(
        http_probe=_StatusProbe(status=200, etag='"changed"')
    )
    explicit_checker = FreshnessChecker(http_probe=_StatusProbe(status=304))

    with mock.patch.object(
        sdk,
        "_replay_action_sequence",
        mock.AsyncMock(return_value={"success": True, "steps": []}),
    ) as replay_mock, mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock()
    ) as orch_mock:
        result = await sdk.execute(
            "https://example.com", "log in", freshness_checker=explicit_checker
        )

    replay_mock.assert_called_once()
    orch_mock.assert_not_called()
    assert result["success"] is True


# ---------------------------------------------------------------------------
# 3. Tenant defaults flow from config; single-tenant callers unaffected.
# ---------------------------------------------------------------------------


def test_archive_tenant_defaults_to_default_matching_archive_own_default(tmp_path):
    sdk = HydraSDK(config=_base_config(tmp_path))
    assert sdk._archive_tenant() == "default"


def test_archive_tenant_honors_real_config_override(tmp_path):
    sdk = HydraSDK(config=_base_config(tmp_path, archive_default_tenant="acme"))
    assert sdk._archive_tenant() == "acme"


def test_archive_tenant_falls_back_safely_for_mock_config(tmp_path):
    """A bare MagicMock config (used throughout existing tests) must not
    leak a mock object as a tenant value into archive SQL calls."""
    from unittest.mock import MagicMock

    config = MagicMock()
    config.archive_db_path = str(tmp_path / "mock_tenant.db")
    config.session_ttl_seconds = 3600
    config.screenshots_dir = tmp_path
    config.vault_key = None
    config.hitl_interactive = False
    config.sniffer_max_calls = 1000
    config.capsolver_api_key = None
    config.twocaptcha_api_key = None

    sdk = HydraSDK(config=config)
    assert sdk._archive_tenant() == "default"


@pytest.mark.asyncio
async def test_replay_fast_path_finds_trace_logged_by_single_tenant_caller(tmp_path):
    """Requirement 3 end-to-end: a trace logged by an existing single-
    tenant caller (no ``tenant=`` anywhere -- the universal pre-Task-12
    calling convention) is found by the new replay-fast-path lookup with
    zero behavior change, because the config default ("default") matches
    KnowledgeArchive's own tenant default exactly."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    sdk.archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"tool": "click_login", "args": {}, "status": "success", "verified": True}],
        success=True,
    )
    sdk.freshness_checker = FreshnessChecker(http_probe=_StatusProbe(status=304))

    with mock.patch.object(
        sdk,
        "_replay_action_sequence",
        mock.AsyncMock(return_value={"success": True, "steps": []}),
    ) as replay_mock, mock.patch.object(
        sdk.orchestrator, "execute", mock.AsyncMock()
    ) as orch_mock:
        result = await sdk.execute("https://example.com", "log in")

    replay_mock.assert_called_once()
    orch_mock.assert_not_called()
    assert result["success"] is True
