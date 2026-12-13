"""Red tests describing the Task 14 --json/--jsonl output contract.

Every new subcommand's output must go through ``redact_secrets`` and never
leak an unredacted secret; ``--json`` emits one scalar object, ``--jsonl``
streams one JSON object per line for list-shaped results. Skipped until the
wave that wires each subcommand to the real SDK lands (Wave 0 only ships
parser stubs -- see ``test_commands.py`` docstring and
``hydra_aci/cli/commands.py``'s ``_not_implemented`` stub).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

def test_mount_redacts_secrets_in_json_output(capsys):
    from hydra_aci.cli import main

    mount_result = {
        "session_id": "session-1",
        "credentials": {"api_key": "sk-super-secret"},
    }
    sdk = SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        mount=AsyncMock(return_value=mount_result),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["mount", "https://shop.example", "--json"])

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "sk-super-secret" not in out
    payload = json.loads(out)
    assert payload["session_id"] == "session-1"


def test_call_supports_json_flag_for_a_single_scalar_object(capsys):
    from hydra_aci.cli import main

    call_result = {"status": "completed"}
    sdk = SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        mount=AsyncMock(return_value={"session_id": "session-1", "capabilities": []}),
        call_tool=AsyncMock(return_value=call_result),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["call", "https://shop.example", "tool", "--arguments", "{}", "--json"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == call_result


def test_tools_list_supports_jsonl_stream_of_tools(capsys):
    from hydra_aci.cli import main

    export_result = {
        "session_id": "session-1",
        "capabilities": [{"capability_id": "cap_a", "name": "tool_a"}],
    }
    sdk = SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        export_dynamic_tools=AsyncMock(return_value=export_result),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["tools", "list", "session-1", "--jsonl"])

    assert exit_code == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    assert json.loads(lines[0])["name"] == "tool_a"


def test_inspect_emits_redacted_session_state(capsys):
    from hydra_aci.cli import main

    sdk = SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        inspect_session=AsyncMock(
            return_value={"session_id": "session-1", "target": "https://shop.example"}
        ),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(["inspect", "session-1", "--json"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == "session-1"
