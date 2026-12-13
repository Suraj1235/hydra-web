"""An outer mount() watchdog: a hang ANYWHERE inside mount must be bounded.

f8b55c9 bounded the camoufox launch and the teardown closes and said so explicitly:
"an outer mount() watchdog remains a reasonable future belt-and-suspenders (deferred,
not built speculatively)". The evidence it was waiting for now exists.

LIVE: board chunk 7's C15 -- a 3-step/194s genuine pass on the baseline -- HARD TIMED
OUT at 598s reporting steps=0, i.e. it never got past mount. Neither existing bound
reaches that: the per-step watchdog (_agent_step_timeout) wraps only a call_tool
await inside the loop, and wall_budget_seconds is checked BETWEEN turns, so a mount
that never returns is reached by neither. Several awaits inside the launch path are
also still unbounded individually (_connect_cdp, _configure_tls, add_init_script), so
their internal ceilings can sum past any one bound.

A tripped watchdog raises BrowserNavigationError, which run() already classifies into
a typed blocked result via _browser_nav_error_run_result -- so callers get a typed
failure with partial context, never a bare hang or a crash.
"""
from __future__ import annotations

import asyncio
import importlib

import pytest

from hydra_aci.action_executor import BrowserNavigationError
from hydra_aci.config import HydraConfig
from hydra_aci.sdk import HydraSDK


def _orch(sdk):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(sdk)


def test_mount_timeout_is_a_declared_env_overridable_knob(monkeypatch):
    assert hasattr(HydraConfig(), "mount_timeout_seconds")
    monkeypatch.setenv("HYDRA_MOUNT_TIMEOUT", "33")
    assert HydraConfig().mount_timeout_seconds == 33.0


@pytest.mark.asyncio
async def test_a_hanging_mount_is_bounded_and_typed():
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "mount_timeout_seconds", 0.3)
    orch = _orch(sdk)

    entered = {"n": 0}

    async def never_returns(*a, **kw):
        entered["n"] += 1
        await asyncio.sleep(3600)

    orch._mount_impl = never_returns

    with pytest.raises(BrowserNavigationError) as exc:
        await asyncio.wait_for(orch.mount("https://example.test"), timeout=10.0)

    assert entered["n"] == 1, "the mount implementation was never entered"
    detail = str(exc.value).lower()
    assert "mount" in detail and ("timed out" in detail or "watchdog" in detail), detail


@pytest.mark.asyncio
async def test_watchdog_disabled_by_zero_preserves_unbounded_behaviour():
    """0 must restore the old unbounded await, so an operator can opt out."""
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "mount_timeout_seconds", 0.0)
    orch = _orch(sdk)

    async def quick(*a, **kw):
        return {"session_id": "s1", "tools": []}

    orch._mount_impl = quick
    result = await orch.mount("https://example.test")
    assert result["session_id"] == "s1"
