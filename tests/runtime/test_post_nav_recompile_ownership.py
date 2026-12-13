"""P1: exactly ONE post-navigation recompile per click.

`_execute_registry_entry` recompiles (settle=False) after a successful
click/type/id_click, and the agent loop then recompiles again (settle=True) in its
nav block. So a single click paid for TWO full `compile_tree` runs in series (each
bounded at 60s) -- a measured contributor to the live board's 87-103s/step heavy
tail (C10: 4 steps / 349.6s; C12: 1 step / 102.9s; median 36.8s/step).

The loop claims ownership via `session["_loop_owns_post_nav_recompile"]`, so the
inner recompile stands down. The direct `execute()` / MCP path never sets the flag
and must keep recompiling, or a click there leaves a stale tool menu (a real prior
C24 root cause).
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import hydra_aci.sdk as sdk_mod
from hydra_aci.sdk import HydraSDK


class _SideEffect:
    value = "read"


class _Descriptor:
    name = "click_thing"
    capability_id = "cap-click-thing"
    semantic_fingerprint = "fp-click-thing"
    side_effect = _SideEffect()


class _Entry:
    descriptor = _Descriptor()
    binding = object()


async def _run_click(monkeypatch, *, loop_owns: bool):
    # meta drives the action branch; keep it to a plain click.
    monkeypatch.setattr(
        sdk_mod, "binding_execution_metadata", lambda binding: {"action": "click"}
    )
    sdk = HydraSDK()
    session = {"enclave": None, "capabilities": []}
    if loop_owns:
        session["_loop_owns_post_nav_recompile"] = True

    sdk.refresh_schemas = AsyncMock()

    class _Executor:
        async def execute(self, page, meta, arguments, session_id):
            return {"success": True}

    sdk.executor = _Executor()
    result = await sdk._execute_registry_entry("s1", session, _Entry(), {})
    return sdk, result


@pytest.mark.asyncio
async def test_inner_recompile_is_suppressed_when_the_loop_owns_it(monkeypatch):
    sdk, result = await _run_click(monkeypatch, loop_owns=True)
    assert result.get("success") is True
    sdk.refresh_schemas.assert_not_awaited()


@pytest.mark.asyncio
async def test_inner_recompile_still_runs_for_the_direct_execute_path(monkeypatch):
    """No flag (MCP / direct execute()) -> the inner recompile MUST still happen,
    otherwise a click there leaves the caller with a stale tool menu."""
    sdk, result = await _run_click(monkeypatch, loop_owns=False)
    assert result.get("success") is True
    sdk.refresh_schemas.assert_awaited_once()
