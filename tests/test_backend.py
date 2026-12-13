"""
Tests for pluggable browser backends in hydra_aci/enclave.py and hydra_aci/config.py.

Coverage
--------
- HydraConfig.browser_backend defaults to "chromium" and is overridable via
  HYDRA_BROWSER_BACKEND env var.
- HydraConfig.lightpanda_url defaults to None and is overridable via
  HYDRA_LIGHTPANDA_URL env var.
- chromium backend: BrowserEnclave.start() calls browser_type.launch(), NOT
  connect_over_cdp.
- lightpanda backend with a URL: start() calls connect_over_cdp with that URL
  and does NOT call launch().
- lightpanda backend without a URL: start() logs a warning and falls back to
  the local Chromium launch.
- cdp backend with a cdp_url: start() calls connect_over_cdp with cdp_url.
- cdp backend without a url: start() falls back to Chromium with a warning.
- Legacy cdp_url constructor arg still routes to connect_over_cdp (backward
  compat).
- Legacy config.engine == "lightpanda" with no cdp_endpoint still falls back
  to Chromium safely (old behaviour preserved for users on old configs).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_cdp_browser_stub():
    """Return a minimal fake browser returned by connect_over_cdp."""
    mock_page = MagicMock()
    mock_context = MagicMock()
    mock_context.pages = [mock_page]
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_browser = MagicMock()
    mock_browser.contexts = [mock_context]
    return mock_browser, mock_context, mock_page


def _make_launch_browser_stub(captured_args: list):
    """Return a fake browser.launch() stub that records args."""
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
    return mock_browser_type, mock_browser, mock_context, mock_page


def _make_playwright_stub(captured_launch_args: list, cdp_browser=None):
    """Build a full playwright stub covering both launch and connect_over_cdp paths."""
    browser_type, _, _, _ = _make_launch_browser_stub(captured_launch_args)

    if cdp_browser is None:
        cdp_browser, _, _ = _make_cdp_browser_stub()

    mock_pw = MagicMock()
    mock_pw.chromium = browser_type
    # connect_over_cdp lives on the browser type object
    mock_pw.chromium.connect_over_cdp = AsyncMock(return_value=cdp_browser)
    return mock_pw


def _make_async_playwright_patcher(mock_pw):
    """Patch playwright.async_api.async_playwright to return mock_pw after .start()."""
    mock_instance = MagicMock()
    mock_instance.start = AsyncMock(return_value=mock_pw)
    mock_ap_callable = MagicMock(return_value=mock_instance)
    return patch("playwright.async_api.async_playwright", mock_ap_callable)


# ---------------------------------------------------------------------------
# Config field tests
# ---------------------------------------------------------------------------


class TestConfigBrowserBackend:
    """HydraConfig exposes browser_backend and lightpanda_url with env overrides."""

    def test_browser_backend_default_is_chromium(self):
        from hydra_aci.config import HydraConfig
        cfg = HydraConfig()
        assert cfg.browser_backend == "chromium"

    def test_browser_backend_env_override(self, monkeypatch):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "lightpanda")
        from hydra_aci.config import HydraConfig
        cfg = HydraConfig()
        assert cfg.browser_backend == "lightpanda"

    def test_lightpanda_url_default_is_none(self):
        from hydra_aci.config import HydraConfig
        cfg = HydraConfig()
        assert cfg.lightpanda_url is None

    def test_lightpanda_url_env_override(self, monkeypatch):
        monkeypatch.setenv("HYDRA_LIGHTPANDA_URL", "ws://localhost:9222")
        from hydra_aci.config import HydraConfig
        cfg = HydraConfig()
        assert cfg.lightpanda_url == "ws://localhost:9222"

    def test_browser_backend_env_chromium(self, monkeypatch):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "chromium")
        from hydra_aci.config import HydraConfig
        cfg = HydraConfig()
        assert cfg.browser_backend == "chromium"

    def test_browser_backend_env_cdp(self, monkeypatch):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "cdp")
        from hydra_aci.config import HydraConfig
        cfg = HydraConfig()
        assert cfg.browser_backend == "cdp"

    def test_browser_backend_env_browserbase(self, monkeypatch):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "browserbase")
        from hydra_aci.config import HydraConfig
        cfg = HydraConfig()
        assert cfg.browser_backend == "browserbase"


# ---------------------------------------------------------------------------
# Chromium default backend
# ---------------------------------------------------------------------------


class TestChromiumDefaultBackend:
    """Default backend launches a local Chromium — connect_over_cdp is never called."""

    @pytest.mark.asyncio
    async def test_chromium_default_calls_launch_not_cdp(self, monkeypatch):
        import hydra_aci.enclave as _enc_mod
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        assert config.browser_backend == "chromium"

        enclave = BrowserEnclave(config=config)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            page = await enclave.start()

        # connect_over_cdp must NOT have been called
        mock_pw.chromium.connect_over_cdp.assert_not_called()
        # is_cdp_connection should remain False
        assert enclave.is_cdp_connection is False
        assert page is not None

    @pytest.mark.asyncio
    async def test_chromium_backend_env_var_launches_locally(self, monkeypatch):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "chromium")
        import hydra_aci.enclave as _enc_mod
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            await enclave.start()

        mock_pw.chromium.connect_over_cdp.assert_not_called()
        assert enclave.is_cdp_connection is False


# ---------------------------------------------------------------------------
# Lightpanda backend
# ---------------------------------------------------------------------------


class TestLightpandaBackend:
    """browser_backend='lightpanda' + lightpanda_url -> connect_over_cdp."""

    @pytest.mark.asyncio
    async def test_lightpanda_calls_connect_over_cdp_with_configured_url(self, monkeypatch):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "lightpanda")
        monkeypatch.setenv("HYDRA_LIGHTPANDA_URL", "ws://localhost:9222")

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        assert config.browser_backend == "lightpanda"
        assert config.lightpanda_url == "ws://localhost:9222"

        enclave = BrowserEnclave(config=config)

        with _make_async_playwright_patcher(mock_pw):
            page = await enclave.start()

        mock_pw.chromium.connect_over_cdp.assert_awaited_once_with("ws://localhost:9222")
        assert enclave.is_cdp_connection is True
        assert page is not None

    @pytest.mark.asyncio
    async def test_lightpanda_missing_url_raises_value_error(
        self, monkeypatch
    ):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "lightpanda")
        monkeypatch.delenv("HYDRA_LIGHTPANDA_URL", raising=False)
        # Also ensure no cdp_endpoint in config
        monkeypatch.delenv("HYDRA_CDP_ENDPOINT", raising=False)
    
        import hydra_aci.enclave as _enc_mod
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: False)
    
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig
    
        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)
    
        config = HydraConfig()
        assert config.browser_backend == "lightpanda"
        assert config.lightpanda_url is None
    
        enclave = BrowserEnclave(config=config)
    
        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()), \
             pytest.raises(ValueError, match="browser_backend='lightpanda' requires a remote Linux host|config.lightpanda_url is not set"):
            await enclave.start()
        
        # connect_over_cdp must NOT have been called
        mock_pw.chromium.connect_over_cdp.assert_not_called()

    @pytest.mark.asyncio
    async def test_lightpanda_uses_cdp_url_constructor_arg_when_lightpanda_url_missing(
        self, monkeypatch
    ):
        """If browser_backend='lightpanda' but lightpanda_url is unset, the
        constructor-level cdp_url is used as the CDP target."""
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "lightpanda")
        monkeypatch.delenv("HYDRA_LIGHTPANDA_URL", raising=False)
        monkeypatch.delenv("HYDRA_CDP_ENDPOINT", raising=False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        # Pass cdp_url directly to the constructor — this should be used as the
        # lightpanda endpoint since lightpanda_url is not set in config.
        enclave = BrowserEnclave(config=config, cdp_url="ws://lp-host:9222")

        with _make_async_playwright_patcher(mock_pw):
            await enclave.start()

        mock_pw.chromium.connect_over_cdp.assert_awaited_once_with("ws://lp-host:9222")
        assert enclave.is_cdp_connection is True


# ---------------------------------------------------------------------------
# Generic CDP backend
# ---------------------------------------------------------------------------


class TestCdpBackend:
    """browser_backend='cdp' routes to connect_over_cdp."""

    @pytest.mark.asyncio
    async def test_cdp_backend_uses_cdp_endpoint(self, monkeypatch):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "cdp")
        monkeypatch.setenv("HYDRA_CDP_ENDPOINT", "ws://remote-cdp:9222")

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)

        with _make_async_playwright_patcher(mock_pw):
            page = await enclave.start()

        mock_pw.chromium.connect_over_cdp.assert_awaited_once_with("ws://remote-cdp:9222")
        assert enclave.is_cdp_connection is True
        assert page is not None

    @pytest.mark.asyncio
    async def test_cdp_backend_missing_url_falls_back_to_chromium(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("HYDRA_BROWSER_BACKEND", "cdp")
        monkeypatch.delenv("HYDRA_CDP_ENDPOINT", raising=False)

        import hydra_aci.enclave as _enc_mod
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig
        import logging

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()), \
             caplog.at_level(logging.WARNING, logger="hydra_aci.enclave"):
            await enclave.start()

        mock_pw.chromium.connect_over_cdp.assert_not_called()
        assert any("falling back" in rec.message.lower() for rec in caplog.records), (
            f"Expected fallback warning, got: {[r.message for r in caplog.records]}"
        )
        assert enclave.is_cdp_connection is False


# ---------------------------------------------------------------------------
# Legacy backward-compat: cdp_url constructor arg
# ---------------------------------------------------------------------------


class TestLegacyCdpUrlBackwardCompat:
    """Passing cdp_url to the constructor still routes to connect_over_cdp."""

    @pytest.mark.asyncio
    async def test_legacy_cdp_url_constructor_arg_connects_via_cdp(self, monkeypatch):
        monkeypatch.delenv("HYDRA_BROWSER_BACKEND", raising=False)
        monkeypatch.delenv("HYDRA_CDP_ENDPOINT", raising=False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        # Default browser_backend is "chromium", but cdp_url kwarg overrides.
        enclave = BrowserEnclave(config=config, cdp_url="ws://legacy:9222")

        with _make_async_playwright_patcher(mock_pw):
            page = await enclave.start()

        mock_pw.chromium.connect_over_cdp.assert_awaited_once_with("ws://legacy:9222")
        assert enclave.is_cdp_connection is True
        assert page is not None


# ---------------------------------------------------------------------------
# Legacy config.engine == "lightpanda" (old config path — backward compat)
# ---------------------------------------------------------------------------


class TestLegacyEngineFieldLightpanda:
    """config.engine='lightpanda' with no cdp_endpoint falls back safely to Chromium."""

    @pytest.mark.asyncio
    async def test_legacy_engine_lightpanda_no_endpoint_falls_back(
        self, monkeypatch, caplog
    ):
        """config.engine='lightpanda' with no CDP URL must fall back without crashing."""
        monkeypatch.delenv("HYDRA_BROWSER_BACKEND", raising=False)
        monkeypatch.delenv("HYDRA_CDP_ENDPOINT", raising=False)
        monkeypatch.delenv("HYDRA_LIGHTPANDA_URL", raising=False)

        import hydra_aci.enclave as _enc_mod
        monkeypatch.setattr(_enc_mod, "_is_in_container", lambda: False)

        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig
        import logging

        captured_args: list = []
        cdp_browser, _, _ = _make_cdp_browser_stub()
        mock_pw = _make_playwright_stub(captured_args, cdp_browser=cdp_browser)

        config = HydraConfig()
        config.engine = "lightpanda"  # old-style direct assignment

        enclave = BrowserEnclave(config=config)

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()), \
             caplog.at_level(logging.DEBUG, logger="hydra_aci.enclave"):
            await enclave.start()

        # Should not call connect_over_cdp; should fall through to chromium launch.
        mock_pw.chromium.connect_over_cdp.assert_not_called()
        assert enclave.is_cdp_connection is False


# ---------------------------------------------------------------------------
# _connect_cdp internal method
# ---------------------------------------------------------------------------


class TestConnectCdpHelper:
    """BrowserEnclave._connect_cdp sets is_cdp_connection and returns a Page."""

    @pytest.mark.asyncio
    async def test_connect_cdp_sets_is_cdp_connection(self):
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        cdp_browser, mock_context, mock_page = _make_cdp_browser_stub()

        mock_pw = MagicMock()
        mock_pw.chromium.connect_over_cdp = AsyncMock(return_value=cdp_browser)

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)
        enclave.playwright = mock_pw

        page = await enclave._connect_cdp("ws://test:9222")

        assert enclave.is_cdp_connection is True
        assert page is mock_page
        mock_pw.chromium.connect_over_cdp.assert_awaited_once_with("ws://test:9222")

    @pytest.mark.asyncio
    async def test_connect_cdp_creates_new_context_when_none_exist(self):
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        new_page = MagicMock()
        new_context = MagicMock()
        new_context.new_page = AsyncMock(return_value=new_page)

        cdp_browser = MagicMock()
        cdp_browser.contexts = []  # no existing contexts
        cdp_browser.new_context = AsyncMock(return_value=new_context)

        mock_pw = MagicMock()
        mock_pw.chromium.connect_over_cdp = AsyncMock(return_value=cdp_browser)

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)
        enclave.playwright = mock_pw

        page = await enclave._connect_cdp("ws://test:9222")

        cdp_browser.new_context.assert_awaited_once()
        new_context.new_page.assert_awaited_once()
        assert page is new_page

    @pytest.mark.asyncio
    async def test_connect_cdp_raises_on_connection_error(self):
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        mock_pw = MagicMock()
        mock_pw.chromium.connect_over_cdp = AsyncMock(
            side_effect=ConnectionError("CDP refused")
        )

        config = HydraConfig()
        enclave = BrowserEnclave(config=config)
        enclave.playwright = mock_pw

        with pytest.raises(ConnectionError, match="CDP refused"):
            await enclave._connect_cdp("ws://bad-host:9222")
