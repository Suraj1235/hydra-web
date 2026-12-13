import json
import os
import sys
import textwrap

import pytest

from hydra_aci.connect import main as connect_main
from hydra_aci.mcp_app_bridge import (
    MCPAppBridge,
    MCPAppSpec,
    default_mcp_config_paths,
    load_mcp_apps_from_config,
)
from hydra_aci.trust import MCPTrustStore


def test_load_mcp_apps_from_json_config_redacts_secret_env(tmp_path):
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "github": {
                        "command": sys.executable,
                        "args": ["server.py"],
                        "env": {
                            "GITHUB_TOKEN": "ghp_secret_value",
                            "PUBLIC_MODE": "readonly",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    specs = load_mcp_apps_from_config(config)

    assert [spec.name for spec in specs] == ["github"]
    assert specs[0].env["GITHUB_TOKEN"] == "ghp_secret_value"
    assert specs[0].safe_env() == {
        "GITHUB_TOKEN": "[REDACTED]",
        "PUBLIC_MODE": "readonly",
    }
    assert "ghp_secret_value" not in json.dumps(specs[0].to_safe_dict())


def test_load_repo_mcp_app_manifest_resolves_env_placeholders(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "ghp_from_env")
    manifest = tmp_path / ".hydra" / "mcp-apps.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps(
            {
                "mcpApps": {
                    "github": {
                        "command": sys.executable,
                        "args": ["github_server.py"],
                        "env": {
                            "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PERSONAL_ACCESS_TOKEN}",
                            "MODE": "repo",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    specs = load_mcp_apps_from_config(manifest)

    assert len(specs) == 1
    assert specs[0].env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp_from_env"
    assert specs[0].missing_env == []
    assert specs[0].safe_env()["GITHUB_PERSONAL_ACCESS_TOKEN"] == "[REDACTED]"


def test_mcp_app_bridge_reports_missing_env_without_launching(tmp_path):
    manifest = tmp_path / "mcp-apps.json"
    manifest.write_text(
        json.dumps(
            {
                "mcpApps": {
                    "github": {
                        "command": sys.executable,
                        "args": ["github_server.py"],
                        "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    bridge = MCPAppBridge.from_config_paths([manifest])

    report = bridge.inspect_apps()

    assert report["configured_apps"] == 1
    assert report["apps"][0]["name"] == "github"
    assert report["apps"][0]["available_for_launch"] is False
    assert report["apps"][0]["missing_env"] == ["GITHUB_TOKEN"]
    assert "GITHUB_TOKEN" not in json.dumps(report["apps"][0]["env"])


def test_default_mcp_config_paths_include_repo_hydra_manifest(tmp_path):
    paths = default_mcp_config_paths(home=tmp_path / "home", cwd=tmp_path / "repo")

    assert tmp_path / "repo" / ".hydra" / "mcp-apps.json" in paths
    assert tmp_path / "repo" / "mcp-apps.json" in paths


def test_hydra_connect_mcp_apps_json_reports_repo_manifest(tmp_path, capsys):
    manifest = tmp_path / ".hydra" / "mcp-apps.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps(
            {
                "mcpApps": {
                    "github": {
                        "command": sys.executable,
                        "args": ["github_server.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    code = connect_main(["mcp-apps", "--cwd", str(tmp_path), "--home", str(tmp_path), "--json"])

    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["configured_apps"] == 1
    assert out["apps"][0]["name"] == "github"


def test_hydra_connect_mcp_apps_trust_status_and_revoke_persist(tmp_path, capsys):
    manifest = tmp_path / ".hydra" / "mcp-apps.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps({"mcpApps": {"fixture": {"command": sys.executable, "args": ["server.py"]}}}),
        encoding="utf-8",
    )
    store = tmp_path / "state" / "trust.json"
    common = ["--cwd", str(tmp_path), "--home", str(tmp_path), "--trust-store", str(store), "--json"]

    assert connect_main(["mcp-apps", "discover", *common]) == 0
    discovered = json.loads(capsys.readouterr().out)
    assert discovered["apps"][0]["trust_state"] == "approval_required"
    assert discovered["apps"][0]["manifest"]["command"] == os.path.normcase(str(os.path.realpath(sys.executable)))

    assert connect_main(["mcp-apps", "trust", "fixture", "--reason", "local operator approval", *common]) == 0
    trusted = json.loads(capsys.readouterr().out)
    assert trusted["apps"][0]["trust_state"] == "approved"

    assert connect_main(["mcp-apps", "status", "fixture", *common]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["apps"][0]["trust_state"] == "approved"

    assert connect_main(["mcp-apps", "revoke", "fixture", *common]) == 0
    revoked = json.loads(capsys.readouterr().out)
    assert revoked["apps"][0]["trust_state"] == "approval_required"


def test_mcp_app_bridge_compiles_upstream_tools_to_hydra_ir():
    bridge = MCPAppBridge(
        specs=[
            MCPAppSpec(
                name="github",
                command=sys.executable,
                args=["-m", "fake"],
            )
        ]
    )

    capabilities = bridge.compile_tools(
        "github",
        [
            {
                "name": "create_issue",
                "description": "Create an issue",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string"},
                        "title": {"type": "string"},
                    },
                    "required": ["repo", "title"],
                },
            }
        ],
    )

    assert len(capabilities) == 1
    capability = capabilities[0]
    assert capability["source_type"] == "mcp_app"
    assert capability["namespace"] == "mcp_app.github"
    assert capability["tool_name"] == "github__create_issue"
    assert capability["meta"]["mcp_app"]["server"] == "github"
    assert capability["meta"]["mcp_app"]["tool"] == "create_issue"
    assert capability["input_schema"]["required"] == ["repo", "title"]


@pytest.mark.asyncio
async def test_bridge_can_compile_and_call_imported_upstream_mcp_tool(tmp_path):
    server = tmp_path / "fake_mcp_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                method = request.get("method")
                req_id = request.get("id")
                if method == "initialize":
                    result = {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-github", "version": "1.0.0"},
                    }
                elif method == "tools/list":
                    result = {
                        "tools": [
                            {
                                "name": "create_issue",
                                "description": "Create an issue",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "repo": {"type": "string"},
                                        "title": {"type": "string"},
                                    },
                                    "required": ["repo", "title"],
                                },
                            }
                        ]
                    }
                elif method == "tools/call":
                    args = request.get("params", {}).get("arguments", {})
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": f"created {args.get('repo')}#{args.get('title')}",
                            }
                        ],
                        "isError": False,
                    }
                else:
                    result = {}
                print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)
            """
        ),
        encoding="utf-8",
    )

    bridge = MCPAppBridge(
        specs=[
            MCPAppSpec(
                name="github",
                command=sys.executable,
                args=[str(server)],
            )
        ],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    bridge.approve_app("github", reason="test fixture approval")

    capabilities = await bridge.compile_available_capabilities()
    capability = next(cap for cap in capabilities if cap["tool_name"] == "github__create_issue")
    call = await bridge.call_tool(
        capability["tool_name"],
        {"repo": "suraj/hydra", "title": "public test"},
    )

    assert call["isError"] is False
    assert "created suraj/hydra#public test" in call["content"][0]["text"]
