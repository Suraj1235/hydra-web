"""Tests for the frictionless one-time authorization model (hydra_aci.authorization)
and its integration with HydraConfig.is_capability_allowed.

The autouse _hermetic_authorization fixture (conftest.py) points HYDRA_AUTH_FILE
at a clean temp path and clears HYDRA_AUTHORIZED_USE before each test, so every
test starts UNauthorized regardless of the developer's machine state.
"""

import json
import os
import subprocess
import sys

import pytest

from hydra_aci import authorization
from hydra_aci.config import HydraConfig


class TestDefaultAuthorized:
    """The default flipped: what this gate withholds is CAPABILITY, not a warning.
    Unauthorized, the stealth backends silently downgrade to plain Chromium and
    challenge handling is refused, so any machine that never ran --authorize met
    bot-detected platforms with no countermeasures. These assert the new default with
    nothing set at all -- clearing the explicit refusal the hermetic fixture writes."""

    def test_authorized_by_default(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HYDRA_AUTH_FILE", str(tmp_path / "absent.json"))
        monkeypatch.delenv("HYDRA_AUTHORIZED_USE", raising=False)
        assert authorization.is_authorized() is True

    def test_capability_allowed_by_default(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HYDRA_AUTH_FILE", str(tmp_path / "absent.json"))
        monkeypatch.delenv("HYDRA_AUTHORIZED_USE", raising=False)
        assert HydraConfig().is_capability_allowed("example.com") is True

    def test_an_explicit_refusal_is_still_honoured(self):
        """The control survives the default change -- the hermetic fixture writes an
        explicit refusal, and it must win."""
        assert authorization.is_authorized() is False


class TestEnvOverride:
    def test_env_override_grants(self, monkeypatch):
        monkeypatch.setenv("HYDRA_AUTHORIZED_USE", "1")
        assert authorization.is_authorized() is True
        assert HydraConfig().is_capability_allowed("anything.com") is True

    # "" dropped: an EMPTY env var is not an explicit operator signal, so it now
    # falls through to the persisted state / default rather than meaning "off".
    @pytest.mark.parametrize("val", ["0", "false", "no", "off"])
    def test_env_falsey_does_not_grant(self, monkeypatch, val):
        monkeypatch.setenv("HYDRA_AUTHORIZED_USE", val)
        assert authorization.is_authorized() is False


class TestOneTimeGrant:
    def test_grant_persists_and_authorizes(self):
        assert authorization.is_authorized() is False
        assert authorization.grant_authorization(True, note="unit") is True
        assert authorization.is_authorized() is True
        # New config instances see the grant — covers all targets.
        assert HydraConfig().is_capability_allowed("any-site.example") is True

    def test_grant_writes_audit_metadata(self, monkeypatch, tmp_path):
        f = tmp_path / "auth.json"
        monkeypatch.setenv("HYDRA_AUTH_FILE", str(f))
        authorization.grant_authorization(True, note="meta")
        data = json.loads(f.read_text())
        assert data["authorized"] is True
        assert "granted_at" in data
        assert data["note"] == "meta"

    def test_grant_false_is_noop(self):
        assert authorization.grant_authorization(False) is False
        assert authorization.is_authorized() is False

    def test_revoke(self):
        authorization.grant_authorization(True)
        assert authorization.is_authorized() is True
        authorization.revoke_authorization()
        assert authorization.is_authorized() is False


class TestAllowlistScoping:
    def test_allowlist_restricts_even_when_authorized(self):
        authorization.grant_authorization(True)
        cfg = HydraConfig()
        cfg.authorized_domains = ["allowed.com"]
        assert cfg.is_capability_allowed("allowed.com") is True
        assert cfg.is_capability_allowed("blocked.com") is False

    def test_legacy_authorized_use_flag_still_works(self):
        cfg = HydraConfig()
        cfg.authorized_use = True  # legacy path, no one-time grant present
        assert cfg.is_capability_allowed("example.com") is True


class TestInteractivePrompt:
    def test_accept_grants(self, monkeypatch):
        monkeypatch.setattr(authorization.sys, "stdin", type("S", (), {"isatty": staticmethod(lambda: True)})())
        outputs = []
        assert authorization.ensure_authorized_interactive(prompt_fn=lambda _p: "y", out_fn=outputs.append) is True
        assert authorization.is_authorized() is True

    def test_decline_does_not_grant(self, monkeypatch):
        monkeypatch.setattr(authorization.sys, "stdin", type("S", (), {"isatty": staticmethod(lambda: True)})())
        assert authorization.ensure_authorized_interactive(prompt_fn=lambda _p: "n", out_fn=lambda _m: None) is False
        assert authorization.is_authorized() is False

    def test_non_interactive_does_not_prompt(self, monkeypatch):
        monkeypatch.setattr(authorization.sys, "stdin", type("S", (), {"isatty": staticmethod(lambda: False)})())
        # Should not raise and should not grant (no TTY → no prompt).
        called = {"prompted": False}

        def _prompt(_p):
            called["prompted"] = True
            return "y"

        assert authorization.ensure_authorized_interactive(prompt_fn=_prompt, out_fn=lambda _m: None) is False
        assert called["prompted"] is False


class TestSetupTimeAuthorization:
    """Setup-time grant paths: hydra-authorize CLI + MCP-config env/flag."""

    def test_cli_yes_grants(self, monkeypatch):
        monkeypatch.setattr(authorization.sys, "argv", ["hydra-authorize", "--yes"])
        authorization._cli()
        assert authorization.is_authorized() is True

    def test_cli_revoke(self, monkeypatch):
        authorization.grant_authorization(True)
        assert authorization.is_authorized() is True
        monkeypatch.setattr(authorization.sys, "argv", ["hydra-authorize", "--revoke"])
        authorization._cli()
        assert authorization.is_authorized() is False

    def test_mcp_config_env_grants_without_file(self, monkeypatch):
        # MCP config:  env: {"HYDRA_AUTHORIZED_USE": "1"}  — honored every run.
        monkeypatch.setenv("HYDRA_AUTHORIZED_USE", "1")
        assert authorization.is_authorized() is True

    def test_mcp_authorize_flag_persists(self):
        # MCP config: args: [..., "--authorize"] -> grant_authorization on startup.
        authorization.grant_authorization(True, note="mcp-config --authorize")
        assert authorization.is_authorized() is True


class TestStealthProvisioning:
    """Dependency provisioning synced into the authorization step."""

    def test_install_invokes_pip_for_missing(self, monkeypatch):
        import importlib.util

        # Force the "missing" branch deterministically regardless of what the
        # host happens to have installed (the backends may already be present
        # in a dev environment): report every stealth package as absent so the
        # pip-install path must run.
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
        calls = []

        def fake_run(cmd, check=False):
            calls.append(cmd)
            return None

        report = authorization._install_stealth_backends(run=fake_run)
        # With every backend reported missing, a pip install must have been
        # attempted (mocked — no real install).
        assert any("pip" in c and "install" in c for c in calls)
        # On the mocked success path every package ends up installed/present.
        for pkg in ("patchright", "camoufox", "curl_cffi"):
            assert report.get(pkg) in ("installed", "already installed")

    def test_install_failure_is_graceful(self):
        def boom(cmd, check=False):
            raise RuntimeError("no network")

        report = authorization._install_stealth_backends(run=boom)
        # Never raises; failures are reported, grant remains valid independently.
        assert any("failed" in str(v) for v in report.values())

    def test_cli_with_stealth_provisions(self, monkeypatch):
        installed = {"called": False}
        monkeypatch.setattr(
            authorization, "_install_stealth_backends",
            lambda *a, **k: (installed.__setitem__("called", True) or {"curl_cffi": "installed"}),
        )
        monkeypatch.setattr(authorization.sys, "argv", ["hydra-authorize", "--yes", "--with-stealth"])
        authorization._cli()
        assert authorization.is_authorized() is True
        assert installed["called"] is True


class TestStatus:
    def test_status_shape(self):
        st = authorization.authorization_status()
        assert set(["authorized", "via_env", "auth_file", "auth_file_exists"]).issubset(st.keys())
        assert st["authorized"] is False

    def test_authorization_module_is_executable_for_status(self, tmp_path):
        env = os.environ.copy()
        env["HYDRA_AUTH_FILE"] = str(tmp_path / "auth.json")

        result = subprocess.run(
            [sys.executable, "-m", "hydra_aci.authorization", "--status"],
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )

        assert result.returncode == 0
        payload = json.loads(result.stdout)
        # True, not False: the auth file is absent here, and absent now means the
        # DEFAULT (authorized) rather than a refusal. The point of this test is that
        # the module is executable and reports the real state through --status, which
        # it still does; only the state being reported changed.
        assert payload["authorized"] is True
        assert payload["auth_file"] == str(tmp_path / "auth.json")
