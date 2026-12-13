"""Task 0 regression: ``MCPAutoDiscoveryVerifier`` fails when a request log
contains BOTH a discovery-surface fetch (/openapi.json) AND a nonce-carrying
call to an endpoint NOT declared in that fetched discovery artifact -- only a
call to a path present in the fetched discovery document passes.
"""
from __future__ import annotations

from benchmarks.harness.verifiers import MCPAutoDiscoveryVerifier, VerifierContext


def _ctx(request_log):
    return VerifierContext(
        task_id="T14",
        adapter="hydra",
        nonce="nonce-1",
        result=None,
        request_log=request_log,
        artifacts={},
    )


def test_fails_when_tool_call_path_not_declared_in_fetched_discovery_artifact():
    """A discovery fetch AND a nonce-carrying call both occurred, but the
    call targets a hand-authored endpoint the discovery document never
    declared -- this is exactly 'fetching a spec and calling a
    hand-authored endpoint', which must fail."""
    request_log = [
        {
            "method": "GET",
            "path": "/openapi.json",
            "nonce": "nonce-1",
            "declared_paths": ["/api/products"],
        },
        {
            "method": "GET",
            "path": "/api/hand-authored-secret-endpoint",
            "nonce": "nonce-1",
        },
    ]
    outcome = MCPAutoDiscoveryVerifier().verify(_ctx(request_log))
    assert outcome.passed is False


def test_passes_when_tool_call_path_is_declared_in_fetched_discovery_artifact():
    request_log = [
        {
            "method": "GET",
            "path": "/openapi.json",
            "nonce": "nonce-1",
            "declared_paths": ["/api/products"],
        },
        {
            "method": "GET",
            "path": "/api/products",
            "nonce": "nonce-1",
        },
    ]
    outcome = MCPAutoDiscoveryVerifier().verify(_ctx(request_log))
    assert outcome.passed is True


def test_fails_when_no_discovery_fetch_occurred_at_all():
    request_log = [
        {"method": "GET", "path": "/api/products", "nonce": "nonce-1"},
    ]
    outcome = MCPAutoDiscoveryVerifier().verify(_ctx(request_log))
    assert outcome.passed is False


def test_passes_when_declared_paths_unavailable_and_base_check_holds():
    """Backward compatibility: when the discovery entry carries no
    declared_paths at all (e.g. a real-world target with no instrumentation),
    the discriminator cannot be evaluated and must not invent a failure from
    missing evidence -- falls back to the pre-existing discovery+nonce check."""
    request_log = [
        {"method": "GET", "path": "/openapi.json", "nonce": "nonce-1"},
        {"method": "GET", "path": "/api/products", "nonce": "nonce-1"},
    ]
    outcome = MCPAutoDiscoveryVerifier().verify(_ctx(request_log))
    assert outcome.passed is True
