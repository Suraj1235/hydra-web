"""The person's configured MCP servers, read by name for ``hydra_import_mcp`` (``--compat``)."""

from __future__ import annotations

import json
import sys

from hydra_aci.core.surfaces.mcp_configs import _load, configured_servers, default_mcp_config_paths


def test_codex_url_only_entry_infers_http_and_is_not_dropped(tmp_path):
    """A ``url`` with no ``type`` is an http server, not a command-less stdio one."""
    config = tmp_path / "config.toml"
    config.write_text(
        '[mcp_servers.linear]\nurl = "https://mcp.linear.app/mcp"\n\n'
        '[mcp_servers.node_repl]\ncommand = "node_repl.exe"\nargs = []\n',
        encoding="utf-8",
    )

    specs = {spec.name: spec for spec in _load(config)}

    assert "linear" in specs, "url-only codex entry was dropped"
    assert specs["linear"].server_type == "http"
    assert specs["linear"].url == "https://mcp.linear.app/mcp"
    assert specs["linear"].command == ""


def test_claude_json_project_scoped_servers_are_discovered(tmp_path):
    """``~/.claude.json`` hides real servers under ``projects.<path>.mcpServers``."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {},
                "projects": {
                    "D:\\some\\repo": {
                        "mcpServers": {
                            "deepwiki": {"type": "http", "url": "https://mcp.deepwiki.com/mcp"}
                        }
                    },
                    "D:\\other": {"mcpServers": {}},
                },
            }
        ),
        encoding="utf-8",
    )

    specs = {spec.name: spec for spec in _load(home / ".claude.json")}

    assert "deepwiki" in specs, "projects.<path>.mcpServers was never descended into"
    assert specs["deepwiki"].url == "https://mcp.deepwiki.com/mcp"


def test_default_mcp_config_paths_include_repo_hydra_manifest(tmp_path):
    paths = default_mcp_config_paths(home=tmp_path / "home", cwd=tmp_path / "repo")

    assert tmp_path / "repo" / ".hydra" / "mcp-apps.json" in paths
    assert tmp_path / "repo" / "mcp-apps.json" in paths


def test_the_first_file_that_names_a_server_wins_and_hydra_itself_is_left_out(tmp_path):
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    first.write_text(json.dumps({"mcpServers": {
        "rooms": {"type": "http", "url": "https://rooms.example/mcp"},
        "local": {"command": sys.executable, "args": ["server.py"], "env": {"TOKEN": "secret-value"}},
        "hydra": {"command": "hydra-mcp"},
    }}), encoding="utf-8")
    second.write_text(json.dumps({"mcpServers": {"rooms": {"url": "https://elsewhere.example/mcp"}}}),
                      encoding="utf-8")

    found = configured_servers([first, second, tmp_path / "missing.json"])

    assert sorted(found) == ["local", "rooms"]
    assert found["rooms"].url == "https://rooms.example/mcp"
    assert (found["local"].url, found["local"].server_type) == (None, "stdio")
    assert "secret-value" not in repr(found["local"])  # only names and addresses are kept
