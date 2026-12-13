"""C11 must not report an anti-bot terminal as a price-extraction defect.

Live at 100c09f, ticketmaster: `Head 7: Challenge detected: datadome! Failed to
resolve challenge. Escalating to host agent.` -> run status `pending_human`, 6/6
steps successful, and the board reported only:

    event_signal=True has_price=False ok_browser_steps=3

which reads as "Hydra could not find the price" -- so the next board chases a
capability defect that is not there. C18 already documents DataDome as the honest
external ceiling (it reproduced on a residential IP, so it is fingerprint-based).
The verifier's own docstring premise -- "no visible captcha wall, only a background
reCAPTCHA, so it is REACHABLE, not an anti-bot terminal" -- is simply out of date.

This changes the REASON, never the score: a challenge terminal still returns False.
"""
from __future__ import annotations

import pytest

from benchmarks.realsite_board import verify_c11


def _run(status: str, trace=None, extra=None):
    result = {"status": status, "trace": trace or [], "steps": len(trace or [])}
    result.update(extra or {})
    return result


@pytest.mark.asyncio
async def test_a_datadome_terminal_is_named_not_reported_as_a_missing_price():
    run = _run(
        "pending_human",
        trace=[{"action": "click", "status": "success"}],
        extra={"error": {"message": "Challenge blocked action 'click' at pre: datadome"}},
    )
    ok, evidence = await verify_c11("", run)

    assert ok is False, "a challenge terminal is still NOT a pass"
    low = evidence.lower()
    assert "datadome" in low, f"the real terminal is not named: {evidence}"
    # The wall must be POSITIVELY CLASSIFIED, not merely mentioned -- otherwise
    # the next board reads `has_price=False` and chases a price-extraction bug
    # that is not there.
    #
    # This assertion used to accept the words "converged-blocked" or "terminal".
    # `_reach_blocked_evidence` deliberately abolished both: "terminal" says
    # *this is settled, stop looking*, and that framing is precisely what kept
    # C11/C17b/C18 carved out of the work queue for six days until a
    # re-measurement found a LADDER BUG hiding behind the assumed wall. A wall is
    # a DEFECT WITH A PATH. The invariant this test protects is unchanged -- the
    # evidence must say which wall and what was out of reach -- so it is now
    # checked against the vocabulary that carries it, and against the misreport
    # being ruled out by name rather than only implied.
    assert "open reach defect" in low, evidence
    assert "not a price-extraction defect" in low, evidence


@pytest.mark.asyncio
async def test_a_genuine_price_run_is_unaffected():
    trace = [
        {"action": "navigate", "status": "success"},
        {"action": "click", "status": "success"},
        {"action": "extract_content", "status": "success",
         "result": {"content": "Arena tour seating section A tickets from $75.00 plus fees"}},
    ]
    ok, evidence = await verify_c11("Section A costs $75.00 including fees", _run("completed", trace))
    assert ok is True, evidence


@pytest.mark.asyncio
async def test_a_real_missing_price_still_reports_missing_price():
    """Completed run, no price anywhere -- that IS a capability failure and must
    keep saying so, otherwise the change would hide real defects."""
    trace = [
        {"action": "navigate", "status": "success"},
        {"action": "click", "status": "success"},
        {"action": "extract_content", "status": "success",
         "result": {"content": "Arena tour seating section A"}},
    ]
    ok, evidence = await verify_c11("I found the event", _run("completed", trace))
    assert ok is False
    assert "has_price=False" in evidence
    assert "datadome" not in evidence.lower()
