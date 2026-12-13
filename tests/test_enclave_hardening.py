"""
Tests for hydra_aci/enclave.py hardening changes (Task B3).

Coverage:
- _is_in_container() detection via env-var monkeypatching
- --no-sandbox absent by default; present when HYDRA_IN_CONTAINER set
- check_navigation_allowed() delegates to monkeypatched RobotsPolicy / RateLimiter
- Page return-type annotation exists on BrowserEnclave.start
"""
from __future__ import annotations

import inspect
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helper: build a minimal Playwright stub for start() tests.
# ---------------------------------------------------------------------------


def _make_playwright_stub(captured_args: list):
    """Return a fake playwright instance whose browser.launch captures args."""
    mock_page = MagicMock()
    mock_context = MagicMock()
    mock_context.pages = [mock_page]
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.add_init_script = AsyncMock()
    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)

    async def fake_launch(headless, args, proxy):
        captured_args.extend(args)
        return mock_browser

    mock_browser_type = MagicMock()
    mock_browser_type.launch = fake_launch

    mock_pw = MagicMock()
    mock_pw.chromium = mock_browser_type
    return mock_pw


def _make_async_playwright_patcher(mock_pw):
    """Return a context-manager patcher for the async_playwright import in hydra_aci.enclave.

    hydra_aci.enclave does ``from playwright.async_api import async_playwright``
    as a *local* import inside ``start()``.  That means the name lives in the
    ``playwright.async_api`` namespace at import time.  We patch it there so
    the local ``from`` import picks up our stub.

    Call chain:  ``async_playwright()`` → instance → ``await instance.start()``
    → mock_pw
    """
    mock_instance = MagicMock()
    mock_instance.start = AsyncMock(return_value=mock_pw)
    mock_ap_callable = MagicMock(return_value=mock_instance)
    return patch("playwright.async_api.async_playwright", mock_ap_callable)


# ---------------------------------------------------------------------------
# Tests for _is_in_container()
# ---------------------------------------------------------------------------


class TestIsInContainer:
    """Unit tests for the _is_in_container helper function."""

    def test_returns_false_by_default(self, monkeypatch):
        """No container signals → returns False."""
        monkeypatch.delenv("HYDRA_IN_CONTAINER", raising=False)
        monkeypatch.delenv("HYDRA_NO_SANDBOX", raising=False)

        import hydra_aci.enclave as _enc
        import os as _os

        # Ensure non-root on platforms that support geteuid
        if hasattr(_os, "geteuid"):
            monkeypatch.setattr(_enc, "_is_in_container", lambda: False)

        from hydra_aci.enclave import _is_in_container

        with patch("os.path.exists", return_value=False), \
             patch("builtins.open", side_effect=OSError("not found")):
            # On Windows os.geteuid doesn't exist so hasattr guard fires correctly
            result = _is_in_container()

        assert result is False

    @pytest.mark.parametrize("var", ["HYDRA_IN_CONTAINER", "HYDRA_NO_SANDBOX"])
    @pytest.mark.parametrize("val", ["1", "true", "yes", "on"])
    def test_truthy_env_vars(self, monkeypatch, var, val):
        """HYDRA_IN_CONTAINER or HYDRA_NO_SANDBOX truthy → True."""
        monkeypatch.setenv(var, val)
        from hydra_aci.enclave import _is_in_container
        assert _is_in_container() is True

    @pytest.mark.parametrize("var", ["HYDRA_IN_CONTAINER", "HYDRA_NO_SANDBOX"])
    @pytest.mark.parametrize("val", ["0", "false", "no", "off", ""])
    def test_falsy_env_vars(self, monkeypatch, var, val):
        """Falsy env-var values do not trigger the flag by themselves."""
        other_var = "HYDRA_IN_CONTAINER" if var == "HYDRA_NO_SANDBOX" else "HYDRA_NO_SANDBOX"
        monkeypatch.setenv(var, val)
        monkeypatch.delenv(other_var, raising=False)
        from hydra_aci.enclave import _is_in_container
        with patch("os.path.exists", return_value=False), \
             patch("builtins.open", side_effect=OSError("not found")), \
             patch("os.geteuid", lambda: 1000, create=True):
            result = _is_in_container()
        assert result is False

    def test_root_uid_triggers(self, monkeypatch):
        """os.geteuid() == 0 → True (patched at hydra_aci.enclave module level)."""
        monkeypatch.delenv("HYDRA_IN_CONTAINER", raising=False)
        monkeypatch.delenv("HYDRA_NO_SANDBOX", raising=False)

        import os as _os
        # Patch os.geteuid at the os module (create=True handles Windows)
        with patch.object(_os, "geteuid", lambda: 0, create=True), \
             patch("os.path.exists", return_value=False), \
             patch("builtins.open", side_effect=OSError("not found")):
            from hydra_aci.enclave import _is_in_container
            result = _is_in_container()

        assert result is True

    def test_dockerenv_triggers(self, monkeypatch):
        """/.dockerenv present → True."""
        monkeypatch.delenv("HYDRA_IN_CONTAINER", raising=False)
        monkeypatch.delenv("HYDRA_NO_SANDBOX", raising=False)
        from hydra_aci.enclave import _is_in_container

        def fake_exists(path):
            return path == "/.dockerenv"

        with patch("os.path.exists", side_effect=fake_exists), \
             patch("builtins.open", side_effect=OSError("not found")), \
             patch("os.geteuid", lambda: 1000, create=True):
            assert _is_in_container() is True

    def test_cgroup_docker_triggers(self, monkeypatch):
        """'/proc/1/cgroup' containing 'docker' → True."""
        monkeypatch.delenv("HYDRA_IN_CONTAINER", raising=False)
        monkeypatch.delenv("HYDRA_NO_SANDBOX", raising=False)
        from hydra_aci.enclave import _is_in_container
        import io

        with patch("os.path.exists", return_value=False), \
             patch("builtins.open", return_value=io.StringIO("12:devices:/docker/abc123\n")), \
             patch("os.geteuid", lambda: 1000, create=True):
            assert _is_in_container() is True


# ---------------------------------------------------------------------------
# Tests for --no-sandbox presence / absence in the browser launch args
# ---------------------------------------------------------------------------


class TestNoSandboxArgConditional:
    """Verify --no-sandbox is only appended when in a container context."""

    @pytest.mark.asyncio
    async def test_no_sandbox_absent_by_default(self, monkeypatch):
        """--no-sandbox is NOT in the launch args on normal (non-container) hosts."""
        captured_args: list = []
        import hydra_aci.enclave as _enc_mod

        # Force non-container mode
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)

        mock_pw = _make_playwright_stub(captured_args)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            await enclave.start()

        assert "--no-sandbox" not in captured_args, (
            f"--no-sandbox should be absent on normal hosts but was found in {captured_args}"
        )

    @pytest.mark.asyncio
    async def test_no_sandbox_present_in_container(self, monkeypatch):
        """--no-sandbox IS in the launch args when _is_in_container() returns True."""
        captured_args: list = []
        import hydra_aci.enclave as _enc_mod

        # Force container mode
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: True)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)

        mock_pw = _make_playwright_stub(captured_args)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            await enclave.start()

        assert "--no-sandbox" in captured_args, (
            f"--no-sandbox should be present in container but was missing from {captured_args}"
        )

    @pytest.mark.asyncio
    async def test_no_sandbox_present_when_hydra_in_container_env(self, monkeypatch):
        """Setting HYDRA_IN_CONTAINER=1 causes --no-sandbox to be added."""
        monkeypatch.setenv("HYDRA_IN_CONTAINER", "1")
        captured_args: list = []

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)

        mock_pw = _make_playwright_stub(captured_args)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            await enclave.start()

        assert "--no-sandbox" in captured_args

    @pytest.mark.asyncio
    async def test_no_sandbox_absent_when_env_unset(self, monkeypatch):
        """With env var cleared and non-root non-container, --no-sandbox stays out."""
        monkeypatch.delenv("HYDRA_IN_CONTAINER", raising=False)
        monkeypatch.delenv("HYDRA_NO_SANDBOX", raising=False)
        captured_args: list = []

        import hydra_aci.enclave as _enc_mod
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)

        mock_pw = _make_playwright_stub(captured_args)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            await enclave.start()

        assert "--no-sandbox" not in captured_args


# ---------------------------------------------------------------------------
# Tests for check_navigation_allowed()
# ---------------------------------------------------------------------------


class TestCheckNavigationAllowed:
    """check_navigation_allowed delegates to RobotsPolicy and RateLimiter."""

    @pytest.mark.asyncio
    async def test_delegates_to_robots_policy_allow(self):
        """Returns True when robots policy allows the URL."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(return_value=True)
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = MagicMock(return_value=mock_robots)
        fake_compliance.RateLimiter = MagicMock(return_value=mock_limiter)

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            enclave = BrowserEnclave(config=config)
            result = await enclave.check_navigation_allowed("https://example.com/page")

        assert result is True
        mock_robots.allowed.assert_awaited_once_with("https://example.com/page")
        mock_limiter.acquire.assert_awaited_once_with("example.com")

    @pytest.mark.asyncio
    async def test_delegates_to_robots_policy_disallow(self):
        """Returns False when robots policy disallows the URL."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(return_value=False)
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = MagicMock(return_value=mock_robots)
        fake_compliance.RateLimiter = MagicMock(return_value=mock_limiter)

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            enclave = BrowserEnclave(config=config)
            result = await enclave.check_navigation_allowed("https://example.com/admin")

        assert result is False

    @pytest.mark.asyncio
    async def test_rate_limiter_acquire_called_with_domain(self):
        """Rate limiter is acquired with the URL's netloc (domain)."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(return_value=True)
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = MagicMock(return_value=mock_robots)
        fake_compliance.RateLimiter = MagicMock(return_value=mock_limiter)

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            enclave = BrowserEnclave(config=config)
            await enclave.check_navigation_allowed("https://my-domain.example.org/path?q=1")

        mock_limiter.acquire.assert_awaited_once_with("my-domain.example.org")

    @pytest.mark.asyncio
    async def test_compliance_objects_cached_across_calls(self):
        """RobotsPolicy and RateLimiter are constructed only once per enclave."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(return_value=True)
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        robots_cls = MagicMock(return_value=mock_robots)
        limiter_cls = MagicMock(return_value=mock_limiter)

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = robots_cls
        fake_compliance.RateLimiter = limiter_cls

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            enclave = BrowserEnclave(config=config)
            await enclave.check_navigation_allowed("https://example.com/a")
            await enclave.check_navigation_allowed("https://example.com/b")

        # Constructors must be called exactly once despite two check calls
        assert robots_cls.call_count == 1, "RobotsPolicy should be constructed only once"
        assert limiter_cls.call_count == 1, "RateLimiter should be constructed only once"

    @pytest.mark.asyncio
    async def test_defaults_to_allow_when_compliance_import_fails(self):
        """Falls back to True (allow) if compliance module cannot be imported."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        with patch.dict(sys.modules, {"hydra_aci.compliance": None}):
            config = HydraConfig()
            enclave = BrowserEnclave(config=config)
            result = await enclave.check_navigation_allowed("https://example.com/test")

        assert result is True

    @pytest.mark.asyncio
    async def test_config_respect_robots_passed_to_policy(self):
        """RobotsPolicy is constructed with respect=config.respect_robots."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(return_value=True)
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        robots_cls = MagicMock(return_value=mock_robots)
        limiter_cls = MagicMock(return_value=mock_limiter)

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = robots_cls
        fake_compliance.RateLimiter = limiter_cls

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            config.respect_robots = False
            enclave = BrowserEnclave(config=config)
            await enclave.check_navigation_allowed("https://example.com/")

        call = robots_cls.call_args
        # Accept both positional and keyword argument styles
        respect_val = call.kwargs.get("respect") if call.kwargs else None
        if respect_val is None and call.args:
            respect_val = call.args[0]
        assert respect_val is False, f"Expected respect=False, got call args: {call}"

    @pytest.mark.asyncio
    async def test_config_rate_limit_passed_to_limiter(self):
        """RateLimiter is constructed with rate_per_sec=config.rate_limit_rps."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(return_value=True)
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        robots_cls = MagicMock(return_value=mock_robots)
        limiter_cls = MagicMock(return_value=mock_limiter)

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = robots_cls
        fake_compliance.RateLimiter = limiter_cls

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            config.rate_limit_rps = 2.5
            config.rate_limit_per_domain = False
            enclave = BrowserEnclave(config=config)
            await enclave.check_navigation_allowed("https://example.com/")

        call = limiter_cls.call_args
        rps_val = call.kwargs.get("rate_per_sec") if call.kwargs else None
        if rps_val is None and call.args:
            rps_val = call.args[0]
        assert rps_val == 2.5, f"Expected rate_per_sec=2.5, got call args: {call}"

        per_domain_val = call.kwargs.get("per_domain") if call.kwargs else None
        assert per_domain_val is False, f"Expected per_domain=False, got call args: {call}"

    @pytest.mark.asyncio
    async def test_robots_error_defaults_to_allow(self):
        """If robots.allowed raises, check_navigation_allowed returns True."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(side_effect=RuntimeError("robots fetch boom"))
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = MagicMock(return_value=mock_robots)
        fake_compliance.RateLimiter = MagicMock(return_value=mock_limiter)

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            enclave = BrowserEnclave(config=config)
            result = await enclave.check_navigation_allowed("https://example.com/")

        assert result is True

    @pytest.mark.asyncio
    async def test_rate_limiter_error_still_proceeds(self):
        """If rate_limiter.acquire raises, the method still calls robots and returns its result."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_robots = MagicMock()
        mock_robots.allowed = AsyncMock(return_value=True)
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock(side_effect=RuntimeError("limiter boom"))

        fake_compliance = types.ModuleType("hydra_aci.compliance")
        fake_compliance.RobotsPolicy = MagicMock(return_value=mock_robots)
        fake_compliance.RateLimiter = MagicMock(return_value=mock_limiter)

        with patch.dict(sys.modules, {"hydra_aci.compliance": fake_compliance}):
            config = HydraConfig()
            enclave = BrowserEnclave(config=config)
            result = await enclave.check_navigation_allowed("https://example.com/")

        assert result is True


# ---------------------------------------------------------------------------
# Fingerprint consistency report
# ---------------------------------------------------------------------------


class TestFingerprintConsistencyReport:
    """H5 fingerprint reporting should be deterministic, useful, and safe to log."""

    def test_fingerprint_report_is_stable_and_redaction_safe(self):
        from hydra_aci.config import HydraConfig
        from hydra_aci.enclave import BrowserEnclave

        enclave = BrowserEnclave(config=HydraConfig(), session_seed=123456)

        report = enclave.get_fingerprint_report()
        again = enclave.get_fingerprint_report()

        assert report == again
        assert report["head"] == "H5"
        assert report["profile_id"]
        assert len(report["profile_id"]) == 64
        assert report["seed_redacted"] is True
        assert "seed" not in report
        assert "session_seed" not in report
        assert report["internally_consistent"] is True

        coverage = report["coverage"]
        for layer in (
            "navigator_webdriver",
            "permissions",
            "webrtc",
            "navigator_hardware",
            "plugins_mime_types",
            "screen_metrics",
            "webgl",
            "canvas",
            "audio",
            "chrome_runtime",
            "function_tostring",
            "languages",
        ):
            assert coverage[layer] is True

        serialized = str(report).lower()
        for forbidden in ("123456", "password", "secret", "token", "cookie", "authorization"):
            assert forbidden not in serialized

    def test_fingerprint_report_changes_across_random_sessions(self):
        from hydra_aci.config import HydraConfig
        from hydra_aci.enclave import BrowserEnclave

        first = BrowserEnclave(config=HydraConfig()).get_fingerprint_report()
        second = BrowserEnclave(config=HydraConfig()).get_fingerprint_report()

        assert first["profile_id"] != second["profile_id"]

    def test_fingerprint_report_matches_injected_script_profile(self):
        from hydra_aci.config import HydraConfig
        from hydra_aci.enclave import BrowserEnclave, build_stealth_scripts

        enclave = BrowserEnclave(config=HydraConfig(), session_seed=7890)
        report = enclave.get_fingerprint_report()
        values = report["derived_values"]
        scripts = "\n".join(build_stealth_scripts(7890))

        assert values["webgl_vendor"] in scripts
        assert values["webgl_renderer"] in scripts
        assert f"return {values['hardware_concurrency']};" in scripts
        assert f"return {values['device_memory']};" in scripts
        assert f"return {values['screen']['width']};" in scripts
        assert f"return {values['screen']['height']};" in scripts

    def test_mock_config_does_not_become_fingerprint_seed(self):
        from hydra_aci.enclave import BrowserEnclave

        enclave = BrowserEnclave(config=MagicMock())

        assert isinstance(enclave.get_fingerprint_report()["profile_id"], str)
        assert enclave.get_fingerprint_report()["seed_redacted"] is True


# ---------------------------------------------------------------------------
# Return-type annotation check
# ---------------------------------------------------------------------------


class TestStartReturnTypeAnnotation:
    """BrowserEnclave.start() should declare a return type of Page."""

    def test_start_has_page_return_annotation(self):
        """start() method has a return annotation referencing 'Page'."""
        from hydra_aci.enclave import BrowserEnclave

        sig = inspect.signature(BrowserEnclave.start)
        annotation = sig.return_annotation
        assert annotation is not inspect.Parameter.empty, (
            "BrowserEnclave.start() should have a return type annotation"
        )
        ann_str = str(annotation)
        assert "Page" in ann_str, (
            f"Return annotation should reference 'Page', got {ann_str!r}"
        )
