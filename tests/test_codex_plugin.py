"""Contracts for Hydra's shared Codex Desktop and Claude Code plugin bundle."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

import pytest


_ROOT = Path(__file__).parent.parent
_PLUGIN = _ROOT / "claude-plugin"


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_launcher():
    path = _PLUGIN / "launcher.py"
    spec = importlib.util.spec_from_file_location("hydra_plugin_launcher", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_codex_and_claude_manifests_share_one_plugin_identity():
    codex = _json(_PLUGIN / ".codex-plugin" / "plugin.json")
    claude = _json(_PLUGIN / ".claude-plugin" / "plugin.json")

    for field in ("name", "version", "description", "repository", "license", "skills", "mcpServers"):
        assert codex[field] == claude[field], field
    assert codex["name"] == "hydra-aci"
    assert codex["license"] == "AGPL-3.0-only"
    assert codex["skills"] == "./skills/"
    assert codex["mcpServers"] == "./.mcp.json"

    interface = codex["interface"]
    assert interface["displayName"] == "Hydra ACI"
    assert interface["category"] == "Developer Tools"
    assert {"Interactive", "Read", "Write"} <= set(interface["capabilities"])
    prompts = interface["defaultPrompt"]
    assert 1 <= len(prompts) <= 3
    assert all(isinstance(prompt, str) and 1 <= len(prompt) <= 128 for prompt in prompts)


def test_shared_mcp_config_uses_plugin_relative_launcher():
    server = _json(_PLUGIN / ".mcp.json")["mcpServers"]["hydra"]
    assert server["type"] == "stdio"
    assert server["cwd"] == "."
    assert server["command"] in {"python", "python3"}
    assert server["args"] == ["./launcher.py"]
    assert "env" not in server
    assert (_PLUGIN / server["args"][0]).resolve().is_relative_to(_PLUGIN.resolve())


def test_repo_marketplace_resolves_to_contained_plugin_bundle():
    marketplace = _json(_ROOT / ".agents" / "plugins" / "marketplace.json")
    assert marketplace["name"] == "hydra-aci"
    entry = next(item for item in marketplace["plugins"] if item["name"] == "hydra-aci")
    assert entry["source"]["source"] == "local"
    assert entry["policy"] == {
        "installation": "AVAILABLE",
        "authentication": "ON_INSTALL",
    }

    source = entry["source"]["path"]
    assert source.startswith("./")
    resolved = (_ROOT / source).resolve()
    assert resolved == _PLUGIN.resolve()
    assert resolved.is_relative_to(_ROOT.resolve()), "marketplace source escaped the repository"


def test_launcher_prefers_the_active_importable_interpreter():
    launcher = _load_launcher()
    command = launcher.resolve_hydra_command(
        executable="C:/venv/python.exe",
        module_finder=lambda _name: object(),
        which=lambda _name: "C:/bin/hydra-mcp.exe",
    )
    assert command == ["C:/venv/python.exe", "-m", "hydra_aci", "mcp"]


def test_launcher_falls_back_to_installed_console_script():
    launcher = _load_launcher()
    command = launcher.resolve_hydra_command(
        executable="C:/other/python.exe",
        module_finder=lambda _name: None,
        which=lambda name: "C:/bin/hydra-mcp.exe" if name == "hydra-mcp" else None,
    )
    assert command == [str(Path("C:/bin/hydra-mcp.exe").resolve())]


def test_launcher_rejects_recursion_and_reports_missing_package_safely(monkeypatch, capsys):
    launcher = _load_launcher()
    launcher_path = str((_PLUGIN / "launcher.py").resolve())
    with pytest.raises(launcher.LauncherError):
        launcher.resolve_hydra_command(
            executable="C:/other/python.exe",
            module_finder=lambda _name: None,
            which=lambda _name: launcher_path,
        )

    secret = "do-not-print-this-secret"
    monkeypatch.setenv("HYDRA_TEST_API_KEY", secret)
    monkeypatch.setattr(
        launcher,
        "resolve_hydra_command",
        lambda: (_ for _ in ()).throw(launcher.LauncherError("Hydra is not installed")),
    )
    assert launcher.main() == 127
    output = capsys.readouterr()
    assert "Hydra is not installed" in output.err
    assert secret not in output.err + output.out


def test_launcher_executes_an_argv_vector_without_a_shell(monkeypatch):
    launcher = _load_launcher()
    expected = ["C:/venv/python.exe", "-m", "hydra_aci", "mcp"]
    observed = []

    monkeypatch.setattr(launcher, "resolve_hydra_command", lambda: expected)
    monkeypatch.setattr(launcher.sys, "argv", ["launcher.py", "--site", "https://example.com/"])

    def _execv(program, argv):
        observed.append((program, argv))
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(launcher.os, "execv", _execv)
    with pytest.raises(RuntimeError, match="exec intercepted"):
        launcher.main()
    assert observed == [(expected[0], [*expected, "--site", "https://example.com/"])]


def test_plugin_docs_cover_both_hosts_and_verifier_backed_handoff():
    readme = (_PLUGIN / "README.md").read_text(encoding="utf-8")
    skill = (_PLUGIN / "skills" / "hydra-operator" / "SKILL.md").read_text(encoding="utf-8")
    assert "Codex Desktop" in readme and "Claude Code" in readme
    assert "python" in readme.lower() and "hydra-aci" in readme
    assert "python -m hydra_aci install-browser" in readme
    assert "hydra_run" in skill
    assert "needs_confirmation" in skill
    assert "evidence" in skill.lower()
