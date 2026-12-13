from __future__ import annotations

from unittest import mock

import pytest

from hydra_aci.mcp_engine import RealtimeMCPEngine
from hydra_aci.preview.contracts import PreviewInputEvent
from hydra_aci.preview.leases import PreviewLeaseManager


class _FakePreviewServer:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def http_url(self, path: str, *, token: str | None = None) -> str:
        suffix = f"?token={token}" if token else ""
        return f"http://127.0.0.1:8765{path}{suffix}"


def _mounted(engine: RealtimeMCPEngine) -> None:
    engine.default_session_id = "session-a"
    engine.sdk.kernel.sessions["session-a"] = {
        "session_id": "session-a",
        "run_id": "run-a",
        "target": "https://shop.example/checkout?secret=hidden",
        "enclave": mock.MagicMock(),
    }


async def _call(engine: RealtimeMCPEngine, name: str, arguments=None):
    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": name,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
    )
    return next(message["result"] for message in messages if "result" in message)


def test_preview_tools_are_typed_and_open_tool_links_mcp_app_resource() -> None:
    tools = {tool["name"]: tool for tool in RealtimeMCPEngine().static_tools()}

    assert {"hydra_open_preview", "hydra_preview_status", "hydra_close_preview"} <= tools.keys()
    open_tool = tools["hydra_open_preview"]
    assert open_tool["_meta"]["ui"]["resourceUri"] == "ui://hydra/session-preview.html"
    assert open_tool["_meta"]["openai/outputTemplate"] == "ui://hydra/session-preview.html"
    assert open_tool["annotations"]["destructiveHint"] is False


@pytest.mark.asyncio
async def test_preview_ui_resource_is_mcp_apps_html() -> None:
    engine = RealtimeMCPEngine()
    listed = await engine.process_request(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}
    )
    resources = listed[0]["result"]["resources"]
    assert any(
        resource["uri"] == "ui://hydra/session-preview.html"
        and resource["mimeType"] == "text/html;profile=mcp-app"
        for resource in resources
    )

    read = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "resources/read",
            "params": {"uri": "ui://hydra/session-preview.html"},
        }
    )
    content = read[0]["result"]["contents"][0]
    assert content["mimeType"] == "text/html;profile=mcp-app"
    assert "ui/notifications/tool-result" in content["text"]
    assert "window.parent.postMessage" in content["text"]
    assert content["_meta"]["ui"]["csp"]["connectDomains"] == [
        "http://127.0.0.1:*",
        "ws://127.0.0.1:*",
    ]


@pytest.mark.asyncio
async def test_open_preview_keeps_bearer_url_out_of_model_visible_fields() -> None:
    manager = PreviewLeaseManager(clock=lambda: 100.0)
    fake_server = _FakePreviewServer()
    engine = RealtimeMCPEngine(
        preview_lease_manager=manager,
        preview_server_factory=lambda _manager: fake_server,
    )
    _mounted(engine)

    result = await _call(engine, "hydra_open_preview")

    assert result["isError"] is False
    assert fake_server.started is True
    visible = str({"content": result["content"], "structuredContent": result["structuredContent"]})
    assert "token=" not in visible
    assert "hidden" not in visible
    assert "shop.example" not in visible
    assert result["structuredContent"]["state"] == "open"
    assert result["structuredContent"]["handoff_url"].startswith(
        "http://127.0.0.1:8765/handoff/"
    )
    assert "token=" in result["_meta"]["hydra/previewUrl"]

    status = await _call(
        engine,
        "hydra_preview_status",
        {"lease_id": result["structuredContent"]["lease_id"]},
    )
    assert status["structuredContent"]["state"] == "open"

    closed = await _call(
        engine,
        "hydra_close_preview",
        {"lease_id": result["structuredContent"]["lease_id"]},
    )
    assert closed["structuredContent"]["state"] == "cancelled"


@pytest.mark.asyncio
async def test_open_preview_requires_a_mounted_session() -> None:
    engine = RealtimeMCPEngine()

    result = await _call(engine, "hydra_open_preview")

    assert result["isError"] is True
    assert result["structuredContent"]["ok"] is False
    assert "session" in result["content"][0]["text"].lower()


@pytest.mark.asyncio
async def test_preview_transport_translates_immutable_event_to_h5_contract() -> None:
    engine = RealtimeMCPEngine()
    _mounted(engine)
    page = mock.MagicMock()
    engine.sdk.kernel.sessions["session-a"]["enclave"].page = page
    camouflage = mock.MagicMock()
    camouflage.apply_preview_input = mock.AsyncMock()
    engine.sdk._get_session_camouflage = mock.MagicMock(return_value=camouflage)
    lease = mock.MagicMock(session_id="session-a")

    await engine._handle_preview_input(
        lease,
        PreviewInputEvent(kind="pointer", sequence=1, x=12, y=34, button=2),
    )

    camouflage.apply_preview_input.assert_awaited_once_with(
        page,
        {
            "type": "pointer",
            "action": "click",
            "x": 12,
            "y": 34,
            "button": "right",
        },
    )
