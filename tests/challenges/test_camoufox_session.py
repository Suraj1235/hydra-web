from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.enclave import BrowserEnclave


@pytest.mark.asyncio
async def test_camoufox_receives_and_records_the_session_proxy() -> None:
    captured: dict = {}
    page = SimpleNamespace()
    context = SimpleNamespace(new_page=AsyncMock(return_value=page))
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context))

    class FakeCamoufox:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return browser

        async def __aexit__(self, *_args):
            return None

    camoufox_package = ModuleType("camoufox")
    camoufox_async = ModuleType("camoufox.async_api")
    camoufox_async.AsyncCamoufox = FakeCamoufox
    playwright = SimpleNamespace()
    playwright_starter = SimpleNamespace(start=AsyncMock(return_value=playwright))
    proxy = {
        "server": "http://proxy.test:8080",
        "username": "user",
        "password": "pass",
    }
    config = HydraConfig(browser_backend="camoufox")
    enclave = BrowserEnclave(config=config)

    with (
        patch("playwright.async_api.async_playwright", return_value=playwright_starter),
        patch("hydra_aci.enclave._stealth_backend_available", return_value=True),
        patch("hydra_aci.authorization.is_authorized", return_value=True),
        patch("hydra_aci.authorization.audit_capability_use"),
        patch.dict(
            sys.modules,
            {"camoufox": camoufox_package, "camoufox.async_api": camoufox_async},
        ),
    ):
        result = await enclave.start(proxy=proxy)

    assert result is page
    assert captured["proxy"] == proxy
    assert captured["geoip"] is True
    assert captured["humanize"] is True
    assert "disable_coop" not in captured
    assert enclave.active_proxy == proxy
