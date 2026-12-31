"""An exception inside a command reaches the person as JSON and exit 1, never as a traceback."""

from __future__ import annotations

import json

from hydra_aci.cli import commands


def test_unhandled_exception_becomes_clean_json_error(capsys, monkeypatch) -> None:
    async def boom(_args):
        raise RuntimeError("boom")

    monkeypatch.delenv("HYDRA_DEBUG", raising=False)
    monkeypatch.setattr(commands, "run_core", boom)

    assert commands.main(["run", "list products", "https://shop.example"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "error", "command": "run", "error": "RuntimeError", "message": "boom"}
