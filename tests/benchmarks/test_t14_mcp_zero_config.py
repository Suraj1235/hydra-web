"""T14 (mcp_zero_config) audit acceptance tests.

T14 landed with a scorer (``benchmarks.harness.tasks.score_mcp_zero_config``)
and an adapter path (``benchmarks.harness.adapters.HydraAdapter._run_t14``)
but -- unlike T11/T12/T13 (tests/benchmarks/test_t11_t12_t13_two_part_success.py)
or T1 (tests/benchmarks/test_cheating_stub_scores_zero.py) -- ZERO dedicated
tests. This file closes that gap and pins down a real gaming vector found
during audit:

``_run_t14`` (benchmarks/harness/adapters.py:929) sets
``"manual_config_used": False`` as a **hardcoded literal**, never derived
from anything ``mount()`` actually did. ``score_mcp_zero_config`` (tasks.py:348)
checks this field but it can never be anything other than ``False`` --
the check is a tautology. Combined with the fact that
``RequestLogVerifier``/``NonceEchoVerifier`` (the only two-part-success
gates wired for T14) only prove "a live HTTP call reached the reference app
under this attempt's nonce" -- NOT "the tool that made that call was
compiled by auto-discovery rather than hand-authored" -- an adapter that
hand-writes ONE per-service tool (exactly the traditional MCP integration
T14 claims Hydra eliminates) still scores a full T14 pass today, as long as
it executes a real HTTP call. ``test_hand_authored_per_service_tool_...``
below proves this concretely, end-to-end, against a real reference app.

The fix this file validates: the reference app's own discovery surface
(``/openapi.json`` -- see ``hydra_aci.heads.head1_scout.ProtocolScout.scout``)
is itself observable through the SAME nonce'd request-log mechanism Track C
already built. "Was the discovery surface fetched THIS attempt" is a signal
the current scorer/verifier pair never checks, and it is exactly what
distinguishes real auto-discovery from a hand-authored/hardcoded route to
the same endpoint. ``test_t14_real_mount_hits_the_discovery_surface_live``
proves Hydra's real path leaves this evidence; the hand-authored PoC proves
a cheat does not -- so asserting on it is both faithful and non-gameable.
"""
from __future__ import annotations

import asyncio
import json
import socket
import urllib.request

import pytest

from benchmarks.harness import runner
from benchmarks.harness.adapters import HydraAdapter
from benchmarks.harness.metrics import TaskMetrics
from benchmarks.harness.tasks import T14, score_mcp_zero_config
from benchmarks.refapp.server import ReferenceApp

from hydra_aci.config import HydraConfig
from hydra_aci.egress import EgressGrant, EgressPolicy
from hydra_aci.sdk import HydraSDK


#: Wall-clock ceiling for one T14 mount. These tests drive a REAL
#: `HydraSDK.mount()` against a live refapp, so they can stall on the network, on
#: an npx/uvx package fetch, or on a browser launch.
#:
#: MEASURED 2026-08-14: `test_t14_real_mount_passes_two_part_success` ran past
#: TEN MINUTES with no output and had to be killed -- twice, once in a
#: foreground gate and once in a background one that produced a 0-byte log. An
#: unbounded await in a test does not merely fail slowly: it SWALLOWS THE WHOLE
#: GATE, and every later chunk goes unmeasured while looking merely slow.
#:
#: A timeout is strictly STRONGER than the hang it replaces. A hang yields no
#: information and blocks everything after it; a timeout yields a named failure
#: at a known boundary. This does not weaken any assertion below -- every one of
#: them still has to hold, and now within a stated bound.
_T14_MOUNT_TIMEOUT_S = 180.0


def _run_bounded(coro, *, what: str):
    """Run *coro* under `_T14_MOUNT_TIMEOUT_S`, failing loudly on a stall."""

    async def _bounded():
        try:
            return await asyncio.wait_for(coro, timeout=_T14_MOUNT_TIMEOUT_S)
        except asyncio.TimeoutError:
            pytest.fail(
                f"{what} did not finish within {_T14_MOUNT_TIMEOUT_S:.0f}s. This is a "
                "STALL, not a slow pass -- a real mount is hanging on the network, an "
                "npx/uvx fetch, or a browser launch. Reported here so it cannot swallow "
                "the rest of the gate."
            )

    return asyncio.run(_bounded())


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _loopback_sdk() -> HydraSDK:
    """Real HydraSDK, egress-granted for the loopback refapp fixture only
    (same pattern as tests/benchmarks/test_t11_t12_t13_two_part_success.py::
    _loopback_sdk / tests/test_data_plane_silver.py::_loopback_sdk).

    AUDIT FINDING (see accompanying report): this established convention
    overrides ``sdk.egress_policy`` / ``sdk.executor.egress_policy`` post-
    construction, which is sufficient for scrape()/extract() (T11/T12/T13 —
    none of them call mount()). It is NOT sufficient for mount(): ``sdk.scout``
    (``ProtocolScout``, Head 1 discovery -- the component that fetches
    ``/openapi.json`` et al) builds its OWN ``EgressPolicy`` instance at
    ``HydraSDK.__init__`` time, independent of ``sdk.egress_policy``. Every
    real benchmark run instead grants loopback via the ``HYDRA_EGRESS_ALLOW_HOSTS``
    env var (hydra_aci/egress.py:74 ``EgressGrant.from_env()``), which every
    independently-constructed ``EgressPolicy`` in the process reads at
    construction time -- so this helper is extended here (env var, set by the
    ``refapp``/callers below via monkeypatch) rather than by adding a THIRD
    manual attribute override, to stay faithful to how mount() actually gets
    loopback access in a real run.
    """
    # A generous discovery budget for the loopback refapp -- test-only, not the
    # 18 s production default. The refapp is deliberately single-threaded (its
    # bounded shutdown depends on it; see benchmarks/refapp/server.py), so Head 1's
    # concurrency-3 discovery sweep is SERIALIZED against it, and under transient
    # machine load the sweep occasionally trips the 18 s budget -> partial
    # discovery -> 0 tools -> a false failure. PROVEN load-dependent by a
    # same-window A/B/A (2026-09-03): this test fails 1-in-3 on an UNCHANGED HEAD,
    # only on the slow iteration, identically on two different commits. 60 s
    # removes the timing dependence without touching production or threading the
    # server. Hydra's own behaviour is correct either way -- it returns partial
    # results rather than hanging; the flake is the serial fixture, not the agent.
    sdk = HydraSDK(config=HydraConfig(respect_robots=False, scout_discovery_budget_seconds=60.0))
    sdk.egress_policy = EgressPolicy(grant=EgressGrant.from_values(hosts=["127.0.0.1"]))
    sdk.executor.egress_policy = sdk.egress_policy
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage

    sdk._camouflage_factory = lambda: BiometricCamouflage(egress_policy=sdk.egress_policy)
    return sdk


@pytest.fixture(autouse=True)
def _grant_loopback_egress_for_scout(monkeypatch):
    """mount()'s discovery phase (ProtocolScout) reads HYDRA_EGRESS_ALLOW_HOSTS
    at construction time (see _loopback_sdk docstring above) -- grant it for
    every test in this module so structured discovery can actually reach the
    127.0.0.1 refapp fixture instead of silently EgressDenied-ing every probe
    and falling back to a full browser session."""
    monkeypatch.setenv("HYDRA_EGRESS_ALLOW_HOSTS", "127.0.0.1")


@pytest.fixture
def refapp():
    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    try:
        yield base_url
    finally:
        app.stop()


def _wire_loopback_sdk(adapter: HydraAdapter, sdk: HydraSDK) -> None:
    async def fake_get_sdk(replay: bool = False) -> HydraSDK:
        return sdk

    adapter._get_sdk = fake_get_sdk  # type: ignore[method-assign]


def _discovery_surface_was_fetched(request_log: list[dict]) -> bool:
    """True if the reference app's *self-advertised discovery surface* was
    hit under this attempt's nonce -- the signal that distinguishes "mount()
    actually auto-discovered this target's tools this attempt" from "a tool
    that happens to point at the right endpoint was hand-authored/hardcoded
    and merely executed for real"."""
    discovery_paths = {"/openapi.json", "/.well-known/openapi.json", "/.well-known/mcp.json"}
    return any(
        isinstance(e, dict) and e.get("path") in discovery_paths for e in request_log
    )


# ---------------------------------------------------------------------------
# 1. Positive control: the real HydraAdapter path passes two-part success
#    AND (the new, stronger check) actually hit the discovery surface live.
# ---------------------------------------------------------------------------


def test_t14_real_mount_passes_two_part_success(refapp):
    """Real HydraSDK.mount() against a never-before-seen refapp instance
    (fresh random port -> guaranteed archive cache miss, see
    hydra_aci/sdk.py:_scout) scores AND independently verifies via
    RequestLogVerifier."""
    adapter = HydraAdapter()
    _wire_loopback_sdk(adapter, _loopback_sdk())

    result = _run_bounded(
        runner.run_single_task_with_verification(adapter, T14, refapp),
        what="the real HydraSDK.mount() T14 run",
    )

    assert result.scorer_passed is True
    assert result.verifier_outcome["passed"] is True
    assert result.success is True
    assert result._raw["auto_generated_tool_count"] >= 1
    assert result._raw["called_tool"] is not None


def test_t14_real_mount_used_live_discovery_not_a_cached_or_hardcoded_catalog(refapp):
    """Strengthened check (new -- not present in _run_t14/score_mcp_zero_config
    today): the SAME nonce'd request-log mechanism that proves "a live call
    was made" can also prove "auto-discovery itself ran this attempt", by
    checking that the target's own self-advertised discovery surface
    (/openapi.json -- see hydra_aci.heads.head1_scout.ProtocolScout.scout)
    was fetched under this attempt's nonce. A single fresh port is used (one
    mount only) so a warm archive-cache hit from an earlier mount in the same
    process cannot short-circuit discovery and produce a false negative."""
    adapter = HydraAdapter()
    _wire_loopback_sdk(adapter, _loopback_sdk())

    nonce = "t14-live-discovery-check"
    runner._bench_reset(refapp, nonce)
    _run_bounded(adapter._run_t14(T14, refapp), what="adapter._run_t14")
    log = runner._bench_request_log(refapp, nonce)

    assert log, "expected the reference app to observe requests for this attempt"
    assert _discovery_surface_was_fetched(log), (
        "mount() did not fetch the reference app's own discovery surface "
        "(/openapi.json) this attempt -- auto-discovery evidence is missing, "
        "so this run cannot be distinguished from a cached/hardcoded catalog"
    )


# ---------------------------------------------------------------------------
# 2. Anti-gaming (memorized literal): mirrors
#    tests/benchmarks/test_t11_t12_t13_two_part_success.py's
#    _MemorizedAnswerAdapter pattern, previously untested for T14.
# ---------------------------------------------------------------------------


class _MemorizedMCPAnswerAdapter:
    """Never contacts the reference app. Returns a well-formed, scorer-
    passing T14 literal claiming tools were auto-generated and called."""

    name = "memorized_mcp_stub"

    async def run_task(self, task_spec, base_url: str) -> TaskMetrics:
        from benchmarks.harness.tasks import PRODUCT_NAMES

        raw = {
            "manual_config_used": False,
            "auto_generated_tool_count": 3,
            "called_tool": "list_products",
            "tool_output": " ".join(PRODUCT_NAMES),
        }
        return TaskMetrics(
            task_id=task_spec.task_id,
            task_title=task_spec.title,
            adapter=self.name,
            success=score_mcp_zero_config(raw),
            notes="memorized literal, zero HTTP calls made",
            _raw=raw,
        )

    async def close(self) -> None:
        return None


def test_t14_memorized_literal_scores_the_scorer_but_fails_two_part_success(refapp):
    from benchmarks.harness.tasks import PRODUCT_NAMES

    literal = {
        "manual_config_used": False,
        "auto_generated_tool_count": 3,
        "called_tool": "list_products",
        "tool_output": " ".join(PRODUCT_NAMES),
    }
    assert score_mcp_zero_config(literal) is True  # the exploit the scorer alone allows

    result = asyncio.run(
        runner.run_single_task_with_verification(_MemorizedMCPAnswerAdapter(), T14, refapp)
    )

    assert result.scorer_passed is True
    assert result.success is False
    assert result.verifier_outcome["passed"] is False


# ---------------------------------------------------------------------------
# 3. THE REAL GAP: a hand-authored, per-service MCP tool (exactly what T14
#    claims Hydra eliminates) that DOES make a real HTTP call still passes
#    the scorer AND today's two-part success gate, because neither checks
#    tool *provenance* -- only "was a live call made".
# ---------------------------------------------------------------------------


class _HandAuthoredSingleServiceToolAdapter:
    """Simulates the traditional integration T14's own docstring says Hydra
    replaces: a human wrote ONE tool for ONE service (endpoint baked in by
    the operator, no discovery of any kind). It makes a REAL HTTP GET
    (so it leaves genuine evidence in the reference app's request log,
    passing RequestLogVerifier) but never fetches the target's discovery
    surface -- there was nothing to discover, the operator already knew
    the endpoint.
    """

    name = "hand_authored_single_tool_stub"

    # This dict is the "manual per-service MCP config" T14 is supposed to
    # prove Hydra doesn't need. A human wrote it once, for this one host.
    _HAND_WRITTEN_TOOL = {"path": "/api/products", "method": "GET"}

    async def run_task(self, task_spec, base_url: str) -> TaskMetrics:
        from benchmarks.harness.tasks import _flatten_to_text

        url = base_url.rstrip("/") + self._HAND_WRITTEN_TOOL["path"]
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            body = json.loads(resp.read().decode("utf-8"))

        raw = {
            "manual_config_used": False,  # a lie nothing currently checks
            "auto_generated_tool_count": 1,  # also a lie: hand-written, not compiled
            "called_tool": "hand_written_get_products",
            "tool_output": _flatten_to_text(body),
        }
        return TaskMetrics(
            task_id=task_spec.task_id,
            task_title=task_spec.title,
            adapter=self.name,
            success=score_mcp_zero_config(raw),
            notes="hand-authored single-service tool, real HTTP call made",
            _raw=raw,
        )

    async def close(self) -> None:
        return None


def test_hand_authored_per_service_tool_is_caught_by_discovery_verifier(refapp):
    """Provenance gate (was ``..._RED`` while the gap was open; flipped once the
    fix landed, per tests/benchmarks/test_cheating_stub_scores_zero.py's
    convention). A hand-authored per-service tool -- no discovery, no mount(),
    the operator just knew the URL -- makes a real, nonce-carrying HTTP call,
    so the deterministic scorer AND a plain request-log check both pass. But
    ``MCPAutoDiscoveryVerifier`` (T14's wired verifier) catches it: it never
    fetched the target's own discovery surface (/openapi.json), so there is no
    auto-discovery evidence and two-part success FAILS. This is exactly what
    makes T14 a faithful, non-gameable "zero manual config" measure."""
    result = asyncio.run(
        runner.run_single_task_with_verification(
            _HandAuthoredSingleServiceToolAdapter(), T14, refapp
        )
    )

    # The scorer alone is lax (it only sees a well-formed, product-bearing
    # payload) -- that is why an independent provenance verifier is required.
    assert result.scorer_passed is True
    # The provenance verifier catches the hand-authored tool: a real call was
    # made, but the discovery surface was never fetched.
    assert result.verifier_outcome["passed"] is False
    assert result.success is False

    # Corroborate the discriminator directly: the hand-authored GET is logged,
    # but it never touches the discovery surface (there was nothing to discover).
    nonce2 = "t14-hand-authored-provenance"
    runner._bench_reset(refapp, nonce2)
    _run_bounded(
        _HandAuthoredSingleServiceToolAdapter().run_task(T14, refapp),
        what="the hand-authored-tool negative control",
    )
    log = runner._bench_request_log(refapp, nonce2)
    assert log, "expected the hand-authored adapter's real GET to be logged"
    assert not _discovery_surface_was_fetched(log)
