"""TDD contracts for the deepened `hydra doctor` checks and `setup --auto` alias."""

from __future__ import annotations

import json
import sys



def test_cli_doctor_json_still_round_trips(capsys):
    """Sanity check that the existing doctor --json contract survives deepening."""
    from hydra_aci.connect import main

    code = main(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code in (0, 1)
    assert "ok" in payload
    assert "readiness" in payload


def test_doctor_rejects_stale_codex_module_without_leaking_configured_secrets(
    tmp_path, capsys
):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    config = home / ".codex" / "config.toml"
    config.parent.mkdir(parents=True)
    cwd.mkdir()
    secret = "doctor-must-never-print-this"
    config.write_text(
        '[mcp_servers.hydra]\n'
        f'command = {json.dumps(sys.executable)}\n'
        'args = ["-m", "hydra.mcp_server"]\n\n'
        '[mcp_servers.hydra.env]\n'
        f'HYDRA_TEST_SECRET = {json.dumps(secret)}\n',
        encoding="utf-8",
    )

    code = main(
        [
            "doctor",
            "--home",
            str(home),
            "--cwd",
            str(cwd),
            "--timeout",
            "1",
            "--json",
        ]
    )
    output = capsys.readouterr().out
    payload = json.loads(output)

    assert code == 1
    assert payload["readiness"]["configured"] is True
    assert payload["readiness"]["launchable"] is False
    assert payload["readiness"]["protocol_ready"] is False
    assert payload["readiness"]["session_ready"] is False
    assert payload["readiness"]["ready_for_harness_use"] is False
    process = payload["harness_summary"]["processes"][0]
    assert process["harness"] == "codex"
    assert process["stale_module"] is True
    assert process["failure_stage"] in {"process_exit", "initialize"}
    assert any(
        "setup codex" in step and "hydra_aci.mcp_server" in step
        for step in payload["next_steps"]
    )
    assert secret not in output


def test_doctor_marks_harness_ready_only_after_initialize_and_tools_list(tmp_path):
    from hydra_aci.harness import doctor
    from tests.test_harness_broker import _write_fake_mcp_server

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    config = home / ".codex" / "config.toml"
    config.parent.mkdir(parents=True)
    cwd.mkdir()
    server = tmp_path / "fake_mcp.py"
    _write_fake_mcp_server(server)
    config.write_text(
        '[mcp_servers.hydra]\n'
        f'command = {json.dumps(sys.executable)}\n'
        f'args = [{json.dumps(str(server))}]\n',
        encoding="utf-8",
    )

    report = doctor(home=home, cwd=cwd, process_timeout_seconds=2)

    assert report["ok"] is True
    assert report["readiness"]["configured"] is True
    assert report["readiness"]["launchable"] is True
    assert report["readiness"]["protocol_ready"] is True
    assert report["readiness"]["session_ready"] is True
    assert report["readiness"]["ready_for_harness_use"] is True
    process = report["harness_summary"]["processes"][0]
    assert process["tool_count"] >= 2
    assert process["failure_stage"] is None


def test_doctor_json_reports_extended_checks_with_pass_warn_fail_statuses(tmp_path, capsys):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(["doctor", "--home", str(home), "--cwd", str(cwd), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    extended = payload["extended_checks"]
    for name in (
        "entry_points",
        "data_directory",
        "browser_binaries",
        "mcp_client_configs",
        "llm_key",
        "egress_policy",
    ):
        assert name in extended
        assert extended[name]["status"] in {"PASS", "WARN", "FAIL"}
        assert isinstance(extended[name]["detail"], str) and extended[name]["detail"]

    # Entry points and the freshly-created data directory must both PASS in a
    # clean source checkout.
    assert extended["entry_points"]["status"] == "PASS"
    assert extended["data_directory"]["status"] == "PASS"
    # Browser binaries are best-effort: absence must WARN, never FAIL.
    assert extended["browser_binaries"]["status"] in {"PASS", "WARN"}
    # LLM key absence is a WARN, never a FAIL: structured mount/call/tools work
    # with no key at all.
    assert extended["llm_key"]["status"] in {"PASS", "WARN"}
    # Egress policy is purely informational: it is always PASS.
    assert extended["egress_policy"]["status"] == "PASS"


def test_doctor_json_still_exposes_original_report_keys(tmp_path, capsys):
    """Deepening must be additive; the original report contract stays intact."""
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(["doctor", "--home", str(home), "--cwd", str(cwd), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["home"] == str(home)
    assert payload["cwd"] == str(cwd)
    assert payload["readiness"]["package_health"] is True
    assert "next_steps" in payload


def test_doctor_human_output_prints_extended_checks_section(tmp_path, capsys):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(["doctor", "--home", str(home), "--cwd", str(cwd)])
    output = capsys.readouterr().out

    assert code == 0
    assert "Extended checks:" in output
    assert "entry_points:" in output
    assert "data_directory:" in output
    assert "browser_binaries:" in output
    assert "mcp_client_configs:" in output


def test_doctor_fails_and_exits_nonzero_when_data_directory_is_not_writable(tmp_path, capsys):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()
    # Block the data directory: a *file* sits where the .hydra directory needs
    # to be created, so mkdir() raises and the check must FAIL (not crash).
    (home / ".hydra").write_text("blocker", encoding="utf-8")

    code = main(["doctor", "--home", str(home), "--cwd", str(cwd), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 1
    assert payload["ok"] is False
    assert payload["extended_checks"]["data_directory"]["status"] == "FAIL"


def test_check_entry_points_fails_closed_on_a_broken_console_script(monkeypatch):
    from hydra_aci import connect

    monkeypatch.setitem(connect._CONSOLE_SCRIPTS, "hydra", ("hydra_aci.does_not_exist", "main"))

    result = connect._check_entry_points()

    assert result["status"] == "FAIL"
    assert "hydra" in result["detail"]


def test_check_data_directory_reports_pass_for_a_writable_directory(tmp_path):
    from hydra_aci.connect import _check_data_directory

    result = _check_data_directory(tmp_path / "home")

    assert result["status"] == "PASS"


def test_check_browser_binaries_never_fails(monkeypatch, tmp_path):
    from hydra_aci import connect

    # Point every candidate at a directory that will not exist, forcing the
    # "not detected" branch, and confirm it WARNs rather than FAILs.
    monkeypatch.setattr(connect.Path, "home", staticmethod(lambda: tmp_path / "nonexistent-home"))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)

    result = connect._check_browser_binaries()

    assert result["status"] == "WARN"


def test_check_mcp_client_configs_warns_when_none_present(tmp_path):
    from hydra_aci.connect import _check_mcp_client_configs

    result = _check_mcp_client_configs(tmp_path / "home", tmp_path / "project")

    assert result["status"] == "WARN"


def test_check_mcp_client_configs_passes_when_one_is_present(tmp_path):
    from hydra_aci.connect import _check_mcp_client_configs

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()
    (cwd / ".mcp.json").write_text("{}", encoding="utf-8")

    result = _check_mcp_client_configs(home, cwd)

    assert result["status"] == "PASS"


def test_check_llm_key_passes_when_a_key_is_configured(monkeypatch):
    from hydra_aci.connect import _check_llm_key

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("HYDRA_LLM_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")

    result = _check_llm_key()

    assert result["status"] == "PASS"
    assert "LLM API key" in result["detail"]


def test_check_llm_key_warns_never_fails_when_no_key_is_configured(monkeypatch):
    from hydra_aci.connect import _check_llm_key

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("HYDRA_LLM_API_KEY", raising=False)
    monkeypatch.delenv("HYDRA_LLM_BASE_URL", raising=False)

    result = _check_llm_key()

    assert result["status"] == "WARN"
    assert "GEMINI_API_KEY" in result["detail"]
    assert "OPENAI_API_KEY" in result["detail"]
    assert "ANTHROPIC_API_KEY" in result["detail"]
    assert "HYDRA_LLM_API_KEY" in result["detail"]
    assert "hydra run" in result["detail"]


def test_check_egress_policy_always_passes_and_notes_default_block(monkeypatch):
    from hydra_aci.connect import _check_egress_policy

    monkeypatch.delenv("HYDRA_EGRESS_ALLOW_HOSTS", raising=False)
    monkeypatch.delenv("HYDRA_EGRESS_ALLOW_NETWORKS", raising=False)

    result = _check_egress_policy()

    assert result["status"] == "PASS"
    assert "HYDRA_EGRESS_ALLOW_HOSTS" in result["detail"]


def test_check_egress_policy_notes_an_explicit_grant_when_set(monkeypatch):
    from hydra_aci.connect import _check_egress_policy

    monkeypatch.setenv("HYDRA_EGRESS_ALLOW_HOSTS", "127.0.0.1,localhost")
    monkeypatch.delenv("HYDRA_EGRESS_ALLOW_NETWORKS", raising=False)

    result = _check_egress_policy()

    assert result["status"] == "PASS"
    assert "localhost" in result["detail"]
    assert "127.0.0.1" in result["detail"]


def test_doctor_next_steps_does_not_recommend_bare_hydra_connect_verify_when_not_on_path():
    """When `commands["hydra-connect"]["ok"]` is False (not on PATH), next_steps
    must not tell the user to run the bare `hydra-connect verify ...` form --
    only the `python -m hydra_aci.connect verify ...` fallback."""
    from hydra_aci.harness import _doctor_next_steps

    readiness = {"package_health": True, "mcp_stdio_ready": True}
    harness_summary = {"configured": ["codex"]}
    commands = {
        "hydra-connect": {"ok": False, "detail": "not on PATH"},
        "hydra-authorize": {"ok": False, "detail": "not on PATH"},
    }
    authorization = {"authorized": False}

    steps = _doctor_next_steps(readiness, harness_summary, commands, authorization)

    joined = " ".join(steps)
    assert "hydra-connect verify" not in joined
    assert "python -m hydra_aci.connect verify codex" in joined
    assert "not on PATH" in joined


def test_doctor_next_steps_recommends_bare_hydra_connect_verify_when_on_path():
    from hydra_aci.harness import _doctor_next_steps

    readiness = {"package_health": True, "mcp_stdio_ready": True}
    harness_summary = {"configured": ["codex"]}
    commands = {
        "hydra-connect": {"ok": True, "detail": "/usr/local/bin/hydra-connect"},
        "hydra-authorize": {"ok": True, "detail": "/usr/local/bin/hydra-authorize"},
    }
    authorization = {"authorized": True}

    steps = _doctor_next_steps(readiness, harness_summary, commands, authorization)

    joined = " ".join(steps)
    assert "hydra-connect verify codex" in joined


def test_setup_auto_is_accepted_and_behaves_like_all(tmp_path):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(
        [
            "setup",
            "--auto",
            "--no-verify",
            "--home",
            str(home),
            "--cwd",
            str(cwd),
            "--json",
        ]
    )
    assert code in (0, 1)


def test_setup_auto_expands_to_every_supported_harness(monkeypatch, tmp_path):
    from hydra_aci import connect

    captured = {}

    def fake_setup_harnesses(requested, **kwargs):
        captured["requested"] = list(requested)
        return {"ok": True, "summary": {"installed": 0, "changed": 0, "failed": 0}, "results": []}

    monkeypatch.setattr(connect, "setup_harnesses", fake_setup_harnesses)

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = connect.main(
        ["setup", "--auto", "--no-verify", "--home", str(home), "--cwd", str(cwd), "--json"]
    )

    assert code == 0
    assert sorted(captured["requested"]) == sorted(connect.SUPPORTED_HARNESSES)


def test_check_reader_proxy_passes_when_enabled_by_default(monkeypatch):
    from hydra_aci.connect import _check_reader_proxy
    monkeypatch.delenv("HYDRA_READER_PROXY_ENABLED", raising=False)
    monkeypatch.delenv("HYDRA_READER_PROXY_URL", raising=False)
    out = _check_reader_proxy()
    assert out["status"] == "PASS"
    assert "{url}" in out["detail"] or "r.jina.ai" in out["detail"]


def test_check_reader_proxy_warns_never_fails_when_disabled(monkeypatch):
    from hydra_aci.connect import _check_reader_proxy
    monkeypatch.setenv("HYDRA_READER_PROXY_ENABLED", "false")
    out = _check_reader_proxy()
    assert out["status"] == "WARN"  # informational; never FAIL


def test_reader_proxy_is_an_optional_accelerator_never_demoting_readiness():
    # A reader-proxy WARN/FAIL must not demote overall doctor readiness.
    from hydra_aci.connect import _OPTIONAL_ACCELERATOR_EXTENDED_CHECKS, _deepened_doctor_checks
    import pathlib
    assert "reader_proxy" in _OPTIONAL_ACCELERATOR_EXTENDED_CHECKS
    checks = _deepened_doctor_checks(pathlib.Path.home(), pathlib.Path.cwd())
    assert "reader_proxy" in checks


def test_check_driving_llm_reports_provider_and_model(monkeypatch):
    """P2.5: the driving-LLM doctor check reports the resolved provider+model
    (so a deprecated model name is visible before a run) and is WARN, never
    FAIL, when no key is set."""
    from hydra_aci.connect import _check_driving_llm, _OPTIONAL_ACCELERATOR_EXTENDED_CHECKS
    for var in ("HYDRA_LLM_BASE_URL", "HYDRA_LLM_API_KEY", "OPENAI_API_KEY",
                "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_OPENAI_MODEL"):
        monkeypatch.delenv(var, raising=False)
    # no key -> WARN, never FAIL
    assert _check_driving_llm()["status"] == "WARN"
    # an openai-compatible endpoint (the Kimi/Azure config) is reported with its model
    monkeypatch.setenv("HYDRA_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("HYDRA_LLM_API_KEY", "x")
    monkeypatch.setenv("HYDRA_OPENAI_MODEL", "kimi-k2.7-code")
    out = _check_driving_llm()
    assert out["status"] == "PASS" and "kimi-k2.7-code" in out["detail"]
    # never demotes readiness
    assert "driving_llm" in _OPTIONAL_ACCELERATOR_EXTENDED_CHECKS
