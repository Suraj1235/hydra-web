from __future__ import annotations

from unittest import mock

import pytest

from hydra_aci.runtime.run_store import RunStore
from hydra_aci.sdk import HydraSDK


def _result(*, status: str = "completed", run_status: str = "verified") -> dict:
    return {
        "run_id": "run-a",
        "session_id": "run-a",
        "status": status,
        "run_status": run_status,
        "answer": "done",
        "route_summary": {"primary": {"route": "structured_api"}},
        "steps": 2,
        "browser_launched": False,
        "recoverable": False,
        "resume_token": None,
        "error": None,
    }


@pytest.mark.asyncio
async def test_sdk_run_journals_normal_production_result(tmp_path) -> None:
    store = RunStore(tmp_path / "runs.db")
    sdk = HydraSDK(run_store=store)
    sdk.orchestrator.run = mock.AsyncMock(return_value=_result())

    result = await sdk.run("read the answer", "https://example.com")

    assert result["run_id"] == "run-a"
    record = store.get_run("run-a")
    assert record is not None
    assert record.status == "verified"
    assert record.answer_redacted == "done"
    assert record.route_summary_json == {"primary": {"route": "structured_api"}}
    store.close()


@pytest.mark.asyncio
async def test_sdk_run_records_pending_resume_without_secret_leak(tmp_path) -> None:
    store = RunStore(tmp_path / "runs.db")
    sdk = HydraSDK(run_store=store)
    pending = _result(status="pending_human", run_status="needs_confirmation")
    pending.update(
        {
            "answer": None,
            "recoverable": True,
            "resume_token": "resume-a",
            "kind": "confirmation",
            "pending_action": {"resume_id": "resume-a"},
        }
    )
    sdk.orchestrator.run = mock.AsyncMock(return_value=pending)
    sdk.kernel.sessions["run-a"] = {
        "_pending_human": {
            "tool_meta": {"capability_id": "checkout"},
            "arguments": {"password": "canary-secret"},
        }
    }

    await sdk.run("confirm checkout", "https://shop.example/checkout?token=hidden")

    record = store.get_run("run-a")
    assert record is not None
    assert record.resumable is True
    assert record.resume_token == "resume-a"
    assert "canary-secret" not in str(record.pending_record_json)
    assert "hidden" not in str(record.target_redacted)
    store.close()


@pytest.mark.asyncio
async def test_run_store_failure_never_aborts_web_run() -> None:
    store = mock.MagicMock()
    store.get_run.side_effect = OSError("path included a secret")
    sdk = HydraSDK(run_store=store)
    sdk.orchestrator.run = mock.AsyncMock(return_value=_result())

    result = await sdk.run("read", "https://example.com")

    assert result["run_id"] == "run-a"
    assert result["persistence_warning"] == {
        "status": "unavailable",
        "reason": "OSError",
    }
    assert "secret" not in str(result["persistence_warning"])


@pytest.mark.asyncio
async def test_close_session_marks_existing_run_closed(tmp_path) -> None:
    store = RunStore(tmp_path / "runs.db")
    store.record_run_started(
        run_id="run-close",
        workspace_id=None,
        tenant_id=None,
        goal="read",
        target="https://example.com",
        deadline_at=None,
    )
    sdk = HydraSDK(run_store=store)
    sdk.kernel.delete_session = mock.AsyncMock(return_value=True)

    await sdk.close_session("run-close")

    record = store.get_run("run-close")
    assert record is not None
    assert record.closed is True
    store.close()
