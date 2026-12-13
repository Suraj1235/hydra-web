"""Task 0 regression: ``HydraSDK._try_replay_fast_path``'s
``verification.reason`` is NEVER 'read_time_verified_replay' unless a live
freshness_checker AND a read-time verifier were both actually consulted for
this replay; otherwise it must carry a distinct, honest stored-only label.
"""
from __future__ import annotations

import uuid
from unittest import mock

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.memory.freshness import FreshnessChecker
from hydra_aci.sdk import HydraSDK


def _base_config(tmp_path, **overrides) -> HydraConfig:
    return HydraConfig(
        archive_db_path=tmp_path / f"replay_label_{uuid.uuid4().hex}.db", **overrides
    )


class _StatusProbe:
    def __init__(self, status: int):
        self._response = {"status": status, "etag": None, "last_modified": None}

    async def conditional_get(self, url, *, etag=None, last_modified=None):
        return self._response


def _seed_log(sdk: HydraSDK, domain: str = "example.com", goal: str = "log in") -> None:
    sdk.archive.log_execution(
        domain=domain,
        goal=goal,
        action_sequence=[{"tool": "click_login", "args": {}, "status": "success", "verified": True}],
        success=True,
    )


@pytest.mark.asyncio
async def test_label_is_stored_only_when_no_freshness_checker_is_wired(tmp_path):
    """No freshness_checker at all (the default) -> the archive's write-time
    columns gate replay eligibility only; read-time liveness was never
    re-confirmed, so the label must say so honestly."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    _seed_log(sdk)
    assert sdk.freshness_checker is None

    with mock.patch.object(
        sdk,
        "_replay_action_sequence",
        mock.AsyncMock(return_value={"success": True, "steps": [{"success": True}]}),
    ), mock.patch.object(sdk.orchestrator, "execute", mock.AsyncMock()) as orch_mock:
        result = await sdk.execute("https://example.com", "log in")

    orch_mock.assert_not_called()
    assert result["route"] == "replay_fast_path"
    assert result["verification"]["reason"] == "stored_replay_no_read_time_check"
    assert result["verification"]["reason"] != "read_time_verified_replay"


@pytest.mark.asyncio
async def test_label_is_read_time_verified_only_when_freshness_checker_and_verifier_ran(tmp_path):
    """A live freshness_checker (304 Not Modified -> fresh) IS wired -- per
    _try_replay_fast_path's own contract this also activates the read-time
    verifier -- so the honest read-time label is now earned."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    _seed_log(sdk)
    sdk.freshness_checker = FreshnessChecker(http_probe=_StatusProbe(status=304))

    with mock.patch.object(
        sdk,
        "_replay_action_sequence",
        mock.AsyncMock(return_value={"success": True, "steps": [{"success": True}]}),
    ), mock.patch.object(sdk.orchestrator, "execute", mock.AsyncMock()) as orch_mock:
        result = await sdk.execute("https://example.com", "log in")

    orch_mock.assert_not_called()
    assert result["route"] == "replay_fast_path"
    assert result["verification"]["reason"] == "read_time_verified_replay"


@pytest.mark.asyncio
async def test_label_never_claims_read_time_verified_when_verifier_arg_is_none_directly(tmp_path):
    """Direct unit-level check on _try_replay_fast_path itself: even with a
    freshness_checker object passed in, if the SDK's own verifier attribute
    is None (so no read_time_verifier could actually be consulted), the
    honest label must still not claim read-time verification."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    _seed_log(sdk)
    sdk.verifier = None  # nothing to consult even if a checker is present

    with mock.patch.object(
        sdk,
        "_replay_action_sequence",
        mock.AsyncMock(return_value={"success": True, "steps": [{"success": True}]}),
    ):
        result = await sdk._try_replay_fast_path(
            "https://example.com",
            "log in",
            freshness_checker=FreshnessChecker(http_probe=_StatusProbe(status=304)),
        )

    assert result is not None
    assert result["verification"]["reason"] == "stored_replay_no_read_time_check"
