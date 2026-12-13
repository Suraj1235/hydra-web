"""A trace step the loop stamped `completed` is a step the board can count.

Found live (C23 k=3, 2026-09-02, main AND branch 0/3 in the same window): Hydra
answered from LinkedIn's GUEST jobs API in five browserless steps, the guest API
really served the companies it named (probe: 200, 29,767 chars, 10 listings, the
two named companies at #2 and #3), and the verifier reported
`ok_browser_steps=0 ... model knowledge, not a pass`.

The verifier already lists `read_web_page` among the steps it accepts -- the
author INTENDED browserless passes. It could not count one because it accepted
only `status == "success"` keyed on `action`, while the loop stamps a read step
`status: completed` with no `action` and its identity in `tool`
(orchestrator.py 5171/5291/5414/5782/6590). `hydra_aci/verifier.py:129` already
names the canonical vocabulary, `TRACE_SUCCESS_STATUSES = {"success",
"completed"}`, after the archive gate hit the same split (08dfbbe). Eight board
verifiers carry the success-only count. A verifier that cannot count a step the
runtime took scores a correct answer as fabrication.
"""
from __future__ import annotations

import asyncio

import pytest

import benchmarks.realsite_board as board


LISTING_PAGE = (
    "Python Developer\nAcme Robotics\nBengaluru, Karnataka, India\n2 days ago\nActively Hiring\n"
    "Python Developer\nBeta Analytics\nHyderabad, Telangana, India\n1 week ago\n"
)


# The shape below is copied from a REAL browserless run captured 2026-09-02
# (scratchpad/c23_real_run_result.json, `hydra run` against linkedin.com/jobs,
# status=max_steps_reached, 10 steps, browser_launched=False):
#
#   trace[i]   = {"args", "status": "completed", "tool"}            -- NO content
#   results[i] = {"args", "content", "details", "executed", "links", "step",
#                 "success": True, "synthetic", "tool", "url"}     -- NO status
#
# The first version of this test put `content` on the trace step. The loop never
# does that, so the grounding half of the test passed for a shape that does not
# exist. A fixture written in the wished-for shape proves nothing.
TRACE_READ_KEYS = ("args", "status", "tool")
RESULTS_READ_KEYS = ("args", "content", "details", "executed", "links", "step", "success", "synthetic", "tool", "url")


def _trace_read(url: str) -> dict:
    return {"tool": "read_web_page", "status": "completed", "args": {"url": url}}


def _results_read(url: str, content: str, step: int) -> dict:
    return {
        "tool": "read_web_page", "args": {"url": url}, "url": url, "content": content,
        "details": f"read {len(content)} chars", "executed": True, "links": [], "step": step,
        "success": True, "synthetic": False,
    }


def _browserless_run(pages: list[tuple[str, str]]) -> dict:
    trace = [_trace_read(u) for u, _ in pages]
    results = [_results_read(u, c, i) for i, (u, c) in enumerate(pages)]
    assert all(tuple(sorted(e)) == tuple(sorted(TRACE_READ_KEYS)) for e in trace)
    assert all(tuple(sorted(e)) == tuple(sorted(RESULTS_READ_KEYS)) for e in results)
    return {"status": "max_steps_reached", "run_status": "partial", "browser_launched": False,
            "steps": len(pages), "data": {}, "trace": trace, "results": results}


@pytest.fixture
def truth_is_acme(monkeypatch):
    async def _truth(url: str = ""):
        return ["Acme Robotics", "Beta Analytics"]
    monkeypatch.setattr(board, "_c23_ground_truth_companies", _truth)


def test_c23_counts_a_browserless_read_the_loop_stamped_completed(truth_is_acme):
    run = _browserless_run([
        ("https://www.linkedin.com/jobs/search?keywords=Python%20Developer", LISTING_PAGE),
        ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords=Python", LISTING_PAGE),
    ])
    ok, ev = asyncio.run(board.verify_c23_linkedin_jobs("Acme Robotics is hiring a Python Developer in Bengaluru.", run))
    assert "ok_browser_steps=2" in ev, ev
    assert "grounded_in_retrieved=['Acme Robotics']" in ev, ev
    assert ok is True, ev


def test_extract_text_sees_what_a_browserless_read_retrieved():
    """The retrieved text of a read lives in results[i].content, never on the
    trace step. extract_text preferred `trace` and fell back to `results` only
    when the trace was EMPTY -- so for every run that took a step, browserless
    content was invisible to grounding while derive_answer (which unions both)
    could see it: the board derived an answer from text it then refused to
    ground."""
    run = _browserless_run([("https://x.example/jobs", LISTING_PAGE)])
    text = board.extract_text(run)
    assert "Acme Robotics" in text, text[:300]


def test_extract_text_does_not_double_content_present_in_both_collections():
    run = _browserless_run([("https://x.example/jobs", LISTING_PAGE)])
    # a browser action's result is recorded on the trace step AND echoed in results
    run["trace"].append({"tool": "click_x", "action": "click", "status": "success", "result": {"content": "ONLY-ONCE marker"}})
    run["results"].append({"tool": "click_x", "action": "click", "success": True, "result": {"content": "ONLY-ONCE marker"}})
    assert board.extract_text(run).count("ONLY-ONCE marker") == 1


def test_c23_still_refuses_a_company_the_run_never_retrieved(truth_is_acme):
    run = _browserless_run([("https://www.linkedin.com/jobs", "Sign in to view more jobs. Join now.")])
    ok, ev = asyncio.run(board.verify_c23_linkedin_jobs("Acme Robotics is hiring a Python Developer.", run))
    assert ok is False, ev
    assert "grounded_in_retrieved=[]" in ev


def test_a_failed_read_is_not_a_step():
    step = {"tool": "read_web_page", "status": "failed", "args": {"url": "x"}}
    assert board._step_succeeded(step) is False


def test_both_success_vocabularies_are_one_vocabulary():
    assert board._step_succeeded({"tool": "click_x", "action": "click", "status": "success"}) is True
    assert board._step_succeeded({"tool": "read_web_page", "status": "completed"}) is True
    assert board._step_succeeded({"tool": "read_web_page", "success": True}) is True
    assert board._step_succeeded({"tool": "read_web_page", "status": "completed", "success": False}) is False


def test_a_step_kind_is_its_action_or_else_its_tool():
    assert board._step_kind({"tool": "click_add_to_cart", "action": "click"}) == "click"
    assert board._step_kind({"tool": "read_web_page"}) == "read_web_page"
    assert board._step_kind({"tool": "read_web_page", "action": None}) == "read_web_page"
    assert board._step_kind({}) == ""
