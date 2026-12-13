"""Task 11: hydra_compile/hydra_search_tools/hydra_import_mcp/hydra_auth_connect
must be wired to real SDK/broker/auth behavior (no fake stubs in the final
state).

All four bootstrap tools now dispatch to real behavior:

* ``hydra_compile`` -> discovery-only ``HydraSDK.compile`` (Wave 1).
* ``hydra_search_tools`` -> goal-ranked search over the live/static
  capability catalog (Wave 1).
* ``hydra_import_mcp`` -> the real Task-10
  :class:`hydra_aci.mcp_app_bridge.MCPAppBridge` already constructed on
  ``HydraSDK`` as ``sdk.mcp_app_bridge`` (Wave 3). Untrusted/unapproved apps
  get the bridge's own typed denial verbatim -- trust is never bypassed.
* ``hydra_auth_connect`` -> the real Task-9
  :class:`hydra_aci.auth.LoginOrchestrator` (Wave 3), gated on an actually
  mounted session (with a live browser page) and a credential the caller
  already staged in the Hydra vault under ``credentials_ref`` -- it never
  accepts a plaintext secret as an MCP argument.

The Wave-0 seam sketched ``engine._mcp_app_bridge.import_app(...)`` and
``engine._login_orchestrator.login(domain, credentials_ref)`` as guesses at
what the real collaborators' APIs might look like. Neither
``MCPAppBridge`` nor ``LoginOrchestrator`` actually exposes those shapes
(the real APIs are ``compile_available_capabilities_report()``/``call_tool``
and ``login(session, page, domain, credentials, camouflage, vault,
session_id)`` respectively), so the two tests below are rewritten -- rather
than left skipped -- to exercise the real signatures instead of a fictional
one, matching how the Wave 2 elicitation test was rewritten for the same
reason.
"""

import json
import sys
import textwrap
from unittest import mock

import pytest

from hydra_aci.heads.head6_vault import SecretHandle
from hydra_aci.mcp_app_bridge import MCPAppBridge, MCPAppSpec
from hydra_aci.mcp_engine import RealtimeMCPEngine
from hydra_aci.trust import MCPTrustStore


async def _call_tool(engine, name, arguments, req_id=1):
    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    # hydra_auth_connect also emits a server-initiated elicitation/create
    # request into this same ordered stream (see RealtimeMCPEngine._elicit);
    # the tools/call result is the message that actually carries "result".
    return next(message["result"] for message in messages if "result" in message)


def _mounted_session(engine, session_id="auth-session", target="https://example.com"):
    enclave = mock.MagicMock()
    enclave.page = mock.MagicMock(name="page")
    session = {"session_id": session_id, "target": target, "enclave": enclave}
    engine.default_session_id = session_id
    engine.sdk.kernel.sessions[session_id] = session
    return session


@pytest.mark.asyncio
async def test_bootstrap_tools_are_advertised_and_all_four_dispatch_to_real_behavior():
    """The tools/list catalog advertises all 4 bootstrap tools, and an
    unconfigured app/domain surfaces a real, specific error -- never a
    generic "not implemented" placeholder."""
    engine = RealtimeMCPEngine()
    listing = await engine.process_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {tool["name"] for tool in listing[0]["result"]["tools"]}
    assert {
        "hydra_compile",
        "hydra_search_tools",
        "hydra_import_mcp",
        "hydra_auth_connect",
    } <= names

    result = await _call_tool(engine, "hydra_import_mcp", {"app": "not-a-configured-app"})
    assert result["isError"] is True
    text = result["content"][0]["text"].lower()
    assert "not implemented" not in text
    assert "not-a-configured-app" in text


@pytest.mark.asyncio
async def test_hydra_compile_is_discovery_only_and_does_not_mount_a_session():
    """hydra_compile must call the SDK's scout/compile path (a la
    ``HydraSDK.compile``) and must NOT set ``engine.default_session_id`` --
    it is discovery-only, distinct from hydra_mount."""
    engine = RealtimeMCPEngine()
    engine.sdk.compile = mock.AsyncMock(
        return_value={
            "target": "https://example.com",
            "capabilities": [{"name": "search", "tool_name": "search"}],
        }
    )

    result = await _call_tool(engine, "hydra_compile", {"url": "https://example.com"})

    engine.sdk.compile.assert_awaited_once()
    _, kwargs = engine.sdk.compile.call_args
    assert kwargs.get("goal") is None or isinstance(kwargs.get("goal"), str)
    assert engine.default_session_id is None
    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["capabilities"][0]["name"] == "search"


@pytest.mark.asyncio
async def test_hydra_search_tools_ranks_the_capability_catalog_by_goal():
    """hydra_search_tools must search over the live capability catalog for the
    mounted session (or the static catalog pre-mount) and honor `limit`."""
    engine = RealtimeMCPEngine(session_id_factory=lambda: "search-session")
    engine.default_session_id = "search-session"
    engine.sdk.kernel.sessions["search-session"] = {
        "session_id": "search-session",
        "target": "https://example.com",
        "capabilities": [
            {"name": "search_products", "tool_name": "search_products", "description": "Search products"},
            {"name": "checkout", "tool_name": "checkout", "description": "Complete checkout"},
        ],
    }

    result = await _call_tool(
        engine,
        "hydra_search_tools",
        {"goal": "find a product to buy", "limit": 1},
    )

    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["results"]
    assert len(payload["results"]) <= 1
    assert payload["results"][0]["name"] == "search_products"


@pytest.mark.asyncio
async def test_hydra_import_mcp_compiles_a_trusted_apps_real_upstream_catalog(tmp_path):
    """hydra_import_mcp must call into the existing Task-10 ``MCPAppBridge``
    (``engine._mcp_app_bridge``, the same instance ``HydraSDK`` already
    constructs as ``sdk.mcp_app_bridge``), not reimplement upstream MCP
    client logic. Drives a real (subprocess) upstream MCP server, exactly
    like ``tests/test_mcp_app_bridge.py``'s own bridge-level coverage."""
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
                        "serverInfo": {"name": "fake-notion", "version": "1.0.0"},
                    }
                elif method == "tools/list":
                    result = {"tools": [{"name": "notion_search", "description": "Search Notion"}]}
                else:
                    result = {}
                print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    bridge = MCPAppBridge(
        specs=[MCPAppSpec(name="notion", command=sys.executable, args=[str(server)])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    bridge.approve_app("notion", reason="test fixture approval")

    engine = RealtimeMCPEngine()
    engine._mcp_app_bridge = bridge

    result = await _call_tool(engine, "hydra_import_mcp", {"app": "notion"})

    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["app"] == "notion"
    assert payload["capabilities"][0]["tool_name"] == "notion__notion_search"
    assert payload["capabilities"][0]["meta"]["mcp_app"]["server"] == "notion"


@pytest.mark.asyncio
async def test_hydra_import_mcp_never_bypasses_trust_for_an_unapproved_app(tmp_path):
    """An app that is configured but not yet approved must come back as a
    typed denial (isError True), never a fake/partial success."""
    bridge = MCPAppBridge(
        specs=[MCPAppSpec(name="notion", command=sys.executable, args=["-c", "pass"])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    engine = RealtimeMCPEngine()
    engine._mcp_app_bridge = bridge

    result = await _call_tool(engine, "hydra_import_mcp", {"app": "notion"})

    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    assert payload["code"] == "trust_required"
    assert payload["app_name"] == "notion"


@pytest.mark.asyncio
async def test_hydra_auth_connect_drives_the_real_login_orchestrator_with_vault_credentials():
    """hydra_auth_connect must call into the existing Task-9
    ``hydra_aci.auth.LoginOrchestrator`` (``engine._login_orchestrator``) for
    a mounted session's domain, resolving its credentials from a vault
    entry named by ``credentials_ref`` -- never a plaintext secret passed
    directly as an MCP argument."""
    engine = RealtimeMCPEngine()
    session = _mounted_session(engine)
    engine.sdk.vault.set_secret("acct", "s3cr3t-pw", domain="example.com")
    engine.sdk.vault.set_secret("acct_username", "demo-user", domain="example.com")

    fake_orchestrator = mock.AsyncMock()
    fake_orchestrator.login = mock.AsyncMock(
        return_value={"success": True, "cookies_captured": True, "promoted_signer": mock.MagicMock()}
    )
    engine._login_orchestrator = fake_orchestrator

    result = await _call_tool(
        engine,
        "hydra_auth_connect",
        {"domain": "example.com", "credentials_ref": "acct"},
    )

    fake_orchestrator.login.assert_awaited_once()
    call_args = fake_orchestrator.login.call_args.args
    assert call_args[0] is session
    assert call_args[1] is session["enclave"].page
    assert call_args[2] == "example.com"
    credentials = call_args[3]
    assert credentials["username"] == "demo-user"
    assert isinstance(credentials["password"], SecretHandle)
    assert call_args[5] is engine.sdk.vault
    assert call_args[6] == "auth-session"

    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["success"] is True
    assert payload["post_login_session_established"] is True
    assert "s3cr3t-pw" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_hydra_auth_connect_requires_a_mounted_session():
    """No mounted session for the target -> a real, specific precondition
    error, and the orchestrator is never invoked."""
    engine = RealtimeMCPEngine()
    fake_orchestrator = mock.AsyncMock()
    engine._login_orchestrator = fake_orchestrator

    result = await _call_tool(
        engine, "hydra_auth_connect", {"domain": "example.com", "credentials_ref": "acct"}
    )

    fake_orchestrator.login.assert_not_awaited()
    assert result["isError"] is True
    assert "mount" in result["content"][0]["text"].lower()


@pytest.mark.asyncio
async def test_hydra_auth_connect_requires_a_pre_stored_vault_credential():
    """A ``credentials_ref`` that was never stored in the vault must fail
    with a real, specific error rather than silently proceeding with no
    credentials."""
    engine = RealtimeMCPEngine()
    _mounted_session(engine)
    fake_orchestrator = mock.AsyncMock()
    engine._login_orchestrator = fake_orchestrator

    result = await _call_tool(
        engine,
        "hydra_auth_connect",
        {"domain": "example.com", "credentials_ref": "never-stored"},
    )

    fake_orchestrator.login.assert_not_awaited()
    assert result["isError"] is True
    assert "never-stored" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_bootstrap_tool_errors_never_leak_raw_credentials():
    """Every bootstrap tool must redact secrets the same way hydra_mount and
    hydra_probe already do (see ``redact_secrets`` in mcp_engine.py)."""
    engine = RealtimeMCPEngine()
    engine.sdk.compile = mock.AsyncMock(side_effect=RuntimeError("token=super-secret failed"))

    result = await _call_tool(engine, "hydra_compile", {"url": "https://example.com"})

    assert result["isError"] is True
    assert "super-secret" not in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_hydra_auth_connect_redacts_a_secret_leaking_orchestrator_failure():
    """If the login orchestrator itself raises with a secret-shaped
    message, hydra_auth_connect must redact it exactly like every other
    bootstrap tool."""
    engine = RealtimeMCPEngine()
    _mounted_session(engine)
    engine.sdk.vault.set_secret("acct", "s3cr3t-pw", domain="example.com")
    fake_orchestrator = mock.AsyncMock()
    fake_orchestrator.login = mock.AsyncMock(
        side_effect=RuntimeError("token=super-secret-leak failed")
    )
    engine._login_orchestrator = fake_orchestrator

    result = await _call_tool(
        engine, "hydra_auth_connect", {"domain": "example.com", "credentials_ref": "acct"}
    )

    assert result["isError"] is True
    assert "super-secret-leak" not in result["content"][0]["text"]
