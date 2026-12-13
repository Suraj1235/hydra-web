import json
import os
import sys
from pathlib import Path


def test_mcp_spec_defaults_to_current_python():
    from hydra_aci.harness import build_mcp_server_spec

    spec = build_mcp_server_spec()

    assert spec.command == sys.executable
    assert spec.args == ["-m", "hydra_aci.mcp_server"]
    assert spec.env == {}


def test_mcp_spec_authorize_adds_startup_flag():
    from hydra_aci.harness import build_mcp_server_spec

    spec = build_mcp_server_spec(authorize=True)

    assert spec.args == ["-m", "hydra_aci.mcp_server", "--authorize"]


def test_codex_install_plan_renders_toml(tmp_path):
    from hydra_aci.harness import build_install_plan

    path = tmp_path / "config.toml"
    plan = build_install_plan("codex", config_path=path, env={"HYDRA_VAULT_KEY": "abc"})

    assert plan.harness == "codex"
    assert plan.config_path == path
    assert plan.format == "toml"
    assert "[mcp_servers.hydra]" in plan.rendered
    assert f"command = {json.dumps(sys.executable)}" in plan.rendered
    assert 'args = ["-m", "hydra_aci.mcp_server"]' in plan.rendered
    assert '[mcp_servers.hydra.env]' in plan.rendered
    assert 'HYDRA_VAULT_KEY = "abc"' in plan.rendered


def test_codex_install_is_idempotent(tmp_path):
    from hydra_aci.harness import install_harness

    path = tmp_path / "config.toml"

    first = install_harness("codex", config_path=path)
    second = install_harness("codex", config_path=path)

    text = path.read_text(encoding="utf-8")
    assert first.changed is True
    assert second.changed is False
    assert text.count("[mcp_servers.hydra]") == 1


def test_codex_install_replaces_existing_hydra_block(tmp_path):
    from hydra_aci.harness import install_harness

    path = tmp_path / "config.toml"
    path.write_text(
        '[mcp_servers.other]\ncommand = "other"\n\n'
        '[mcp_servers.hydra]\ncommand = "old"\nargs = ["old"]\n\n'
        '[projects."D:/work"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )

    install_harness("codex", config_path=path, authorize=True)

    text = path.read_text(encoding="utf-8")
    assert text.count("[mcp_servers.hydra]") == 1
    assert 'command = "old"' not in text
    assert 'args = ["-m", "hydra_aci.mcp_server", "--authorize"]' in text
    assert "[mcp_servers.other]" in text
    assert '[projects."D:/work"]' in text


def test_claude_code_install_writes_mcp_json(tmp_path):
    from hydra_aci.harness import install_harness

    path = tmp_path / ".mcp.json"

    result = install_harness("claude-code", config_path=path, env={"HYDRA_VAULT_KEY": "abc"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert result.changed is True
    assert server["type"] == "stdio"
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci.mcp_server"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "abc"


def test_json_install_preserves_existing_servers(tmp_path):
    from hydra_aci.harness import install_harness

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
    from hydra_aci.harness import install_harness, uninstall_harness

    path = tmp_path / "config.toml"
    path.write_text(
        '[mcp_servers.other]\ncommand = "other"\n\n'
        '[projects."D:/work"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    install_harness("codex", config_path=path, authorize=True)

    result = uninstall_harness("codex", config_path=path)

    text = path.read_text(encoding="utf-8")
    assert result.changed is True
    assert result.removed is True
    assert "[mcp_servers.hydra]" not in text
    assert "[mcp_servers.hydra.env]" not in text
    assert "[mcp_servers.other]" in text
    assert '[projects."D:/work"]' in text


def test_uninstall_harness_is_noop_when_codex_block_missing(tmp_path):
    from hydra_aci.harness import uninstall_harness

    path = tmp_path / "config.toml"
    original = '[mcp_servers.other]\ncommand = "other"\n\n'
    path.write_text(original, encoding="utf-8")

    result = uninstall_harness("codex", config_path=path)

    assert result.changed is False
    assert result.removed is False
    assert path.read_text(encoding="utf-8") == original


def test_uninstall_harness_removes_json_server_and_preserves_existing_servers(tmp_path):
    from hydra_aci.harness import install_harness, uninstall_harness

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
    from hydra_aci.harness import install_harness

    path = tmp_path / "settings.json"

    result = install_harness("gemini-cli", config_path=path, env={"HYDRA_VAULT_KEY": "$HYDRA_VAULT_KEY"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert result.changed is True
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci.mcp_server"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "$HYDRA_VAULT_KEY"
    assert "type" not in server


def test_antigravity_install_writes_shared_mcp_config(tmp_path):
    from hydra_aci.harness import install_harness

    path = tmp_path / "mcp_config.json"

    result = install_harness("antigravity", config_path=path, env={"HYDRA_VAULT_KEY": "$HYDRA_VAULT_KEY"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert result.changed is True
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci.mcp_server"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "$HYDRA_VAULT_KEY"
    assert "type" not in server


def test_antigravity_default_config_path_uses_shared_gemini_config(monkeypatch, tmp_path):
    from hydra_aci.harness import default_config_path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert default_config_path("antigravity") == tmp_path / ".gemini" / "config" / "mcp_config.json"


def test_default_config_path_honors_known_scopes(monkeypatch, tmp_path):
    from hydra_aci.harness import default_config_path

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
    from hydra_aci.harness import default_config_path

    try:
        default_config_path("antigravity", home=tmp_path, cwd=tmp_path, scope="project")
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("expected unsupported scope to fail clearly")

    assert "does not support scope 'project'" in message
    assert "--config" in message


def test_openclaw_default_config_path_uses_hydra_agent_when_none_exist(tmp_path):
    from hydra_aci.harness import default_config_path

    path = default_config_path("openclaw", home=tmp_path)

    assert path == tmp_path / ".openclaw" / "agents" / "hydra" / "agent.json"
    assert "<agentId>" not in str(path)


def test_openclaw_default_config_path_discovers_single_existing_agent(tmp_path):
    from hydra_aci.harness import default_config_path

    agent = tmp_path / ".openclaw" / "agents" / "research-agent" / "agent.json"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"name": "research-agent"}), encoding="utf-8")

    assert default_config_path("openclaw", home=tmp_path) == agent


def test_openclaw_default_config_path_fails_when_multiple_agents_exist(tmp_path):
    from hydra_aci.harness import default_config_path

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
    assert "hydra-connect install openclaw --config" in message


def test_gemini_alias_preserves_existing_settings(tmp_path):
    from hydra_aci.harness import install_harness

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
    from hydra_aci.harness import install_harness

    path = tmp_path / "opencode.json"

    result = install_harness("opencode", config_path=path, env={"HYDRA_VAULT_KEY": "{env:HYDRA_VAULT_KEY}"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcp"]["hydra"]
    assert result.changed is True
    assert data["$schema"] == "https://opencode.ai/config.json"
    assert server["type"] == "local"
    assert server["command"] == [sys.executable, "-m", "hydra_aci.mcp_server"]
    assert server["enabled"] is True
    assert server["environment"]["HYDRA_VAULT_KEY"] == "{env:HYDRA_VAULT_KEY}"


def test_opencode_install_preserves_existing_config(tmp_path):
    from hydra_aci.harness import install_harness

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
    from hydra_aci.harness import install_harness, uninstall_harness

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
    from hydra_aci.harness import install_harness, uninstall_harness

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
    from hydra_aci.harness import install_harness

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
    from hydra_aci.harness import install_harness

    path = tmp_path / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"existing": {"command": "node"}}}), encoding="utf-8")
    first_backup = path.with_name(".mcp.json.bak")
    first_backup.write_text("older backup", encoding="utf-8")

    result = install_harness("cursor", config_path=path, backup=True)

    assert result.backup_path == path.with_name(".mcp.json.bak.1")
    assert first_backup.read_text(encoding="utf-8") == "older backup"


def test_dry_run_does_not_write_file(tmp_path):
    from hydra_aci.harness import install_harness

    path = tmp_path / "config.toml"

    result = install_harness("codex", config_path=path, dry_run=True)

    assert result.changed is True
    assert result.dry_run is True
    assert not path.exists()


def test_doctor_reports_core_imports():
    from hydra_aci.harness import doctor

    report = doctor()

    assert report["readiness"]["package_health"] is True
    assert report["readiness"]["mcp_stdio_ready"] is True
    assert report["checks"]["hydra_aci.mcp_server"]["ok"] is True
    assert report["checks"]["hydra_aci.sdk"]["ok"] is True


def test_doctor_reports_public_readiness_sections(tmp_path):
    from hydra_aci.harness import doctor

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    report = doctor(home=home, cwd=cwd)

    assert report["ok"] is True
    assert report["readiness"]["package_health"] is True
    assert report["readiness"]["ready_for_harness_use"] is False
    assert report["readiness"]["advanced_authorized"] is False
    assert report["checks"]["hydra_aci.mcp_engine"]["ok"] is True
    assert report["commands"]["stdio_module"]["ok"] is True
    assert report["harness_summary"]["configured_harnesses"] == 0
    assert report["harness_summary"]["supported_harnesses"] >= 1
    assert any("hydra-connect setup" in step for step in report["next_steps"])


def test_doctor_core_install_is_healthy_without_optional_browser_extra(tmp_path, monkeypatch):
    from hydra_aci import harness

    real_check = harness._check_import

    def without_browser(module_name):
        if module_name == "playwright.async_api":
            return {"ok": False, "detail": "not installed"}
        return real_check(module_name)

    monkeypatch.setattr(harness, "_check_import", without_browser)
    report = harness.doctor(home=tmp_path / "home", cwd=tmp_path / "project")

    assert report["ok"] is True
    assert report["readiness"]["package_health"] is True
    assert report["checks"]["playwright"]["required"] is False
    assert any("hydra-aci[browser]" in item for item in report["remediation"])


def test_doctor_marks_harness_ready_when_hydra_is_configured(tmp_path, monkeypatch):
    from hydra_aci.harness import doctor, install_harness

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()
    source_root = str(Path(__file__).resolve().parents[1])
    existing_pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(
            item for item in (source_root, existing_pythonpath) if item
        ),
    )
    install_harness("codex", home=home, cwd=cwd)

    report = doctor(home=home, cwd=cwd)

    assert report["readiness"]["ready_for_harness_use"] is True
    assert report["harness_summary"]["configured_harnesses"] == 1
    assert "codex" in report["harness_summary"]["configured"]
    assert not any("hydra-connect setup" in step for step in report["remediation"])


def test_connect_doctor_json_accepts_home_and_cwd_overrides(tmp_path, capsys):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(["doctor", "--home", str(home), "--cwd", str(cwd), "--json"])
    output = capsys.readouterr().out
    payload = json.loads(output)

    assert code == 0
    assert payload["home"] == str(home)
    assert payload["cwd"] == str(cwd)
    assert payload["readiness"]["package_health"] is True
    assert "next_steps" in payload


def test_detect_harnesses_reports_default_paths_and_python(tmp_path):
    from hydra_aci.harness import detect_harnesses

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
    from hydra_aci.harness import detect_harnesses

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    (home / ".codex").mkdir(parents=True)
    cwd.mkdir()
    (home / ".codex" / "config.toml").write_text(
        '[mcp_servers.other]\ncommand = "node"\n\n'
        '[mcp_servers.hydra]\ncommand = "python"\nargs = ["-m", "hydra_aci.mcp_server"]\n',
        encoding="utf-8",
    )
    (cwd / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "existing": {"command": "node"},
                "hydra": {"command": sys.executable, "args": ["-m", "hydra_aci.mcp_server"]},
            }
        }),
        encoding="utf-8",
    )
    (cwd / "opencode.json").write_text(
        json.dumps({
            "mcp": {
                "hydra": {
                    "type": "local",
                    "command": [sys.executable, "-m", "hydra_aci.mcp_server"],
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
    assert by_name["opencode"]["hydra_command"] == [sys.executable, "-m", "hydra_aci.mcp_server"]


def test_detect_harnesses_reports_openclaw_ambiguity_without_crashing(tmp_path):
    from hydra_aci.harness import detect_harnesses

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
    from hydra_aci.connect import main

    path = tmp_path / "config.toml"

    code = main(["install", "codex", "--config", str(path), "--dry-run"])

    out = capsys.readouterr().out
    assert code == 0
    assert "[mcp_servers.hydra]" in out
    assert not path.exists()


def test_cli_install_accepts_python_arg_and_backup(tmp_path, capsys):
    from hydra_aci.connect import main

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
        "--arg=hydra_aci.mcp_server",
        "--authorize",
        "--backup",
    ])

    out = capsys.readouterr().out
    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert code == 0
    assert server["command"] == python_path
    assert server["args"] == ["-m", "hydra_aci.mcp_server", "--authorize"]
    assert path.with_name(".mcp.json.bak").read_text(encoding="utf-8") == original
    assert "backup at" in out


def test_cli_install_scope_project_selects_known_project_path(tmp_path, capsys):
    from hydra_aci.connect import main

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
    from hydra_aci.connect import main

    path = tmp_path / ".mcp.json"

    code = main([
        "install",
        "cursor",
        "--config",
        str(path),
        "--use-native-cli",
        "--authorize",
    ])

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["hydra"]
    assert code == 0
    assert server["command"] == "hydra-mcp"
    assert server["args"] == ["--authorize"]


def test_cli_uninstall_removes_hydra_server(tmp_path, capsys):
    from hydra_aci.connect import main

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
    from hydra_aci.harness import setup_harnesses

    home = tmp_path / "home"
    cwd = tmp_path / "project"

    report = setup_harnesses(
        ["codex", "cursor"],
        home=home,
        cwd=cwd,
        verify=False,
    )

    assert report["ok"] is True
    assert report["summary"]["installed"] == 2
    assert report["summary"]["failed"] == 0
    assert report["results"][0]["harness"] == "codex"
    assert report["results"][1]["harness"] == "cursor"
    assert (home / ".codex" / "config.toml").exists()
    assert (cwd / ".mcp.json").exists()


def test_cli_setup_all_writes_public_testing_configs(tmp_path, capsys):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"

    code = main([
        "setup",
        "--all",
        "--home",
        str(home),
        "--cwd",
        str(cwd),
        "--no-verify",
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
    from hydra_aci.connect import setup_main

    home = tmp_path / "home"
    cwd = tmp_path / "project"

    code = setup_main([
        "codex",
        "--home",
        str(home),
        "--cwd",
        str(cwd),
        "--no-verify",
    ])

    out = capsys.readouterr().out
    assert code == 0
    assert "Hydra setup: ok" in out
    assert (home / ".codex" / "config.toml").exists()


def test_cli_doctor_json_outputs_report(capsys):
    from hydra_aci.connect import main

    code = main(["doctor", "--json"])

    out = capsys.readouterr().out
    report = json.loads(out)
    assert code in (0, 1)
    assert report["readiness"]["package_health"] is True


def test_cli_detect_json_outputs_report(tmp_path, capsys):
    from hydra_aci.connect import main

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


def _write_fake_mcp_server(
    path: Path,
    *,
    tools=None,
    execute_error=False,
    execute_extra=None,
    realtime=False,
    phase_progress=False,
):
    tools = tools or ["navigate", "hydra_execute"]
    path.write_text(
        "import json, sys\n"
        f"TOOLS = {tools!r}\n"
        f"EXECUTE_ERROR = {execute_error!r}\n"
        f"EXECUTE_EXTRA = {execute_extra!r}\n"
        f"REALTIME = {realtime!r}\n"
        f"PHASE_PROGRESS = {phase_progress!r}\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {'protocolVersion': '2024-11-05'}}), flush=True)\n"
        "    elif req.get('method') == 'ping':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {}}), flush=True)\n"
        "    elif req.get('method') == 'logging/setLevel':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {}}), flush=True)\n"
        "    elif req.get('method') == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {'tools': [{'name': name} for name in TOOLS]}}), flush=True)\n"
        "    elif req.get('method') == 'prompts/list':\n"
        "        prompts = ['hydra_execute_web_task', 'hydra_mount_web_session', 'hydra_inspect_current_session']\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {'prompts': [{'name': name} for name in prompts]}}), flush=True)\n"
        "    elif req.get('method') == 'prompts/get':\n"
        "        text = 'Use hydra_execute for the requested web task.'\n"
        "        result = {'description': 'Run a one-shot HYDRA web task.', 'messages': [{'role': 'user', 'content': {'type': 'text', 'text': text}}]}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n"
        "    elif req.get('method') == 'tools/call':\n"
        "        args = req.get('params', {}).get('arguments', {})\n"
        "        payload = {'status': 'completed (api-first)', 'api_first': True, 'target': args.get('target')}\n"
        "        payload.update(EXECUTE_EXTRA or {})\n"
        "        result = {'isError': EXECUTE_ERROR, 'content': [{'type': 'text', 'text': json.dumps(payload)}]}\n"
        "        if req.get('id') == 9 and req.get('params', {}).get('_meta', {}).get('progressToken') and REALTIME:\n"
        "            token = req.get('params', {}).get('_meta', {}).get('progressToken')\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': token, 'progress': 1, 'total': 100}}), flush=True)\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'level': 'info', 'logger': 'hydra_aci.mcp_engine', 'data': {'event': 'tool_call_started', 'tool': req.get('params', {}).get('name')}}}), flush=True)\n"
        "            if PHASE_PROGRESS:\n"
        "                print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': token, 'progress': 15, 'total': 100, 'message': 'Hydra phase: scout'}}), flush=True)\n"
        "                print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': token, 'progress': 20, 'total': 100, 'message': 'Hydra H1: api_surface_found'}}), flush=True)\n"
        "                print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': token, 'progress': 70, 'total': 100, 'message': 'Hydra route selected: api_call'}}), flush=True)\n"
        "                print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'level': 'info', 'logger': 'hydra_aci.mcp_engine', 'data': {'event': 'hydra_context_progress', 'context': {'type': 'route', 'route': 'api_call'}}}}), flush=True)\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': token, 'progress': 100, 'total': 100}}), flush=True)\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'level': 'info', 'logger': 'hydra_aci.mcp_engine', 'data': {'event': 'tool_call_completed', 'tool': req.get('params', {}).get('name')}}}), flush=True)\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n",
        encoding="utf-8",
    )


def _write_fake_realtime_mcp_server(path: Path):
    path.write_text(
        "import json, sys\n"
        "navigated = False\n"
        "static_tools = ['navigate', 'hydra_execute']\n"
        "dynamic_tools = ['navigate', 'hydra_execute', 'ordinary_page_button', 'extract_page_content']\n"
        "capabilities = [{'id': 'cap_extract', 'name': 'fixture__extract_page_content', 'tool_name': 'extract_page_content'}]\n"
        "prompts = ['hydra_execute_web_task', 'hydra_mount_web_session', 'hydra_inspect_current_session']\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    method = req.get('method')\n"
        "    if method == 'initialize':\n"
        "        result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {'listChanged': True}, 'resources': {'listChanged': True}}}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n"
        "    elif method == 'ping':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {}}), flush=True)\n"
        "    elif method == 'tools/list':\n"
        "        names = dynamic_tools if navigated else static_tools\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {'tools': [{'name': name} for name in names]}}), flush=True)\n"
        "    elif method == 'prompts/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {'prompts': [{'name': name} for name in prompts]}}), flush=True)\n"
        "    elif method == 'prompts/get':\n"
        "        text = 'Use hydra_execute for the requested web task.'\n"
        "        result = {'description': 'Run a one-shot HYDRA web task.', 'messages': [{'role': 'user', 'content': {'type': 'text', 'text': text}}]}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n"
        "    elif method == 'resources/list':\n"
        "        resources = [{'uri': 'hydra://hydra/capabilities'}, {'uri': 'hydra://hydra/tools/static'}]\n"
        "        if navigated:\n"
        "            resources.extend([{'uri': 'hydra://session/current'}, {'uri': 'hydra://session/current/tools'}, {'uri': 'hydra://session/current/capabilities'}, {'uri': 'hydra://session/current/tools/extract_page_content'}])\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {'resources': resources}}), flush=True)\n"
        "    elif method == 'resources/read':\n"
        "        uri = req.get('params', {}).get('uri')\n"
        "        if uri == 'hydra://session/current/tools':\n"
        "            text = json.dumps({'tools': [{'name': name} for name in dynamic_tools]})\n"
        "            result = {'contents': [{'uri': uri, 'mimeType': 'application/json', 'text': text}]}\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n"
        "        elif uri == 'hydra://session/current/capabilities':\n"
        "            text = json.dumps({'capabilities': capabilities})\n"
        "            result = {'contents': [{'uri': uri, 'mimeType': 'application/json', 'text': text}]}\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n"
        "        else:\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'error': {'code': -32002, 'message': 'Resource not found'}}), flush=True)\n"
        "    elif method == 'resources/subscribe':\n"
        "        uri = req.get('params', {}).get('uri')\n"
        "        if navigated and uri == 'hydra://session/current/tools':\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': {}}), flush=True)\n"
        "        else:\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'error': {'code': -32002, 'message': 'Resource not found'}}), flush=True)\n"
        "    elif method == 'tools/call' and req.get('params', {}).get('name') == 'navigate':\n"
        "        navigated = True\n"
        "        result = {'isError': False, 'content': [{'type': 'text', 'text': 'navigated'}]}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'}), flush=True)\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/resources/list_changed'}), flush=True)\n"
        "    elif method == 'tools/call' and req.get('params', {}).get('name') == 'extract_page_content':\n"
        "        result = {'isError': False, 'content': [{'type': 'text', 'text': 'ordinary page content'}]}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)\n",
        encoding="utf-8",
    )


def test_verify_harness_smokes_configured_stdio_mcp_server(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness("cursor", config_path=config)

    assert report["ok"] is True
    assert report["checks"]["initialize"]["ok"] is True
    assert report["checks"]["ping"]["ok"] is True
    assert report["checks"]["tools_list"]["ok"] is True
    assert report["checks"]["prompts_list"]["ok"] is True
    assert report["checks"]["hydra_prompt_get"]["ok"] is True
    assert report["checks"]["required_tools"]["ok"] is True
    assert report["tools"] == ["navigate", "hydra_execute"]
    assert report["prompts"] == [
        "hydra_execute_web_task",
        "hydra_mount_web_session",
        "hydra_inspect_current_session",
    ]
    assert report["remediation"] == []


def test_verify_harness_execute_smoke_calls_hydra_execute(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness(
        "cursor",
        config_path=config,
        execute_smoke=True,
        smoke_target="http://127.0.0.1/smoke",
        smoke_goal="hydra smoke status",
    )

    assert report["ok"] is True
    assert report["checks"]["hydra_execute_smoke"]["ok"] is True
    assert report["execute_smoke"]["isError"] is False
    assert report["execute_smoke"]["status"] == "completed (api-first)"
    assert report["execute_smoke"]["api_first"] is True


def test_verify_harness_realtime_smoke_checks_progress_and_logs_before_response(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script, realtime=True, phase_progress=True)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness(
        "cursor",
        config_path=config,
        realtime_smoke=True,
        smoke_target="http://127.0.0.1/realtime-smoke",
        smoke_goal="hydra smoke status",
    )

    assert report["ok"] is True
    assert report["checks"]["mcp_realtime_smoke"]["ok"] is True
    realtime = report["realtime_smoke"]
    assert realtime["progress_received"] is True
    assert realtime["log_received"] is True
    assert realtime["progress_before_response"] is True
    assert realtime["log_before_response"] is True
    assert realtime["phase_progress_received"] is True
    assert realtime["phase_progress_before_response"] is True
    assert realtime["context_log_received"] is True
    assert realtime["context_log_before_response"] is True
    assert realtime["phase_messages"] == [
        "Hydra phase: scout",
        "Hydra H1: api_surface_found",
        "Hydra route selected: api_call",
    ]
    assert realtime["progress_token"] == "hydra-connect-realtime"


def test_verify_harness_session_smoke_observes_navigate_notification_and_new_tools(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_realtime_mcp.py"
    _write_fake_realtime_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness(
        "cursor",
        config_path=config,
        session_smoke=True,
        smoke_target="http://127.0.0.1/ordinary",
    )

    assert report["ok"] is True
    assert report["checks"]["mcp_session_smoke"]["ok"] is True
    assert report["session_smoke"]["notification_received"] is True
    assert report["session_smoke"]["resource_notification_received"] is True
    assert report["session_smoke"]["resource_count"] == 6
    assert report["session_smoke"]["resource_read"]["ok"] is True
    assert report["session_smoke"]["resource_read"]["tool_count"] == 4
    assert report["session_smoke"]["capability_read"]["ok"] is True
    assert report["session_smoke"]["capability_read"]["capability_count"] == 1
    assert report["session_smoke"]["resource_subscribe"]["ok"] is True
    assert report["session_smoke"]["dynamic_tool_count"] == 2
    assert report["session_smoke"]["dynamic_tools"] == [
        "ordinary_page_button",
        "extract_page_content",
    ]
    assert report["session_smoke"]["dynamic_tool_call"]["ok"] is True
    assert report["session_smoke"]["dynamic_tool_call"]["tool"] == "extract_page_content"


def test_verify_harness_execute_smoke_summarizes_large_payload(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(
        script,
        execute_extra={
            "tools": [{"name": "tool", "description": "x" * 1000}],
            "trace": [{"tool": "hydraSmokeStatus", "status": "success"}],
            "execution_context": {
                "route_selected": "api_call",
                "fallback_reason": "structured surface matched",
                "terminal": True,
            },
        },
    )
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness(
        "cursor",
        config_path=config,
        execute_smoke=True,
        smoke_target="http://127.0.0.1/smoke",
    )

    smoke = report["execute_smoke"]
    assert "tools" not in smoke
    assert '"tools"' not in smoke["text_preview"]
    assert smoke["trace_count"] == 1
    assert smoke["route_selected"] == "api_call"
    assert len(smoke["text_preview"]) < 600


def test_verify_harness_execute_smoke_reports_mcp_tool_error(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script, execute_error=True)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness(
        "cursor",
        config_path=config,
        execute_smoke=True,
        smoke_target="http://127.0.0.1/smoke",
        smoke_goal="hydra smoke status",
    )

    assert report["ok"] is False
    assert report["checks"]["hydra_execute_smoke"]["ok"] is False


def test_verify_harness_accepts_utf8_bom_json_config(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8-sig",
    )

    report = verify_harness("cursor", config_path=config)

    assert report["ok"] is True


def test_verify_harness_reports_missing_hydra_server(tmp_path):
    from hydra_aci.harness import verify_harness

    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"other": {"command": sys.executable}}}),
        encoding="utf-8",
    )

    report = verify_harness("cursor", config_path=config)

    assert report["ok"] is False
    assert report["checks"]["hydra_configured"]["ok"] is False
    assert "hydra" in report["checks"]["hydra_configured"]["detail"]
    assert any("hydra-connect install cursor --config" in item for item in report["remediation"])
    assert any(str(config) in item for item in report["remediation"])


def test_verify_harness_remediation_for_missing_config(tmp_path):
    from hydra_aci.harness import verify_harness

    config = tmp_path / "missing.mcp.json"

    report = verify_harness("cursor", config_path=config)

    assert report["ok"] is False
    assert report["checks"]["config_exists"]["ok"] is False
    assert any("hydra-connect detect --json" in item for item in report["remediation"])
    assert any("hydra-connect install cursor --config" in item for item in report["remediation"])
    assert any(str(config) in item for item in report["remediation"])


def test_verify_harness_remediation_for_unlaunchable_command(tmp_path):
    from hydra_aci.harness import verify_harness

    config = tmp_path / ".mcp.json"
    missing_command = tmp_path / "missing-python"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": str(missing_command),
                    "args": ["-m", "hydra_aci.mcp_server"],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness("cursor", config_path=config)

    assert report["ok"] is False
    assert report["checks"]["process_started"]["ok"] is False
    assert any(str(missing_command) in item for item in report["remediation"])
    assert any(sys.executable in item for item in report["remediation"])


def test_verify_harness_fails_when_required_tools_missing(tmp_path):
    from hydra_aci.harness import verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script, tools=["hydra_execute"])
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness("cursor", config_path=config)

    assert report["ok"] is False
    assert report["checks"]["required_tools"]["ok"] is False
    assert "navigate" in report["checks"]["required_tools"]["detail"]
    assert any("required Hydra MCP tools" in item for item in report["remediation"])


def test_cli_verify_json_outputs_report(tmp_path, capsys):
    from hydra_aci.connect import main

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    code = main(["verify", "cursor", "--config", str(config), "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["ok"] is True
    assert report["checks"]["ping"]["ok"] is True
    assert report["tools"] == ["navigate", "hydra_execute"]


def test_cli_verify_text_prints_remediation(tmp_path, capsys):
    from hydra_aci.connect import main

    config = tmp_path / "missing.mcp.json"

    code = main(["verify", "cursor", "--config", str(config)])

    out = capsys.readouterr().out
    assert code == 1
    assert "Remediation:" in out
    assert "hydra-connect install cursor --config" in out
    assert str(config) in out


def test_cli_verify_execute_smoke_json_outputs_report(tmp_path, capsys):
    from hydra_aci.connect import main

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    code = main([
        "verify",
        "cursor",
        "--config",
        str(config),
        "--execute-smoke",
        "--smoke-target",
        "http://127.0.0.1/smoke",
        "--smoke-goal",
        "hydra smoke status",
        "--json",
    ])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["checks"]["hydra_execute_smoke"]["ok"] is True


def test_cli_verify_realtime_smoke_json_outputs_report(tmp_path, capsys):
    from hydra_aci.connect import main

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script, realtime=True, phase_progress=True)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    code = main([
        "verify",
        "cursor",
        "--config",
        str(config),
        "--realtime-smoke",
        "--smoke-target",
        "http://127.0.0.1/realtime-smoke",
        "--json",
    ])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["checks"]["mcp_realtime_smoke"]["ok"] is True
    assert report["realtime_smoke"]["progress_before_response"] is True
    assert report["realtime_smoke"]["log_before_response"] is True
    assert report["realtime_smoke"]["phase_progress_received"] is True
    assert report["realtime_smoke"]["context_log_received"] is True


def test_cli_verify_session_smoke_json_outputs_report(tmp_path, capsys):
    from hydra_aci.connect import main

    script = tmp_path / "fake_realtime_mcp.py"
    _write_fake_realtime_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    code = main([
        "verify",
        "cursor",
        "--config",
        str(config),
        "--session-smoke",
        "--smoke-target",
        "http://127.0.0.1/ordinary",
        "--json",
    ])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["checks"]["mcp_session_smoke"]["ok"] is True
    assert report["session_smoke"]["dynamic_tool_call"]["ok"] is True
    assert report["session_smoke"]["dynamic_tool_call"]["tool"] == "extract_page_content"


def test_openclaw_install_writes_new_agent_config(tmp_path):
    from hydra_aci.harness import install_harness

    path = tmp_path / "agent.json"

    result = install_harness("openclaw", config_path=path, env={"HYDRA_VAULT_KEY": "abc"})

    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcp"]["servers"]["hydra"]
    assert result.changed is True
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "hydra_aci.mcp_server"]
    assert server["env"]["HYDRA_VAULT_KEY"] == "abc"


def test_openclaw_install_uses_discovered_single_agent_without_config(tmp_path):
    from hydra_aci.harness import install_harness

    agent = tmp_path / ".openclaw" / "agents" / "research-agent" / "agent.json"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"name": "research-agent"}), encoding="utf-8")

    result = install_harness("openclaw", home=tmp_path)

    data = json.loads(agent.read_text(encoding="utf-8"))
    assert result.config_path == agent
    assert "hydra" in data["mcp"]["servers"]


def test_openclaw_install_preserves_existing_strict_json(tmp_path):
    from hydra_aci.harness import install_harness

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
    from hydra_aci.harness import install_harness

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


def test_harness_tiers_cover_every_supported_harness():
    from hydra_aci.harness import HARNESS_TIERS, SUPPORTED_HARNESSES

    assert set(HARNESS_TIERS.keys()) == SUPPORTED_HARNESSES
    assert all(tier in (1, 2, 3) for tier in HARNESS_TIERS.values())


def test_harness_tier_marks_only_the_well_tested_harnesses_as_tier_one():
    from hydra_aci.harness import harness_tier

    assert harness_tier("codex") == 1
    assert harness_tier("claude-code") == 1
    assert harness_tier("cursor") == 1
    # Aliases resolve through the same normalization as the rest of the broker.
    assert harness_tier("claude") == 1
    # Harnesses that ride on a shared codepath without dedicated tests are
    # conservatively NOT tier 1.
    assert harness_tier("cline") > 1
    assert harness_tier("windsurf") > 1
    assert harness_tier("gemini-cli") > 1
    assert harness_tier("antigravity") > 1


def test_harness_tier_rejects_unsupported_harness():
    import pytest

    from hydra_aci.harness import harness_tier

    with pytest.raises(ValueError):
        harness_tier("not-a-real-harness")


# ---------------------------------------------------------------------------
# Task 15: compatibility matrix (derived from real verify_harness reports)
# ---------------------------------------------------------------------------


def test_compatibility_matrix_is_unknown_without_verify_results():
    from hydra_aci.harness import (
        COMPATIBILITY_CAPABILITIES,
        SUPPORTED_HARNESSES,
        build_compatibility_matrix,
    )

    matrix = build_compatibility_matrix()

    assert set(matrix.keys()) == SUPPORTED_HARNESSES
    for capabilities in matrix.values():
        assert set(capabilities.keys()) == set(COMPATIBILITY_CAPABILITIES)
        assert all(status == "UNKNOWN" for status in capabilities.values())


def test_compatibility_matrix_derives_pass_from_real_session_smoke_report(tmp_path):
    from hydra_aci.harness import build_compatibility_matrix, verify_harness

    script = tmp_path / "fake_realtime_mcp.py"
    _write_fake_realtime_mcp_server(script)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness(
        "cursor",
        config_path=config,
        session_smoke=True,
        smoke_target="http://127.0.0.1/ordinary",
    )
    assert report["ok"] is True  # ground the fixture before trusting the matrix

    matrix = build_compatibility_matrix({"cursor": report})

    assert matrix["cursor"]["mcp_install"] == "PASS"
    assert matrix["cursor"]["session"] == "PASS"
    assert matrix["cursor"]["resources"] == "PASS"
    assert matrix["cursor"]["dynamic_tools"] == "PASS"
    # Capabilities that were never exercised by this report stay honest.
    assert matrix["cursor"]["execute_smoke"] == "UNKNOWN"
    assert matrix["cursor"]["realtime_progress"] == "UNKNOWN"
    # Harnesses not present in `results` are untouched by the one real report.
    assert matrix["codex"]["session"] == "UNKNOWN"


def test_compatibility_matrix_derives_pass_from_real_execute_and_realtime_smoke(tmp_path):
    from hydra_aci.harness import build_compatibility_matrix, verify_harness

    script = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(script, realtime=True, phase_progress=True)
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps({
            "mcpServers": {
                "hydra": {
                    "command": sys.executable,
                    "args": [str(script)],
                }
            }
        }),
        encoding="utf-8",
    )

    report = verify_harness(
        "cursor",
        config_path=config,
        execute_smoke=True,
        realtime_smoke=True,
        smoke_target="http://127.0.0.1/smoke",
    )
    assert report["ok"] is True

    matrix = build_compatibility_matrix({"cursor": report})

    assert matrix["cursor"]["mcp_install"] == "PASS"
    assert matrix["cursor"]["execute_smoke"] == "PASS"
    assert matrix["cursor"]["realtime_progress"] == "PASS"
    assert matrix["cursor"]["session"] == "UNKNOWN"
    assert matrix["cursor"]["resources"] == "UNKNOWN"


def test_compatibility_matrix_derives_partial_and_unsupported_from_broken_reports(tmp_path):
    from hydra_aci.harness import build_compatibility_matrix, verify_harness

    missing_hydra_config = tmp_path / "missing_hydra.mcp.json"
    missing_hydra_config.write_text(
        json.dumps({"mcpServers": {"other": {"command": sys.executable}}}),
        encoding="utf-8",
    )
    missing_hydra_report = verify_harness("cursor", config_path=missing_hydra_config)
    assert missing_hydra_report["ok"] is False

    missing_config_report = verify_harness(
        "codex", config_path=tmp_path / "does-not-exist.toml"
    )
    assert missing_config_report["ok"] is False

    matrix = build_compatibility_matrix(
        {
            "cursor": missing_hydra_report,
            "codex": missing_config_report,
        }
    )

    # config_exists + config_parse passed, hydra_configured failed -> PARTIAL.
    assert matrix["cursor"]["mcp_install"] == "PARTIAL"
    # Not even config_exists passed -> UNSUPPORTED.
    assert matrix["codex"]["mcp_install"] == "UNSUPPORTED"
    assert matrix["cursor"]["execute_smoke"] == "UNKNOWN"


def test_compatibility_matrix_accepts_harness_aliases_as_result_keys(tmp_path):
    from hydra_aci.harness import build_compatibility_matrix, verify_harness

    config = tmp_path / "missing.mcp.json"
    report = verify_harness("claude-code", config_path=config)

    matrix = build_compatibility_matrix({"claude": report})

    assert matrix["claude-code"]["mcp_install"] == "UNSUPPORTED"


# ---------------------------------------------------------------------------
# Task 15: capability manifest + negotiation
# ---------------------------------------------------------------------------


def test_hydra_capability_manifest_reflects_actual_engine_capabilities():
    from hydra_aci.adapters.mcp import MCP_PROTOCOL_VERSION, MCP_SUPPORTED_PROTOCOL_VERSIONS
    from hydra_aci.harness import hydra_capability_manifest

    manifest = hydra_capability_manifest()

    assert manifest["protocol_version"] == MCP_PROTOCOL_VERSION
    assert manifest["supported_protocol_versions"] == list(MCP_SUPPORTED_PROTOCOL_VERSIONS)
    assert manifest["tools"] == {"supported": True, "list_changed": True, "dynamic": True}
    assert manifest["resources"] == {"supported": True, "list_changed": True, "subscribe": True}
    assert manifest["prompts"]["supported"] is True
    assert manifest["progress"] is True
    assert manifest["cancellation"] is True
    assert manifest["elicitation"] is True
    assert manifest["logging"] is True


def test_negotiate_falls_back_to_hydra_protocol_version_for_unknown_client_version():
    from hydra_aci.adapters.mcp import MCP_PROTOCOL_VERSION
    from hydra_aci.harness import negotiate

    negotiated = negotiate({"protocolVersion": "1999-01-01"})

    assert negotiated["protocol_version"] == MCP_PROTOCOL_VERSION
    assert negotiated["requested_protocol_version"] == "1999-01-01"


def test_negotiate_preserves_a_supported_older_client_protocol_version():
    from hydra_aci.harness import negotiate

    negotiated = negotiate({"protocolVersion": "2024-11-05"})

    assert negotiated["protocol_version"] == "2024-11-05"


def test_negotiate_reports_elicitation_enabled_only_when_client_declares_it():
    from hydra_aci.harness import negotiate

    with_elicitation = negotiate({"capabilities": {"elicitation": {}}})
    without_elicitation = negotiate({"capabilities": {}})
    no_caps_at_all = negotiate(None)

    assert with_elicitation["elicitation_enabled"] is True
    assert without_elicitation["elicitation_enabled"] is False
    assert no_caps_at_all["elicitation_enabled"] is False
