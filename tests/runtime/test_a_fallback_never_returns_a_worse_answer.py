"""A last-resort fallback must never leave the run worse than it found it.

MEASURED as a REGRESSION I introduced. R12 (browser market share) was
STABLE-PASS 3 of 3 in the baseline at `completed/2 steps`. After the
dump-detection change it measured STABLE-FAIL 0 of 2 at `completed/1 step`, with
the harness rejecting the answer as a raw page dump:

    Browsers Percentage Market Share
    Browser Market Share Worldwide - July 2026
    Chrome 68.22 %
    Safari 16.47 %
    # Browser Market Share Worldwide
    -  [Save Chart Image (.png) ](https://gs.statcounter.com/browser-market-share/)

The correct values are right there in the text. The run had found them; what it
lost was the ability to STATE them.

The chain: making `_api_payload_answers` refuse a prose dump (>=3 markdown links)
also made `_run_came_back_empty` return True for a dump-shaped answer -- which is
correct, a dump is not an answer -- so the better-source fallback fired on a run
that had genuinely retrieved the data. When that fallback's own synthesis then
returned nothing, the result fell back to `served["content"]`: raw fetched text,
substituted for whatever the run had already composed.

So a mechanism added to reject dumps could hand back a dump of its own, and
replace a better answer while doing it. The original answer is now preferred over
raw served content, and only genuinely composed prose can displace it.

This is the second time this fallback has made a run worse -- it previously
REPLACED the run's history and cost R11 the footnote it had found. Both are the
same mistake: a recovery path that assumes the run had nothing.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime import orchestrator as orch


GOAL = "What percentage share do Chrome and Safari have?"
DUMP = (
    "Browsers Percentage Market Share\nChrome 68.22 %\nSafari 16.47 %\n"
    "-  [Save Chart Image (.png) ](https://gs.statcounter.com/browser-market-share/)\n"
    "-  [Download Data ](https://gs.statcounter.com/dl)\n"
    "-  [Embed Chart ](https://gs.statcounter.com/embed)\n"
)


class _Orch(orch.HydraOrchestrator):
    """Only the synthesis step is stubbed -- everything else is the real thing."""

    def __init__(self, synthesized):
        self._synthesized = synthesized

    async def _synthesize_answer_from_evidence(self, goal, history):
        return self._synthesized


@pytest.mark.asyncio
async def test_the_runs_own_answer_survives_when_synthesis_produces_nothing():
    """The regression. Synthesis declining must not promote raw text over what
    the run already said."""
    served = {
        "tool": "read_web_page", "status": "success", "success": True,
        "args": {"url": "https://example.test/data"}, "content": DUMP,
    }
    prior = {"answer": "Chrome has 68.22% and Safari 16.47%."}
    out = await _Orch(None)._run_result_from_api_fallback(
        req=type("R", (), {"target": "https://gs.statcounter.com/"})(),
        goal=GOAL,
        served=served,
        walled={"status": "completed", "steps": 2, "results": [prior],
                "answer": "Chrome has 68.22% and Safari 16.47%."},
    )
    assert out["answer"] == "Chrome has 68.22% and Safari 16.47%.", (
        f"a composed answer was replaced by raw fetched text: {out['answer'][:120]!r}"
    )


@pytest.mark.asyncio
async def test_a_real_synthesis_still_wins():
    served = {
        "tool": "read_web_page", "status": "success", "success": True,
        "args": {"url": "https://example.test/data"}, "content": DUMP,
    }
    out = await _Orch("Chrome 68.22%, Safari 16.47%.")._run_result_from_api_fallback(
        req=type("R", (), {"target": "https://gs.statcounter.com/"})(),
        goal=GOAL,
        served=served,
        walled={"status": "failed", "steps": 0, "results": [], "answer": ""},
    )
    assert out["answer"] == "Chrome 68.22%, Safari 16.47%."


@pytest.mark.asyncio
async def test_served_content_is_used_when_there_was_no_prior_answer():
    """The walled case, where the run genuinely had nothing -- served content is
    better than an empty answer."""
    served = {
        "tool": "read_web_page", "status": "success", "success": True,
        "args": {"url": "https://api.test/x"}, "content": '{"count": 2219381}',
    }
    out = await _Orch(None)._run_result_from_api_fallback(
        req=type("R", (), {"target": "https://blocked.test/"})(),
        goal="How many questions are tagged python?",
        served=served,
        walled={"status": "failed", "steps": 0, "results": [], "answer": ""},
    )
    assert "2219381" in out["answer"]


@pytest.mark.asyncio
async def test_the_prior_evidence_is_still_kept():
    """The FIRST time this fallback made a run worse it replaced the history and
    cost R11 the footnote it had found. That must stay fixed."""
    served = {
        "tool": "read_web_page", "status": "success", "success": True,
        "args": {"url": "https://example.test/data"}, "content": DUMP,
    }
    prior = {"tool": "read_web_page", "success": True,
             "args": {"url": "https://first.test/p"}, "content": "the footnote"}
    out = await _Orch("composed")._run_result_from_api_fallback(
        req=type("R", (), {"target": "https://first.test/p"})(),
        goal=GOAL,
        served=served,
        walled={"status": "completed", "steps": 3, "results": [prior], "answer": ""},
    )
    bodies = " ".join(str(e.get("content") or "") for e in out["results"])
    assert "the footnote" in bodies
    assert out["steps"] == 4
