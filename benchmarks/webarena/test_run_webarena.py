from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from benchmarks.webarena import run_webarena as runner


@pytest.mark.asyncio
async def test_hydra_mcp_client_uses_advertised_bootstrap_tool() -> None:
    requests: list[dict[str, Any]] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        requests.append(
            {
                "method": request.method,
                "payload": payload,
                "session": request.headers.get("Mcp-Session-Id"),
                "protocol": request.headers.get("MCP-Protocol-Version"),
            }
        )

        if request.method == "DELETE":
            return httpx.Response(202, request=request)

        assert isinstance(payload, dict)
        method = payload["method"]
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "mcp-session-1"},
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {"listChanged": True}},
                        "serverInfo": {"name": "project-hydra-mcp", "version": "test"},
                    },
                },
                request=request,
            )
        if method == "notifications/initialized":
            return httpx.Response(202, request=request)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "tools": [
                            {"name": "navigate", "inputSchema": {"type": "object"}},
                            {"name": "hydra_execute", "inputSchema": {"type": "object"}},
                        ]
                    },
                },
                request=request,
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "success": True,
                                        "output": {"answer": 42},
                                        "api_first": True,
                                    }
                                ),
                            }
                        ],
                        "isError": False,
                    },
                },
                request=request,
            )
        raise AssertionError(f"Unexpected MCP method: {method}")

    client = runner.HydraMCPHTTPClient(
        "http://hydra.test/mcp",
        transport=httpx.MockTransport(handle),
    )
    result = await client.execute("http://shop.test/products", "Find order 42")

    assert result["output"] == {"answer": 42}
    methods = [
        request["payload"]["method"]
        for request in requests
        if request["payload"] is not None
    ]
    assert methods == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    call = next(request["payload"] for request in requests if request["payload"] and request["payload"].get("method") == "tools/call")
    assert call["params"] == {
        "name": "hydra_execute",
        "arguments": {
            "target": "http://shop.test/products",
            "goal": "Find order 42",
        },
    }
    assert "web_act" not in json.dumps(requests)
    assert all(
        request["session"] == "mcp-session-1"
        for request in requests[1:]
    )
    assert all(
        request["protocol"] == "2025-11-25"
        for request in requests[1:]
    )
    assert requests[-1]["method"] == "DELETE"


@pytest.mark.asyncio
async def test_hydra_mcp_client_rejects_server_without_hydra_execute() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        if request.method == "DELETE":
            return httpx.Response(202, request=request)
        assert isinstance(payload, dict)
        if payload["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "mcp-session-1"},
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"protocolVersion": "2025-11-25"},
                },
                request=request,
            )
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202, request=request)
        if payload["method"] == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"tools": [{"name": "navigate"}]},
                },
                request=request,
            )
        raise AssertionError("tools/call must not be sent for an unknown tool")

    client = runner.HydraMCPHTTPClient(
        "http://hydra.test/mcp",
        transport=httpx.MockTransport(handle),
    )

    with pytest.raises(runner.MCPBridgeError, match="does not advertise hydra_execute"):
        await client.execute("http://shop.test", "Find order 42")


def test_task_manifest_loader_accepts_only_real_manifest_ids(tmp_path: Path) -> None:
    webarena_manifest = tmp_path / "webarena-hard.json"
    webarena_manifest.write_text(
        json.dumps({"task_ids": [11, 42]}),
        encoding="utf-8",
    )
    webchore_manifest = tmp_path / "webchore.json"
    webchore_manifest.write_text(
        json.dumps([{"task_id": 10000}, {"task_id": 10001}]),
        encoding="utf-8",
    )

    assert runner._load_task_manifest(webarena_manifest, "WebArena-Verified") == [11, 42]
    assert runner._load_task_manifest(webchore_manifest, "WebChoreArena") == [10000, 10001]

    with pytest.raises(runner.BenchmarkSetupError, match="official manifest was not found"):
        runner._load_task_manifest(tmp_path / "missing.json", "WebChoreArena")


def test_help_does_not_promise_counts_before_manifests_are_loaded(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        runner._parse_args(["--help"])

    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "WebGames" not in help_text
    assert "258" not in help_text
    assert "532" not in help_text
    assert "official manifest" in help_text


def test_browsergym_actions_are_serialized_as_high_level_action_strings() -> None:
    assert runner._to_browsergym_action(
        {"type": "send_msg_to_user", "text": 'answer "42"'}
    ) == 'send_msg_to_user("answer \\"42\\"")'
    assert runner._to_browsergym_action(
        {"type": "fill", "bid": "12", "value": "hello"}
    ) == 'fill("12", "hello")'
    assert runner._to_browsergym_action(
        {"type": "scroll", "direction": "up"}
    ) == "scroll(0, -500)"


@pytest.mark.asyncio
async def test_run_benchmark_preflights_manifest_before_creating_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_preflight(
        stage: str,
        *,
        webchorearena_manifest: Path | None = None,
    ) -> list[str]:
        assert stage == "2"
        assert webchorearena_manifest is None
        raise runner.BenchmarkSetupError("official manifest unavailable")

    monkeypatch.setattr(runner, "_load_stage_env_ids", fail_preflight)
    output_base = tmp_path / "results"

    with pytest.raises(runner.BenchmarkSetupError, match="official manifest unavailable"):
        await runner.run_benchmark(
            stages=["2"],
            agent_names=["hydra"],
            k=1,
            output_base=output_base,
            max_tasks=1,
        )

    assert not output_base.exists()


def test_main_reports_setup_error_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail_preflight(
        stage: str,
        *,
        webchorearena_manifest: Path | None = None,
    ) -> list[str]:
        raise runner.BenchmarkSetupError("official manifest unavailable")

    monkeypatch.setattr(runner, "_load_stage_env_ids", fail_preflight)

    with pytest.raises(SystemExit) as exit_info:
        runner.main(
            [
                "--stage",
                "2",
                "--agents",
                "hydra",
                "--output",
                str(tmp_path / "results"),
            ]
        )

    assert exit_info.value.code == 2
    captured = capsys.readouterr()
    assert "Benchmark setup error: official manifest unavailable" in captured.err
    assert "Traceback" not in captured.err
