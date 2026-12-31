"""WS5b: validate the bundled Claude Code plugin (claude-plugin/).

The plugin packages Hydra's MCP surface as a turnkey Claude Code plugin (Route B)
and the operator skill. These checks keep the manifest/config honest and prove
the MCP server it launches is importable.
"""

import json
import pathlib
import re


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
    # The skill must teach running a task and collecting a paused one.
    assert "hydra_run" in text and "hydra_resume" in text


def test_skill_and_readme_reference_only_real_mcp_tools():
    """Every ``hydra_*`` name the skill or README presents is a tool the server lists."""
    from hydra_aci.core.surfaces.mcp_server import _CORE

    real = {tool.name for tool in _CORE}
    for name in ("skills/hydra-operator/SKILL.md", "README.md"):
        text = (_PLUGIN / name).read_text(encoding="utf-8")
        named = set(re.findall(r"`(hydra_[a-z_]+)`", text))
        assert named <= real, f"{name} names tools the server does not list: {sorted(named - real)}"


def test_mcp_server_entrypoint_importable():
    """The command the plugin launches (``python -m hydra_aci mcp``) must resolve."""
    from hydra_aci.cli.commands import mcp_main

    assert callable(mcp_main)
