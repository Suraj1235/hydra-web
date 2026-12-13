"""A transient Playwright driver-start failure must not zero a whole run.

`BrowserEnclave.start()` did `self.playwright = await async_playwright().start()` with
no guard at all. When the node driver fails to come up, that raises and the entire mount
dies -- the run reports steps=0, trace=[], and every scrap of progress is lost.

Live evidence, board5 (keyless): `Connection.init: Connection closed while reading from
the driver` -- a Playwright START-UP failure, raised from
playwright/_impl/_connection.py, not from Hydra -- zeroed **11 consecutive classes**
(C16 C17a C17b C17d C18 C19 C20 C22 C23 C24 C25). It recurred on C25 inside a 4-class
tail batch. Yet C23/C24/C19/C25 all pass when run individually, and C25 later passed
with 6 steps.

Three root-cause hypotheses were measured and disproved: heavy-class resource
exhaustion (the Kimi board ran C10+C11 back to back with zero deaths), driver-process
leak (6 sequential real launches, node.exe stayed at 0 throughout), and anti-bot-block
poisoning (C18 blocked, driver healthy afterwards). It does not reproduce on demand.

So this fixes the SYMPTOM deliberately: the failure is transient and a fresh
`async_playwright()` instance recovers it. One bounded retry, never silent -- a
persistent failure must still raise with the original error, because a browser that
genuinely cannot start is not something to paper over.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.enclave import BrowserEnclave


class _FakeDriver:
    def __init__(self, tag="ok"):
        self.tag = tag


class _Starter:
    """Stands in for `async_playwright()` -- fails `fail_times` then succeeds."""

    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.attempts = 0

    def __call__(self):
        return self

    async def start(self):
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise Exception("Connection.init: Connection closed while reading from the driver")
        return _FakeDriver()


def _enclave():
    return BrowserEnclave.__new__(BrowserEnclave)


def test_a_transient_start_failure_is_retried():
    starter = _Starter(fail_times=1)
    drv = asyncio.run(_enclave()._start_playwright_driver_with_retry(starter))
    assert isinstance(drv, _FakeDriver)
    assert starter.attempts == 2, (
        f"expected one retry after a transient driver-start failure, got {starter.attempts}"
    )


def test_a_persistent_failure_still_raises_the_original_error():
    """A browser that genuinely cannot start must not be papered over."""
    starter = _Starter(fail_times=99)
    with pytest.raises(Exception) as excinfo:
        asyncio.run(_enclave()._start_playwright_driver_with_retry(starter))
    assert "Connection closed while reading from the driver" in str(excinfo.value)


def test_a_healthy_start_is_not_retried():
    """No extra driver process, no added latency, on the normal path."""
    starter = _Starter(fail_times=0)
    asyncio.run(_enclave()._start_playwright_driver_with_retry(starter))
    assert starter.attempts == 1


def test_the_retry_is_bounded():
    """Two attempts, not an unbounded loop that could hang a board."""
    starter = _Starter(fail_times=99)
    with pytest.raises(Exception):
        asyncio.run(_enclave()._start_playwright_driver_with_retry(starter))
    assert starter.attempts == 2, f"expected exactly 2 attempts, got {starter.attempts}"
