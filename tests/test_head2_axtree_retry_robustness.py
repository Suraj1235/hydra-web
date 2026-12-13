"""Regression tests for Head 2's AXTree-read retry + observability hardening.

Root cause (see hydra_aci/heads/head2_compiler.py `AXTreeCompiler.compile_tree`):
a single failed/timed-out CDP `Accessibility.getFullAXTree` read used to fall
straight to the empty stub tree (`{"role": "Root", "name": "Fallback Page",
"children": []}`), silently producing a ZERO-tool mount (no `input_*`/
`click_*` capabilities) on nothing more than one slow/flaky CDP round-trip.

These tests verify:
  1. A single transient CDP failure is retried once (after a load-state
     settle wait) with a longer timeout, and a retry that succeeds is used
     instead of falling back to the stub.
  2. A CDP *timeout* (not just an exception) is retried the same way, with
     the retry's timeout longer than the primary attempt's.
  3. When both the primary attempt and the retry fail, the stub is still
     returned (never raises) but a WARNING is logged making the zero-tool
     mount observable instead of silent.
"""

import asyncio
import logging

import pytest

from hydra_aci.heads.head2_compiler import AXTreeCompiler


class _FakeConfig:
    def __init__(self, api_timeout: float):
        self.api_timeout = api_timeout


class _FlakyThenOkPage:
    """No `accessibility`/`locator` attrs, so compile_tree falls straight to
    the CDP path. `new_cdp_session` raises a plain exception `fail_times`
    times before succeeding."""

    def __init__(self, fail_times: int, ax_tree: dict):
        self._fail_times = fail_times
        self._ax_tree = ax_tree
        self.attempts = 0
        self.load_state_calls: list[str] = []

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise RuntimeError("CDP session flake")
        return self

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            return self._ax_tree
        return {}

    async def detach(self):
        pass

    async def wait_for_load_state(self, state):
        self.load_state_calls.append(state)


class _TimeoutThenOkPage:
    """First `Accessibility.getFullAXTree` read sleeps past the tiny primary
    timeout (so `asyncio.wait_for` raises `TimeoutError`); the retry read
    returns immediately, well within the (longer) retry timeout."""

    def __init__(self):
        self.attempts = 0
        self.load_state_calls: list[str] = []

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        return self

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            self.attempts += 1
            if self.attempts == 1:
                await asyncio.sleep(0.2)
                return {"nodes": []}
            return {
                "nodes": [
                    {
                        "nodeId": "1",
                        "role": {"value": "RootWebArea"},
                        "name": {"value": "OK"},
                        "childIds": [],
                    }
                ]
            }
        return {}

    async def detach(self):
        pass

    async def wait_for_load_state(self, state):
        self.load_state_calls.append(state)


class _AlwaysFailsPage:
    """CDP never succeeds; used to confirm the double-failure stub fallback
    stays observable (WARNING log) rather than silent."""

    def __init__(self):
        self.attempts = 0
        self.load_state_calls: list[str] = []

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        self.attempts += 1
        raise RuntimeError("CDP permanently broken")

    async def wait_for_load_state(self, state):
        self.load_state_calls.append(state)


@pytest.mark.asyncio
async def test_compile_tree_retries_transient_cdp_failure_and_succeeds():
    ax_tree = {
        "nodes": [
            {
                "nodeId": "1",
                "role": {"value": "RootWebArea"},
                "name": {"value": "Retried Root"},
                "childIds": [],
            }
        ]
    }
    page = _FlakyThenOkPage(fail_times=1, ax_tree=ax_tree)
    compiler = AXTreeCompiler()

    result = await compiler.compile_tree(page)

    assert result["simplified"]["name"] == "Retried Root"
    # Exactly one failed attempt + one successful retry -- not more, not less.
    assert page.attempts == 2
    # The retry path must have tried to let the page settle first.
    assert page.load_state_calls == ["networkidle"]


@pytest.mark.asyncio
async def test_compile_tree_retries_after_cdp_timeout_with_longer_timeout():
    page = _TimeoutThenOkPage()
    compiler = AXTreeCompiler(config=_FakeConfig(api_timeout=0.05))

    result = await compiler.compile_tree(page)

    assert result["simplified"]["name"] == "OK"
    assert page.attempts == 2
    assert page.load_state_calls == ["networkidle"]


@pytest.mark.asyncio
async def test_compile_tree_falls_back_to_observable_stub_after_retry_exhausted(caplog):
    page = _AlwaysFailsPage()
    compiler = AXTreeCompiler()

    with caplog.at_level(logging.WARNING, logger="hydra_aci.heads.head2"):
        result = await compiler.compile_tree(page)

    # Still returns the expected stub shape -- never raises.
    assert result["simplified"] == {
        "role": "Root",
        "name": "Fallback Page",
        "children": [],
    }
    # Exactly the primary attempt + one retry, then give up (bounded).
    assert page.attempts == 2
    assert page.load_state_calls == ["networkidle"]

    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "EMPTY stub tree" in message and "direct-DOM fallback" in message
        for message in warnings
    ), f"expected an observable AXTree-failure recovery WARNING, got: {warnings!r}"


class _HangingAriaLocator:
    async def aria_snapshot(self):
        await asyncio.sleep(3600)  # models a wedged Playwright node-driver read


class _HangingAriaPage(_AlwaysFailsPage):
    """body.aria_snapshot() hangs forever AND CDP always fails -- so compile_tree
    must BOUND the aria_snapshot, fall through to CDP, and reach the stub without
    ever hanging (the residual mount-hang: aria_snapshot was the AXTree path
    actually used on modern Playwright and was not wrapped in asyncio.wait_for)."""

    def locator(self, selector):
        return _HangingAriaLocator()


@pytest.mark.asyncio
async def test_compile_tree_bounds_a_hanging_aria_snapshot():
    compiler = AXTreeCompiler(config=_FakeConfig(api_timeout=0.05))
    page = _HangingAriaPage()
    # aria_snapshot hangs 3600s; compile_tree must still COMPLETE (bounded by the
    # AXTree deadline), degrading to CDP -> stub. Pre-fix this hung forever.
    result = await asyncio.wait_for(compiler.compile_tree(page), timeout=5.0)
    assert isinstance(result, dict) and "simplified" in result
