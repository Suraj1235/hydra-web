"""Task 1: the goal-first run contract (plan.md L995-1182)."""

import dataclasses
import json

import pytest

from hydra_aci.runtime.run_contract import (
    RunRequest,
    RunResult,
    RunStatus,
    merge_legacy_run_result,
)
from hydra_aci.structured_logging import redact_secrets


def test_run_request_matches_plan_dataclass_shape():
    assert dataclasses.is_dataclass(RunRequest)
    assert dataclasses.fields(RunRequest)[0].name == "goal"
    fields = {f.name: f for f in dataclasses.fields(RunRequest)}
    expected_defaults = {
        "goal": dataclasses.MISSING,
        "target": None,
        "output_schema": None,
        "credentials": None,
        "max_steps": 20,
        "timeout_seconds": 300.0,
        "side_effect_policy": "confirm_consequential",
        "browser_policy": "adaptive_stealth",
        "challenge_policy": "automatic_authorized",
        "attachments": (),
        "download_dir": None,
    }
    assert set(fields) == set(expected_defaults)
    for name, default in expected_defaults.items():
        if default is dataclasses.MISSING:
            assert fields[name].default is dataclasses.MISSING
        else:
            assert fields[name].default == default

    # frozen
    req = RunRequest(goal="find a widget")
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.goal = "other"  # type: ignore[misc]


def test_run_result_matches_plan_dataclass_shape():
    assert dataclasses.is_dataclass(RunResult)
    field_names = [f.name for f in dataclasses.fields(RunResult)]
    assert field_names == [
        "run_id",
        "status",
        "answer",
        "data",
        "destinations",
        "provenance",
        "verification",
        "route_summary",
        "recoverable",
        "resume_token",
        "error",
    ]
    # none of the fields carry a default -- every RunResult must be built explicitly
    assert all(f.default is dataclasses.MISSING for f in dataclasses.fields(RunResult))

    result = RunResult(
        run_id="run-1",
        status=RunStatus.VERIFIED,
        answer="42",
        data={"n": 42},
        destinations=("https://example.com",),
        provenance=({"action": "api_call"},),
        verification={"passed": True},
        route_summary={"primary": {"capability_id": "cap"}},
        recoverable=False,
        resume_token=None,
        error=None,
    )
    # frozen
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.answer = "other"  # type: ignore[misc]

    assert result.to_dict() == {
        "run_id": "run-1",
        "status": "verified",
        "answer": "42",
        "data": {"n": 42},
        "destinations": ("https://example.com",),
        "provenance": ({"action": "api_call"},),
        "verification": {"passed": True},
        "route_summary": {"primary": {"capability_id": "cap"}},
        "recoverable": False,
        "resume_token": None,
        "error": None,
    }
    # to_dict must serialize the enum to its plain string value, not the enum member
    assert json.dumps(result.to_dict()["status"]) == '"verified"'


def test_run_status_enum_values_match_plan():
    expected = {
        "VERIFIED": "verified",
        "PARTIAL": "partial",
        "NEEDS_AUTH": "needs_auth",
        "NEEDS_CLARIFICATION": "needs_clarification",
        "NEEDS_CONFIRMATION": "needs_confirmation",
        "BLOCKED": "blocked",
        "FAILED": "failed",
    }
    assert {member.name: member.value for member in RunStatus} == expected
    assert json.dumps(RunStatus.VERIFIED) == '"verified"'


_LEGACY_SHAPES = {
    "completed_verified": {
        "session_id": "s1",
        "status": "completed",
        "stop_reason": "verified_success",
        "steps": 1,
        "trace": [{"action": "api_call"}],
        "results": [{"output": {"ok": True}, "answer": "done"}],
        "catalog_id": "cat-1",
        "route_plan": {"primary": {"capability_id": "cap"}},
        "browser_launched": False,
        "verification": {"passed": True},
        "execution_context": None,
    },
    "completed_unverified": {
        "session_id": "s2",
        "status": "completed",
        "stop_reason": "verified_success",
        "steps": 1,
        "trace": [],
        "results": [{"output": {"ok": True}}],
        "catalog_id": "cat-2",
        "route_plan": {},
        "browser_launched": False,
        "verification": {"passed": False, "reason": "no evidence"},
        "execution_context": None,
    },
    "failed": {
        "session_id": "s3",
        "status": "failed",
        "stop_reason": "no_route",
        "steps": 0,
        "trace": [],
        "results": [],
        "catalog_id": "cat-3",
        "route_plan": {},
        "browser_launched": False,
        "verification": None,
        "execution_context": None,
    },
    "max_steps_reached": {
        "session_id": "s4",
        "status": "max_steps_reached",
        "stop_reason": "budget_exhausted",
        "steps": 20,
        "trace": [],
        "results": [{"output": {"partial": True}}],
        "catalog_id": "cat-4",
        "route_plan": {},
        "browser_launched": False,
        "verification": None,
        "execution_context": None,
    },
    "no_tools_executed": {
        "session_id": "s5",
        "status": "no_tools_executed",
        "stop_reason": "no_matching_tool",
        "steps": 0,
        "trace": [],
        "results": [],
        "catalog_id": "cat-5",
        "route_plan": {},
        "browser_launched": False,
        "verification": None,
        "execution_context": None,
    },
    "pending_human_mfa": {
        "session_id": "s6",
        "status": "pending_human",
        "kind": "mfa",
        "stop_reason": "human_confirmation_required",
        "pending_action": {"resume_id": "resume-6", "summary": "Enter MFA code"},
        "resume_id": "resume-6",
        "steps": 3,
        "trace": [],
        "results": [{"output": {}}],
        "catalog_id": "cat-6",
        "route_plan": {},
        "browser_launched": True,
    },
    "pending_human_confirmation": {
        "session_id": "s7",
        "status": "pending_human",
        "kind": "financial_confirmation",
        "stop_reason": "human_confirmation_required",
        "pending_action": {"resume_id": "resume-7", "summary": "Confirm $50 purchase"},
        "resume_id": "resume-7",
        "steps": 3,
        "trace": [],
        "results": [{"output": {}}],
        "catalog_id": "cat-7",
        "route_plan": {},
        "browser_launched": True,
    },
}


@pytest.mark.parametrize("shape_name", list(_LEGACY_SHAPES))
def test_merge_legacy_preserves_every_legacy_key(shape_name):
    legacy = _LEGACY_SHAPES[shape_name]
    req = RunRequest(goal="do the thing", target="https://example.com")
    merged = merge_legacy_run_result(req, legacy, run_id="run-123")

    for key, value in legacy.items():
        assert merged[key] == value, f"legacy key {key!r} was altered"

    assert merged["run_id"] == "run-123"
    assert "run_status" in merged
    assert merged["run_status"] in {member.value for member in RunStatus}
    assert "status" in merged  # legacy status key never overwritten
    assert isinstance(merged["recoverable"], bool)
    assert "resume_token" in merged
    assert "error" in merged


def test_pending_human_mfa_maps_to_needs_auth_and_confirmation_maps_to_needs_confirmation():
    req = RunRequest(goal="log in")
    mfa_merged = merge_legacy_run_result(
        req, _LEGACY_SHAPES["pending_human_mfa"], run_id="run-mfa"
    )
    assert mfa_merged["run_status"] == RunStatus.NEEDS_AUTH.value
    assert mfa_merged["recoverable"] is True
    assert mfa_merged["resume_token"] == "resume-6"

    confirm_merged = merge_legacy_run_result(
        req, _LEGACY_SHAPES["pending_human_confirmation"], run_id="run-confirm"
    )
    assert confirm_merged["run_status"] == RunStatus.NEEDS_CONFIRMATION.value
    assert confirm_merged["recoverable"] is True
    assert confirm_merged["resume_token"] == "resume-7"


def test_unrecognized_legacy_status_maps_to_blocked_never_verified():
    req = RunRequest(goal="whatever")
    weird_legacy = {"session_id": "s8", "status": "something_new_and_unmapped"}
    merged = merge_legacy_run_result(req, weird_legacy, run_id="run-weird")
    assert merged["run_status"] == RunStatus.BLOCKED.value
    assert merged["run_status"] != RunStatus.VERIFIED.value

    # A missing status entirely must also fail closed, never VERIFIED.
    merged_missing = merge_legacy_run_result(req, {"session_id": "s9"}, run_id="run-missing")
    assert merged_missing["run_status"] == RunStatus.BLOCKED.value


def test_redact_secrets_still_scrubs_merged_run_result():
    req = RunRequest(goal="log in", target="https://example.com")
    legacy = {
        "session_id": "s10",
        "status": "completed",
        "verification": {"passed": True},
        "results": [
            {
                "output": {"api_key": "sk-super-secret-value", "ok": True},
            }
        ],
        "trace": [],
        "route_plan": {},
    }
    merged = merge_legacy_run_result(req, legacy, run_id="run-secret")
    redacted = redact_secrets(merged)
    assert redacted["results"][0]["output"]["api_key"] == "[REDACTED]"
    # sanity: the raw secret string does not survive redaction anywhere
    assert "sk-super-secret-value" not in json.dumps(redacted, default=str)


def test_sdk_run_old_positional_signature_unchanged():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hydra_aci.sdk import HydraSDK

    async def _inner():
        sdk = HydraSDK()
        legacy_result = {"session_id": "s", "status": "completed", "verification": {"passed": True}}
        delegated = SimpleNamespace(run=AsyncMock(return_value=legacy_result))
        sdk.orchestrator = delegated

        def fake_policy(goal, tools, history):
            return None

        r1 = await sdk.run("goal one", "https://example.com")
        r2 = await sdk.run(goal="goal two", target="https://example.com", max_steps=5, policy=fake_policy)

        assert r1 is legacy_result
        assert r2 is legacy_result
        delegated.run.assert_any_await("goal one", "https://example.com", max_steps=10, policy=None)
        delegated.run.assert_any_await(
            "goal two", "https://example.com", max_steps=5, policy=fake_policy
        )

    asyncio.run(_inner())


def test_orchestrator_run_goal_only_target_none_fails_closed(monkeypatch):
    import asyncio
    from hydra_aci.runtime import search_backends
    from hydra_aci.sdk import HydraSDK

    async def _no_candidates(*_args, **_kwargs):
        return ()

    monkeypatch.setattr(search_backends, "discover", _no_candidates)

    async def _inner():
        sdk = HydraSDK()
        try:
            result = await sdk.orchestrator.run("find me a widget", None)
        finally:
            await sdk.stop()
        assert result["run_status"] == RunStatus.BLOCKED.value
        assert result["error"]["type"] == "target_required"

    asyncio.run(_inner())
