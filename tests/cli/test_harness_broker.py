import json
import os
import sys
from pathlib import Path


def test_mcp_spec_defaults_to_current_python():
    from hydra_aci.cli.connect import build_mcp_server_spec

    spec = build_mcp_server_spec()

    assert spec.command == sys.executable
    assert spec.args == ["-m", "hydra_aci", "mcp"]
    assert spec.env == {}


def test_mcp_spec_names_the_granted_sites_and_writes():
    from hydra_aci.cli.connect import build_mcp_server_spec

    spec = build_mcp_server_spec(sites=["https://a.example/", "https://b.example/"], writes=True)

    assert spec.args == ["-m", "hydra_aci", "mcp", "--site", "https://a.example/", "--site", "https://b.example/",
                         "--writes"]


def test_codex_install_plan_renders_toml(tmp_path):
    from hydra_aci.cli.connect import build_install_plan

    path = tmp_path / "config.toml"
    plan = build_install_plan("codex", config_path=path, env={"HYDRA_VAULT_KEY": "abc"})

    assert plan.harness == "codex"
    assert plan.config_path == path
    assert plan.format == "toml"
    assert "[mcp_servers.hydra]" in plan.rendered
    assert f"command = {json.dumps(sys.executable)}" in plan.rendered
    assert 'args = ["-m", "hydra_aci", "mcp"]' in plan.rendered
    assert '[mcp_servers.hydra.env]' in plan.rendered
    assert 'HYDRA_VAULT_KEY = "abc"' in plan.rendered


def test_codex_install_is_idempotent(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "config.toml"

    first = install_harness("codex", config_path=path)
    second = install_harness("codex", config_path=path)

    text = path.read_text(encoding="utf-8")
    assert first.changed is True
    assert second.changed is False
    assert text.count("[mcp_servers.hydra]") == 1


def test_codex_install_replaces_existing_hydra_block(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "config.toml"
    path.write_text(
        '[mcp_servers.other]\ncommand = "other"\n\n'
        '[mcp_servers.hydra]\ncommand = "old"\nargs = ["old"]\n\n'
        '[projects."D:/work"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )

    install_harness("codex", config_path=path)

    text = path.read_text(encoding="utf-8")
    assert text.count("[mcp_servers.hydra]") == 1
    assert 'command = "old"' not in text
    assert 'args = ["-m", "hydra_aci", "mcp"]' in text
    assert "[mcp_servers.other]" in text
    assert '[projects."D:/work"]' in text


def test_claude_code_install_writes_mcp_json(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / ".mcp.json"

    result = install_harness("claude-code", config_path=path, env={"HYDRA_VAULT_KEY": "abc"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert result.changed is True
    assert server["type"] == "stdio"
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci", "mcp"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "abc"


def test_json_install_preserves_existing_servers(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / ".mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {"existing": {"command": "node", "args": ["server.js"]}}}),
        encoding="utf-8",
    )

    install_harness("cursor", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert "existing" in data["mcpServers"]
    assert "hydra" in data["mcpServers"]


def test_uninstall_harness_removes_codex_block_and_preserves_other_config(tmp_path):
    from hydra_aci.cli.connect import install_harness, uninstall_harness

    path = tmp_path / "config.toml"
    path.write_text(
        '[mcp_servers.other]\ncommand = "other"\n\n'
        '[projects."D:/work"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    install_harness("codex", config_path=path)

    result = uninstall_harness("codex", config_path=path)

    text = path.read_text(encoding="utf-8")
    assert result.changed is True
    assert result.removed is True
    assert "[mcp_servers.hydra]" not in text
    assert "[mcp_servers.hydra.env]" not in text
    assert "[mcp_servers.other]" in text
    assert '[projects."D:/work"]' in text


def test_uninstall_harness_is_noop_when_codex_block_missing(tmp_path):
    from hydra_aci.cli.connect import uninstall_harness

    path = tmp_path / "config.toml"
    original = '[mcp_servers.other]\ncommand = "other"\n\n'
    path.write_text(original, encoding="utf-8")

    result = uninstall_harness("codex", config_path=path)

    assert result.changed is False
    assert result.removed is False
    assert path.read_text(encoding="utf-8") == original


def test_uninstall_harness_removes_json_server_and_preserves_existing_servers(tmp_path):
    from hydra_aci.cli.connect import install_harness, uninstall_harness

    path = tmp_path / ".mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {"existing": {"command": "node"}}}),
        encoding="utf-8",
    )
    install_harness("cursor", config_path=path)

    result = uninstall_harness("cursor", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert result.changed is True
    assert result.removed is True
    assert "existing" in data["mcpServers"]
    assert "hydra" not in data["mcpServers"]


def test_gemini_cli_install_writes_settings_json(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "settings.json"

    result = install_harness("gemini-cli", config_path=path, env={"HYDRA_VAULT_KEY": "$HYDRA_VAULT_KEY"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert result.changed is True
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci", "mcp"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "$HYDRA_VAULT_KEY"
    assert "type" not in server


def test_antigravity_install_writes_shared_mcp_config(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "mcp_config.json"

    result = install_harness("antigravity", config_path=path, env={"HYDRA_VAULT_KEY": "$HYDRA_VAULT_KEY"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert result.changed is True
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci", "mcp"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "$HYDRA_VAULT_KEY"
    assert "type" not in server


def test_antigravity_default_config_path_uses_shared_gemini_config(monkeypatch, tmp_path):
    from hydra_aci.cli.connect import default_config_path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert default_config_path("antigravity") == tmp_path / ".gemini" / "config" / "mcp_config.json"


def test_default_config_path_honors_known_scopes(monkeypatch, tmp_path):
    from hydra_aci.cli.connect import default_config_path

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    roaming = tmp_path / "roaming"
    monkeypatch.setenv("APPDATA", str(roaming))

    assert default_config_path("codex", home=home, cwd=cwd, scope="project") == cwd / ".codex" / "config.toml"
    assert default_config_path("codex", home=home, cwd=cwd, scope="user") == home / ".codex" / "config.toml"
    assert default_config_path("cursor", home=home, cwd=cwd, scope="project") == cwd / ".cursor" / "mcp.json"
    assert default_config_path("cursor", home=home, cwd=cwd, scope="user") == home / ".cursor" / "mcp.json"
    assert default_config_path("gemini-cli", home=home, cwd=cwd, scope="project") == cwd / ".gemini" / "settings.json"
    assert default_config_path("gemini-cli", home=home, cwd=cwd, scope="user") == home / ".gemini" / "settings.json"
    assert default_config_path("opencode", home=home, cwd=cwd, scope="project") == cwd / "opencode.json"
    expected_opencode_user = (
        roaming / "opencode" / "opencode.json"
        if os.name == "nt"
        else home / ".config" / "opencode" / "opencode.json"
    )
    assert default_config_path("opencode", home=home, cwd=cwd, scope="user") == expected_opencode_user


def test_default_config_path_rejects_unknown_scope_pair(tmp_path):
    from hydra_aci.cli.connect import default_config_path

    try:
        default_config_path("antigravity", home=tmp_path, cwd=tmp_path, scope="project")
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("expected unsupported scope to fail clearly")

    assert "does not support scope 'project'" in message
    assert "--config" in message


def test_openclaw_default_config_path_uses_hydra_agent_when_none_exist(tmp_path):
    from hydra_aci.cli.connect import default_config_path

    path = default_config_path("openclaw", home=tmp_path)

    assert path == tmp_path / ".openclaw" / "agents" / "hydra" / "agent.json"
    assert "<agentId>" not in str(path)


def test_openclaw_default_config_path_discovers_single_existing_agent(tmp_path):
    from hydra_aci.cli.connect import default_config_path

    agent = tmp_path / ".openclaw" / "agents" / "research-agent" / "agent.json"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"name": "research-agent"}), encoding="utf-8")

    assert default_config_path("openclaw", home=tmp_path) == agent


def test_openclaw_default_config_path_fails_when_multiple_agents_exist(tmp_path):
    from hydra_aci.cli.connect import default_config_path

    for agent_id in ("research", "ops"):
        agent = tmp_path / ".openclaw" / "agents" / agent_id / "agent.json"
        agent.parent.mkdir(parents=True)
        agent.write_text(json.dumps({"name": agent_id}), encoding="utf-8")

    try:
        default_config_path("openclaw", home=tmp_path)
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("expected OpenClaw ambiguity to require --config")

    assert "Multiple OpenClaw agent configs" in message
    assert "hydra connect install openclaw --config" in message


def test_gemini_alias_preserves_existing_settings(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({
            "theme": "dark",
            "mcpServers": {"existing": {"command": "node", "args": ["server.js"]}},
        }),
        encoding="utf-8",
    )

    install_harness("gemini", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert "existing" in data["mcpServers"]
    assert "hydra" in data["mcpServers"]


def test_opencode_install_writes_local_mcp_config(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "opencode.json"

    result = install_harness("opencode", config_path=path, env={"HYDRA_VAULT_KEY": "{env:HYDRA_VAULT_KEY}"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcp"]["hydra"]
    assert result.changed is True
    assert data["$schema"] == "https://opencode.ai/config.json"
    assert server["type"] == "local"
    assert server["command"] == [sys.executable, "-m", "hydra_aci", "mcp"]
    assert server["enabled"] is True
    assert server["environment"]["HYDRA_VAULT_KEY"] == "{env:HYDRA_VAULT_KEY}"


def test_opencode_install_preserves_existing_config(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "opencode.json"
    path.write_text(
        json.dumps({
            "$schema": "https://opencode.ai/config.json",
            "model": "some-model",
            "mcp": {"existing": {"type": "local", "command": ["node", "server.js"]}},
        }),
        encoding="utf-8",
    )

    install_harness("opencode", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == "some-model"
    assert "existing" in data["mcp"]
    assert "hydra" in data["mcp"]


def test_uninstall_harness_removes_opencode_server(tmp_path):
    from hydra_aci.cli.connect import install_harness, uninstall_harness

    path = tmp_path / "opencode.json"
    path.write_text(
        json.dumps({
            "$schema": "https://opencode.ai/config.json",
            "mcp": {"existing": {"type": "local", "command": ["node", "server.js"]}},
        }),
        encoding="utf-8",
    )
    install_harness("opencode", config_path=path)

    result = uninstall_harness("opencode", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert result.changed is True
    assert result.removed is True
    assert "existing" in data["mcp"]
    assert "hydra" not in data["mcp"]


def test_uninstall_harness_removes_openclaw_server(tmp_path):
    from hydra_aci.cli.connect import install_harness, uninstall_harness

    path = tmp_path / "agent.json"
    path.write_text(
        "{mcp: {servers: {existing: {command: \"node\"},},},}",
        encoding="utf-8",
    )
    install_harness("openclaw", config_path=path)

    result = uninstall_harness("openclaw", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert result.changed is True
    assert result.removed is True
    assert "existing" in data["mcp"]["servers"]
    assert "hydra" not in data["mcp"]["servers"]


def test_install_harness_backup_preserves_previous_config(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / ".mcp.json"
    original = json.dumps({"mcpServers": {"existing": {"command": "node"}}})
    path.write_text(original, encoding="utf-8")

    result = install_harness("cursor", config_path=path, backup=True)

    assert result.changed is True
    assert result.backup_path == path.with_name(".mcp.json.bak")
    assert result.backup_path.read_text(encoding="utf-8") == original
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "existing" in data["mcpServers"]
    assert "hydra" in data["mcpServers"]


def test_install_harness_backup_does_not_overwrite_existing_backup(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"existing": {"command": "node"}}}), encoding="utf-8")
    first_backup = path.with_name(".mcp.json.bak")
    first_backup.write_text("older backup", encoding="utf-8")

    result = install_harness("cursor", config_path=path, backup=True)

    assert result.backup_path == path.with_name(".mcp.json.bak.1")
    assert first_backup.read_text(encoding="utf-8") == "older backup"


def test_dry_run_does_not_write_file(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "config.toml"

    result = install_harness("codex", config_path=path, dry_run=True)

    assert result.changed is True
    assert result.dry_run is True
    assert not path.exists()












def test_detect_harnesses_reports_default_paths_and_python(tmp_path):
    from hydra_aci.cli.connect import detect_harnesses

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    report = detect_harnesses(home=home, cwd=cwd)

    assert report["python"] == sys.executable
    assert report["cwd"] == str(cwd)
    assert report["home"] == str(home)

    by_name = {item["harness"]: item for item in report["harnesses"]}
    assert by_name["codex"]["config_path"] == str(home / ".codex" / "config.toml")
    assert by_name["codex"]["scope"] == "user"
    assert by_name["cursor"]["config_path"] == str(cwd / ".mcp.json")
    assert by_name["cursor"]["scope"] == "project"
    assert by_name["opencode"]["config_path"] == str(cwd / "opencode.json")
    assert by_name["opencode"]["hydra_installed"] is False


def test_detect_harnesses_finds_existing_hydra_entries(tmp_path):
    from hydra_aci.cli.connect import detect_harnesses

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    (home / ".codex").mkdir(parents=True)
    cwd.mkdir()
    (home / ".codex" / "config.toml").write_text(
        '[mcp_servers.other]\ncommand = "node"\n\n'
        '[mcp_servers.hydra]\ncommand = "python"\nargs = ["-m", "hydra_aci", "mcp"]\n',
        encoding="utf-8",
    )
    (cwd / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "existing": {"command": "node"},
                "hydra": {"command": sys.executable, "args": ["-m", "hydra_aci", "mcp"]},
            }
        }),
        encoding="utf-8",
    )
    (cwd / "opencode.json").write_text(
        json.dumps({
            "mcp": {
                "hydra": {
                    "type": "local",
                    "command": [sys.executable, "-m", "hydra_aci", "mcp"],
                }
            }
        }),
        encoding="utf-8",
    )

    report = detect_harnesses(home=home, cwd=cwd)

    by_name = {item["harness"]: item for item in report["harnesses"]}
    assert by_name["codex"]["hydra_installed"] is True
    assert set(by_name["codex"]["mcp_server_names"]) == {"other", "hydra"}
    assert by_name["cursor"]["hydra_installed"] is True
    assert set(by_name["cursor"]["mcp_server_names"]) == {"existing", "hydra"}
    assert by_name["opencode"]["hydra_installed"] is True
    assert by_name["opencode"]["hydra_command"] == [sys.executable, "-m", "hydra_aci", "mcp"]


def test_detect_harnesses_reports_openclaw_ambiguity_without_crashing(tmp_path):
    from hydra_aci.cli.connect import detect_harnesses

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    for agent_id in ("research", "ops"):
        agent = home / ".openclaw" / "agents" / agent_id / "agent.json"
        agent.parent.mkdir(parents=True)
        agent.write_text(json.dumps({"name": agent_id}), encoding="utf-8")

    report = detect_harnesses(home=home, cwd=cwd)

    by_name = {item["harness"]: item for item in report["harnesses"]}
    openclaw = by_name["openclaw"]
    assert openclaw["config_path"] is None
    assert openclaw["path_resolution_error"]
    assert "Multiple OpenClaw agent configs" in openclaw["path_resolution_error"]


def test_cli_dry_run_outputs_plan_without_writing(tmp_path, capsys):
    from hydra_aci.cli.connect import main

    path = tmp_path / "config.toml"

    code = main(["install", "codex", "--config", str(path), "--dry-run"])

    out = capsys.readouterr().out
    assert code == 0
    assert "[mcp_servers.hydra]" in out
    assert not path.exists()


def test_cli_install_accepts_python_arg_and_backup(tmp_path, capsys):
    from hydra_aci.cli.connect import main

    path = tmp_path / ".mcp.json"
    original = json.dumps({"mcpServers": {"existing": {"command": "node"}}})
    path.write_text(original, encoding="utf-8")
    python_path = str(tmp_path / "python-custom")

    code = main([
        "install",
        "cursor",
        "--config",
        str(path),
        "--python",
        python_path,
        "--arg=-m",
        "--arg=hydra_aci",
        "--arg=mcp",
        "--backup",
    ])

    out = capsys.readouterr().out
    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert code == 0
    assert server["command"] == python_path
    assert server["args"] == ["-m", "hydra_aci", "mcp"]
    assert path.with_name(".mcp.json.bak").read_text(encoding="utf-8") == original
    assert "backup at" in out


def test_cli_install_scope_project_selects_known_project_path(tmp_path, capsys):
    from hydra_aci.cli.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"

    code = main([
        "install",
        "codex",
        "--home",
        str(home),
        "--cwd",
        str(cwd),
        "--scope",
        "project",
    ])

    out = capsys.readouterr().out
    path = cwd / ".codex" / "config.toml"
    assert code == 0
    assert path.exists()
    assert f"at {path}" in out


def test_cli_install_use_native_cli_writes_hydra_mcp_command(tmp_path):
    from hydra_aci.cli.connect import main

    path = tmp_path / ".mcp.json"

    code = main([
        "install",
        "cursor",
        "--config",
        str(path),
        "--use-native-cli",
        "--site",
        "https://example.com/",
    ])

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert code == 0
    assert server["command"] == "hydra-mcp"
    assert server["args"] == ["--site", "https://example.com/"]


def test_cli_uninstall_removes_hydra_server(tmp_path, capsys):
    from hydra_aci.cli.connect import main

    path = tmp_path / ".mcp.json"

    install_code = main(["install", "cursor", "--config", str(path)])
    uninstall_code = main(["uninstall", "cursor", "--config", str(path)])

    out = capsys.readouterr().out
    data = json.loads(path.read_text(encoding="utf-8"))
    assert install_code == 0
    assert uninstall_code == 0
    assert "cursor: removed" in out
    assert "hydra" not in data["mcpServers"]


def test_setup_harnesses_installs_multiple_harnesses_without_verify(tmp_path):
    from hydra_aci.cli.connect import setup_harnesses

    home = tmp_path / "home"
    cwd = tmp_path / "project"

    report = setup_harnesses(
        ["codex", "cursor"],
        home=home,
        cwd=cwd,
    )

    assert report["ok"] is True
    assert report["summary"]["installed"] == 2
    assert report["summary"]["failed"] == 0
    assert report["results"][0]["harness"] == "codex"
    assert report["results"][1]["harness"] == "cursor"
    assert (home / ".codex" / "config.toml").exists()
    assert (cwd / ".mcp.json").exists()


def test_cli_setup_all_writes_public_testing_configs(tmp_path, capsys):
    from hydra_aci.cli.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"

    code = main([
        "setup",
        "--all",
        "--home",
        str(home),
        "--cwd",
        str(cwd),
    ])

    out = capsys.readouterr().out
    assert code == 0
    assert "Hydra setup: ok" in out
    assert "codex" in out
    assert "claude-code" in out
    assert (home / ".codex" / "config.toml").exists()
    assert (cwd / ".mcp.json").exists()
    assert (cwd / ".gemini" / "settings.json").exists()
    assert (cwd / "opencode.json").exists()


def test_hydra_setup_entrypoint_runs_setup_flow(tmp_path, capsys):
    from hydra_aci.cli.connect import setup_main

    home = tmp_path / "home"
    cwd = tmp_path / "project"

    code = setup_main([
        "codex",
        "--home",
        str(home),
        "--cwd",
        str(cwd),
    ])

    out = capsys.readouterr().out
    assert code == 0
    assert "Hydra setup: ok" in out
    assert (home / ".codex" / "config.toml").exists()




def test_cli_detect_json_outputs_report(tmp_path, capsys):
    from hydra_aci.cli.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(["detect", "--home", str(home), "--cwd", str(cwd), "--json"])

    out = capsys.readouterr().out
    report = json.loads(out)
    assert code == 0
    assert report["python"] == sys.executable
    assert "harnesses" in report
    assert any(item["harness"] == "codex" for item in report["harnesses"])






































def test_openclaw_install_writes_new_agent_config(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "agent.json"

    result = install_harness("openclaw", config_path=path, env={"HYDRA_VAULT_KEY": "abc"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcp"]["servers"]["hydra"]
    assert result.changed is True
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci", "mcp"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "abc"


def test_openclaw_install_uses_discovered_single_agent_without_config(tmp_path):
    from hydra_aci.cli.connect import install_harness

    agent = tmp_path / ".openclaw" / "agents" / "research-agent" / "agent.json"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"name": "research-agent"}), encoding="utf-8")

    result = install_harness("openclaw", home=tmp_path)

    data = json.loads(agent.read_text(encoding="utf-8"))
    assert result.config_path == agent
    assert "hydra" in data["mcp"]["servers"]


def test_openclaw_install_preserves_existing_strict_json(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "agent.json"
    path.write_text(
        json.dumps({
            "name": "research-agent",
            "mcp": {"servers": {"existing": {"command": "node", "args": ["server.js"]}}},
        }),
        encoding="utf-8",
    )

    install_harness("openclaw", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["name"] == "research-agent"
    assert "existing" in data["mcp"]["servers"]
    assert "hydra" in data["mcp"]["servers"]


def test_openclaw_install_accepts_json5_subset(tmp_path):
    from hydra_aci.cli.connect import install_harness

    path = tmp_path / "agent.json"
    path.write_text(
        """
        {
          // OpenClaw agent config with JSON5 conveniences
          name: "research-agent",
          mcp: {
            servers: {
              existing: { command: "node", args: ["server.js"], },
            },
          },
        }
        """,
        encoding="utf-8",
    )

    install_harness("openclaw", config_path=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["name"] == "research-agent"
    assert "existing" in data["mcp"]["servers"]
    assert "hydra" in data["mcp"]["servers"]


# ---------------------------------------------------------------------------
# Task 15: harness tiers
# ---------------------------------------------------------------------------








# ---------------------------------------------------------------------------
# Task 15: compatibility matrix (derived from real verify_harness reports)
# ---------------------------------------------------------------------------












# ---------------------------------------------------------------------------
# Task 15: capability manifest + negotiation
# ---------------------------------------------------------------------------








