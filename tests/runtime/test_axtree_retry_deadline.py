"""Task 0 regression: ``AXTreeCompiler.compile_tree``'s CDP-read retry
sequence obeys ONE explicit total deadline -- not the sum of four
independently-defaulted timeouts (primary read, two settle-wait fallbacks,
retry read) -- even on a page whose CDP read AND wait_for_load_state calls
all hang/timeout.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from hydra_aci.heads.head2_compiler import AXTreeCompiler


class _FakeConfig:
    def __init__(self, api_timeout: float, ax_total_deadline_seconds: float | None = None):
        self.api_timeout = api_timeout
        if ax_total_deadline_seconds is not None:
            self.ax_total_deadline_seconds = ax_total_deadline_seconds


class _PermanentlyBusyPage:
    """No `accessibility`/`aria_snapshot`, so compile_tree goes straight to
    the CDP path. Every CDP read AND every wait_for_load_state call sleeps
    far longer than any single configured timeout -- a permanently busy
    page. Only the compiler's own `asyncio.wait_for` wrapping (driven off
    ONE total deadline) can bound the overall wall-clock time."""

    def __init__(self, hang_seconds: float):
        self._hang_seconds = hang_seconds
        self.cdp_reads = 0
        self.load_state_calls = 0

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        return self

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            self.cdp_reads += 1
            await asyncio.sleep(self._hang_seconds)
            return {"nodes": []}
        return {}

    async def detach(self):
        pass

    async def wait_for_load_state(self, state):
        self.load_state_calls += 1
        await asyncio.sleep(self._hang_seconds)


@pytest.mark.asyncio
async def test_total_wall_clock_time_is_bounded_by_one_explicit_deadline():
    # Each individual hang (5s) would, if independently timed out against
    # api_timeout(1s)*[primary, retry=2x] plus two settle waits with no
    # shared budget, sum to well over 10s. The explicit total deadline (2s)
    # must cap the WHOLE sequence instead.
    page = _PermanentlyBusyPage(hang_seconds=5.0)
    compiler = AXTreeCompiler(
        config=_FakeConfig(api_timeout=1.0, ax_total_deadline_seconds=2.0)
    )

    start = time.monotonic()
    result = await asyncio.wait_for(compiler.compile_tree(page), timeout=6.0)
    elapsed = time.monotonic() - start

    assert elapsed < 3.0, (
        f"compile_tree took {elapsed:.2f}s -- exceeded its one explicit "
        f"total deadline (2.0s) plus reasonable scheduling slack"
    )
    # Degrades to the stub tree -- never raises, never hangs past the
    # deadline.
    assert result["simplified"] == {
        "role": "Root",
        "name": "Fallback Page",
        "children": [],
    }


@pytest.mark.asyncio
async def test_deadline_already_exhausted_skips_straight_to_stub_without_reading():
    """When the configured total deadline is effectively zero, compile_tree
    must not even attempt the primary CDP read -- proving the deadline is
    checked BEFORE each step, not merely used as a per-call timeout value."""
    page = _PermanentlyBusyPage(hang_seconds=5.0)
    compiler = AXTreeCompiler(
        config=_FakeConfig(api_timeout=1.0, ax_total_deadline_seconds=0.0)
    )

    start = time.monotonic()
    result = await asyncio.wait_for(compiler.compile_tree(page), timeout=2.0)
    elapsed = time.monotonic() - start

    assert elapsed < 1.0
    assert page.cdp_reads == 0, "no CDP read should be attempted once the deadline is already exhausted"
    assert result["simplified"] == {
        "role": "Root",
        "name": "Fallback Page",
        "children": [],
    }


@pytest.mark.asyncio
async def test_default_total_deadline_is_a_bounded_multiple_of_api_timeout():
    """With no explicit ax_total_deadline_seconds override, the default must
    still be a single bounded value (not unbounded, not the naive sum of
    four independently-defaulted timeouts left unbounded)."""
    page = _PermanentlyBusyPage(hang_seconds=5.0)
    compiler = AXTreeCompiler(config=_FakeConfig(api_timeout=0.2))

    start = time.monotonic()
    result = await asyncio.wait_for(compiler.compile_tree(page), timeout=6.0)
    elapsed = time.monotonic() - start

    # Default deadline documented as api_timeout * 4 == 0.8s; allow generous
    # scheduling slack without allowing the old "sum of 4 independent
    # timeouts against a 5s hang" unbounded behavior back in.
    assert elapsed < 3.0
    assert result["simplified"] == {
        "role": "Root",
        "name": "Fallback Page",
        "children": [],
    }
