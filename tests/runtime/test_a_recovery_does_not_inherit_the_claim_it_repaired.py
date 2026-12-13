"""A rescue reported the success of the run it was sent to rescue.

MEASURED live on OB11, instrumented, immediately after the relevance fix
(d3746dd) made the empty check start firing:

    _run_came_back_empty -> True   for 'United States Census Bureau | An
                                    official website of the ... U.S. flag'
    ... better-source fallback runs, returns different text ...
    final: stop_reason = verified_success

So the gate worked, recovery ran, and the run still announced
`verified_success`. That string was never re-derived: `_run_result_from_api_
fallback` builds its result as `{**walled, ...}`, so it INHERITS the stop_reason
of the very run that had just been judged empty-handed. A recovery cannot
truthfully report the verdict of the thing it was repairing.

This is the "work done and never inspected" pattern again -- the third place it
has turned up: an action reporting success without looking at the page, a dump
compressor never checking it had compressed, and now a rescue never checking
whether it rescued anything.

SCOPE, chosen deliberately: only `stop_reason` is corrected. `status` and
`success` are left alone because here they mean "the fallback hop executed",
and several callers branch on `status == "completed"`; changing those to signal
an unhelpful ANSWER would conflate two different questions and risks the
fallback-never-worse property this file's sibling exists to protect. The answer
itself is never discarded -- a wrong-but-present answer still beats none.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime import orchestrator as orch

GOAL = (
    "According to the U.S. Census Bureau's latest population estimates, "
    "which U.S. state is the third most populous?"
)
# VERBATIM from a measured OB11 run. An invented fixture was tried first and was
# WRONG for an instructive reason: it said "United States Census Bureau", and
# "States" satisfies the goal's own token "state", so the relevance check
# correctly declined to call it empty. That is a real limit of that check --
# a goal token can appear incidentally in a site's boilerplate -- and it is
# recorded here rather than papered over. This fixture is what the run actually
# returned.
CHROME = (
    "Page Last Revised - May 26, 2026 255 characters maximum "
    "255 characters maximum reached"
)


class _Orch(orch.HydraOrchestrator):
    """Only synthesis is stubbed; everything else is the real thing."""

    def __init__(self, synthesized):
        self._synthesized = synthesized

    async def _synthesize_answer_from_evidence(self, goal, history):
        return self._synthesized


def _served(content):
    return {
        "tool": "read_web_page", "status": "success", "success": True,
        "args": {"url": "https://www.census.gov/topics/population.html"},
        "content": content,
    }


async def _run(synthesized, served_content):
    return await _Orch(synthesized)._run_result_from_api_fallback(
        req=type("R", (), {"target": "https://www.census.gov/"})(),
        goal=GOAL,
        served=_served(served_content),
        walled={
            "status": "completed", "stop_reason": "verified_success",
            "steps": 1, "results": [], "answer": CHROME,
        },
    )


@pytest.mark.asyncio
async def test_a_rescue_that_found_nothing_does_not_report_success():
    """THE REGRESSION -- measured live on OB11."""
    out = await _run(None, CHROME)
    assert out["stop_reason"] != "verified_success", out["stop_reason"]


@pytest.mark.asyncio
async def test_the_reason_says_what_actually_happened():
    out = await _run(None, CHROME)
    assert out["stop_reason"] == "no_answer_found"


@pytest.mark.asyncio
async def test_a_rescue_that_worked_still_reports_success():
    """The common path must not move: a real answer keeps the run's verdict."""
    out = await _run("Florida is the 3rd most populous U.S. state.", CHROME)
    assert out["answer"] == "Florida is the 3rd most populous U.S. state."
    assert out["stop_reason"] == "verified_success"


@pytest.mark.asyncio
async def test_the_answer_is_never_discarded_by_the_correction():
    """Correcting the CLAIM must not throw away the text -- a wrong-but-present
    answer still beats none, and the sibling test guards that property."""
    out = await _run(None, CHROME)
    assert out["answer"], "the correction removed the answer"


@pytest.mark.asyncio
async def test_status_and_success_are_left_alone():
    """They mean 'the hop executed'. Several callers branch on
    `status == completed`; this fix must not overload them."""
    out = await _run(None, CHROME)
    assert out["status"] == "completed"
    assert out["success"] is True
