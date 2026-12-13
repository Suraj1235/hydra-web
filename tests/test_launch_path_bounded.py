"""The launch path's enhancement awaits must be bounded AND fail-soft.

P6 named these as still-unbounded after f8b55c9: `_configure_tls`,
`add_init_script` (x4+), `_connect_cdp`. Their internal ceilings can SUM past any
single bound, which is mechanically how live board C15 accumulated ~600s inside mount
and reported steps=0.

Two distinct properties are required, and they are not the same thing:

  BOUNDED  -- a HANG cannot consume the mount budget. `_configure_tls` already has an
              internal try/except, but that catches exceptions, not hangs.
  FAIL-SOFT -- these are stealth/TLS ENHANCEMENTS, not load-bearing. A failed init
              script must leave a working browser, not kill the mount. The
              STEALTH_EVASION_JS block in the same function already behaves this way
              ("base scripts only"); the others did not, so one wedged enhancement
              could fail an otherwise-healthy mount.
"""
from __future__ import annotations

import asyncio

import pytest

import hydra_aci.enclave as enclave_module
from hydra_aci.config import HydraConfig
from hydra_aci.enclave import BrowserEnclave


class _HangingContext:
    def __init__(self):
        self.calls = 0

    async def add_init_script(self, script):
        self.calls += 1
        await asyncio.sleep(3600)


class _RaisingContext:
    def __init__(self):
        self.calls = 0

    async def add_init_script(self, script):
        self.calls += 1
        raise RuntimeError("context is wedged")


@pytest.mark.asyncio
async def test_hanging_init_script_does_not_hang_or_fail_the_launch(monkeypatch):
    monkeypatch.setenv("HYDRA_BROWSER_LAUNCH_TIMEOUT", "0.3")
    enclave = BrowserEnclave(config=HydraConfig())
    ctx = _HangingContext()
    enclave.context = ctx
    # Must RETURN (bounded), not raise, and not hang.
    await asyncio.wait_for(enclave._inject_stealth_scripts("en-US"), timeout=10.0)
    assert ctx.calls >= 1, "no init script was attempted"


@pytest.mark.asyncio
async def test_raising_init_script_does_not_fail_the_launch():
    enclave = BrowserEnclave(config=HydraConfig())
    ctx = _RaisingContext()
    enclave.context = ctx
    await enclave._inject_stealth_scripts("en-US")   # must not raise
    assert ctx.calls >= 1


@pytest.mark.asyncio
async def test_hanging_configure_tls_is_bounded(monkeypatch):
    monkeypatch.setenv("HYDRA_BROWSER_LAUNCH_TIMEOUT", "0.3")
    cfg = HydraConfig()
    object.__setattr__(cfg, "tls_ja4_fingerprint", "t13d1516h2_8daaf6152771_b186095e22b6")
    enclave = BrowserEnclave(config=cfg)

    class _Ctx:
        async def new_cdp_session(self, *a, **kw):
            await asyncio.sleep(3600)
        pages = []

    await asyncio.wait_for(enclave._configure_tls_bounded(_Ctx()), timeout=10.0)


# ---------------------------------------------------------------------------
# _connect_cdp: the remaining unbounded launch path (P6's third item)
# ---------------------------------------------------------------------------


class _HangingPlaywright:
    """playwright.chromium.connect_over_cdp() never returns."""

    def __init__(self):
        self.attempts = 0
        outer = self

        class _Chromium:
            async def connect_over_cdp(self, url):
                outer.attempts += 1
                await asyncio.sleep(3600)

        self.chromium = _Chromium()


@pytest.mark.asyncio
async def test_hanging_cdp_connect_is_bounded_and_raises_clearly(monkeypatch):
    """`_connect_cdp` awaited connect_over_cdp -- a REMOTE WebSocket connect, the most
    hang-prone call in the whole launch path -- plus new_context()/new_page(), all
    unbounded. It is the third thing P6 named and the one I wrongly claimed was already
    closed.

    All three call sites (browserbase 719, lightpanda 744, cdp 763) are TERMINAL --
    `return await self._connect_cdp(...)` with no fallback after them -- so a timeout
    must raise a clear, actionable error rather than degrade silently. The mount
    watchdog would eventually catch the hang at 240s, but failing at the right layer
    gives an error that names the endpoint and the knob."""
    monkeypatch.setenv("HYDRA_BROWSER_LAUNCH_TIMEOUT", "0.3")
    enclave = BrowserEnclave(config=HydraConfig())
    pw = _HangingPlaywright()
    enclave.playwright = pw

    with pytest.raises(RuntimeError) as exc:
        await asyncio.wait_for(
            enclave._connect_cdp("ws://127.0.0.1:9222/devtools/browser/x"), timeout=10.0
        )

    assert pw.attempts == 1, "the CDP connect was never attempted"
    msg = str(exc.value).lower()
    assert "cdp" in msg and ("timed out" in msg or "bound" in msg), msg
    assert "ws://127.0.0.1:9222" in str(exc.value), "the endpoint must be named"


# ---------------------------------------------------------------------------
# The patchright driver swap -- now the DEFAULT path -- was unbounded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patchright_driver_swap_is_bounded(monkeypatch):
    """The patchright swap awaits `playwright.stop()` then patchright's `start()`,
    both unbounded. It is the most-travelled path in the codebase now: scoping the
    harness's blanket stealth_mode made patchright the DEFAULT engine, so every
    ordinary browser mount runs this swap.

    The block is already exception-SOFT (`except Exception` -> falls back to chromium)
    but a HANG is not an exception, so a wedged driver stop/start had nothing cutting
    it. Bounding it means the timeout surfaces as an exception the EXISTING fallback
    already handles -- degrade to chromium rather than invent a second mechanism."""
    monkeypatch.setenv("HYDRA_BROWSER_LAUNCH_TIMEOUT", "0.3")
    enclave = BrowserEnclave(config=HydraConfig())

    class _HangingDriver:
        async def stop(self):
            await asyncio.sleep(3600)

    class _UnusedPatchrightStarter:
        async def start(self):
            raise AssertionError("patchright start must not run while vanilla stop is hanging")

    enclave.playwright = _HangingDriver()

    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await asyncio.wait_for(
            enclave._start_patchright_driver(lambda: _UnusedPatchrightStarter()),
            timeout=10.0,
        )


@pytest.mark.asyncio
async def test_patchright_import_race_degrades_to_vanilla_chromium(monkeypatch):
    """Losing the optional package after detection must not destroy the live driver."""
    monkeypatch.setenv("HYDRA_AUTHORIZED_USE", "1")
    monkeypatch.setattr(enclave_module, "_stealth_backend_available", lambda _name: True)

    def _missing_patchright():
        raise ModuleNotFoundError("patchright disappeared after availability detection")

    monkeypatch.setattr(enclave_module, "_load_patchright_starter", _missing_patchright)

    class _Page:
        pass

    page = _Page()

    class _Context:
        async def new_page(self):
            return page

    context = _Context()

    class _Browser:
        async def new_context(self, **_kwargs):
            return context

    class _Chromium:
        launches = 0

        async def launch(self, **_kwargs):
            self.launches += 1
            return _Browser()

    class _VanillaPlaywright:
        def __init__(self):
            self.chromium = _Chromium()
            self.stop_calls = 0

        async def stop(self):
            self.stop_calls += 1

    vanilla = _VanillaPlaywright()

    async def _start_vanilla(_starter):
        return vanilla

    async def _noop(_self, *_args, **_kwargs):
        return None

    monkeypatch.setattr(
        BrowserEnclave,
        "_start_playwright_driver_with_retry",
        staticmethod(_start_vanilla),
    )
    monkeypatch.setattr(BrowserEnclave, "_configure_tls_bounded", _noop)
    monkeypatch.setattr(BrowserEnclave, "_inject_stealth_scripts", _noop)

    enclave = BrowserEnclave(config=HydraConfig(browser_backend="patchright"))

    assert await enclave.start() is page
    assert vanilla.chromium.launches == 1
    assert vanilla.stop_calls == 0
