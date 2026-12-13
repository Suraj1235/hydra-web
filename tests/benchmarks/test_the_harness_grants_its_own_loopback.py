"""The harness grants egress to the reference app it starts itself.

MEASURED at `4c879e2`, local-smoke, equal driver (gemini both sides), the ONLY
difference between the two legs being two environment variables:

    without the grant   T1 fail  T2 fail  T3 fail  T4 fail  T5 fail   -> 0/5
    with the grant      T1 PASS  T2 PASS  T3 PASS  T4 PASS  T5 PASS   -> 5/5

and T2 named the cause outright::

    T2: Error: Egress policy denied the request

WHY. Hydra's egress policy blocks private and loopback addresses as SSRF
protection -- correctly, and that default must not change. The reference app
runs on 127.0.0.1, so Hydra was refusing to reach the very target the harness
had just started for it. T3 "crawled 0 pages" and T4 "0 fields typed" are the
same denial wearing different scorer text.

THE ESCAPE HATCH ALREADY EXISTS AND NAMES THIS CASE. `EgressGrant.from_env`
(hydra_aci/egress.py:136) reads HYDRA_EGRESS_ALLOW_HOSTS /
HYDRA_EGRESS_ALLOW_NETWORKS and its own docstring calls them "an explicit,
opt-in operator escape hatch (e.g. granting a loopback target for local
benchmarking)". The harness simply never set them.

WHY THE HARNESS IS THE RIGHT PLACE. The grant is the OPERATOR's decision, and
for this suite the harness IS the operator: it chooses the port, starts the
server on loopback, and owns the target URL. Leaving it to whoever runs the
command means every competitor number is quietly wrong unless that person
happens to know -- which is exactly what happened. It is scoped to loopback
only, so no public target's protection is relaxed.

CONSEQUENCE: every head-to-head this harness has produced understated Hydra.
A competitor comparison drawn from those runs measured Hydra's SSRF guard, not
its capability.
"""

from __future__ import annotations

import inspect

import benchmarks.harness.runner as runner


class TestTheGrantIsApplied:
    def test_the_runner_grants_loopback(self) -> None:
        src = inspect.getsource(runner)
        assert "HYDRA_EGRESS_ALLOW_HOSTS" in src, (
            "the harness starts its reference app on loopback and never grants "
            "egress to it, so Hydra's SSRF guard fails every task"
        )

    def test_it_grants_the_network_too(self) -> None:
        # A host grant alone does not cover the pinned-IP form the ladder uses.
        src = inspect.getsource(runner)
        assert "HYDRA_EGRESS_ALLOW_NETWORKS" in src

    def test_the_helper_exists_and_is_callable(self) -> None:
        assert callable(getattr(runner, "_grant_loopback_egress", None))


class TestTheGrantIsScopedToLoopback:
    def test_it_names_only_loopback_hosts(self) -> None:
        env: dict[str, str] = {}
        runner._grant_loopback_egress(env)
        hosts = env.get("HYDRA_EGRESS_ALLOW_HOSTS", "")
        assert "127.0.0.1" in hosts and "localhost" in hosts
        # Nothing public may be granted -- the SSRF default protects every real
        # target and this must not widen it.
        for public in ("example.com", "0.0.0.0", "169.254.169.254"):
            assert public not in hosts

    def test_the_network_is_the_loopback_block(self) -> None:
        env: dict[str, str] = {}
        runner._grant_loopback_egress(env)
        assert env.get("HYDRA_EGRESS_ALLOW_NETWORKS", "").startswith("127.")

    def test_an_operator_setting_is_not_overwritten(self) -> None:
        # An operator who set their own grant meant it; the harness adds to it
        # rather than replacing it.
        env = {"HYDRA_EGRESS_ALLOW_HOSTS": "my-fixture.internal"}
        runner._grant_loopback_egress(env)
        hosts = env["HYDRA_EGRESS_ALLOW_HOSTS"]
        assert "my-fixture.internal" in hosts
        assert "127.0.0.1" in hosts

    def test_it_is_idempotent(self) -> None:
        env: dict[str, str] = {}
        runner._grant_loopback_egress(env)
        first = env["HYDRA_EGRESS_ALLOW_HOSTS"]
        runner._grant_loopback_egress(env)
        assert env["HYDRA_EGRESS_ALLOW_HOSTS"] == first
