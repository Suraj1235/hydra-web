"""`hydra run` opens the live panel on a terminal and stays JSON everywhere else.

The contract scripts depend on: `--json`, or a stdout that is not a TTY, prints
exactly what `hydra run` printed before this panel existed -- one
`json.dumps(redact_secrets(result), default=str)` line, byte for byte. The
panel is only ever chosen when a person is looking (a TTY, no `--json`) AND
`rich` is importable; without `rich` the run still prints JSON and one hint
line on stderr so stdout stays parseable.
"""
from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hydra_aci.cli import tui

URL = "https://shop.example"
RESULT = {
    "status": "completed",
    "stop_reason": "policy_reported_done_unverified",
    "run_status": "failed",
    "answer": "The widget is $49.",
    "steps": 2,
    "trace": [{"tool": "read_web_page", "status": "completed", "args": {"url": URL}}],
    "results": [{"tool": "done", "answer": "The widget is $49."}],
    "credentials": {"api_key": "sk-super-secret"},
}


def _sdk():
    return SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        run=AsyncMock(return_value=RESULT),
        orchestrator=MagicMock(),
    )


def _expected_json():
    from hydra_aci.structured_logging import redact_secrets

    return json.dumps(redact_secrets(RESULT), default=str) + "\n"


def test_json_flag_prints_exactly_todays_output(capsys, monkeypatch):
    from hydra_aci.cli import main

    monkeypatch.setattr(tui, "_stdout_is_tty", lambda: True)   # a person IS looking
    sdk = _sdk()
    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        assert main(["run", "price?", URL, "--json"]) == 0
    out = capsys.readouterr()
    assert out.out == _expected_json()
    assert "sk-super-secret" not in out.out
    sdk.orchestrator.add_run_observer.assert_not_called()


def test_a_non_tty_stdout_prints_exactly_todays_output(capsys, monkeypatch):
    from hydra_aci.cli import main

    monkeypatch.setattr(tui, "_stdout_is_tty", lambda: False)
    sdk = _sdk()
    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        assert main(["run", URL, "--goal", "price?"]) == 0
    out = capsys.readouterr()
    assert out.out == _expected_json()
    assert out.err == ""
    sdk.orchestrator.add_run_observer.assert_not_called()


def test_without_rich_the_run_prints_json_and_one_hint_on_stderr(capsys, monkeypatch):
    from hydra_aci.cli import main

    monkeypatch.setattr(tui, "_stdout_is_tty", lambda: True)

    def _no_rich():
        raise ImportError("No module named 'rich'")

    monkeypatch.setattr(tui, "_import_rich", _no_rich)
    sdk = _sdk()
    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        assert main(["run", "price?", URL]) == 0
    out = capsys.readouterr()
    assert out.out == _expected_json()
    hint_lines = [line for line in out.err.splitlines() if line.strip()]
    assert len(hint_lines) == 1
    assert "hydra-aci[tui]" in hint_lines[0]


def test_on_a_tty_with_rich_the_panel_runs_and_reports_the_honest_terminal(monkeypatch, capsys):
    pytest.importorskip("rich")
    from rich.console import Console

    from hydra_aci.cli import main

    monkeypatch.setattr(tui, "_stdout_is_tty", lambda: True)
    sink = io.StringIO()
    monkeypatch.setattr(tui, "_make_console", lambda: Console(file=sink, width=100, force_terminal=False))

    sdk = _sdk()
    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        assert main(["run", "price?", URL]) == 0

    # the observer was attached for the run and detached after it
    sdk.orchestrator.add_run_observer.assert_called_once()
    sdk.orchestrator.remove_run_observer.assert_called_once()
    observer = sdk.orchestrator.add_run_observer.call_args.args[0]
    assert observer is sdk.orchestrator.remove_run_observer.call_args.args[0]

    rendered = sink.getvalue()
    assert "The widget is $49." in rendered
    assert "policy_reported_done_unverified" in rendered
    assert "run_status: failed" in rendered
    assert "verified_success" not in rendered
    assert "sk-super-secret" not in rendered
    # stdout carried no JSON: the panel IS the output on a terminal
    assert capsys.readouterr().out.strip() == ""


def test_the_panel_observer_feeds_the_view_and_the_view_shows_it(monkeypatch):
    pytest.importorskip("rich")
    from rich.console import Console

    sink = io.StringIO()
    monkeypatch.setattr(tui, "_make_console", lambda: Console(file=sink, width=100, force_terminal=False))

    sdk = _sdk()

    async def run_and_emit(goal, target, **kwargs):
        observer = sdk.orchestrator.add_run_observer.call_args.args[0]
        observer({
            "event": "agent_loop_turn", "phase": "turn", "session_id": "s1", "goal": goal,
            "steps": 1, "max_steps": 10, "corrective_turns": 3, "max_corrective_turns": 8,
            "wall_remaining_s": None, "browser_launched": False,
            "trace": [{"tool": "read_web_page", "status": "completed", "args": {"url": target}}],
            "last_result": {"tool": "read_web_page", "args": {"url": target},
                            "output": {"provenance": {"method": "static", "source_url": target}}},
        })
        return RESULT

    sdk.run = run_and_emit
    import asyncio

    result, view = asyncio.run(tui.run_with_panel(sdk, "price?", URL, max_steps=10))
    assert result is RESULT
    assert view.corrective_turns == 3
    assert view.rung == "static"
    rendered = sink.getvalue()
    assert "3/8" in rendered
    # rich reads `[static]` / `[###...]` as markup unless told otherwise --
    # measured: the rung marker and two bars vanished from the first render.
    assert "[static]" in rendered
    assert "[###" in rendered
