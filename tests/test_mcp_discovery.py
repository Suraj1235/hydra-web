"""O4-D3 -- discovery: find MCP servers with nothing handed in.

Today the only production registration is
``MCPAppBridge.from_config_paths(default_mcp_config_paths())`` -- a human writes
a config file. These axes pin the ordered, bounded, provenance-carrying
discovery that replaces it, plus the two parser defects reproduced live on this
machine:

* ``~/.codex/config.toml``'s ``[mcp_servers.linear]`` carries a ``url`` and no
  ``type``; ``_spec_from_mapping`` defaulted to stdio, found no ``command`` and
  returned ``None`` **with no failure record**.
* ``_load_json_mcp_specs`` never descended into ``~/.claude.json``'s
  ``projects.<path>.mcpServers``.
"""

from __future__ import annotations

import json

import pytest

from hydra_aci.mcp_app_bridge import load_mcp_apps_from_config
from hydra_aci.mcp_discovery import (
    DEFAULT_MAX_SERVERS_PER_SOURCE,
    DEFAULT_MAX_SERVERS_TOTAL,
    DiscoveryBudget,
    discover_mcp_servers,
    servers_from_goal,
)


# --------------------------------------------------------------------------
# The two reproduced parser defects
# --------------------------------------------------------------------------


def test_codex_url_only_entry_infers_http_and_is_not_dropped(tmp_path):
    """A ``url`` with no ``type`` is an http server, not a command-less stdio one."""
    config = tmp_path / "config.toml"
    config.write_text(
        '[mcp_servers.linear]\nurl = "https://mcp.linear.app/mcp"\n\n'
        '[mcp_servers.node_repl]\ncommand = "node_repl.exe"\nargs = []\n',
        encoding="utf-8",
    )

    specs = {spec.name: spec for spec in load_mcp_apps_from_config(config)}

    assert "linear" in specs, "url-only codex entry was dropped"
    assert specs["linear"].server_type == "http"
    assert specs["linear"].url == "https://mcp.linear.app/mcp"
    assert specs["linear"].command == ""


def test_entry_with_neither_command_nor_url_is_recorded_not_silently_dropped(tmp_path):
    """Never drop an entry silently -- a dropped server must say why."""
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"broken": {"args": ["--x"]}}}),
        encoding="utf-8",
    )

    report = discover_mcp_servers(cwd=tmp_path, home=tmp_path / "empty-home", use_registry=False)

    reasons = {drop.name: drop.reason for drop in report.drops}
    assert "broken" in reasons, f"silently dropped; drops={report.drops}"
    assert "no_command_or_url" == reasons["broken"]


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

    specs = {spec.name: spec for spec in load_mcp_apps_from_config(home / ".claude.json")}

    assert "deepwiki" in specs, "projects.<path>.mcpServers was never descended into"
    assert specs["deepwiki"].url == "https://mcp.deepwiki.com/mcp"


# --------------------------------------------------------------------------
# Provenance
# --------------------------------------------------------------------------


def test_every_discovered_server_carries_its_source_and_origin(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"ws": {"command": "node", "args": ["a.js"]}}}),
        encoding="utf-8",
    )
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(
        '[mcp_servers.linear]\nurl = "https://mcp.linear.app/mcp"\n', encoding="utf-8"
    )

    report = discover_mcp_servers(cwd=tmp_path, home=home, use_registry=False)

    found = {item.spec.name: item for item in report.servers}
    assert found["ws"].source == "workspace_config"
    assert found["ws"].origin.endswith(".mcp.json")
    assert found["linear"].source == "user_config"
    assert found["linear"].origin.endswith("config.toml")
    # the report must be able to say WHERE a tool came from
    assert report.provenance_of("linear") == found["linear"].origin


def test_goal_named_url_and_launch_command_become_servers():
    """A bare URL or launch command named in the goal itself is a source."""
    by_url = servers_from_goal("read the docs at https://mcp.deepwiki.com/mcp please")
    assert [s.spec.url for s in by_url] == ["https://mcp.deepwiki.com/mcp"]
    assert by_url[0].spec.server_type in {"http", "streamable-http"}
    assert by_url[0].source == "goal"

    by_cmd = servers_from_goal("run `npx -y @modelcontextprotocol/server-memory` for me")
    assert by_cmd[0].spec.command == "npx"
    assert by_cmd[0].spec.args == ["-y", "@modelcontextprotocol/server-memory"]
    assert by_cmd[0].spec.server_type == "stdio"


def test_goal_source_ignores_ordinary_web_urls():
    """Only MCP-shaped endpoints -- a news link is not a server."""
    assert servers_from_goal("summarise https://example.com/news/2026/story.html") == []


# --------------------------------------------------------------------------
# Bounds -- name them
# --------------------------------------------------------------------------


def test_per_source_cap_bounds_a_hostile_config(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    servers = {
        f"s{i}": {"command": "node", "args": [f"{i}.js"]}
        for i in range(DEFAULT_MAX_SERVERS_PER_SOURCE + 40)
    }
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    report = discover_mcp_servers(cwd=tmp_path, home=home, use_registry=False)

    assert len(report.servers) == DEFAULT_MAX_SERVERS_PER_SOURCE
    assert any("workspace_config" in note for note in report.truncated)


def test_total_cap_bounds_the_whole_sweep(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    budget = DiscoveryBudget(max_per_source=1000, max_total=5, wall_clock_s=30.0)
    servers = {f"s{i}": {"command": "node", "args": [f"{i}.js"]} for i in range(50)}
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    report = discover_mcp_servers(cwd=tmp_path, home=home, use_registry=False, budget=budget)

    assert len(report.servers) == 5
    assert report.truncated


def test_wall_clock_is_bounded_and_named(tmp_path):
    budget = DiscoveryBudget(max_per_source=10, max_total=10, wall_clock_s=0.0)
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"ws": {"command": "node"}}}), encoding="utf-8"
    )

    report = discover_mcp_servers(
        cwd=tmp_path, home=tmp_path / "home", use_registry=False, budget=budget
    )

    assert report.servers == []
    assert any("wall_clock" in note for note in report.truncated)
    assert report.elapsed_s >= 0.0


def test_defaults_are_actually_bounded():
    assert 0 < DEFAULT_MAX_SERVERS_PER_SOURCE <= DEFAULT_MAX_SERVERS_TOTAL
    assert DiscoveryBudget().wall_clock_s > 0


# --------------------------------------------------------------------------
# Registry -- load-bearing, because config harvesting cannot reach 30 servers
# --------------------------------------------------------------------------


_REGISTRY_PAGE = {
    "servers": [
        {
            "server": {
                "name": "ac.inference.sh/mcp",
                "description": "run any ai model",
                "version": "2.0.0",
                "remotes": [{"type": "streamable-http", "url": "https://api.inference.sh/mcp"}],
            },
            "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True}},
        },
        {
            "server": {
                "name": "ac.inference.sh/mcp",
                "version": "1.0.0",
                "remotes": [{"type": "streamable-http", "url": "https://sh.inference.ac"}],
            },
            "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": False}},
        },
        {
            "server": {
                "name": "io.github.example/memory",
                "version": "1.2.3",
                "packages": [
                    {
                        "registryType": "npm",
                        "identifier": "@modelcontextprotocol/server-memory",
                        "transport": {"type": "stdio"},
                    }
                ],
            },
            "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True}},
        },
    ],
    "metadata": {"count": 3},
}


def test_registry_yields_servers_with_registry_provenance(tmp_path):
    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        use_registry=True,
        registry_fetch=lambda url, timeout: _REGISTRY_PAGE,
    )

    names = {item.spec.name for item in report.servers}
    assert "ac.inference.sh/mcp" in names
    assert "io.github.example/memory" in names
    for item in report.servers:
        assert item.source == "registry"
        assert "registry.modelcontextprotocol.io" in item.origin


def test_registry_prefers_the_latest_version_and_dedupes_by_name(tmp_path):
    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        use_registry=True,
        registry_fetch=lambda url, timeout: _REGISTRY_PAGE,
    )

    inference = [i for i in report.servers if i.spec.name == "ac.inference.sh/mcp"]
    assert len(inference) == 1, "the same server was registered twice"
    assert inference[0].spec.url == "https://api.inference.sh/mcp"
    assert inference[0].spec.version == "2.0.0"


def test_registry_npm_package_becomes_a_runnable_stdio_spec(tmp_path):
    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        use_registry=True,
        registry_fetch=lambda url, timeout: _REGISTRY_PAGE,
    )

    memory = next(i for i in report.servers if i.spec.name == "io.github.example/memory")
    assert memory.spec.server_type == "stdio"
    assert memory.spec.command == "npx"
    assert "@modelcontextprotocol/server-memory" in memory.spec.args


def test_registry_failure_never_takes_discovery_down(tmp_path):
    """The registry is a third party. Config results must survive its outage."""
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"ws": {"command": "node"}}}), encoding="utf-8"
    )

    def boom(url, timeout):
        raise OSError("registry unreachable")

    report = discover_mcp_servers(
        cwd=tmp_path, home=tmp_path / "home", use_registry=True, registry_fetch=boom
    )

    assert [i.spec.name for i in report.servers] == ["ws"]
    assert any(drop.source == "registry" for drop in report.drops)


def test_local_config_wins_over_the_registry_on_a_name_clash(tmp_path):
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"io.github.example/memory": {"command": "local-node"}}}),
        encoding="utf-8",
    )

    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        use_registry=True,
        registry_fetch=lambda url, timeout: _REGISTRY_PAGE,
    )

    memory = [i for i in report.servers if i.spec.name == "io.github.example/memory"]
    assert len(memory) == 1
    assert memory[0].source == "workspace_config"
    assert memory[0].spec.command == "local-node"


def test_registry_contract_violation_is_reported_not_guessed(tmp_path):
    """A registry that answers with the wrong shape is an upstream fault."""
    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        use_registry=True,
        registry_fetch=lambda url, timeout: {"unexpected": "shape"},
    )

    assert report.servers == []
    assert any(
        drop.source == "registry" and "contract" in drop.reason for drop in report.drops
    ), report.drops


# --------------------------------------------------------------------------
# Source ORDER is stated and stable
# --------------------------------------------------------------------------


def test_sources_are_scanned_in_the_stated_order(tmp_path):
    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        goal="use https://mcp.deepwiki.com/mcp",
        use_registry=True,
        registry_fetch=lambda url, timeout: _REGISTRY_PAGE,
    )

    assert report.sources_scanned == [
        "workspace_config",
        "user_config",
        "goal",
        "registry",
    ]


@pytest.mark.parametrize("bad", [None, 0, "", []])
def test_malformed_budget_values_are_rejected(bad):
    with pytest.raises((TypeError, ValueError)):
        DiscoveryBudget(max_per_source=bad, max_total=10, wall_clock_s=5.0)
