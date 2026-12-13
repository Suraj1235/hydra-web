"""Task 3A: DependencyMode.BUILTIN refuses specialized vendor credentials/
egress; AUGMENTED requires an explicit opt-in, never mere key presence.
"""
from __future__ import annotations

import pytest

from hydra_aci.challenges.credentials import PROVIDER_CONFIG_ATTRIBUTES, bootstrap_provider_secrets
from hydra_aci.runtime.dependency_mode import (
    BuiltinModeBlockedVendorError,
    DependencyMode,
    blocked_hosts_for_builtin,
    resolve_mode,
)


class _FakeVault:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def set_secret(self, name: str, value: str, *, tool: str) -> None:
        self.store[name] = value


class _FakeConfig:
    def __init__(self, **attrs) -> None:
        for key, value in attrs.items():
            setattr(self, key, value)


def test_builtin_mode_bootstrap_provider_secrets_refuses_to_import_any_solver_key():
    config = _FakeConfig(
        capsolver_api_key="fake-capsolver-key",
        capmonster_api_key="fake-capmonster-key",
        anticaptcha_api_key="fake-anticaptcha-key",
        twocaptcha_api_key="fake-twocaptcha-key",
        nopecha_api_key="fake-nopecha-key",
    )
    vault = _FakeVault()

    imported = bootstrap_provider_secrets(vault, config, mode=DependencyMode.BUILTIN)

    assert imported == []
    for provider in PROVIDER_CONFIG_ATTRIBUTES:
        assert f"captcha:{provider}:api_key" not in vault.store
    # BUILTIN mode also does not clear the config attribute -- a later
    # explicit AUGMENTED opt-in must still find the key.
    assert config.capsolver_api_key == "fake-capsolver-key"


def test_augmented_mode_still_bootstraps_provider_secrets():
    config = _FakeConfig(capsolver_api_key="fake-capsolver-key")
    vault = _FakeVault()

    imported = bootstrap_provider_secrets(vault, config, mode=DependencyMode.AUGMENTED)

    assert imported == ["capsolver"]
    assert vault.store["captcha:capsolver:api_key"] == "fake-capsolver-key"
    assert config.capsolver_api_key is None


def test_builtin_mode_refuses_explicit_browserbase_api_key_with_named_offending_component(monkeypatch):
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    from hydra_aci.config import HydraConfig
    from hydra_aci.enclave import BrowserEnclave

    config = HydraConfig()
    assert resolve_mode(config) is DependencyMode.BUILTIN

    with pytest.raises(BuiltinModeBlockedVendorError) as excinfo:
        BrowserEnclave(config=config, browserbase_api_key="fake-secret-value-should-never-leak")

    message = str(excinfo.value)
    assert "browserbase" in message.lower()
    assert "fake-secret-value-should-never-leak" not in message


def test_augmented_mode_requires_explicit_opt_in_not_mere_key_presence(monkeypatch, tmp_path):
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "settings.json"))

    class _ConfigWithVendorKeyOnly:
        capsolver_api_key = "present-but-not-an-opt-in"
        # dependency_mode attribute deliberately absent/default.

    assert resolve_mode(_ConfigWithVendorKeyOnly()) is DependencyMode.BUILTIN
    assert resolve_mode(None) is DependencyMode.BUILTIN


def test_augmented_mode_activates_via_persisted_setup_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "settings.json"))
    from hydra_aci.config import configure_dependency_mode

    configure_dependency_mode("augmented")

    assert resolve_mode(None) is DependencyMode.AUGMENTED


def test_env_var_overrides_persisted_augmented_back_to_builtin(monkeypatch, tmp_path):
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "settings.json"))
    from hydra_aci.config import configure_dependency_mode

    configure_dependency_mode("augmented")
    monkeypatch.setenv("HYDRA_DEPENDENCY_MODE", "builtin")

    assert resolve_mode(None) is DependencyMode.BUILTIN


class _RecordingEgress:
    """A minimal recording transport -- every call() records its host and
    asserts it against the allowed set BEFORE 'sending' anything."""

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        self._allowed = allowed_hosts
        self.calls: list[str] = []

    def call(self, url: str) -> None:
        import urllib.parse

        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        self.calls.append(host)
        if host in blocked_hosts_for_builtin() and host not in self._allowed:
            raise AssertionError(f"BUILTIN-mode run attempted a blocked vendor egress: {host!r}")


def test_egress_recorder_flags_a_call_to_a_known_solver_or_search_or_extraction_vendor_host():
    allowed = frozenset({"example.com", "generativelanguage.googleapis.com"})
    recorder = _RecordingEgress(allowed)

    # Destination + LLM traffic is fine.
    recorder.call("https://example.com/page")
    recorder.call("https://generativelanguage.googleapis.com/v1beta/models/x")

    # A call to a known solver vendor must be flagged.
    with pytest.raises(AssertionError, match="capsolver.com"):
        recorder.call("https://capsolver.com/api/createTask")


def test_blocked_hosts_for_builtin_covers_every_named_vendor():
    blocked = blocked_hosts_for_builtin()
    for host in (
        "capsolver.com",
        "capmonster.cloud",
        "anti-captcha.com",
        "2captcha.com",
        "api.nopecha.com",
        "api.browserbase.com",
    ):
        assert host in blocked
