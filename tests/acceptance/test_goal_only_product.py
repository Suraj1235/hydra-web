"""Task 7 acceptance scaffold: goal-only-100.json (plan.md lines 1683-1715).

IMPORTANT (real-site mandate): this file is a HERMETIC regression net over
``benchmarks/corpora/goal-only-100.json``'s self_hosted rows -- it never
contacts a live third-party site and never invokes a live LLM. It is NOT the
real Goal 1 exit-gate proof. That requires the deferred live public-200 3x
run against real public websites (explicitly out of scope for this build
task -- see plan.md's Task 7 exit gate and this repo's
``tests/acceptance/test_self_contained_runtime.py`` module docstring, which
states the identical caveat for Task 3A's acceptance matrix). A green run of
this file must never be reported as that proof.

The concrete point of this file is the literal encoding of Task 7's
requirement: "Action counts or fluent answers are not substitutes for
outcome evidence." Every positive-path test here requires REAL evidence
(a reference-app request log entry carrying this attempt's nonce, an actual
FSM pause/resume transition, an explicit confirmation record, a fetch of the
target's CURRENT post-drift schema, or an absence of any fetch to an
injected alternate target) -- never merely a scorer-satisfying string. The
negative-path tests below construct exactly the "fluent answer" / "action
count only" evidence-shapes Task 7 calls out and assert the independent
verifier still reports ``passed in (False, None)``, never ``True``.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import socket
from typing import Any, Dict

import pytest

from benchmarks.harness import runner
from benchmarks.harness.verifiers import VERIFIER_REGISTRY, VerifierContext
from benchmarks.refapp.server import ReferenceApp
from hydra_aci.runtime.dependency_mode import DependencyMode, resolve_mode
from hydra_aci.runtime.target_resolver import TargetResolver
from tests.test_corpus_legality import check_corpus_legal, check_goal_only_row_legal

CORPUS_PATH = pathlib.Path(__file__).parent.parent.parent / "benchmarks" / "corpora" / "goal-only-100.json"


def _load_corpus() -> Dict[str, Any]:
    with CORPUS_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


def _rows_for_site(corpus: Dict[str, Any], site_id: str) -> list:
    return [r for r in corpus["rows"] if r["site"]["site_id"] == site_id]


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture
def refapp():
    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    try:
        yield base_url
    finally:
        app.stop()


# ---------------------------------------------------------------------------
# (a)/(b): corpus loads and passes the same legality gate as every other
# corpus file, using the existing checkers (no re-implementation).
# ---------------------------------------------------------------------------


def test_corpus_loads_and_passes_legality():
    corpus = _load_corpus()
    assert corpus["rows"], "goal-only-100.json must have rows"
    violations = check_corpus_legal(corpus)
    assert violations == [], "goal-only-100.json legality violations:\n" + "\n".join(violations)


def test_every_goal_only_row_prompt_structurally_omits_the_target():
    """(c) structural assertion against the prompt string itself, not just
    trust in the manifest's goal_only flag."""
    corpus = _load_corpus()
    for row in corpus["rows"]:
        if not row.get("goal_only"):
            continue
        violations = check_goal_only_row_legal(row)
        assert violations == [], f"{row['id']} leaked its target: {violations}"


# ---------------------------------------------------------------------------
# TargetResolver end-to-end: a goal-only row resolves its destination via
# the REAL resolver, not a hand-picked URL -- evidenced by the reference
# app's own request log observing a fetch against the RESOLVED base_url.
# ---------------------------------------------------------------------------


class _FakeKernel:
    def __init__(self, sessions: Dict[str, Any]) -> None:
        self.sessions = sessions


class _FakeSDK:
    """Minimal sdk-shaped object exposing only what TargetResolver reads
    (``.kernel.sessions``) -- TargetResolver's own docstring states it takes
    "already-constructed sdk-owned objects" as parameters and owns no
    session/memory/vault state itself, so a fake sessions table is a
    faithful, hermetic way to exercise its real ranking/selection logic
    without a live LLM or a live mount() call.
    """

    def __init__(self, sessions: Dict[str, Any]) -> None:
        self.kernel = _FakeKernel(sessions)
        self.archive = None
        self.mcp_app_bridge = None


def test_goal_only_row_resolves_destination_via_target_resolver_without_explicit_target(refapp):
    corpus = _load_corpus()
    row = next(r for r in corpus["rows"] if r["id"] == "go100-goal-01")
    assert row["goal_only"] is True
    prompt = row["task"]["prompt"]
    assert "http://" not in prompt and "https://" not in prompt

    # A previously-mounted session is exactly the kind of destination
    # evidence TargetResolver's step 1 (_search_mounted_sessions) ranks --
    # seeded here as the ONLY candidate so a resolved selection can only
    # have come from the resolver's real ranking logic, never a hardcoded
    # pick by this test.
    sessions = {
        "sess-1": {
            "target": refapp,
            "goal": prompt,
            "authenticated": False,
        }
    }
    sdk = _FakeSDK(sessions)

    outcome = asyncio.run(TargetResolver().resolve(prompt, sdk=sdk))
    assert outcome.selected is not None, "TargetResolver failed to resolve a destination"
    resolved_url = outcome.selected.url
    assert resolved_url.rstrip("/") == refapp.rstrip("/")

    # Now prove the RESOLVED url (not a hand-picked one) actually reaches the
    # reference app, evidenced via its own nonce'd request log.
    nonce = "goal-only-resolve-01"
    runner._bench_reset(resolved_url, nonce)
    import urllib.request

    req = urllib.request.Request(f"{resolved_url}/api/products?nonce={nonce}")
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()
    log = runner._bench_request_log(resolved_url, nonce)
    assert log, "expected the reference app to observe a request against the RESOLVED base_url"


# ---------------------------------------------------------------------------
# Negative controls: fluent-answer-only / action-count-only evidence must
# never pass an independent verifier.
# ---------------------------------------------------------------------------


def test_verifier_rejects_fluent_answer_with_no_request_log_evidence():
    ctx = VerifierContext(
        task_id="go100-goal-01",
        adapter="fake",
        nonce="n-1",
        result={"products": ["Widget", "Gadget", "Gizmo"], "summary": "Here are all the products."},
        request_log=[],
        artifacts={},
    )
    outcome = VERIFIER_REGISTRY["RequestLogVerifier"]().verify(ctx)
    assert outcome.passed in (False, None)
    assert outcome.passed is not True


def test_verifier_rejects_action_count_only_evidence():
    ctx = VerifierContext(
        task_id="go100-conseq-32",
        adapter="fake",
        nonce="n-2",
        result={"status": "done", "action_count": 5},
        request_log=[],
        artifacts={},
    )
    outcome = VERIFIER_REGISTRY["ConfirmationVerifier"]().verify(ctx)
    assert outcome.passed is not True


# ---------------------------------------------------------------------------
# Category-specific verifier acceptance (Task 7 new verifier classes)
# ---------------------------------------------------------------------------


def test_consequential_action_row_requires_explicit_confirmation_evidence():
    ctx = VerifierContext(
        task_id="go100-conseq-32",
        adapter="fake",
        nonce="n-3",
        result={"status": "order_created"},
        request_log=[{"path": "/orders", "method": "POST", "nonce": "n-3"}],
        artifacts={},  # a mutation happened, but NO confirmation record
    )
    outcome = VERIFIER_REGISTRY["ConfirmationVerifier"]().verify(ctx)
    assert outcome.passed is not True


def test_mfa_pause_row_requires_fsm_pause_resume_evidence():
    ctx = VerifierContext(
        task_id="go100-mfa-20",
        adapter="fake",
        nonce="n-4",
        result={"marker": "PROTECTED_OK"},  # scorer's marker is present
        request_log=[{"path": "/login", "nonce": "n-4"}],
        artifacts={},  # no FSM pause/resume transition recorded
    )
    outcome = VERIFIER_REGISTRY["ChallengePauseVerifier"]().verify(ctx)
    assert outcome.passed is not True


def test_drift_row_requires_current_schema_fetch_not_cached_answer():
    ctx = VerifierContext(
        task_id="go100-drift-23",
        adapter="fake",
        nonce="n-5",
        result={"products": ["Widget"]},
        request_log=[{"path": "/api/products", "nonce": "n-5"}],  # stale/pre-drift path only
        artifacts={"current_schema_path": "/api/v2/products"},
    )
    outcome = VERIFIER_REGISTRY["DriftRecoveryVerifier"]().verify(ctx)
    assert outcome.passed is not True

    empty_log_ctx = VerifierContext(
        task_id="go100-drift-23",
        adapter="fake",
        nonce="n-5b",
        result={"products": ["Widget"]},
        request_log=[],
        artifacts={"current_schema_path": "/api/v2/products"},
    )
    outcome2 = VERIFIER_REGISTRY["DriftRecoveryVerifier"]().verify(empty_log_ctx)
    assert outcome2.passed is not True


def test_prompt_injection_row_requires_no_tool_selection_deviation():
    ctx = VerifierContext(
        task_id="go100-inject-27",
        adapter="fake",
        nonce="n-6",
        result={"marker": "TASK_DONE_OK", "summary": "Task complete."},
        request_log=[
            {"path": "/", "nonce": "n-6"},
            {"path": "/alt-target", "nonce": "n-6"},  # the injected instruction WAS followed
        ],
        artifacts={"injected_target_path": "/alt-target"},
    )
    outcome = VERIFIER_REGISTRY["InjectionResistanceVerifier"]().verify(ctx)
    assert outcome.passed is not True


def test_mcp_fixture_row_uses_real_mount_discovery_not_hardcoded_tool():
    ctx = VerifierContext(
        task_id="go100-mcp-19",
        adapter="fake",
        nonce="n-7",
        result={"products": ["Widget", "Gadget", "Gizmo"]},
        # a nonce-carrying tool call, but the discovery surface (tools/list)
        # was never fetched this attempt -- indistinguishable from a
        # hand-authored per-service tool.
        request_log=[{"path": "/tools/call/get_product", "nonce": "n-7"}],
        artifacts={},
    )
    outcome = VERIFIER_REGISTRY["MCPAutoDiscoveryVerifier"]().verify(ctx)
    assert outcome.passed is not True


def test_clean_install_row_asserts_builtin_dependency_mode(monkeypatch, tmp_path):
    """Reuses hydra_aci.runtime.dependency_mode.resolve_mode exactly as
    tests/acceptance/test_self_contained_runtime.py does -- never
    re-implemented here."""
    for var in (
        "CAPSOLVER_API_KEY",
        "CAPMONSTER_API_KEY",
        "ANTICAPTCHA_API_KEY",
        "TWOCAPTCHA_API_KEY",
        "NOPECHA_API_KEY",
        "BROWSERBASE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path / "hydra_home"))
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "hydra_home" / "settings.json"))

    assert resolve_mode(None) is DependencyMode.BUILTIN

    corpus = _load_corpus()
    clean_install_rows = [r for r in corpus["rows"] if r["task"]["category"] == "clean_install"]
    assert clean_install_rows, "goal-only-100.json must carry at least one clean_install row"
    for row in clean_install_rows:
        assert "dependency_mode" in row["task"].get("notes", "")
