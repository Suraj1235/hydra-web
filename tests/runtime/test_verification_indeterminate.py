"""Task 0 regression: an indeterminate postcondition/verifier outcome
(``VerifierResult``/``VerifierOutcome.passed is None``) is never coerced to
``passed=True`` (or a truthy 'passed' status) anywhere it is surfaced --
sdk.py replay/execute paths, and benchmarks/harness/verifiers.py
VerifierOutcome consumers. Indeterminate stays indeterminate end to end.
"""
from __future__ import annotations

import uuid

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.sdk import HydraSDK
from hydra_aci.verifier import TraceVerifier, VerifierResult


def _base_config(tmp_path) -> HydraConfig:
    return HydraConfig(
        archive_db_path=tmp_path / f"indeterminate_{uuid.uuid4().hex}.db"
    )


# ---------------------------------------------------------------------------
# 1. hydra_aci.verifier.TraceVerifier itself
# ---------------------------------------------------------------------------


def test_trace_verifier_returns_none_passed_for_uninspectable_trace():
    verifier = TraceVerifier()
    # A pure action trace (no output evidence, no verifier metadata) is
    # unverified -- must be indeterminate (None), never coerced to True.
    trace = [{"tool": "click_login", "action": "click", "status": "success"}]
    result = verifier.verify(trace)
    assert result.passed is None
    assert result.status == "unverified"


# ---------------------------------------------------------------------------
# 2. hydra_aci.sdk._log_replay_trace / archive.log_execution wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_replay_trace_never_coerces_unverified_to_replay_safe_true(tmp_path):
    """An unverified trace (require_replay_verification is False, the
    default) must be logged with verified=None-equivalent semantics -- it
    may still be replay_safe on trace_success/no-redaction grounds alone,
    but the verification status itself is never claimed as a definite pass."""
    sdk = HydraSDK(config=_base_config(tmp_path))
    safe_trace = [{"tool": "click_login", "action": "click", "status": "success"}]

    await sdk._log_replay_trace("example.com", "log in", safe_trace)

    with sdk.archive._get_connection() as conn:
        row = conn.execute(
            "SELECT verification_status FROM execution_traces WHERE domain=? ORDER BY id DESC LIMIT 1",
            ("example.com",),
        ).fetchone()
    assert row is not None
    # Must never be the string "passed" -- an uninspectable trace has no
    # verified evidence.
    assert row[0] != "passed"


# ---------------------------------------------------------------------------
# 3. benchmarks/harness verifier consumers: VerifierOutcome.passed is None
#    must never combine to a hard pass.
# ---------------------------------------------------------------------------


def test_combine_scorer_and_verifier_never_upgrades_none_to_pass():
    from benchmarks.harness.runner import combine_scorer_and_verifier
    from benchmarks.harness.verifiers import VerifierOutcome

    indeterminate = VerifierOutcome(passed=None, reason="no evidence to check")
    assert combine_scorer_and_verifier(True, indeterminate) is False
    assert combine_scorer_and_verifier(False, indeterminate) is False

    confirmed = VerifierOutcome(passed=True, reason="evidence confirmed")
    assert combine_scorer_and_verifier(True, confirmed) is True


def test_request_log_verifier_reports_none_not_true_when_nonce_not_required():
    from benchmarks.harness.verifiers import RequestLogVerifier, VerifierContext

    ctx = VerifierContext(
        task_id="T99",
        adapter="hydra",
        nonce=None,
        result=None,
        request_log=[{"method": "GET", "path": "/x", "nonce": "irrelevant"}],
        artifacts={},
    )
    outcome = RequestLogVerifier().verify(ctx)
    assert outcome.passed is None
    assert outcome.passed is not True
    assert outcome.passed is not False


# ---------------------------------------------------------------------------
# 4. orchestrator.execute()'s surfaced "verification" dict must preserve
#    VerifierResult.passed exactly (None stays None, never coerced).
# ---------------------------------------------------------------------------


def test_verifier_result_passed_none_is_a_first_class_value_not_falsy_coerced():
    """VerifierResult.passed is Optional[bool] by contract -- confirm the
    dataclass itself never defaults/coerces None away, and that a direct
    dict projection (the exact shape orchestrator.execute() builds) keeps it
    as None, not False."""
    result = VerifierResult(status="unverified", passed=None, reason="no evidence")
    projected = {
        "status": result.status,
        "passed": result.passed,
        "reason": result.reason,
        "evidence": result.evidence,
    }
    assert projected["passed"] is None
    assert projected["status"] == "unverified"
    # The only way callers may treat this as a pass is `is True` -- never
    # falsy/truthy coercion.
    assert (projected["passed"] is True) is False
