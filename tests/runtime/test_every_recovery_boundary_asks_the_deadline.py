"""Every recovery boundary asks the shared wall deadline before it spends time.

`wall_deadline` is `time.monotonic() + budget`, absolute and shared by every
sub-run of a fan-out -- and until now no boundary asked it. MEASURED 2026-09-02:
OB07's two-site fan-out overran a 420 s budget to 474-521 s (each sub-run mounted
with a share of the ORIGINAL budget, then recovered, then synthesized); OB08's
walled-mount recovery chain -- same-site read, API guess, profile, archive, each
with its own network waits -- ran a suite's whole 520 s at 0 steps.

A rung that starts with no time left cannot finish with any. The mount's timeout
is bounded by what the deadline has left, and every recovery rung is skipped
once it has none. As expressions, not new returns: the guard that counts
`_run_one_destination`'s answer exits keeps its number.
"""
from __future__ import annotations

import inspect
import time

from hydra_aci.runtime import orchestrator as orch


def test_out_of_time_reads_the_absolute_monotonic_deadline():
    assert orch._out_of_time(None) is False
    assert orch._out_of_time(time.monotonic() + 30) is False
    assert orch._out_of_time(time.monotonic() - 1) is True
    assert orch._out_of_time(time.monotonic() + 0.5) is True, "less than the 1 s floor left counts as none"


def test_a_timeout_is_bounded_by_what_the_deadline_has_left():
    assert orch._bounded_by_deadline(120.0, None) == 120.0
    left = orch._bounded_by_deadline(120.0, time.monotonic() + 30)
    assert 28.0 < left <= 30.0
    assert orch._bounded_by_deadline(120.0, time.monotonic() - 5) == 1.0, "never below the floor"
    assert orch._bounded_by_deadline(10.0, time.monotonic() + 3600) == 10.0


def test_the_mount_and_every_recovery_rung_consult_the_deadline():
    src = inspect.getsource(orch.HydraOrchestrator._run_one_destination)
    assert "_bounded_by_deadline(budget * self._MOUNT_BUDGET_SHARE, wall_deadline)" in src
    # the four recovery rungs, each conditioned on time remaining
    for rung in ("_browserless_read_of_same_site(", "_api_fallback_for_wall(", "_archived_copy_of("):
        assert rung in src
    guarded = src.count("if not _out_of_time(wall_deadline) else None")
    assert guarded >= 4, f"only {guarded} rung(s) ask the deadline"
    assert "self._should_escalate_to_profile(nav_failed) and not _out_of_time(wall_deadline)" in src


def test_answered_sub_runs_are_the_ones_with_a_stated_non_dump_answer():
    good = {"status": "completed", "answer": "Unicode 17.0 defines 159,801 characters."}
    failed = {"status": "failed", "answer": "Navigation to x returned HTTP 403 -- this is an error page"}
    empty = {"status": "completed", "answer": ""}
    # a real raw-table dump is over _is_dump_answer's length bar (a short pipe table
    # is a legitimate answer and is left alone -- the helper is deliberately lenient)
    dump = {"status": "completed", "answer": "| .aaa | generic | Verisign |\n" * 80}
    assert orch._is_dump_answer(dump["answer"]) is True
    out = orch._answered_sub_runs(["a", "b", "c", "d"], [good, failed, empty, dump])
    assert out == [("a", "Unicode 17.0 defines 159,801 characters.")]
