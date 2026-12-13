"""`run()` promises "never an uncaught raise out of run() (plan.md 2A.1: fail
closed)" -- and kept that promise for every exception type except one.

MEASURED at 02457f5: `grep -c EgressDenied hydra_aci/runtime/orchestrator.py`
returned **0**. `EgressDenied` is a plain `RuntimeError` (egress.py:161). The
mount seam in `_run_one_destination` catches exactly
`(asyncio.TimeoutError, TimeoutError)` and `BrowserNavigationError`;
`orchestrator.mount` catches only `asyncio.TimeoutError`. So an `EgressDenied`
raised anywhere below the seam escaped `run()` entirely and the caller got a raw
exception instead of a typed result.

Demonstrated concretely: `head1_scout._fetch_root_advertised_specs` fetched a
third-party `.json` URL a page merely MENTIONED; the host did not resolve,
`EgressDenied(DNS_FAILURE)` came back, and it took down the whole run. That one
source is now guarded at its own call site -- but the seam stayed open, so the
next raiser escaped the same way.

Note the asymmetry that made this an oversight rather than a design: the REFRESH
scout call (orchestrator.py:8004) is guarded with `except Exception`, and so are
`sdk.crawl` (sdk.py:4111) and `sdk.map` (sdk.py:4234). Only the MOUNT scout
(orchestrator.py:3174) and `sdk._navigate_legacy` (sdk.py:7619) were not.

⚠ THE BOUND, AND IT DOES NOT MOVE. Trading the crash for silence would be worse
than the crash. An egress denial must stay VISIBLE and TYPED:

  * never a silent success -- `run_status` must not be `verified`, and no answer
    may be synthesised out of a refusal;
  * never an untyped generic failure -- the caller must be able to tell "Hydra
    refused this on policy grounds" (`stop_reason="policy_denied"`, carrying the
    `EgressDecision` and its remediation hint) from "the site was down"
    (`navigation_failed` / an HTTP code);
  * never `recoverable` -- retrying is not a way around Hydra's own SSRF guard.

The low-level raisers are untouched. `EgressPolicy` and
`BiometricCamouflage._drain_response_checks` still raise exactly as
tests/security/test_authoritative_egress.py and
tests/security/test_a_dead_tracker_does_not_wall_the_page.py pin them; this is
only about the SHAPE `run()` reports at its own boundary.
"""

from __future__ import annotations

import importlib

import pytest

from hydra_aci.egress import EgressDecision, EgressDenied, EgressIndeterminate, EgressReason
from hydra_aci.sdk import HydraSDK


def _orch(sdk=None):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(sdk if sdk is not None else HydraSDK())


def _req(**kw):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RunRequest(**kw)


def _denial(
    reason: EgressReason = EgressReason.DNS_FAILURE,
    url: str = "https://cdn.dead-tracker.example/config.json",
) -> EgressDenied:
    return EgressDenied(
        EgressDecision(
            False,
            reason,
            url,
            host="cdn.dead-tracker.example",
            detail="DNS resolution failed: [Errno 11001] getaddrinfo failed",
        )
    )


async def _run_with_denied_mount(orch, exc: BaseException):
    async def denying_mount(target, goal=None, probe=None, **kw):
        raise exc

    async def fake_loop(*a, **kw):  # pragma: no cover - the mount never returns
        return {"status": "completed", "steps": 1, "trace": []}

    orch.mount = denying_mount
    orch._agent_loop = fake_loop
    return await orch.run(_req(target="https://example.test", goal="read the page"))


# ---------------------------------------------------------------------------
# THE DEFECT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_egress_denial_below_the_seam_does_not_escape_run() -> None:
    """THE DEFECT: a raw RuntimeError left run(), past a seam promising otherwise."""
    result = await _run_with_denied_mount(_orch(), _denial())

    assert isinstance(result, dict), "run() must return a typed result, never raise"
    assert result.get("status"), "a typed result carries a status"


@pytest.mark.asyncio
async def test_an_indeterminate_denial_is_covered_by_the_same_catch() -> None:
    """`EgressIndeterminate` subclasses `EgressDenied` -- one catch owns both."""
    exc = EgressIndeterminate(
        EgressDecision(
            False,
            EgressReason.PEER_MISMATCH,
            "https://example.test/",
            host="example.test",
            detail="connected peer could not be trusted",
        )
    )
    result = await _run_with_denied_mount(_orch(), exc)

    assert isinstance(result, dict)
    assert result.get("stop_reason") == "policy_denied"


@pytest.mark.asyncio
async def test_a_denial_raised_outside_mount_is_caught_too() -> None:
    """Four interior exits were never enough for the answer guard either -- the
    promise is about run()'s BOUNDARY, so a denial from the loop counts."""
    orch = _orch()

    async def ok_mount(target, goal=None, probe=None, **kw):
        return {"session_id": "s1", "tools": [], "catalog_id": "c1"}

    async def denying_loop(*a, **kw):
        raise _denial(EgressReason.BLOCKED_ADDRESS, "http://169.254.169.254/")

    orch.mount = ok_mount
    orch._agent_loop = denying_loop
    orch._configure_file_transfers = lambda *a, **kw: _noop()

    result = await orch.run(_req(target="https://example.test", goal="read the page"))

    assert isinstance(result, dict), "run() must not raise from the loop either"
    assert result.get("stop_reason") == "policy_denied"


async def _noop() -> None:
    return None


# ---------------------------------------------------------------------------
# THE BOUND -- visible and typed. Every assertion here is a way the fix could
# have traded a crash for silent wrongness.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_policy_denial_is_never_a_silent_success() -> None:
    """The worst outcome available: swallow the refusal and answer anyway.

    ADJUDICATED. This first asserted `not result["answer"]` and FAILED -- and
    the assertion was wrong, not the code. `_extract_answer`
    (run_contract.py:169-173) deliberately falls back to `error["message"]` for
    any run that carries no step answer, and the sibling navigation-failure path
    behaves identically (measured: `answer == 'Navigation to https://x/ returned
    HTTP 503'`). So an `answer` here is the refusal STATED, which serves the
    bound rather than breaking it. The real property is that the answer names
    the refusal instead of a fabricated value or a page dump.
    """
    result = await _run_with_denied_mount(_orch(), _denial())

    assert result.get("status") != "completed"
    assert result.get("run_status") != "verified"
    assert int(result.get("steps") or 0) == 0
    answer = result.get("answer")
    assert answer is None or "denied" in str(answer).lower(), (
        f"a refusal must not be reported as a substantive answer: {answer!r}"
    )


@pytest.mark.asyncio
async def test_a_policy_denial_is_typed_as_a_policy_denial() -> None:
    """Not a generic failure: the caller must be able to name the cause."""
    result = await _run_with_denied_mount(_orch(), _denial())

    assert result.get("status") == "blocked"
    assert result.get("run_status") == "blocked"
    assert result.get("stop_reason") == "policy_denied"
    error = result.get("error")
    assert isinstance(error, dict) and error.get("type") == "policy_denied"


@pytest.mark.asyncio
async def test_the_result_carries_the_decision_that_refused_it() -> None:
    """"Hydra refused this" is unactionable without WHAT was refused and WHY."""
    result = await _run_with_denied_mount(_orch(), _denial())

    policy = result.get("policy")
    assert isinstance(policy, dict), "the egress decision must reach the caller"
    assert policy.get("type") == "egress"
    assert policy.get("reason") == EgressReason.DNS_FAILURE.value
    assert policy.get("url") == "https://cdn.dead-tracker.example/config.json"
    assert policy.get("host") == "cdn.dead-tracker.example"


@pytest.mark.asyncio
async def test_a_blocked_address_denial_states_its_remedy() -> None:
    """`egress_denial_hint` already owns the remediation -- reuse it, do not
    invent a second wording."""
    result = await _run_with_denied_mount(
        _orch(), _denial(EgressReason.BLOCKED_ADDRESS, "http://127.0.0.1:8099/")
    )

    hint = str(result.get("hint") or "")
    assert "HYDRA_EGRESS_ALLOW_HOSTS" in hint, (
        "a refused localhost target must name the env var that opts it in"
    )


@pytest.mark.asyncio
async def test_a_policy_denial_is_not_recoverable() -> None:
    """`recoverable` means "retrying can help". Retrying is not a way around
    Hydra's own SSRF guard."""
    result = await _run_with_denied_mount(_orch(), _denial())

    assert result.get("recoverable") is False


# ---------------------------------------------------------------------------
# THE OTHER UNGUARDED CALLER. `sdk._navigate_legacy` (sdk.py:7619) ran the
# ~18s domain-root sweep with no guard at all, while its three siblings --
# `sdk.crawl` (4111), `sdk.map` (4234) and the orchestrator's REFRESH scout
# (orchestrator.py:8004) -- each already swallow their own. The sweep is
# ENRICHMENT and the navigation above it has ALREADY SUCCEEDED, so one dead
# third-party spec url advertised by the page must not retroactively fail it.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_denied_enrichment_sweep_does_not_fail_a_navigation_that_worked() -> None:
    from unittest.mock import AsyncMock, patch

    sdk = HydraSDK()
    enclave = AsyncMock()
    enclave.page = AsyncMock()
    enclave.check_navigation_allowed = AsyncMock(return_value=True)

    called = {"n": 0}

    async def denying_scout(url):
        called["n"] += 1
        raise _denial()

    sdk.scout.scout = denying_scout
    sdk._execute_browser_navigation = AsyncMock(return_value=None)
    sdk._compile = AsyncMock(return_value=None)

    try:
        with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
            await sdk.kernel.create_session(
                "nav-session", "https://shop.example", "read the page"
            )
        result = await sdk._navigate_legacy("nav-session", "https://shop.example")
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()

    assert called["n"] == 1, "the sweep must actually have been attempted"
    assert result["status"] == "navigated", (
        "a denied ENRICHMENT sweep must not fail a navigation that succeeded"
    )


@pytest.mark.asyncio
async def test_a_policy_denial_is_distinguishable_from_a_dead_site() -> None:
    """THE BOUND'S SHARP EDGE. If both collapse to one stop_reason the caller
    cannot tell a refusal from an outage, and the refusal is unactionable."""
    from hydra_aci.action_executor import BrowserNavigationError

    denied = await _run_with_denied_mount(_orch(), _denial())
    site_down = await _run_with_denied_mount(
        _orch(),
        BrowserNavigationError(
            {
                "status": "failed",
                "success": False,
                "error": "Navigation to https://example.test/ returned HTTP 503",
                "fallback_reason": "navigation_failed",
            }
        ),
    )

    assert denied.get("stop_reason") == "policy_denied"
    assert site_down.get("stop_reason") == "navigation_failed"
    assert denied.get("stop_reason") != site_down.get("stop_reason")
