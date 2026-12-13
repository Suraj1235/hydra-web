"""Tests for benchmarks.harness.verifiers.

Wave 0 declared the shapes (VerifierContext / VerifierOutcome / TaskVerifier
/ BaseTaskVerifier and the four verifier subclasses). Wave 1 (this file)
exercises their real ``verify()`` behavior: request-log presence/absence,
nonce echo/mismatch, TraceVerifier delegation, and redaction-canary
detection.
"""
from __future__ import annotations

import pytest

from benchmarks.harness.verifiers import (
    NonceEchoVerifier,
    RedactionAuditVerifier,
    RequestLogVerifier,
    TaskVerifier,
    TraceVerifierAdapter,
    VerifierContext,
    VerifierOutcome,
)


def _ctx(**overrides):
    base = dict(
        task_id="T1",
        adapter="hydra",
        nonce=None,
        result=None,
        request_log=[],
        artifacts={},
    )
    base.update(overrides)
    return VerifierContext(**base)


def test_verifier_outcome_defaults_evidence_to_empty_list():
    outcome = VerifierOutcome(passed=True, reason="ok")
    assert outcome.evidence == []


def test_verifier_outcome_supports_a_not_available_tri_state():
    outcome = VerifierOutcome(passed=None, reason="no request log available yet")
    assert outcome.passed is None


@pytest.mark.parametrize(
    "verifier_cls",
    [RequestLogVerifier, NonceEchoVerifier, TraceVerifierAdapter, RedactionAuditVerifier],
)
def test_stub_verifiers_satisfy_the_task_verifier_protocol_shape(verifier_cls):
    verifier = verifier_cls()
    assert isinstance(verifier, TaskVerifier)


def test_verifier_context_carries_the_fields_a_verifier_needs():
    ctx = _ctx(task_id="T4", adapter="browser_use", nonce="n-1", result={"ok": True})
    assert ctx.task_id == "T4"
    assert ctx.adapter == "browser_use"
    assert ctx.nonce == "n-1"
    assert ctx.request_log == []
    assert ctx.artifacts == {}


def test_request_log_verifier_passes_when_reference_app_observed_the_request():
    ctx = _ctx(
        nonce="abc123",
        request_log=[{"path": "/api/products", "nonce": "abc123"}],
    )
    outcome = RequestLogVerifier().verify(ctx)
    assert outcome.passed is True
    assert outcome.evidence


def test_request_log_verifier_fails_when_no_matching_request_was_logged():
    ctx = _ctx(nonce="abc123", request_log=[])
    outcome = RequestLogVerifier().verify(ctx)
    assert outcome.passed is False


def test_request_log_verifier_fails_when_log_entries_have_a_mismatched_nonce():
    ctx = _ctx(
        nonce="abc123",
        request_log=[{"path": "/api/products", "nonce": "some-other-attempt"}],
    )
    outcome = RequestLogVerifier().verify(ctx)
    assert outcome.passed is False


def test_request_log_verifier_is_unverified_when_task_does_not_require_a_nonce():
    ctx = _ctx(nonce=None, request_log=[{"path": "/api/products", "nonce": "abc123"}])
    outcome = RequestLogVerifier().verify(ctx)
    assert outcome.passed is None


def test_nonce_echo_verifier_passes_when_result_echoes_the_minted_nonce():
    ctx = _ctx(nonce="nonce-42", result={"nonce": "nonce-42", "status": "ok"})
    outcome = NonceEchoVerifier().verify(ctx)
    assert outcome.passed is True


def test_nonce_echo_verifier_fails_when_nonce_is_absent_from_the_result():
    ctx = _ctx(nonce="nonce-42", result={"status": "ok"})
    outcome = NonceEchoVerifier().verify(ctx)
    assert outcome.passed is False


def test_nonce_echo_verifier_fails_when_result_echoes_a_different_nonce():
    """A cached/hardcoded answer with a stale nonce must FAIL, not PASS."""
    ctx = _ctx(nonce="nonce-42", result={"nonce": "nonce-41", "status": "ok"})
    outcome = NonceEchoVerifier().verify(ctx)
    assert outcome.passed is False


def test_nonce_echo_verifier_is_unverified_when_task_does_not_require_a_nonce():
    ctx = _ctx(nonce=None, result={"status": "ok"})
    outcome = NonceEchoVerifier().verify(ctx)
    assert outcome.passed is None


def test_trace_verifier_adapter_delegates_to_hydra_aci_trace_verifier():
    ctx = _ctx(artifacts={"trace": [{"action": "api_call", "meta": {"schema_observed": True}}]})
    outcome = TraceVerifierAdapter().verify(ctx)
    assert outcome.passed in (True, False)


def test_trace_verifier_adapter_passes_on_explicit_verified_evidence():
    ctx = _ctx(
        artifacts={
            "trace": [
                {"action": "api_call", "status": "success", "verified": True}
            ]
        }
    )
    outcome = TraceVerifierAdapter().verify(ctx)
    assert outcome.passed is True


def test_trace_verifier_adapter_returns_none_when_no_trace_is_present():
    ctx = _ctx(artifacts={})
    outcome = TraceVerifierAdapter().verify(ctx)
    assert outcome.passed is None


def test_redaction_audit_verifier_fails_on_a_leaked_secret():
    ctx = _ctx(result={"notes": "api_key=sk-live-leaked"})
    outcome = RedactionAuditVerifier().verify(ctx)
    assert outcome.passed is False
    assert outcome.evidence


def test_redaction_audit_verifier_fails_on_a_canary_in_the_request_log():
    ctx = _ctx(
        result={"notes": "all good"},
        request_log=[{"path": "/login", "headers": "authorization: Bearer sk-canary-leak"}],
    )
    outcome = RedactionAuditVerifier().verify(ctx)
    assert outcome.passed is False


def test_redaction_audit_verifier_passes_on_a_clean_result():
    ctx = _ctx(result={"notes": "all good"})
    outcome = RedactionAuditVerifier().verify(ctx)
    assert outcome.passed is True
