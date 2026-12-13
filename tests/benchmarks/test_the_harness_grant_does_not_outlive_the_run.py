"""The benchmark harness must not permanently disarm this process's SSRF guard.

THE 100, item 81 -- "fix the test-isolation leak so a gate result means the
suite, not the partition". The leaker is identified here after a halving search
over all 206 root test files.

`benchmarks/harness/runner.run()` called

    _grant_loopback_egress(os.environ)

which writes `HYDRA_EGRESS_ALLOW_HOSTS=127.0.0.1,localhost,::1` and
`HYDRA_EGRESS_ALLOW_NETWORKS=127.0.0.0/8` into the REAL process environment and
never restores them. `EgressGrant.from_env()` is read afresh every time an
`EgressPolicy` is constructed, so from that moment on -- for the life of the
process -- every new policy grants loopback.

MEASURED. `tests/test_benchmark_runner_truthfulness.py` calls `runner.run()`
in-process, so running it before the security tests turns four of them red:

    pytest tests/security/test_egress_policy.py                     -> 27 passed
    pytest tests/test_benchmark_runner_truthfulness.py <same file>  ->  4 FAILED

All four are "loopback/private addresses must be DENIED" assertions. Across the
full root set the same cause produces the recorded five (the fifth is
`tests/security/test_authoritative_egress.py::test_head5_denies_private_main_
navigation_before_goto`).

⚠ THIS IS NOT ONLY A TEST-ISOLATION BUG. Hydra is a LIBRARY. Any process that
runs the harness in-process -- and then does anything else with Hydra -- has its
loopback SSRF protection silently removed for the rest of its life. The tests
are just where it was visible.

⚠ AND IT MADE THE GATE MEAN LESS THAN IT SAID. The suite passed only because the
chunk split happened to put this file and `tests/security` in different
processes; a different partition turned five security tests red with no code
change. "Full gate green" was partly a statement about the PARTITION.

⚠ THE BOUND, and it must not move: the harness still needs that grant WHILE it
runs. It starts the reference app on 127.0.0.1 itself, and without the grant
Hydra refuses the very target the harness just started -- measured at 0/5 vs
5/5, which is why the grant exists. This scopes the grant to the run; it does
not remove it.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from benchmarks.harness import runner
from hydra_aci.egress import EgressPolicy

_KEYS = ("HYDRA_EGRESS_ALLOW_HOSTS", "HYDRA_EGRESS_ALLOW_NETWORKS")


@pytest.fixture(autouse=True)
def _pristine_env(monkeypatch):
    """Start from a process with no operator grant, and leave one behind."""
    for key in _KEYS:
        monkeypatch.delenv(key, raising=False)


def _snapshot() -> dict:
    return {key: os.environ.get(key) for key in _KEYS}


# --- the scoped grant itself ------------------------------------------------


def test_the_grant_is_applied_and_then_undone_exactly() -> None:
    """THE MECHANISM: apply, then restore to precisely the prior state."""
    before = _snapshot()

    restore = runner._grant_loopback_egress_scoped(os.environ)
    assert "127.0.0.1" in os.environ["HYDRA_EGRESS_ALLOW_HOSTS"]

    restore()
    assert _snapshot() == before


def test_an_operators_own_grant_is_preserved_not_clobbered() -> None:
    """An operator who set a grant meant it. Restoring must put back THEIR
    value, not delete the variable."""
    os.environ["HYDRA_EGRESS_ALLOW_HOSTS"] = "10.0.0.5"

    restore = runner._grant_loopback_egress_scoped(os.environ)
    assert "10.0.0.5" in os.environ["HYDRA_EGRESS_ALLOW_HOSTS"]
    assert "127.0.0.1" in os.environ["HYDRA_EGRESS_ALLOW_HOSTS"]

    restore()
    assert os.environ["HYDRA_EGRESS_ALLOW_HOSTS"] == "10.0.0.5"


def test_the_underlying_grant_rule_is_untouched() -> None:
    """THE BOUND. `_grant_loopback_egress` is what makes the benchmark able to
    reach its own reference app, and it has its own test. Scoping must not
    change what it grants."""
    env: dict = {}
    runner._grant_loopback_egress(env)

    assert "127.0.0.1" in env["HYDRA_EGRESS_ALLOW_HOSTS"]
    assert "localhost" in env["HYDRA_EGRESS_ALLOW_HOSTS"]
    assert "127.0.0.0/8" in env["HYDRA_EGRESS_ALLOW_NETWORKS"]


# --- the run ----------------------------------------------------------------


def test_a_harness_run_leaves_the_environment_as_it_found_it(tmp_path, monkeypatch) -> None:
    """THE DEFECT: the grant outlived the run and disarmed the whole process."""
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)
    before = _snapshot()

    asyncio.run(runner.run(adapters_to_run=["hydra"], dry_run=True, runs=1))

    assert _snapshot() == before


def test_loopback_is_still_refused_after_a_harness_run(tmp_path, monkeypatch) -> None:
    """What the leak actually cost, stated as the security property itself: a
    policy built AFTER the harness ran must still refuse loopback."""
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    asyncio.run(runner.run(adapters_to_run=["hydra"], dry_run=True, runs=1))
    decision = asyncio.run(EgressPolicy().evaluate("http://127.0.0.1/"))

    assert decision.allowed is False, decision
