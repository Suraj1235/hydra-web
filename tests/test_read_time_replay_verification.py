"""Red tests for Task 12 (H8 live web memory) read-time replay verification.

Covers CRITICAL GAPS (1)/(2)/(3) from the Task 12 findings:

(1) Warm mount / replay must never trust the cached generation's own stored
    fingerprint as proof of liveness — a cheap conditional probe
    (ETag/Last-Modified/HEAD) must confirm the live source first.
(2) Verification is bound at WRITE time only (sdk._archive_trace); the read
    path (has_replay/get_replay_plan) never re-binds a TraceVerifier.
(3) get_replay_plan/has_replay have NO PRODUCTION CALLER today — a later
    wave must wire a real caller (sdk.py warm-mount/replay path).

Exercises the seam declared in head8_archive.py
(``is_replay_fresh``/``has_replay(freshness_checker=...)``/
``get_replay_plan(freshness_checker=..., verifier=...)``) together with
``hydra_aci.memory.freshness.FreshnessChecker``.

Skip-marked per Task 12 Wave 0 — unskip once the read-time gate is wired.
"""
import os
import time

import pytest

from hydra_aci.heads.head8_archive import KnowledgeArchive
from hydra_aci.memory.freshness import CachedValidators, FreshnessChecker


def _make_db(tmp_path: str) -> str:
    return os.path.join(tmp_path, "read_time_replay_test.db")


def test_freshness_checker_gate_fails_closed_without_a_live_probe(tmp_path):
    """Read-time gate contract: the new kwargs are wired for real (no longer
    NotImplementedError placeholders). A ``freshness_checker`` with no
    ``http_probe`` configured, or omitting ``url`` entirely, must fail
    *closed* (deny replay) rather than silently ignore the gate and return a
    stale-trusting True/plan — the cache's own stored columns are never
    sufficient proof of liveness on their own."""
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"action": "click"}],
        success=True,
    )
    checker = FreshnessChecker(http_probe=None)

    # No live probe transport configured -> cannot confirm liveness -> deny.
    assert archive.has_replay("example.com", freshness_checker=checker, url="https://example.com/") is False
    assert archive.get_replay_plan(
        "example.com", "log in", min_similarity=0.0, freshness_checker=checker, url="https://example.com/"
    ) is None
    assert archive.is_replay_fresh("example.com", freshness_checker=checker, url="https://example.com/") is False

    # freshness_checker supplied but no url to probe -> also fails closed.
    assert archive.is_replay_fresh("example.com", freshness_checker=checker) is False


def test_wave0_omitting_new_kwargs_keeps_existing_behavior(tmp_path):
    """Backward compatibility: has_replay/get_replay_plan called exactly as
    before (no freshness_checker/verifier) are completely unaffected by the
    Wave 0 signature extension."""
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    assert archive.has_replay("example.com") is False
    archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"action": "click"}],
        success=True,
    )
    assert archive.has_replay("example.com") is True
    plan = archive.get_replay_plan("example.com", "log in", min_similarity=0.0)
    assert plan == [{"action": "click"}]


def test_is_replay_fresh_denies_when_stored_gate_passes_but_source_changed(tmp_path):
    """Even when has_replay()'s stored-column gate would say True, a live
    conditional probe reporting a changed source must deny the replay."""
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"action": "click"}],
        success=True,
    )

    class _StaleProbe:
        async def conditional_get(self, url, *, etag=None, last_modified=None):
            return {"status": 200, "etag": '"changed"', "last_modified": None}

    checker = FreshnessChecker(http_probe=_StaleProbe())
    validators = CachedValidators(etag='"original"', checked_at=time.time() - 10_000)

    fresh = archive.is_replay_fresh(
        "example.com",
        freshness_checker=checker,
        url="https://example.com/",
        cached_validators=validators,
    )
    assert fresh is False


def test_is_replay_fresh_denies_mutation_replay_by_default(tmp_path):
    """Mutation replay (replay_safe=False, e.g. a traced action with side
    effects) must be denied regardless of freshness/verification passing."""
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.log_execution(
        domain="example.com",
        goal="delete account",
        action_sequence=[{"action": "click", "status": "success"}],
        success=True,
        replay_safe=False,  # explicit mutation marker
    )

    class _AlwaysFreshProbe:
        async def conditional_get(self, url, *, etag=None, last_modified=None):
            return {"status": 304, "etag": etag, "last_modified": last_modified}

    checker = FreshnessChecker(http_probe=_AlwaysFreshProbe())
    validators = CachedValidators(etag='"v1"', checked_at=time.time())

    fresh = archive.is_replay_fresh(
        "example.com",
        freshness_checker=checker,
        url="https://example.com/",
        cached_validators=validators,
    )
    assert fresh is False


@pytest.mark.asyncio
async def test_has_replay_wired_into_a_real_sdk_caller():
    """CRITICAL GAP 3: has_replay/get_replay_plan must gain a real production
    caller (sdk.py warm-mount/replay path), not just unit-test coverage.

    ``HydraSDK.replay(trace_id, freshness_checker=...)`` is that caller: it
    calls ``archive.is_replay_fresh`` (binding ``sdk.verifier`` as the
    re-verification seam) before re-executing a trace, and denies the replay
    outright when the gate reports stale — exercised here end-to-end through
    the real ``sdk.replay()`` method, not just direct archive calls.
    """
    from unittest.mock import MagicMock

    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()
    sdk.archive = MagicMock()
    sdk.archive.get_trace_by_id.return_value = {
        "id": 99,
        "domain": "example.com",
        "goal": "log in",
        "replay_safe": True,
        "action_sequence": [{"action": "click"}],
    }
    sdk.archive.is_replay_fresh.return_value = False

    class _StaleProbe:
        async def conditional_get(self, url, *, etag=None, last_modified=None):
            return {"status": 200, "etag": '"changed"'}

    checker = FreshnessChecker(http_probe=_StaleProbe())

    result = await sdk.replay("99", freshness_checker=checker)

    sdk.archive.is_replay_fresh.assert_called_once()
    call_kwargs = sdk.archive.is_replay_fresh.call_args.kwargs
    assert call_kwargs["freshness_checker"] is checker
    assert call_kwargs["verifier"] is sdk.verifier
    assert result["success"] is False
    assert "error" in result


def test_get_replay_plan_reverifies_at_read_time_not_just_write_time(tmp_path):
    """CRITICAL GAP 2: verification_status is bound once in
    sdk._archive_trace(); get_replay_plan(verifier=...) must re-bind/re-check
    a TraceVerifier at read time rather than trusting the stored column."""
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    # verification_status defaults to 'not_required', which passes the
    # stored-column-only gate today.
    archive.log_execution(
        domain="example.com",
        goal="log in",
        action_sequence=[{"action": "click"}],
        success=True,
    )

    class _FailingVerifier:
        def verify(self, trace):
            from hydra_aci.verifier import TraceVerificationResult

            return TraceVerificationResult(status="failed", passed=False, reason="forced failure")

    class _AlwaysFreshProbe:
        async def conditional_get(self, url, *, etag=None, last_modified=None):
            return {"status": 304}

    checker = FreshnessChecker(http_probe=_AlwaysFreshProbe())
    validators = CachedValidators(etag='"v1"', checked_at=time.time())

    # Sanity: without re-verification, the stored-only path returns a plan.
    assert archive.get_replay_plan("example.com", "log in", min_similarity=0.0) == [{"action": "click"}]

    # With a read-time verifier that rejects the trace, the plan is denied
    # even though the stored verification_status ('not_required') would
    # have passed has_replay()'s stored-column gate.
    plan = archive.get_replay_plan(
        "example.com",
        "log in",
        min_similarity=0.0,
        freshness_checker=checker,
        url="https://example.com/",
        cached_validators=validators,
        verifier=_FailingVerifier(),
    )
    assert plan is None
