"""A demotion the loop computed must reach the field the caller reads.

⚠ THIRD OCCURRENCE OF ONE CLASS, AND I SHIPPED THIS ONE MYSELF. A council
(1 fable + 2 opus) convened on "what must RunStatus.VERIFIED mean" and all three
seats independently found the same thing before answering the question asked:

    `succeeded_and_verified` is computed at orchestrator.py:8114-8142 -- it
    carries the empty-answer demotion AND the grounding demotion shipped in
    57a028c -- and is then consumed at EXACTLY ONE place: `stop_reason`
    (orchestrator.py:8177).

`run_status` is derived from two OTHER values: `status` (":8163", gated on
`succeeded`, fixed at :8079 BEFORE any demotion) and `verification`
(":8187-8189", the LAST STEP's single-entry block, not the demoted boolean).
`_map_legacy_status` reads only those.

MEASURED BY EXECUTION, the exact shape a demoted run produces today:

    {'status':'completed','stop_reason':'policy_reported_done_unverified',
     'verification':{'passed':True}}                        -> VERIFIED
    {'status':'completed','stop_reason':'no_answer_found',
     'verification':{'passed':True}}                        -> VERIFIED

So the run says "unverified" in one field and "verified" in the other, and the
caller reads the second. THREE demotions were invisible: the empty answer, the
grounding check, and `_guard_run_answer`'s `no_answer_found`.

⚠ I PREVIOUSLY REPORTED 57a028c AS "live, not inert" BECAUSE AN INSTRUMENTED SPY
SHOWED THE CHECK FIRING. The check did fire. Its RESULT never reached the
headline. Watching a function get called is not watching its effect arrive --
which is precisely what "evidence must reach the channel" means, and I had that
memory open at the time.

⚠ THE BOUND: this must not make VERIFIED unreachable. Measured live at HEAD, five
well-posed goals on five real sites were correct AND verified 5/5. Those must
stay verified; only runs the loop ALREADY decided to demote may move.
"""

from __future__ import annotations

import pytest

from hydra_aci.runtime.run_contract import RunStatus, _map_legacy_status


def _completed(stop_reason: str, passed: bool = True) -> dict:
    return {
        "status": "completed",
        "stop_reason": stop_reason,
        "verification": {"passed": passed},
    }


@pytest.mark.parametrize(
    "stop_reason",
    ["policy_reported_done_unverified", "no_answer_found"],
)
def test_a_demoted_run_is_not_verified(stop_reason) -> None:
    """THE DEFECT: the loop demoted it and the caller was told VERIFIED."""
    mapped, _recoverable, _token = _map_legacy_status(_completed(stop_reason))

    assert mapped is not RunStatus.VERIFIED, stop_reason
    assert mapped is RunStatus.PARTIAL, (stop_reason, mapped)


def test_a_genuinely_verified_run_still_verifies() -> None:
    """THE BOUND THAT MATTERS MOST. Five well-posed goals on five real sites
    measured correct AND verified 5/5 at HEAD; making VERIFIED unreachable would
    trade a false claim for a useless one."""
    mapped, _recoverable, _token = _map_legacy_status(_completed("verified_success"))

    assert mapped is RunStatus.VERIFIED


def test_the_invariant_holds_both_ways() -> None:
    """`run_status == VERIFIED` must imply the run said so itself. Asserted as an
    invariant because the two fields disagreeing IS the defect."""
    for stop_reason in (
        "verified_success",
        "policy_reported_done_unverified",
        "no_answer_found",
        "no_route",
    ):
        mapped, _rec, _ = _map_legacy_status(_completed(stop_reason))
        if mapped is RunStatus.VERIFIED:
            assert stop_reason == "verified_success", stop_reason


def test_a_completed_run_without_a_passing_verification_is_still_partial() -> None:
    """The existing rule is unchanged: no verification block, no certification."""
    assert _map_legacy_status(_completed("verified_success", passed=False))[0] is (
        RunStatus.PARTIAL
    )
    assert _map_legacy_status({"status": "completed"})[0] is RunStatus.PARTIAL


def test_the_other_terminals_are_untouched() -> None:
    """This gate applies to `completed` only -- the budget and refusal terminals
    keep the mapping they were given in cce24ca."""
    assert _map_legacy_status({"status": "max_steps_reached"})[0] is RunStatus.PARTIAL
    assert _map_legacy_status({"status": "budget_exhausted"})[0] is RunStatus.PARTIAL
    assert _map_legacy_status({"status": "failed"})[0] is RunStatus.FAILED
    assert _map_legacy_status({"status": "a_status_from_the_future"})[0] is (
        RunStatus.BLOCKED
    )
