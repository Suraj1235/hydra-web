"""A wall recovery that SERVED a page must not answer with the wall's own error.

MEASURED on main b5afdaf (2026-09-02, eight walled targets, cold): etsy,
stackoverflow and wine.com were served from the public archive -- the ARCHIVED
banner is in the result -- and every one of the three still ANSWERED with the
navigation failure verbatim: "Navigation to https://... returned HTTP 403 --
this is an error page, not the content you wanted...". `_run_result_from_api_
fallback` composes the served page through `_synthesize_answer_from_evidence`
and, when that yields nothing, fell back to

    answer or str(walled.get("answer") or "") or served["content"]

-- the WALLED result's own answer before the SERVED content. The walled answer
is, by construction, the failure this exit exists to rescue. It is the
"a rescue inherited the failure it rescued" class again (restamp_run_status
fixed it for `run_status`); this time the inheritance is in `answer`, the one
field every caller reads.

When synthesis yields nothing, the answer is composed from what was SERVED: the
archive's dated banner and the page's lead, finalized like any other answer.
Never the refusal.
"""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

URL = "https://www.etsy.com/search?q=ceramic+mug"
GOAL = "Give the page's title and the names of the first three items listed on it."
NAV_ERROR = (
    f"Navigation to {URL} returned HTTP 403 -- this is an error page, not the content you "
    "wanted. Do NOT build a URL from a title or slug; open the link on the page instead."
)
PAGE = (
    "Ceramic mugs - Etsy\n\nHandmade Stoneware Mug, 12oz - $28.00\n"
    "Speckled Ceramic Coffee Cup - $24.50\nMinimalist Pottery Mug Set of 2 - $46.00\n"
    + "More results below. " * 80
)


def _walled() -> dict:
    return {
        "status": "failed",
        "run_status": "failed",
        "stop_reason": "navigation_failed",
        "answer": NAV_ERROR,
        "error": {"type": "navigation_failed", "message": NAV_ERROR},
        "results": [{"tool": "navigate", "success": False, "error": NAV_ERROR, "args": {"url": URL}}],
        "trace": [{"tool": "navigate", "status": "failed", "args": {"url": URL}}],
        "steps": 0,
        "route_plan": {},
        "browser_launched": True,
    }


def _served() -> dict:
    return {
        "tool": "read_web_page", "status": "success", "success": True, "executed": True,
        "synthetic": False, "args": {"url": f"http://web.archive.org/web/20260720id_/{URL}"},
        "content": orch_mod._ARCHIVE_BANNER.format(when=" captured 2026-07-20") + PAGE,
    }


def _orch(monkeypatch, synthesized):
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())

    async def _synth(goal, history):
        return synthesized

    monkeypatch.setattr(orch, "_synthesize_answer_from_evidence", _synth)
    return orch


@pytest.mark.asyncio
async def test_when_synthesis_yields_nothing_the_answer_is_never_the_failure(monkeypatch):
    """With nothing composed, the served page is dump-shaped and a dump is not an
    answer (the standing ruling), so the run may be honestly answerless -- the
    served content is in `results` for a caller to read. What it must NEVER be
    is the refusal restated as the answer."""
    orch = _orch(monkeypatch, synthesized=None)
    out = await orch._run_result_from_api_fallback(SimpleNamespace(target=URL), GOAL, _served(), _walled())
    answer = str(out.get("answer") or "")
    assert "returned HTTP 403" not in answer, answer[:200]
    assert "error page" not in answer, answer[:200]
    if answer:
        assert "ARCHIVED COPY" in answer or "Ceramic" in answer, answer[:200]
    assert out["results"][-1]["content"].startswith("[ARCHIVED COPY")
    assert out["status"] == "completed"


def test_the_failure_narrative_is_recognised_in_its_three_shapes():
    walled = _walled()
    assert orch_mod._is_failure_narrative(NAV_ERROR, walled) is True                  # equals the recorded error
    assert orch_mod._is_failure_narrative("Blocked: status 429 Too Many Requests", {}) is True   # door-level evidence
    assert orch_mod._is_failure_narrative("This is an error page, not the content.", {}) is True  # names itself
    assert orch_mod._is_failure_narrative("Chrome has 68.22% and Safari 16.47%.", walled) is False
    assert orch_mod._is_failure_narrative("", walled) is False


@pytest.mark.asyncio
async def test_a_synthesized_answer_still_wins_and_the_wall_is_no_longer_the_terminal(monkeypatch):
    orch = _orch(monkeypatch, synthesized="Ceramic mugs - Etsy: Handmade Stoneware Mug; Speckled Ceramic Coffee Cup; Minimalist Pottery Mug Set of 2.")
    out = await orch._run_result_from_api_fallback(SimpleNamespace(target=URL), GOAL, _served(), _walled())
    assert out["answer"].startswith("Ceramic mugs - Etsy")
    # MEASURED on etsy 2026-09-02: a grounded answer reported stop_reason=navigation_failed
    assert out["stop_reason"] == "answered_after_wall", out["stop_reason"]
    assert out["route_plan"]["walled_destination"] == URL, "the wall stays legible in the route plan"


@pytest.mark.asyncio
async def test_a_rescue_that_answered_nothing_keeps_the_honest_terminal(monkeypatch):
    orch = _orch(monkeypatch, synthesized=None)
    out = await orch._run_result_from_api_fallback(SimpleNamespace(target=URL), GOAL, _served(), _walled())
    assert out["stop_reason"] == "no_answer_found"


@pytest.mark.asyncio
async def test_the_walled_answer_never_reaches_the_results_either(monkeypatch):
    orch = _orch(monkeypatch, synthesized="")
    out = await orch._run_result_from_api_fallback(SimpleNamespace(target=URL), GOAL, _served(), _walled())
    last = out["results"][-1]
    assert "returned HTTP 403" not in str(last.get("answer") or "")
