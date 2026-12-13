"""WS5b: validate the bundled Claude Code plugin (claude-plugin/).

The plugin packages Hydra's MCP surface as a turnkey Claude Code plugin (Route B)
and the operator skill. These checks keep the manifest/config honest and prove
the MCP server it launches is importable.
"""

import json
import pathlib


_PLUGIN = pathlib.Path(__file__).parent.parent / "claude-plugin"


def test_plugin_manifest_is_valid():
    manifest = _PLUGIN / ".claude-plugin" / "plugin.json"
    assert manifest.exists(), f"plugin manifest missing at {manifest}"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data.get("name"), "plugin.json must declare a non-empty name"
    assert isinstance(data.get("description", ""), str) and data["description"]
    assert data.get("license") == "AGPL-3.0-only"
    assert data.get("repository") == "https://github.com/Suraj1235/Hydra-aci"


def test_plugin_mcp_json_launches_hydra_server():
    mcp = _PLUGIN / ".mcp.json"
    assert mcp.exists(), f".mcp.json missing at {mcp}"
    data = json.loads(mcp.read_text(encoding="utf-8"))
    servers = data.get("mcpServers") or {}
    assert "hydra" in servers, f"'hydra' MCP server not declared: {list(servers)}"
    hydra = servers["hydra"]
    assert hydra.get("command"), "hydra MCP server needs a command"
    assert hydra.get("cwd") == "."
    assert hydra.get("args") == ["./launcher.py"]
    assert (_PLUGIN / hydra["args"][0]).is_file()


def test_operator_skill_present_with_frontmatter():
    skill = _PLUGIN / "skills" / "hydra-operator" / "SKILL.md"
    assert skill.exists(), f"hydra-operator SKILL.md missing at {skill}"
    text = skill.read_text(encoding="utf-8")
    assert text.startswith("---"), "SKILL.md must open with YAML frontmatter"
    head = text.split("---", 2)[1]
    assert "name:" in head and "description:" in head
    # The skill must teach the core loop and the direct-fetch/read/navigate split.
    assert "hydra_mount" in text and "hydra_refresh" in text


def test_skill_and_readme_reference_only_real_mcp_tools():
    """Doc-correctness (found via the adapter audit): SKILL.md/README must not
    present MCP PROMPT names as if they were callable `tools/call` tools. The
    real tools are hydra_inspect_session (not ..._current_session) and
    hydra_execute / hydra_run (not hydra_execute_web_task)."""
    skill = (_PLUGIN / "skills" / "hydra-operator" / "SKILL.md").read_text(encoding="utf-8")
    readme = (_PLUGIN / "README.md").read_text(encoding="utf-8")
    for doc in (skill, readme):
        assert "hydra_inspect_current_session" not in doc, "names a prompt as a tool"
        assert "hydra_execute_web_task" not in doc, "names a prompt as a tool"
    assert "hydra_inspect_session" in skill
    assert "hydra_run" in skill and "hydra_execute" in skill


def test_mcp_server_entrypoint_importable():
    """The command the plugin launches (`python -m hydra_aci.mcp_server`) must
    resolve to a module with a main()."""
    import hydra_aci.mcp_server as srv

    assert hasattr(srv, "main"), "hydra_aci.mcp_server.main is missing"
