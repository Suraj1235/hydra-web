"""A page the operator merely VISITS must not be able to drive the agent.

`hydra-daemon` serves JSON-RPC over a WebSocket on localhost:8765. Browsers do
NOT apply the Same-Origin Policy to WebSocket handshakes -- any origin may open
one -- and `handle_rpc` (kernel.py:534) goes from `json.loads` straight to
dispatch with no token and no Origin check. That is Cross-Site WebSocket
Hijacking, and loopback binding is no defence: the attacker's code runs in the
operator's own browser.

MEASURED BY EXECUTION against a real kernel:

    Origin: https://evil.example   -> EXECUTED  {"sessions": []}
    no Origin (SDK / CLI / tests)  -> EXECUTED
    Origin: http://localhost:8799  -> EXECUTED

The reachable surface is not read-only. `session.init` accepts a caller-chosen
`target`, `cdp_url` and `browserbase_api_key` (kernel.py:627), so a hostile page
can point Hydra's browser control at an endpoint it owns; `session.close` is a
denial of service.

⚠ THIS IS NOT THE "SKIP SAFETY GATES" DIRECTION. That direction is about never
refusing a TASK the operator asked for. This is access control: deciding WHO may
ask. A local control plane that any web page can drive is a hole, not a
capability.

THE FIX REUSES THE LIBRARY'S OWN OWNER. `websockets.serve(origins=...)` already
implements this check; `None` in the allowlist means "a client that sends no
Origin header", which is every non-browser caller -- the SDK, the CLI, this
suite. So the default allows exactly those and refuses every browser origin,
while an operator running a legitimate local web UI can name it explicitly.
"""

from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from hydra_aci.config import HydraConfig
from hydra_aci.kernel import OrchestrationKernel

_PORT = 8797  # never the 8765 default, so a real daemon is never disturbed
_REQUEST = json.dumps(
    {"jsonrpc": "2.0", "id": 1, "method": "session.list", "params": {}}
)


async def _rpc(port: int, origin: str | None) -> str:
    """Returns "executed", "rpc_error" or "refused"."""
    kwargs = {}
    if origin is not None:
        kwargs["additional_headers"] = {"Origin": origin}
    try:
        async with websockets.connect(f"ws://localhost:{port}", **kwargs) as ws:
            await ws.send(_REQUEST)
            reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
    except Exception:  # noqa: BLE001 - a refused handshake is the point
        return "refused"
    return "executed" if "result" in reply else "rpc_error"


class _Kernel:
    def __init__(self, config: HydraConfig | None = None, port: int = _PORT) -> None:
        self.kernel = OrchestrationKernel(config=config, host="localhost", port=port)
        self.port = port

    async def __aenter__(self) -> "_Kernel":
        await self.kernel.start_server()
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await asyncio.wait_for(self.kernel.stop_server(), timeout=10)
        except Exception:  # noqa: BLE001 - teardown must never fail a test
            pass


@pytest.mark.asyncio
async def test_a_hostile_page_cannot_drive_the_daemon() -> None:
    """THE MEASURED CASE."""
    async with _Kernel(port=_PORT) as k:
        assert await _rpc(k.port, "https://evil.example") == "refused", (
            "a page the operator merely visited executed an RPC against the agent"
        )


@pytest.mark.asyncio
async def test_a_non_browser_client_still_works() -> None:
    """THE BOUND THAT MATTERS MOST. The SDK, the CLI and this suite send no
    Origin header; refusing them would break the daemon for its actual users."""
    async with _Kernel(port=_PORT + 1) as k:
        assert await _rpc(k.port, None) == "executed"


@pytest.mark.asyncio
async def test_an_operator_can_name_an_origin_they_trust() -> None:
    """A local web UI is a legitimate client -- but only when the operator says
    so, never by default."""
    config = HydraConfig()
    config.ws_allowed_origins = ("http://localhost:3000",)

    async with _Kernel(config=config, port=_PORT + 2) as k:
        assert await _rpc(k.port, "http://localhost:3000") == "executed"
        assert await _rpc(k.port, "https://evil.example") == "refused"


@pytest.mark.asyncio
async def test_naming_an_origin_does_not_lock_out_the_sdk() -> None:
    """Allowing a browser origin must not stop the non-browser callers working."""
    config = HydraConfig()
    config.ws_allowed_origins = ("http://localhost:3000",)

    async with _Kernel(config=config, port=_PORT + 3) as k:
        assert await _rpc(k.port, None) == "executed"


def test_the_default_allows_no_browser_origin() -> None:
    """Stated as configuration, so a future edit that opens this up has to do so
    deliberately."""
    assert HydraConfig().ws_allowed_origins == ()
