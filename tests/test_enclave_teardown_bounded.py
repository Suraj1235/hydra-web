"""Browser lifecycle robustness (live-board root cause): a browser launch and
each teardown close must be BOUNDED, so a stuck launch / hanging close cannot
hang the whole mount (the board's C24/C10/C25 ``browser=False`` 600s+ timeouts)
or leak an un-reaped browser subprocess (the leak that exhausts resources and
makes the NEXT mount's launch hang -- the board-tail contention). C24 mounts +
drives fine in isolation; only a long multi-mount run degrades it, which is the
leak/bounding signature, not a per-class mount defect."""
import asyncio

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.enclave import (
    BrowserEnclave,
    _browser_close_timeout,
    _browser_launch_timeout,
)


def test_launch_and_close_timeout_env_overrides(monkeypatch):
    monkeypatch.setenv("HYDRA_BROWSER_LAUNCH_TIMEOUT", "42")
    monkeypatch.setenv("HYDRA_BROWSER_CLOSE_TIMEOUT", "7")
    assert _browser_launch_timeout() == 42.0
    assert _browser_close_timeout() == 7.0
    monkeypatch.delenv("HYDRA_BROWSER_LAUNCH_TIMEOUT")
    monkeypatch.delenv("HYDRA_BROWSER_CLOSE_TIMEOUT")
    # 60.0, not 90.0: this function used to carry its OWN default of 90 while
    # config.browser_launch_timeout_seconds declared 60 for the same conceptual
    # ceiling -- both read in enclave.py, so the bound was 60 in one place and 90 in
    # another and the documented knob did not affect this function at all. Unified on
    # the DECLARED value. Still comfortably above a cold start (measured: camoufox
    # 17.0s, patchright 2.3s) and it satisfies the 40 < t < 300 ceiling test below.
    assert _browser_launch_timeout() == 60.0
    assert _browser_close_timeout() == 15.0


def test_launch_timeout_is_a_hard_ceiling_not_infinite():
    # A cold camoufox start is ~40s; the ceiling must exceed that but stay far
    # under a caller's 600s+ run budget so a stuck launch fails fast.
    assert 40.0 < _browser_launch_timeout() < 300.0


class _HangingResource:
    """A browser/context/camoufox/playwright stand-in whose every close-path
    coroutine hangs forever -- models a wedged Playwright/camoufox teardown."""

    async def close(self):
        await asyncio.sleep(3600)

    async def stop(self):
        await asyncio.sleep(3600)

    async def __aexit__(self, *exc):
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_close_is_bounded_when_every_teardown_step_hangs(monkeypatch):
    monkeypatch.setenv("HYDRA_BROWSER_CLOSE_TIMEOUT", "0.3")
    enclave = BrowserEnclave(config=HydraConfig())
    enclave.context = _HangingResource()
    enclave._camoufox_cm = _HangingResource()
    enclave.playwright = _HangingResource()
    enclave.browser = None
    enclave._cdp_session = None

    # Despite three hanging closes, teardown must COMPLETE (bounded), well under
    # the 3600s hangs -- prior to the fix this awaited the first close forever.
    await asyncio.wait_for(enclave.close(), timeout=5.0)
    # the camoufox context manager is cleared even though its __aexit__ hung, so
    # a subsequent mount does not see a stale handle.
    assert enclave._camoufox_cm is None


class _HangingCdpSession:
    async def detach(self):
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_close_bounds_a_hanging_cdp_detach(monkeypatch):
    """Residual mount-hang: cdp_session.detach() in close() was the one teardown
    step NOT wrapped in a timeout -- a wedged CDP session would hang teardown and
    re-leak the browser the bounding was meant to reap. It must now be bounded
    like every other close."""
    monkeypatch.setenv("HYDRA_BROWSER_CLOSE_TIMEOUT", "0.3")
    enclave = BrowserEnclave(config=HydraConfig())
    enclave._cdp_session = _HangingCdpSession()
    enclave.context = None
    enclave._camoufox_cm = None
    enclave.browser = None
    enclave.playwright = None

    await asyncio.wait_for(enclave.close(), timeout=5.0)  # would hang forever pre-fix
    assert enclave._cdp_session is None


# ---------------------------------------------------------------------------
# A CANCELLED close must still reap the browser (live board C15 root cause)
# ---------------------------------------------------------------------------


class _HangingEnclave:
    """An enclave whose close() never returns -- the wedged-teardown case."""

    def __init__(self):
        self.playwright = _RecordingPlaywright()
        self.browser = object()
        self.close_started = False

    async def close(self):
        self.close_started = True
        await asyncio.sleep(3600)


class _RecordingPlaywright:
    def __init__(self):
        self.stopped = False

    async def stop(self):
        self.stopped = True


@pytest.mark.asyncio
async def test_cancelled_enclave_close_still_reaps_the_driver_process():
    """`_close_session_record` bounds `enclave.close()` (good), but on timeout it
    only CANCELLED the task and logged a warning -- and a cancelled close leaves the
    Playwright driver subprocess, and every browser it spawned, alive.

    Live evidence (board chunk 7): C11 ended `pending_human` after 7 steps, then C15
    -- a 3-step/194s genuine pass on the baseline board -- HARD TIMED OUT at 598s
    with `steps=0`, i.e. it never got past mount. Same process, consecutive classes:
    the previous class's un-reaped browser starved the next launch. Bounding the wait
    without guaranteeing release only converts a hang into a leak.

    So after cancelling, the driver must be force-stopped."""
    from hydra_aci.kernel import OrchestrationKernel

    kernel = OrchestrationKernel(config=HydraConfig(), cleanup_timeout=0.05)
    enclave = _HangingEnclave()
    session = {"enclave": enclave}
    kernel.sessions["s-wedged"] = session

    await kernel.delete_session("s-wedged")

    assert enclave.close_started, "close() was never attempted"
    assert enclave.playwright.stopped, (
        "the wedged close was cancelled but the Playwright driver was never "
        "force-stopped -- the browser subprocess leaks into the next mount"
    )
    assert "s-wedged" not in kernel.sessions, "session record survived deletion"


# ---------------------------------------------------------------------------
# The CHROMIUM path's new_context/new_page were never bounded (P6)
# ---------------------------------------------------------------------------


class _HangingBrowser:
    """A launched browser whose new_context() never returns."""

    def __init__(self):
        self.calls = 0

    async def new_context(self, **kw):
        self.calls += 1
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_chromium_new_context_is_bounded(monkeypatch):
    """`f8b55c9` bounded new_context()/new_page() on the CAMOUFOX branch only --
    precisely because they were observed to hang under resource exhaustion. The
    chromium branch (enclave.py ~866/906) kept awaiting them unbounded, and
    `enclave.start()` itself is awaited unbounded by the kernel (kernel.py:635), so
    nothing above caught it either.

    That path is now the DEFAULT: scoping the harness's blanket stealth_mode moved
    non-hostile mounts onto patchright (a patched Chromium), so every ordinary browser
    mount now takes the unbounded route. A hang there is the "mount takes forever"
    class with no ceiling at all."""
    monkeypatch.setenv("HYDRA_BROWSER_LAUNCH_TIMEOUT", "0.3")
    enclave = BrowserEnclave(config=HydraConfig())
    browser = _HangingBrowser()
    enclave.browser = browser

    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await asyncio.wait_for(
            enclave._open_context_bounded({"accept_downloads": True}), timeout=5.0
        )
    assert browser.calls == 1, "new_context was never attempted"
