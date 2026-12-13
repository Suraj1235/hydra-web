"""Action-plane / data-plane parity for async-rendered content (§2A.1a Layer 2).

Layer 2's acquisition precedence is a *single shared substrate* that "governs
the data plane (``extract``/``scrape``) and the action plane
(``run``/``mount``/``execute``) identically". The data-plane ``scrape()`` path
waits for a page to render past a bare loading shell (via
:func:`wait_for_rendered_content`) *before* it compiles the AXTree. The
action-plane agent loop recompiles the AXTree after every navigate/click/submit
so the next step sees the new page's tools — but it used to recompile
*immediately*, racing a page that is still streaming async content in over XHR
(e.g. a flight-fare metasearch that polls fares for several seconds after the
"Search" click). The next step then read a stale shell and could never extract
the result.

These tests pin the fix: ``refresh_schemas(..., settle=True)`` settles the page
(bounded ``networkidle`` wait + the shared render-content heuristic) *before*
recompiling, and the agent loop opts in after a nav-class action. The default
(``settle=False``) is byte-identical to the previous behavior.
"""
from __future__ import annotations

from typing import Any, List
from unittest.mock import MagicMock

import pytest

from hydra_aci.sdk import HydraSDK


class _RecordingPage:
    """A fake Playwright page that records the settle calls, in order."""

    def __init__(self, order: List[str], *, load_state_raises: bool = False) -> None:
        self._order = order
        self.load_state_calls: List[str] = []
        self.render_wait_calls: List[tuple] = []
        self._load_state_raises = load_state_raises

    async def wait_for_load_state(self, state: str) -> None:
        self.load_state_calls.append(state)
        self._order.append(f"networkidle:{state}")
        if self._load_state_raises:
            raise RuntimeError("page never reaches networkidle (streaming)")

    async def wait_for_function(self, expr: str, arg: Any = None, timeout: Any = None) -> None:
        self.render_wait_calls.append((arg, timeout))
        self._order.append("render_wait")


def _stub_sdk_compile(sdk: HydraSDK, order: List[str]) -> None:
    """Neutralize the compile/schema collaborators so the test isolates the
    settle-vs-compile ordering, appending ``compile`` to *order* when reached."""

    async def _fake_compile(page: Any) -> dict:
        order.append("compile")
        return {"simplified": {"role": "Root", "name": "p", "children": []}, "fingerprint": "fp"}

    sdk.compiler.compile_tree = _fake_compile  # type: ignore[assignment]
    sdk.compiler.to_markdown = MagicMock(return_value="md")
    sdk.schema_engine.compile_schema = MagicMock(return_value=[])
    sdk._collect_native_head_capabilities = MagicMock(return_value={})  # type: ignore[assignment]
    sdk._sync_session_capabilities = MagicMock()  # type: ignore[assignment]


def _install_session(sdk: HydraSDK, session_id: str, page: Any) -> None:
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://travel.example.com/flights",
        "goal": "search a date block, sort by price, read the cheapest fare",
        "enclave": MagicMock(page=page),
        "capabilities": [],
    }


@pytest.mark.asyncio
async def test_settle_true_waits_for_networkidle_then_render_before_compile() -> None:
    sdk = HydraSDK()
    order: List[str] = []
    _stub_sdk_compile(sdk, order)
    page = _RecordingPage(order)
    _install_session(sdk, "s-settle", page)

    await sdk.refresh_schemas("s-settle", settle=True)

    # Both settle signals fired, and BOTH strictly precede the AXTree compile.
    assert page.load_state_calls == ["networkidle"]
    assert len(page.render_wait_calls) == 1
    assert order == ["networkidle:networkidle", "render_wait", "compile"]


@pytest.mark.asyncio
async def test_settle_default_is_byte_identical_no_settle() -> None:
    sdk = HydraSDK()
    order: List[str] = []
    _stub_sdk_compile(sdk, order)
    page = _RecordingPage(order)
    _install_session(sdk, "s-nosettle", page)

    await sdk.refresh_schemas("s-nosettle")  # default settle=False

    assert page.load_state_calls == []
    assert page.render_wait_calls == []
    assert order == ["compile"]


@pytest.mark.asyncio
async def test_settle_is_best_effort_when_networkidle_never_resolves() -> None:
    """A streaming/keepalive page that never reaches networkidle must not crash
    the recompile — the settle degrades and the compile still runs."""
    sdk = HydraSDK()
    order: List[str] = []
    _stub_sdk_compile(sdk, order)
    page = _RecordingPage(order, load_state_raises=True)
    _install_session(sdk, "s-stream", page)

    await sdk.refresh_schemas("s-stream", settle=True)  # must not raise

    # networkidle attempted, then the render-content heuristic still ran, then compile.
    assert page.load_state_calls == ["networkidle"]
    assert len(page.render_wait_calls) == 1
    assert order == ["networkidle:networkidle", "render_wait", "compile"]


@pytest.mark.asyncio
async def test_settle_no_ops_on_page_without_wait_apis() -> None:
    """A page double lacking the Playwright wait APIs settles to a no-op (never
    an AttributeError) and still compiles."""
    sdk = HydraSDK()
    order: List[str] = []
    _stub_sdk_compile(sdk, order)
    page = MagicMock(spec=[])  # no wait_for_load_state / wait_for_function
    _install_session(sdk, "s-bare", page)

    await sdk.refresh_schemas("s-bare", settle=True)

    assert order == ["compile"]
