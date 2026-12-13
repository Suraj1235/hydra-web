"""Red tests for the Task 14 session-oriented CLI subcommands.

These exercise ``hydra mount/tools/call/refresh/inspect/close/run`` against
a stubbed SDK once Wave 1+ wires the CLI to ``HydraSDK``. Skipped until
then -- Wave 0 only lands parser stubs that print a ``not_implemented``
JSON error (covered by ``test_json_output.py``).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def _patched_sdk(**overrides):
    base = dict(
        start=AsyncMock(),
        stop=AsyncMock(),
        mount=AsyncMock(),
        call_tool=AsyncMock(),
        refresh=AsyncMock(),
        close_session=AsyncMock(),
        run=AsyncMock(),
        export_dynamic_tools=AsyncMock(),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_mount_prints_session_id_and_catalog(capsys):
    from hydra_aci.cli import main

    mount_result = {
        "session_id": "session-1",
        "target": "https://shop.example",
        "status": "mounted",
        "capabilities": [{"capability_id": "cap_products", "name": "list_products"}],
    }
    sdk = _patched_sdk(mount=AsyncMock(return_value=mount_result))

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["mount", "https://shop.example", "--goal", "list products"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == "session-1"
    sdk.mount.assert_awaited_once()


def test_tools_list_emits_jsonl_one_tool_per_line(capsys):
    from hydra_aci.cli import main

    export_result = {
        "session_id": "session-1",
        "capabilities": [
            {"capability_id": "cap_a", "name": "tool_a"},
            {"capability_id": "cap_b", "name": "tool_b"},
        ],
    }
    sdk = _patched_sdk(export_dynamic_tools=AsyncMock(return_value=export_result))

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["tools", "list", "https://shop.example", "--jsonl"])

    assert exit_code == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 2
    assert {json.loads(line)["name"] for line in lines} == {"tool_a", "tool_b"}
    sdk.export_dynamic_tools.assert_awaited_once()
    assert sdk.export_dynamic_tools.await_args.args[0] == "https://shop.example"


def test_call_invokes_call_tool_with_parsed_arguments(capsys):
    from hydra_aci.cli import main

    call_result = {"status": "completed", "output": {"ok": True}}
    sdk = _patched_sdk(
        mount=AsyncMock(
            return_value={"session_id": "session-1", "capabilities": [{"name": "list_products"}]}
        ),
        call_tool=AsyncMock(return_value=call_result),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(
            [
                "call",
                "https://shop.example",
                "list_products",
                "--arguments",
                '{"category": "widgets"}',
            ]
        )

    assert exit_code == 0
    sdk.mount.assert_awaited_once()
    sdk.call_tool.assert_awaited_once_with(
        "session-1", "list_products", arguments={"category": "widgets"}
    )
    assert json.loads(capsys.readouterr().out) == call_result


def test_call_reports_tool_not_found_with_available_tools(capsys):
    from hydra_aci.cli import main

    sdk = _patched_sdk(
        mount=AsyncMock(
            return_value={"session_id": "session-1", "capabilities": [{"name": "list_products"}]}
        ),
        call_tool=AsyncMock(side_effect=KeyError("no_such_tool")),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["call", "https://shop.example", "no_such_tool"])

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "tool_not_found"
    assert payload["available_tools"] == ["list_products"]


def test_refresh_invokes_sdk_refresh(capsys):
    from hydra_aci.cli import main

    sdk = _patched_sdk(
        mount=AsyncMock(return_value={"session_id": "session-1", "capabilities": []}),
        refresh=AsyncMock(return_value={"session_id": "session-1"}),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["refresh", "https://shop.example"])

    assert exit_code == 0
    sdk.refresh.assert_awaited_once_with("session-1")


def test_unhandled_sdk_exception_becomes_clean_json_error(capsys):
    from hydra_aci.cli import main

    sdk = _patched_sdk(mount=AsyncMock(side_effect=RuntimeError("boom")))

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["mount", "https://shop.example"])

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "error",
        "command": "mount",
        "error": "RuntimeError",
        "message": "boom",
    }


def test_close_invokes_sdk_close_session(capsys):
    from hydra_aci.cli import main

    sdk = _patched_sdk(
        close_session=AsyncMock(return_value={"session_id": "session-1", "status": "closed"})
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["close", "session-1"])

    assert exit_code == 0
    sdk.close_session.assert_awaited_once_with("session-1")


def test_run_invokes_sdk_run_with_goal_and_target(capsys):
    from hydra_aci.cli import main

    run_result = {"status": "completed", "output": {}}
    sdk = _patched_sdk(run=AsyncMock(return_value=run_result))

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["run", "https://shop.example", "--goal", "list products"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == run_result


def test_run_accepts_optional_target_via_nargs():
    """Task 1: the CLI parser must accept ``run`` with no target positional
    (goal-only invocation) without an argparse crash -- Task 2 destination
    resolution isn't wired yet, but the parser shape must not block it."""
    from hydra_aci.cli.parser import build_parser

    parser = build_parser()
    args, _ = parser.parse_known_args(["run", "--goal", "find a widget"])
    assert args.target is None
    assert args.goal == "find a widget"


def test_run_goal_only_returns_clean_typed_error_when_discovery_is_empty(
    capsys, monkeypatch
):
    """An empty keyless-discovery result still fails closed without a traceback."""
    from hydra_aci.runtime import search_backends
    from hydra_aci.cli import main

    async def _no_candidates(*_args, **_kwargs):
        return ()

    monkeypatch.setattr(search_backends, "discover", _no_candidates)

    exit_code = main(["run", "--goal", "find a widget"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_status"] == "blocked"
    assert payload["error"]["type"] == "target_required"


def test_run_prompts_once_for_llm_key_when_none_configured_and_tty(capsys, monkeypatch):
    """Task 3: a bare ``hydra run`` on a clean, interactive machine with no
    LLM key configured gets exactly one interactive prompt before the SDK is
    constructed."""
    from hydra_aci import llm_policy
    from hydra_aci.cli import main

    run_result = {"status": "completed", "output": {}}
    sdk = _patched_sdk(run=AsyncMock(return_value=run_result))

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda *a, **k: False)

    called = {"count": 0}

    def _spy(*args, **kwargs):
        called["count"] += 1
        return True

    monkeypatch.setattr(llm_policy, "ensure_llm_key_interactive", _spy)

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk) as sdk_ctor:
        exit_code = main(["run", "https://shop.example", "--goal", "list products"])

    assert exit_code == 0
    assert called["count"] == 1
    sdk_ctor.assert_called_once()


def test_run_no_llm_prompt_flag_suppresses_interactive_prompt(capsys, monkeypatch):
    from hydra_aci import llm_policy
    from hydra_aci.cli import main

    run_result = {"status": "completed", "output": {}}
    sdk = _patched_sdk(run=AsyncMock(return_value=run_result))

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda *a, **k: False)

    called = {"count": 0}

    def _spy(*args, **kwargs):
        called["count"] += 1
        return True

    monkeypatch.setattr(llm_policy, "ensure_llm_key_interactive", _spy)

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(
            ["run", "https://shop.example", "--goal", "list products", "--no-llm-prompt"]
        )

    assert exit_code == 0
    assert called["count"] == 0


def test_mount_and_tools_never_invoke_llm_key_prompt(capsys, monkeypatch):
    from hydra_aci import llm_policy
    from hydra_aci.cli import main

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda *a, **k: False)

    called = {"count": 0}

    def _spy(*args, **kwargs):
        called["count"] += 1
        return True

    monkeypatch.setattr(llm_policy, "ensure_llm_key_interactive", _spy)

    mount_result = {
        "session_id": "session-1",
        "target": "https://shop.example",
        "status": "mounted",
        "capabilities": [],
    }
    sdk = _patched_sdk(mount=AsyncMock(return_value=mount_result))

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        main(["mount", "https://shop.example", "--goal", "explore"])

    export_result = {"session_id": "session-1", "capabilities": []}
    sdk2 = _patched_sdk(export_dynamic_tools=AsyncMock(return_value=export_result))
    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk2):
        main(["tools", "list", "https://shop.example"])

    assert called["count"] == 0
