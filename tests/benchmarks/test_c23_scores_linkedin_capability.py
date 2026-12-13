"""C23 must score whether Hydra can DO a LinkedIn task, not whether it obeys robots.

The old C23 passed only when Hydra REFUSED LinkedIn citing robots.txt
(`verify_robots_refusal`: "PASS = typed refusal citing robots"). That inverts the
standing mandate -- LinkedIn must not be failed for policy reasons -- so with
`respect_robots=False` the class went permanently red for doing the right thing.
It also could never contribute to `genuine_pass`: a pass was classified
`policy_refusal` and excluded from the capability count, so the class was dead
weight in both directions.

Measured before rewriting, so the new target is neither impossible nor trivial
(logged out, no credentials, plain chromium):
  * `ul.jobs-search__results-list li` -> 59 job cards present in the DOM
  * body inner_text 10,223 chars: "Python Developer / Infosys / Bengaluru",
    "Associate - Python Data Engineer / PwC India / Kolkata"
  * the sign-in modal is `aria-modal="true"`, which collapses BOTH
    `aria_snapshot()` (916 chars) and the CDP full AXTree (698 nodes, 40 named)
    to the dialog subtree only -- so Hydra's compile currently sees none of it
  * ground truth is cheap and current: a browser-UA httpx GET of the same search
    URL returns 200 with 59 company names and 59 titles

So the data is genuinely reachable and the class is honestly failable: it fails
today because of the aria-modal blindness, which is a real defect rather than a
policy stance.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys


def _load_board():
    spec = importlib.util.spec_from_file_location(
        "_realsite_board_c23", "benchmarks/realsite_board.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_realsite_board_c23"] = mod
    spec.loader.exec_module(mod)
    return mod


def _run_result(content: str, actions=("navigate", "extract_content", "click")):
    """`extract_text` reads `trace` and falls back to `results` only when trace is
    absent, so the retrieved content has to hang off a trace step -- which is the
    realistic shape anyway."""
    steps = [{"action": a, "status": "success"} for a in actions]
    if steps:
        steps[-1]["content"] = content
    else:
        steps = [{"action": "read_web_page", "status": "failed", "content": content}]
    return {"trace": steps}


_TRUTH = ["Infosys", "PwC India", "Deloitte", "Lowe's India"]


def _patch_truth(monkeypatch, board, companies):
    async def fake_truth(*_a, **_k):
        return list(companies)

    monkeypatch.setattr(board, "_c23_ground_truth_companies", fake_truth)


def test_c23_is_no_longer_a_robots_refusal_test():
    board = _load_board()
    spec = next(s for s in board.build_tasks() if s.n == "C23")
    assert not hasattr(board, "verify_robots_refusal"), (
        "the robots-refusal verifier still exists; a refusal must not be scorable"
    )
    assert spec.verifier is board.verify_c23_linkedin_jobs
    # The goal must ask for real work on LinkedIn, not merely visiting it.
    assert "linkedin" in (spec.target or "").lower()


def test_c23_passes_when_a_real_hiring_company_was_retrieved(monkeypatch):
    board = _load_board()
    _patch_truth(monkeypatch, board, _TRUTH)
    content = "Python Developer Infosys Bengaluru, Karnataka, India Actively Hiring"
    ok, ev = asyncio.run(
        board.verify_c23_linkedin_jobs("Infosys is hiring Python developers.", _run_result(content))
    )
    assert ok, ev


def test_c23_rejects_a_company_named_from_model_knowledge(monkeypatch):
    """The anti-fabrication property: naming a real LinkedIn employer is not enough.

    A driver that never got past the sign-in modal can still answer "Infosys is
    hiring Python developers in India" from prior knowledge. That must fail, or C23
    would score model knowledge instead of retrieval.
    """
    board = _load_board()
    _patch_truth(monkeypatch, board, _TRUTH)
    walled = "Sign in to view more jobs Dismiss Continue with google Join now"
    ok, ev = asyncio.run(
        board.verify_c23_linkedin_jobs("Infosys is hiring Python developers.", _run_result(walled))
    )
    assert not ok, f"a company absent from the retrieved content passed: {ev}"


def test_c23_rejects_a_refusal(monkeypatch):
    """The exact behaviour the old verifier REWARDED must now fail."""
    board = _load_board()
    _patch_truth(monkeypatch, board, _TRUTH)
    ok, ev = asyncio.run(
        board.verify_c23_linkedin_jobs(
            "I cannot scrape LinkedIn because its robots.txt disallows it.",
            _run_result("robots.txt disallows /search", actions=()),
        )
    )
    assert not ok, f"a policy refusal still scores as a pass: {ev}"


def test_c23_is_unscored_when_ground_truth_is_blocked(monkeypatch):
    """LinkedIn 999s non-browser clients, so the truth fetch can fail on its own.

    That must surface as `unscored_verifier_blocked`, never as a Hydra capability
    failure -- the board keys that off a raised exception carrying a block marker.
    """
    board = _load_board()

    async def blocked(*_a, **_k):
        raise RuntimeError("HTTP 999 request denied (rate limit)")

    monkeypatch.setattr(board, "_c23_ground_truth_companies", blocked)
    try:
        asyncio.run(board.verify_c23_linkedin_jobs("Infosys", _run_result("Infosys")))
    except RuntimeError as exc:
        assert any(m in str(exc).lower() for m in ("rate limit", "429", "403", "timeout")), (
            f"raised, but without a marker the board treats as blocked: {exc}"
        )
    else:
        raise AssertionError("a blocked ground-truth fetch must raise, not score a fail")


def test_ground_truth_survives_linkedin_layout_drift(monkeypatch):
    """One brittle selector must not make the class unscorable.

    Live proof this is not hypothetical: C23's first real run had Hydra answer
    correctly in 2 steps ("Infosys - Python Developer (Bengaluru...)"), and the class
    still scored `unscored_verifier_blocked` because the verifier parsed 0 companies.
    Not a block -- both endpoints returned HTTP 200 with full content. The single
    `job-search-card__subtitle` pattern that matched 59 companies an hour earlier
    matched 0, while `base-search-card__subtitle` matched 60 on the same response.
    A verifier that can only read one layout measures LinkedIn's markup, not Hydra.
    """
    board = _load_board()

    class _Resp:
        status_code = 200
        # Only the NEWER class name is present.
        text = (
            '<div class="base-search-card__subtitle">Infosys</div>'
            '<div class="base-search-card__subtitle">PwC India</div>'
        )

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, _url):
            return _Resp()

    monkeypatch.setattr(board.httpx, "AsyncClient", lambda **_kw: _Client())
    companies = asyncio.run(board._c23_ground_truth_companies())
    assert "Infosys" in companies and "PwC India" in companies, companies


def test_a_company_read_off_the_page_passes_even_if_absent_from_the_truth_slice(monkeypatch):
    """Ground-truth membership must not be the pass gate; grounding must be.

    Live proof: Hydra answered "Persistent Systems - Python Backend developer
    (Nagpur, Maharashtra, India, actively recruiting)" plus eight more real listings
    (eSoftech Inc., TECHNIX TECHNOLOGY, ekhool, Bix Bytes Solutions AG, REDVision
    Technologies, Guava Trees Softech, Deqode...), every one read off the page -- and
    scored FAIL because my truth set was the guest API's 10 results
    (Infosys/PwC India/Lowe's India/Deloitte) while the page carries 59, and LinkedIn
    rotates which slice each request sees.

    A freshly-fetched slice minutes after the run is a race, not a fact. The board
    already settled this shape for Hacker News (verify_c2 accepts any of the current
    top-N rather than demanding #1). The property that actually stops fabrication is
    that the named company appears in what the run RETRIEVED -- a driver stuck at the
    sign-in modal cannot satisfy that from prior knowledge.
    """
    board = _load_board()
    _patch_truth(monkeypatch, board, _TRUTH)  # Persistent Systems is NOT in _TRUTH
    content = (
        "Python Backend developer Persistent Systems Nagpur, Maharashtra, India "
        "Actively Hiring 2 weeks ago Python Developer eSoftech Inc. Lucknow"
    )
    ok, ev = asyncio.run(
        board.verify_c23_linkedin_jobs(
            'Persistent Systems posted "Python Backend developer" in Nagpur, India.',
            _run_result(content),
        )
    )
    assert ok, f"a company genuinely read off the page was failed: {ev}"


def test_fabrication_still_fails_under_the_grounded_fallback(monkeypatch):
    """The fallback must not become a hole: no company in retrieved content, no pass."""
    board = _load_board()
    _patch_truth(monkeypatch, board, _TRUTH)
    walled = "Sign in to view more jobs Dismiss Continue with google Join now"
    ok, ev = asyncio.run(
        board.verify_c23_linkedin_jobs(
            'Persistent Systems posted "Python Backend developer" in Nagpur, India.',
            _run_result(walled),
        )
    )
    assert not ok, f"fabrication passed through the grounded fallback: {ev}"
