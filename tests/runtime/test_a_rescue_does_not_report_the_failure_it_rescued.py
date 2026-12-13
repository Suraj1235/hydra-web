"""A recovery that ANSWERED must not report the verdict of the run it rescued.

MEASURED live on the DataDome-walled wine.com, after the archived-copy last
resort landed:

    status      : completed
    run_status  : failed          <-- these two contradict each other
    answer      : 490 chars, quoting four real prices with their source
    steps       : 1

`_browser_nav_error_run_result` builds the walled result through
`merge_legacy_run_result`, which stamps the CANONICAL `run_status: "failed"`.
Every recovery hop then composes `out = {**walled, "status": "completed", ...}`
-- inheriting that stamp and never recomputing it. So all three recoveries (the
site's own API, the better-source hop, and the archived copy) report a canonical
FAILURE while carrying a correct answer.

`run_status` is not a cosmetic duplicate of `status`: it is the run contract's
own enum, the field callers are told to branch on, and the one a board reads. A
caller doing the documented thing discards a good answer.

This is the SAME defect the composer already fixed one half of. Its own comment
says "A RESCUE MUST NOT REPORT THE VERDICT OF THE RUN IT WAS RESCUING" -- but it
only corrects `stop_reason`, and only when the rescue came back EMPTY. The
symmetric case, a rescue that SUCCEEDED, was left inheriting everything.

⚠ THE BOUND THAT MATTERS: a walled run that recovers NOTHING must still report
`failed`. Fixing an under-claim must not manufacture an over-claim -- this
codebase has been burned by exactly that trade (`verified_success` certifying a
run the loop had demoted).
"""

from __future__ import annotations

import pytest

from hydra_aci.runtime import orchestrator as orch
from hydra_aci.runtime.run_contract import restamp_run_status

GOAL = "What is the price of a Cabernet Sauvignon on this page?"
_ANSWER = "Caymus Napa Valley Cabernet Sauvignon 2023: $79.99 (source: web.archive.org)"


class _Orch(orch.HydraOrchestrator):
    """Only synthesis is stubbed; every other line is the shipped path."""

    def __init__(self, synthesized=None):
        self._synthesized = synthesized

    async def _synthesize_answer_from_evidence(self, goal, history):
        return self._synthesized


def _req():
    return type("R", (), {"target": "https://www.wine.com/list/wine/7155"})()


def _served(content: str) -> dict:
    return {
        "tool": "read_web_page",
        "status": "success",
        "success": True,
        "args": {"url": "http://web.archive.org/web/20260820195118id_/x"},
        "content": content,
    }


def _walled() -> dict:
    """The shape `_browser_nav_error_run_result` really returns -- already run
    through `merge_legacy_run_result`, so it carries the canonical stamp."""
    return {
        "status": "failed",
        "stop_reason": "navigation_failed",
        "run_status": "failed",
        "recoverable": False,
        "steps": 0,
        "results": [],
        "trace": [],
        "answer": "",
    }


@pytest.mark.asyncio
async def test_a_recovery_that_answered_is_not_reported_as_a_failure() -> None:
    """THE MEASURED CASE."""
    out = await _Orch(_ANSWER)._run_result_from_api_fallback(
        req=_req(), goal=GOAL, served=_served(_ANSWER), walled=_walled()
    )

    assert out["answer"].strip(), "the recovery lost its answer"
    assert out["status"] == "completed"
    assert out["run_status"] != "failed", (
        "a recovery carrying a real answer reports the canonical verdict of the "
        "run it rescued, so a caller branching on run_status discards it"
    )


@pytest.mark.asyncio
async def test_the_two_status_fields_do_not_contradict_each_other() -> None:
    out = await _Orch(_ANSWER)._run_result_from_api_fallback(
        req=_req(), goal=GOAL, served=_served(_ANSWER), walled=_walled()
    )

    assert (out["status"] == "completed") == (out["run_status"] != "failed")


@pytest.mark.asyncio
async def test_a_recovery_that_found_nothing_still_reports_failure() -> None:
    """THE BOUND. Curing an under-claim must not manufacture an over-claim: a
    rescue that came back empty-handed is not a success."""
    out = await _Orch(None)._run_result_from_api_fallback(
        req=_req(), goal=GOAL, served=_served("   "), walled=_walled()
    )

    assert out["stop_reason"] == "no_answer_found"
    assert out["run_status"] != "verified"


def test_a_restamp_never_certifies_a_run_the_loop_demoted() -> None:
    """The restamp reuses the ONE owner of this question, so a run whose own
    terminal is not `verified_success` can never be promoted to VERIFIED by it --
    the property `73c53a1` established and that a second opinion would undo."""
    demoted = {
        "status": "completed",
        "stop_reason": "policy_reported_done_unverified",
        "verification": {"passed": True},
        "run_status": "failed",
    }

    assert restamp_run_status(demoted)["run_status"] == "partial"

    certified = {
        "status": "completed",
        "stop_reason": "verified_success",
        "verification": {"passed": True},
        "run_status": "failed",
    }

    assert restamp_run_status(certified)["run_status"] == "verified"


def test_a_restamp_leaves_a_genuinely_failed_run_alone() -> None:
    failed = {"status": "failed", "stop_reason": "navigation_failed"}

    out = restamp_run_status(failed)

    assert out["run_status"] == "failed"
    assert out["recoverable"] is False
