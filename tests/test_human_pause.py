"""Human-in-the-loop pause/resume (1C).

The autonomous runtime pauses only for a financial/destructive finalization
or an unsolvable MFA challenge; these cover the pause result shape and the
``HydraSDK.resume`` decision logic (approve / cancel / stale token / none).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.config import HydraConfig
from hydra_aci.egress import EgressPolicy
from hydra_aci.sdk import HydraSDK
from hydra_aci.side_effects import MutationPolicy, PendingKind


async def _public_resolver(_host: str, _port: int):
    return ["93.184.216.34"]


@pytest.mark.asyncio
async def test_financial_api_call_returns_pending_human_shape() -> None:
    sdk = SimpleNamespace(
        config=None,
        egress_policy=EgressPolicy(resolver=_public_resolver),
        mutation_policy=MutationPolicy(),
    )
    executor = ActionExecutor(sdk)
    executor._get_http_client = AsyncMock()

    result = await executor._api_call(
        {"method": "POST", "url": "https://api.example.com/checkout", "capability_id": "cap-pay"},
        {"amount": 5, "currency": "USD"},
    )

    assert result["status"] == "pending_human"
    assert result["kind"] == PendingKind.FINANCIAL_CONFIRMATION.value
    # Backward-compatible error code retained for existing callers/tests.
    assert result["error"]["code"] == "approval_required"
    pending = result["pending_action"]
    assert pending["resume_id"]
    # Redaction proof: no raw argument values leak into the pending payload.
    blob = str(pending)
    assert "USD" not in blob and "amount" not in blob


def _pin_financial_session(sdk: HydraSDK, session_id: str):
    from hydra_aci.side_effects import PendingHumanAction

    pending = PendingHumanAction(
        session_id=session_id,
        kind=PendingKind.FINANCIAL_CONFIRMATION,
        resume_id=f"{session_id}.abcd1234",
        tool_name="cap-pay",
        arguments_hash="h",
        summary="Confirm payment.",
        domain="example.com",
        expires_at=1e12,
    )
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://example.com",
        "_pinned": True,
        "_pending_human": {"pending": pending, "tool_meta": {}, "arguments": {}},
    }
    return pending


@pytest.mark.asyncio
async def test_resume_cancel_closes_session(tmp_path) -> None:
    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "r1.db"))
    sid = "resume-cancel"
    pending = _pin_financial_session(sdk, sid)
    sdk.close_session = AsyncMock(return_value={"status": "closed"})

    out = await sdk.resume(sid, approve=False, resume_id=pending.resume_id)

    assert out["status"] == "cancelled_by_human"
    sdk.close_session.assert_awaited_once_with(sid)


@pytest.mark.asyncio
async def test_resume_rejects_stale_token(tmp_path) -> None:
    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "r2.db"))
    sid = "resume-stale"
    _pin_financial_session(sdk, sid)

    out = await sdk.resume(sid, approve=True, resume_id="not-the-token")

    assert out["status"] == "error"
    assert out["error"] == "resume_id_mismatch"
    # The pin is preserved so a correct token can still resume.
    assert sdk.kernel.sessions[sid].get("_pending_human") is not None


@pytest.mark.asyncio
async def test_resume_with_no_pending_is_an_error(tmp_path) -> None:
    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "r3.db"))
    sdk.kernel.sessions["bare"] = {"session_id": "bare"}

    out = await sdk.resume("bare", approve=True)

    assert out["status"] == "error"
    assert out["error"] == "no_pending_action"


@pytest.mark.asyncio
async def test_resume_approve_grants_and_delegates(tmp_path) -> None:
    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "r4.db"))
    sid = "resume-approve"
    pending = _pin_financial_session(sdk, sid)
    sdk.orchestrator.resume_agent_loop = AsyncMock(return_value={"status": "completed"})

    out = await sdk.resume(sid, approve=True, resume_id=pending.resume_id)

    assert out["status"] == "completed"
    # Exactly one call-bound approval was granted for the pending capability.
    assert sdk.mutation_approvals.is_approved(sid, pending.tool_name, {})
    sdk.orchestrator.resume_agent_loop.assert_awaited_once()
