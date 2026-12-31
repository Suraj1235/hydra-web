from __future__ import annotations

import subprocess

from hydra_aci.cli import browser as harness


def test_install_browser_bootstraps_playwright_before_browser_binary(monkeypatch) -> None:
    commands: list[list[str]] = []

    monkeypatch.setattr(harness.importlib.util, "find_spec", lambda _name: None)

    def fake_run(command, *, check):
        assert check is True
        commands.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    result = harness.install_browser(run=fake_run)

    assert result["ok"] is True
    assert commands == [
        [
            harness.sys.executable,
            "-m",
            "pip",
            "install",
            "playwright>=1.64,<2",
        ],
        [harness.sys.executable, "-m", "playwright", "install", "chromium"],
    ]


def test_install_browser_reports_playwright_bootstrap_failure(monkeypatch) -> None:
    monkeypatch.setattr(harness.importlib.util, "find_spec", lambda _name: None)

    def fake_run(command, *, check):
        raise subprocess.CalledProcessError(1, command)

    result = harness.install_browser(run=fake_run)

    assert result["ok"] is False
    assert result["stage"] == "dependency"
    assert "playwright dependency install failed" in result["detail"]
    assert "api" not in result["detail"].lower()
