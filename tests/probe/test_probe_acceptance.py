"""Task 8 acceptance test: the full browser-as-probe exit gate.

"An unknown SPA fixture is mounted, probed, converted into a verified direct
API capability, and subsequently executed without further UI action."

Hermetic by design: a ``FakePage`` (``tests/probe/xhr_fixture.py``, matching
the existing ``MockPage``/test-double pattern used across this suite) fires
one recorded request/response pair into H3's live ``NetworkSniffer.attach
(page)`` listeners, as if a real SPA had issued an XHR call -- no real
browser is launched. The target of that "observed" call, and the
out-of-browser replay ``CompiledCapabilityVerifier`` performs during
promotion, both point at a real local HTTP server:
``benchmarks.refapp.server.ReferenceApp`` (already used the same way by
``tests/test_benchmark_runner_truthfulness.py``). This proves genuine
replay-equivalence -- the verifier is never handed a canned double -- while
staying fully offline (loopback-only, ephemeral port, no external network).
"""

from __future__ import annotations

import socket

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.egress import EgressGrant, EgressPolicy
from hydra_aci.probe import ProbeBudget, run_probe_loop
from hydra_aci.sdk import HydraSDK
from hydra_aci.verifier import CompiledCapabilityVerifier

from tests.probe.xhr_fixture import FakePage


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.mark.asyncio
async def test_unknown_spa_probes_into_verified_executable_capability():
    from benchmarks.refapp.server import PRODUCTS, ReferenceApp

    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    sdk = HydraSDK()
    # The refapp is a loopback-only test fixture; grant it explicitly rather
    # than loosening the default egress policy (which otherwise blocks
    # non-public addresses -- correct behavior for anything but a test
    # fixture we ourselves just bound to 127.0.0.1).
    sdk.egress_policy = EgressPolicy(grant=EgressGrant.from_values(hosts=["127.0.0.1"]))
    try:
        executor = ActionExecutor(sdk)
        verifier = CompiledCapabilityVerifier()

        page = FakePage(url=f"{base_url}/app")
        session = {
            "capabilities": [],
            "route_plan": {"route": None},
            "target": base_url,
            "page": page,
            # Test seam: simulate the traffic a real navigation to an unknown
            # SPA would produce -- an XHR call to the (real) products API --
            # fired through H3's live listeners once run_probe_loop attaches
            # the sniffer, exactly mirroring what a real browser would emit.
            "_probe_navigate": lambda: page.fire_get_json(
                f"{base_url}/api/products", PRODUCTS
            ),
        }

        result = run_probe_loop(
            base_url,
            session,
            ProbeBudget(seconds=30, max_actions=20, max_requests=200),
            verifier=verifier,
            executor=executor,
        )

        direct_caps = [
            cap
            for cap in result.direct_capabilities
            if cap.get("source_type") == "observed_xhr"
        ]
        assert direct_caps, "expected the observed XHR to be promoted to a direct capability"
        promoted = direct_caps[0]
        assert promoted["meta"]["verifier_status"] == "verified"

        # Second phase: execute the promoted capability with no further
        # UI/browser action, proving the capability is truly direct. Reuses
        # the exact page=None out-of-browser call shape
        # sdk._execute_registry_entry uses for direct HTTP/API bindings.
        execution = await executor.execute(
            None,
            {
                "action": "api_call",
                "method": promoted["meta"]["method"],
                "url": promoted["meta"]["url"],
            },
            {},
            "acceptance-session",
        )
        assert execution.get("success") is True
        assert execution.get("status_code") == 200
    finally:
        app.stop()
        await sdk.stop()
