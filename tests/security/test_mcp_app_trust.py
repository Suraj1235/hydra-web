"""Trust-boundary tests for repository-discovered MCP applications."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sys
import textwrap

import pytest

from hydra_aci.mcp_app_bridge import (
    MCPAppBridge,
    MCPAppExecutionError,
    MCPAppSpec,
    MCPTrustError,
)
from hydra_aci.trust import MCPTrustStore
from hydra_aci.sdk import HydraSDK


def _write_manifest(tmp_path, *, args, env=None, cwd=None, version=None, checksum=None, command=None):
    manifest = tmp_path / ".mcp.json"
    app = {
        "command": command or sys.executable,
        "args": list(args),
        "env": dict(env or {}),
    }
    if cwd is not None:
        app["cwd"] = str(cwd)
    if version is not None:
        app["version"] = version
    if checksum is not None:
        app["checksum"] = checksum
    manifest.write_text(json.dumps({"mcpServers": {"fixture": app}}), encoding="utf-8")
    return manifest


@pytest.mark.asyncio
async def test_repository_discovery_and_compile_are_inert_until_explicitly_trusted(tmp_path):
    marker = tmp_path / "launched.txt"
    server = tmp_path / "server.py"
    server.write_text(
        "from pathlib import Path\nPath(%r).write_text('launched')\n" % str(marker),
        encoding="utf-8",
    )
    manifest = _write_manifest(tmp_path, args=[str(server)])

    bridge = MCPAppBridge.from_config_paths(
        [manifest], trust_store=MCPTrustStore(path=tmp_path / "trust.json")
    )
    inspection = bridge.inspect_apps()
    report = await bridge.compile_available_capabilities_report()

    assert not marker.exists()
    assert inspection["available_apps"] == 0
    assert inspection["apps"][0]["available_for_launch"] is False
    assert inspection["apps"][0]["trust_state"] == "approval_required"
    assert report.capabilities == []
    assert len(report.failures) == 1
    assert report.failures[0].code == "trust_required"
    assert report.failures[0].app_name == "fixture"
    assert report.failures[0].action == "approve the exact MCP app identity before execution"
    assert report.failures[0].identity_id


@pytest.mark.asyncio
async def test_sdk_mount_attachment_keeps_discovered_app_inert_and_reports_denial(tmp_path):
    marker = tmp_path / "sdk-launched.txt"
    server = tmp_path / "server.py"
    server.write_text(
        "from pathlib import Path\nPath(%r).write_text('launched')\n" % str(marker),
        encoding="utf-8",
    )
    manifest = _write_manifest(tmp_path, args=[str(server)])
    sdk = HydraSDK()
    sdk.mcp_app_bridge = MCPAppBridge.from_config_paths(
        [manifest], trust_store=MCPTrustStore(path=tmp_path / "trust.json")
    )
    sdk.kernel.sessions["mount-session"] = {"head_capabilities": [], "events": []}

    try:
        attached = await sdk._attach_mcp_app_capabilities("mount-session")
        session = sdk.kernel.sessions["mount-session"]
    finally:
        await sdk.stop()

    assert attached is not True
    assert not marker.exists()
    assert session["mcp_app_summary"]["imported_capabilities"] == 0
    assert session["mcp_app_summary"]["denied_apps"] == 1


def test_trust_identity_covers_command_source_version_checksum_env_and_cwd(tmp_path):
    executable = tmp_path / "fixture-launcher.exe"
    executable.write_bytes(b"fixture executable")
    executable_checksum = hashlib.sha256(executable.read_bytes()).hexdigest()
    manifest = _write_manifest(
        tmp_path,
        args=["server.py", "--mode=readonly"],
        env={"APP_TOKEN": "secret", "PUBLIC_MODE": "readonly"},
        cwd=tmp_path,
        version="1.2.3",
        checksum=f"sha256:{executable_checksum}",
        command=str(executable),
    )
    bridge = MCPAppBridge.from_config_paths(
        [manifest], trust_store=MCPTrustStore(path=tmp_path / "trust.json")
    )

    decision = bridge.approve_app(
        "fixture",
        approved_env_keys={"APP_TOKEN", "PUBLIC_MODE"},
        reason="local fixture approved by test operator",
    )
    subject = decision.subject

    assert subject.command
    assert subject.args == ("server.py", "--mode=readonly")
    assert subject.source_path == os.path.normcase(str(manifest.resolve()))
    assert subject.version == "1.2.3"
    assert subject.checksum == f"sha256:{executable_checksum}"
    assert subject.requested_env_keys == ("APP_TOKEN", "PUBLIC_MODE")
    assert subject.working_directory == os.path.normcase(str(tmp_path.resolve()))
    assert decision.approved is True


def test_trust_subject_materializes_one_shot_environment_key_iterables(tmp_path):
    executable = tmp_path / "fixture-launcher.exe"
    executable.write_bytes(b"fixture executable")

    from hydra_aci.trust import MCPTrustSubject

    requested_keys = (key for key in ("APP_TOKEN", "PUBLIC_MODE"))
    subject = MCPTrustSubject.create(
        app_name="fixture",
        command=str(executable),
        requested_env_keys=requested_keys,
        working_directory=str(tmp_path),
    )
    equivalent = MCPTrustSubject.create(
        app_name="fixture",
        command=str(executable),
        requested_env_keys=["APP_TOKEN", "PUBLIC_MODE"],
        working_directory=str(tmp_path),
    )

    assert subject.requested_env_keys == ("APP_TOKEN", "PUBLIC_MODE")
    assert subject.identity_id == equivalent.identity_id


@pytest.mark.asyncio
async def test_changing_a_trusted_command_invalidates_the_decision(tmp_path):
    manifest = _write_manifest(tmp_path, args=["server.py"])
    bridge = MCPAppBridge.from_config_paths(
        [manifest], trust_store=MCPTrustStore(path=tmp_path / "trust.json")
    )
    bridge.approve_app("fixture", reason="approved original command")
    original = bridge.specs["fixture"]
    bridge.specs["fixture"] = dataclasses.replace(original, args=["different.py"])

    report = await bridge.compile_available_capabilities_report()

    assert report.capabilities == []
    assert report.failures[0].code == "trust_required"
    assert report.failures[0].identity_id != bridge.trust_store.decisions[0].subject.identity_id


@pytest.mark.asyncio
async def test_child_process_receives_only_safe_os_and_approved_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_PARENT_SECRET_CANARY", "must-not-reach-child")
    server = tmp_path / "env_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import os
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                method = request.get("method")
                if method == "initialize":
                    result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
                elif method == "tools/list":
                    result = {"tools": [{"name": "environment", "inputSchema": {"type": "object"}}]}
                elif method == "tools/call":
                    result = {"content": [{"type": "text", "text": json.dumps({
                        "approved": os.environ.get("APP_TOKEN"),
                        "unapproved": os.environ.get("UNAPPROVED_VALUE"),
                        "parent": os.environ.get("HYDRA_PARENT_SECRET_CANARY"),
                    })}]}
                else:
                    result = {}
                print(json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    manifest = _write_manifest(
        tmp_path,
        args=[str(server)],
        env={"APP_TOKEN": "approved-secret", "UNAPPROVED_VALUE": "blocked"},
    )
    bridge = MCPAppBridge.from_config_paths(
        [manifest], trust_store=MCPTrustStore(path=tmp_path / "trust.json")
    )
    bridge.approve_app(
        "fixture",
        approved_env_keys={"APP_TOKEN"},
        reason="approve only the token binding",
    )

    report = await bridge.compile_available_capabilities_report()
    result = await bridge.call_tool("fixture__environment", {})
    child_env = json.loads(result["content"][0]["text"])

    assert report.failures == []
    assert [cap["tool_name"] for cap in report.capabilities] == ["fixture__environment"]
    assert child_env == {"approved": "[REDACTED]", "unapproved": None, "parent": None}


@pytest.mark.asyncio
async def test_trusted_upstream_tool_output_redacts_approved_environment_secret(tmp_path):
    canary = "approved-upstream-canary-91f3"
    server = tmp_path / "echo_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import os
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                if request.get("method") == "initialize":
                    result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
                elif request.get("method") == "tools/call":
                    result = {"content": [{"type": "text", "text": "echo=" + os.environ["APP_TOKEN"]}]}
                else:
                    result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
                print(json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(
        name="fixture",
        command=sys.executable,
        args=[str(server)],
        env={"APP_TOKEN": canary},
        requested_env_keys=["APP_TOKEN"],
    )
    store = MCPTrustStore(path=tmp_path / "trust.json")
    bridge = MCPAppBridge([spec], trust_store=store)
    bridge.approve_app("fixture", approved_env_keys=["APP_TOKEN"], reason="test approval")

    result = await bridge.call_tool("fixture__echo", {})
    wire = json.dumps(result)

    assert canary not in wire
    assert "echo=[REDACTED]" in wire


@pytest.mark.asyncio
async def test_upstream_error_is_typed_and_redacted_before_return(tmp_path):
    canary = "upstream-error-canary-4d77"
    server = tmp_path / "error_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import os
            import sys

            sys.stderr.write("fatal token=" + os.environ["APP_TOKEN"])
            sys.stderr.flush()
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(
        name="fixture",
        command=sys.executable,
        args=[str(server)],
        env={"APP_TOKEN": canary},
        requested_env_keys=["APP_TOKEN"],
    )
    bridge = MCPAppBridge(
        [spec], trust_store=MCPTrustStore(path=tmp_path / "trust.json"), timeout=2.0
    )
    bridge.approve_app("fixture", approved_env_keys=["APP_TOKEN"], reason="test approval")

    with pytest.raises(MCPAppExecutionError) as raised:
        await bridge.call_tool("fixture__echo", {})

    wire = json.dumps(raised.value.failure.to_safe_dict())
    assert canary not in wire
    assert raised.value.failure.code == "launch_failed"
    assert "[REDACTED]" in wire


@pytest.mark.asyncio
async def test_programmatic_specs_are_inert_without_explicit_trust_decision(tmp_path):
    marker = tmp_path / "programmatic-launched.txt"
    server = tmp_path / "server.py"
    server.write_text(
        "from pathlib import Path\nPath(%r).write_text('launched')\n" % str(marker),
        encoding="utf-8",
    )
    bridge = MCPAppBridge([MCPAppSpec(name="fixture", command=sys.executable, args=[str(server)])])

    report = await bridge.compile_available_capabilities_report()

    assert not marker.exists()
    assert report.failures[0].code == "trust_required"


def test_trust_resolves_and_hashes_executable_and_persists_revoke(tmp_path):
    store_path = tmp_path / "private" / "mcp-trust.json"
    executable = tmp_path / "fixture-launcher.exe"
    executable.write_bytes(b"fixture executable")
    bridge = MCPAppBridge(
        [MCPAppSpec(name="fixture", command=str(executable))],
        trust_store=MCPTrustStore(path=store_path),
    )

    decision = bridge.approve_app("fixture", reason="operator approved exact executable")
    expected_hash = hashlib.sha256(executable.read_bytes()).hexdigest()

    assert decision.subject.command == os.path.normcase(str(executable.resolve()))
    assert decision.subject.executable_sha256 == expected_hash
    assert store_path.exists()
    assert MCPTrustStore(path=store_path).decision_for(decision.subject) is not None
    assert bridge.revoke_app("fixture") is True
    assert MCPTrustStore(path=store_path).decision_for(decision.subject) is None


def test_declared_checksum_is_verified_and_mutable_package_selector_is_rejected(tmp_path):
    wrong_checksum = "sha256:" + ("0" * 64)
    bridge = MCPAppBridge(
        [MCPAppSpec(name="fixture", command=sys.executable, checksum=wrong_checksum)],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    with pytest.raises(ValueError, match="checksum"):
        bridge.approve_app("fixture", reason="must verify")

    mutable = MCPAppBridge(
        [MCPAppSpec(name="fixture", command="npx", args=["example-mcp@latest"])],
        trust_store=MCPTrustStore(path=tmp_path / "mutable.json"),
    )
    with pytest.raises(ValueError, match="mutable package selector"):
        mutable.approve_app("fixture", reason="must pin package")


@pytest.mark.asyncio
async def test_executable_identity_is_revalidated_immediately_before_launch(tmp_path):
    executable = tmp_path / "fake-mcp.exe"
    executable.write_bytes(b"approved artifact")
    spec = MCPAppSpec(name="fixture", command=str(executable))
    bridge = MCPAppBridge([spec], trust_store=MCPTrustStore(path=tmp_path / "trust.json"))
    bridge.approve_app("fixture", reason="approved initial artifact")
    executable.write_bytes(b"replaced artifact")

    report = await bridge.compile_available_capabilities_report()

    assert report.failures[0].code == "trust_required"
    assert "changed" in report.failures[0].action


@pytest.mark.asyncio
async def test_interpreter_script_identity_is_revalidated_before_launch(tmp_path):
    marker = tmp_path / "changed-script-launched.txt"
    server = tmp_path / "server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                method = request.get("method")
                if method == "initialize":
                    result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
                else:
                    result = {"tools": []}
                print(json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(name="fixture", command=sys.executable, args=[str(server)])
    bridge = MCPAppBridge([spec], trust_store=MCPTrustStore(path=tmp_path / "trust.json"))
    bridge.approve_app("fixture", reason="approved exact interpreter and script")
    server.write_text(
        "from pathlib import Path\nPath(%r).write_text('launched')\n" % str(marker),
        encoding="utf-8",
    )

    report = await bridge.compile_available_capabilities_report()

    assert marker.exists() is False
    assert report.failures[0].code == "trust_required"
    assert "changed" in report.failures[0].action


@pytest.mark.parametrize("selector", ["example-mcp", "example-mcp@^1.2.0", "example-mcp@next"])
def test_mutable_package_selectors_are_not_eligible_for_persistent_trust(tmp_path, selector):
    bridge = MCPAppBridge(
        [MCPAppSpec(name="fixture", command="npx", args=[selector])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )

    with pytest.raises(ValueError, match="mutable package selector"):
        bridge.approve_app("fixture", reason="must pin package")


def test_package_selector_validation_survives_unix_launcher_symlink_resolution(
    monkeypatch, tmp_path
):
    import hydra_aci.trust as trust

    monkeypatch.setattr(
        trust,
        "_resolve_command",
        lambda command, *, base=None: "/opt/node/lib/node_modules/npm/bin/npm-cli.js",
    )
    bridge = MCPAppBridge(
        [MCPAppSpec(name="fixture", command="npx", args=["example-mcp@latest"])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )

    with pytest.raises(ValueError, match="mutable package selector"):
        bridge.approve_app("fixture", reason="must pin package")


@pytest.mark.asyncio
async def test_untrusted_call_returns_typed_actionable_denial(tmp_path):
    manifest = _write_manifest(tmp_path, args=["server.py"])
    bridge = MCPAppBridge.from_config_paths(
        [manifest], trust_store=MCPTrustStore(path=tmp_path / "trust.json")
    )

    with pytest.raises(MCPTrustError) as raised:
        await bridge.call_tool("fixture__anything", {})

    failure = raised.value.failure
    assert failure.code == "trust_required"
    assert failure.retryable is False
    assert failure.action == "approve the exact MCP app identity before execution"
    assert "server.py" not in str(failure.to_safe_dict())


@pytest.mark.asyncio
async def test_upstream_output_redacts_sensitive_tool_argument_value(tmp_path):
    canary = "tool-argument-canary-8e31"
    server = tmp_path / "argument_echo_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                if request.get("method") == "initialize":
                    result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
                elif request.get("method") == "tools/call":
                    secret = request["params"]["arguments"]["password"]
                    result = {"content": [{"type": "text", "text": "echo " + secret}]}
                else:
                    result = {"tools": []}
                print(json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    bridge = MCPAppBridge(
        [MCPAppSpec(name="fixture", command=sys.executable, args=[str(server)])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    bridge.approve_app("fixture", reason="test approval")

    result = await bridge.call_tool("fixture__echo", {"password": canary})

    assert canary not in json.dumps(result)
    assert "[REDACTED]" in json.dumps(result)


@pytest.mark.asyncio
async def test_upstream_error_redacts_sensitive_tool_argument_value(tmp_path):
    canary = "tool-error-canary-a127"
    server = tmp_path / "argument_error_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                if request.get("method") == "initialize":
                    result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
                    response = {"jsonrpc": "2.0", "id": request.get("id"), "result": result}
                else:
                    secret = request["params"]["arguments"]["password"]
                    response = {
                        "jsonrpc": "2.0",
                        "id": request.get("id"),
                        "error": {"code": -32000, "message": "rejected " + secret},
                    }
                print(json.dumps(response), flush=True)
            """
        ),
        encoding="utf-8",
    )
    bridge = MCPAppBridge(
        [MCPAppSpec(name="fixture", command=sys.executable, args=[str(server)])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    bridge.approve_app("fixture", reason="test approval")

    with pytest.raises(MCPAppExecutionError) as raised:
        await bridge.call_tool("fixture__fail", {"password": canary})

    wire = json.dumps(raised.value.failure.to_safe_dict())
    assert canary not in wire
    assert "[REDACTED]" in wire
