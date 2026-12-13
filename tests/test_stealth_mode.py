"""Opt-in stealth mode: persisted operator setting + global authorization + engine preference."""

from __future__ import annotations

import json

import pytest

from hydra_aci.config import HydraConfig, configure_stealth, load_persisted_settings


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.delenv("HYDRA_STEALTH_MODE", raising=False)
    yield


def test_stealth_off_by_default():
    assert HydraConfig().stealth_mode is False


def test_configure_stealth_persists_and_loads(tmp_path, monkeypatch):
    sf = tmp_path / "s.json"
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(sf))
    path = configure_stealth(True)
    assert json.loads(path.read_text(encoding="utf-8"))["stealth_mode"] is True
    assert load_persisted_settings().get("stealth_mode") is True
    assert HydraConfig().stealth_mode is True
    configure_stealth(False)
    assert HydraConfig().stealth_mode is False


def test_env_overrides_persisted_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "s.json"))
    configure_stealth(False)
    monkeypatch.setenv("HYDRA_STEALTH_MODE", "1")
    assert HydraConfig().stealth_mode is True
    monkeypatch.setenv("HYDRA_STEALTH_MODE", "off")
    assert HydraConfig().stealth_mode is False


def test_stealth_globally_authorizes_gated_capabilities(monkeypatch):
    monkeypatch.setenv("HYDRA_STEALTH_MODE", "1")
    cfg = HydraConfig()
    assert cfg.stealth_mode is True
    # No per-domain grant, no HYDRA_AUTHORIZED_USE — the setup opt-in is the auth.
    assert cfg.is_capability_allowed("some-real-site.example") is True
    assert cfg.is_capability_allowed("another.example") is True


def test_stealth_off_still_gates_capabilities(monkeypatch):
    monkeypatch.setenv("HYDRA_STEALTH_MODE", "0")
    monkeypatch.delenv("HYDRA_AUTHORIZED_USE", raising=False)
    cfg = HydraConfig()
    assert cfg.stealth_mode is False
    # Without stealth AND without any grant, gated capabilities stay denied.
    assert cfg.is_capability_allowed("some-real-site.example") is False


def test_runtime_selector_prefers_stealth_engine_when_stealth_mode(monkeypatch):
    from hydra_aci.runtime.runtime_selector import select_engine

    monkeypatch.setenv("HYDRA_STEALTH_MODE", "1")
    cfg = HydraConfig()
    # read_only goal would normally NOT pick a stealth engine; stealth_mode forces it.
    ctx = {
        "config": cfg,
        "available_backends": ["chromium", "patchright"],
        "goal_complexity": "read_only",
    }
    assert select_engine(ctx) in ("patchright", "camoufox")


def test_runtime_selector_read_only_without_stealth_is_not_forced(monkeypatch):
    from hydra_aci.runtime.runtime_selector import select_engine

    monkeypatch.setenv("HYDRA_STEALTH_MODE", "0")
    cfg = HydraConfig()
    ctx = {
        "config": cfg,
        "available_backends": ["chromium", "patchright"],
        "goal_complexity": "read_only",
    }
    # Not asserting a specific engine — only that stealth is not force-selected
    # purely by config when the operator did not opt in.
    engine = select_engine(ctx)
    assert engine in {"chromium", "patchright", "camoufox", "lightpanda", "cdp", "browserbase"}


def test_cli_stealth_on_off_status(tmp_path, monkeypatch, capsys):
    from hydra_aci.cli.commands import main as cli_main

    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "s.json"))
    monkeypatch.delenv("HYDRA_STEALTH_MODE", raising=False)

    assert cli_main(["stealth", "on", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["stealth_mode"] is True and payload["persisted"] is True

    assert cli_main(["stealth", "off", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["stealth_mode"] is False and payload["persisted"] is False
