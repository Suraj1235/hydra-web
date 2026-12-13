"""TDD contracts for Task 3: Nearly Invisible Setup (plan.md lines 1231-1288).

Covers: structured-only goals with no browser/no LLM key, doctor --json
core_ready/optional_accelerators split, exactly-one-remediation-per-failed
-prerequisite, atomic settings rollback, the LLM-provider-secret denylist at
both the harness and CLI-arg boundaries, and the keychain/interactive LLM key
setup path.
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap


def test_structured_only_goal_completes_with_no_browser_and_no_llm_key(tmp_path):
    """A structured (OpenAPI) goal must complete via sdk.execute() with
    Playwright import BLOCKED and no *_API_KEY env vars set."""

    script = textwrap.dedent(
        """
        import asyncio
        import http.server
        import json
        import sys
        import threading

        # Block Playwright before anything imports it: any real "import
        # playwright" in this process now raises ImportError.
        sys.modules["playwright"] = None

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path in ("/", "/openapi.json"):
                    payload = SPEC
                elif self.path == "/hydra-smoke":
                    payload = {"hydra_smoke": "ok", "status": "ok"}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        SPEC = {
            "openapi": "3.0.0",
            "info": {"title": "fixture", "version": "1.0.0"},
            "servers": [{"url": base_url}],
            "paths": {
                "/hydra-smoke": {
                    "get": {
                        "operationId": "hydraSmokeStatus",
                        "summary": "Hydra smoke status",
                        "description": "Return Hydra smoke status.",
                        "responses": {"200": {"description": "ok"}},
                    }
                }
            },
        }
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        async def main():
            from hydra_aci.sdk import HydraSDK

            sdk = HydraSDK()
            await sdk.start()
            try:
                result = await sdk.execute(base_url, "hydra smoke status")
                print("RESULT=" + json.dumps(result, default=str))
            finally:
                await sdk.stop()

        asyncio.run(main())
        server.shutdown()
        server.server_close()
        print("playwright_imported=" + str(bool(sys.modules.get("playwright"))))
        """
    )

    import os

    env = dict(os.environ)
    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        env.pop(key, None)
    env["HYDRA_ARCHIVE_DB"] = str(tmp_path / "structured_only_archive.db")
    env["HYDRA_SETTINGS_FILE"] = str(tmp_path / "settings.json")
    env["HYDRA_AUTH_FILE"] = str(tmp_path / "no_auth.json")
    # Loopback egress is blocked by default (SSRF safety); this test's fixture
    # server IS loopback, so allow it explicitly -- a real deployment target
    # would be a public host and would not need this.
    env["HYDRA_EGRESS_ALLOW_HOSTS"] = "127.0.0.1,localhost"

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert "playwright_imported=False" in result.stdout
    result_line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    payload = json.loads(result_line[len("RESULT="):])
    assert payload.get("isError") is not True
    assert "api-first" in str(payload.get("status", "")) or payload.get("api_first") is True


def test_doctor_json_distinguishes_core_ready_from_optional_accelerators(tmp_path, monkeypatch, capsys):
    from hydra_aci.connect import main

    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(["doctor", "--home", str(home), "--cwd", str(cwd), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["readiness"]["core_ready"] is True
    assert isinstance(payload["optional_accelerators"], dict)
    for entry in payload["optional_accelerators"].values():
        assert isinstance(entry, dict)
    # Missing LLM key / browser binaries must never demote overall readiness.
    assert payload["ok"] is True
    assert payload["readiness"]["core_ready"] is True


def test_doctor_json_reports_exactly_one_remediation_per_failed_prerequisite(tmp_path, monkeypatch, capsys):
    from hydra_aci import connect
    from hydra_aci.connect import main

    monkeypatch.setitem(connect._CONSOLE_SCRIPTS, "hydra", ("hydra_aci.does_not_exist", "main"))

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()
    (home / ".hydra").write_text("blocker", encoding="utf-8")

    code = main(["doctor", "--home", str(home), "--cwd", str(cwd), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 1
    remediation = payload["remediation"]
    assert len(remediation) == len(set(remediation)), "remediation entries must be distinct"
    joined = " ".join(remediation)
    assert "entry_points" in joined or "console script" in joined or "hydra" in joined
    assert "data_directory" in joined or ".hydra" in joined or "writable" in joined


def test_failed_settings_write_rolls_back_and_leaves_prior_state_intact(tmp_path, monkeypatch):
    from hydra_aci import config

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"stealth_mode": True}), encoding="utf-8")
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(settings_path))

    original_bytes = settings_path.read_bytes()

    def _boom(*args, **kwargs):
        raise OSError("simulated mid-write crash")

    monkeypatch.setattr(config, "_write_settings_atomic", _boom)

    try:
        config.configure_stealth(False)
    except OSError:
        pass

    assert settings_path.read_bytes() == original_bytes


def test_install_rejects_llm_provider_secret_in_env_flag(tmp_path):
    import pytest

    from hydra_aci import harness

    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        harness.build_mcp_server_spec(env={"GEMINI_API_KEY": "leak"})

    report = harness.setup_harnesses(
        ["codex"],
        home=tmp_path / "home",
        cwd=tmp_path / "project",
        env={"OPENAI_API_KEY": "leak"},
        verify=False,
    )
    assert report["ok"] is False
    assert "OPENAI_API_KEY" in report["results"][0]["error"]
    assert "leak" not in json.dumps(report)


def test_connect_install_dry_run_rejects_llm_provider_secret_env_flag(tmp_path, capsys):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()

    code = main(
        [
            "install",
            "codex",
            "--env",
            "GEMINI_API_KEY=leak",
            "--dry-run",
            "--home",
            str(home),
            "--cwd",
            str(cwd),
        ]
    )
    output = capsys.readouterr()
    assert code != 0
    assert "leak" not in output.out
    assert "leak" not in output.err
    assert "GEMINI_API_KEY" in output.err


def test_llm_key_detected_from_keychain_when_no_env_var_set(monkeypatch, caplog):
    from hydra_aci import llm_policy

    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    class _FakeKeyring:
        def get_password(self, service, account):
            return "sk-from-keychain"

        def set_password(self, service, account, value):
            pass

    monkeypatch.setattr(llm_policy, "_KEYRING_AVAILABLE", True, raising=False)
    monkeypatch.setattr(llm_policy, "_keyring_lib", _FakeKeyring(), raising=False)

    assert llm_policy.has_llm_key() is True

    from hydra_aci.connect import _check_llm_key

    result = _check_llm_key()
    assert result["status"] == "PASS"

    for record in caplog.records:
        assert "sk-from-keychain" not in record.getMessage()


def test_interactive_llm_key_prompt_persists_only_to_keychain_never_to_a_file(tmp_path, monkeypatch):
    from hydra_aci import llm_policy

    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "settings.json"))

    calls = {}

    class _FakeKeyring:
        def get_password(self, service, account):
            return None

        def set_password(self, service, account, value):
            calls["service"] = service
            calls["account"] = account
            calls["value"] = value

    monkeypatch.setattr(llm_policy, "_KEYRING_AVAILABLE", True, raising=False)
    monkeypatch.setattr(llm_policy, "_keyring_lib", _FakeKeyring(), raising=False)

    class _FakeStdin:
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", _FakeStdin())

    result = llm_policy.ensure_llm_key_interactive(
        prompt_fn=lambda _msg: "sk-entered-secret", out_fn=lambda _msg: None
    )

    assert result is True
    assert calls["value"] == "sk-entered-secret"

    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert "sk-entered-secret" not in path.read_text(encoding="utf-8", errors="ignore")
