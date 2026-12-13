"""C2 must be judged against the front page the RUN saw, not a freshly fetched one.

`verify_c2` fetches HN's top stories when the VERIFIER runs -- minutes after the agent
read the page -- and HN re-ranks continuously. Both sides end up legitimately correct and
simply disagree, so the class fails on churn rather than on capability. It has now missed
on every recent board:

  * "Show HN: Port Zero - how I learned to stop worrying and love PORT=0" answered, while
    the verifier's fresh top-5 was ['PGSimCity...', 'Decker...', 'We have proof
    automation now', 'French firefighters...', 'Teaching Kids Forth'].
  * Earlier: "Be skeptical of OpenAI's rogue hacker agent story" answered, #1 had already
    become "Claude Opus 5".

Widening the window further is the wrong fix -- the goal says "#1 story", and accepting
the current top-30 would make the class trivial. The right ground truth is the page state
the run ACTUALLY retrieved: HN serves stories in rank order, so the #1 story is the FIRST
headline in the captured content. That preserves the "#1" semantics exactly while being
immune to rotation, and it is the same grounding principle already used for C23 (the
answer's facts must appear in what the run retrieved, so model knowledge cannot
self-validate).

The live fetch is kept as an ADDITIONAL way to pass, for the case where nothing rotated.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys


def _load_board():
    spec = importlib.util.spec_from_file_location(
        "_realsite_board_c2", "benchmarks/realsite_board.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_realsite_board_c2"] = mod
    spec.loader.exec_module(mod)
    return mod


# What the agent captured: HN's front page in rank order at READ time.
_CAPTURED = (
    "1. Show HN: Port Zero - how I learned to stop worrying and love PORT=0 (example.com) "
    "142 points by someone 2 hours ago | 61 comments\n"
    "2. A second story that was ranked below it (other.com) 90 points\n"
    "3. A third story further down the page (third.com) 40 points\n"
)


def _run_result(content=_CAPTURED):
    return {"trace": [{"action": "extract_content", "status": "success", "content": content}]}


def _stub_live_top(board, titles):
    async def fake(*_a, **_k):
        return list(titles)

    board._c2_live_top_titles = fake


def test_the_story_the_run_read_as_number_one_passes_after_rotation(monkeypatch):
    """The live board's exact failure: correct answer, rotated ground truth."""
    board = _load_board()
    _stub_live_top(board, [
        "PGSimCity - How PostgreSQL Works", "Decker, a platform", "We have proof automation now",
        "French firefighters face pyrocumulonimbus", "Teaching Kids Forth",
    ])
    ok, ev = asyncio.run(board.verify_c2(
        "The #1 story is \"Show HN: Port Zero - how I learned to stop worrying and love PORT=0\".",
        _run_result(),
    ))
    assert ok, f"a genuinely-read #1 headline still failed on rotation: {ev}"


def test_a_story_from_far_down_the_captured_page_still_fails():
    """Guard: this must not become "any story on the page". The goal says #1."""
    board = _load_board()
    _stub_live_top(board, ["something else entirely"])
    ok, ev = asyncio.run(board.verify_c2(
        "The #1 story is \"A third story further down the page\".", _run_result()
    ))
    assert not ok, f"a story ranked well below #1 was accepted: {ev}"


def test_a_fabricated_headline_fails():
    """Guard: nothing in the captured content, nothing live -> no pass."""
    board = _load_board()
    _stub_live_top(board, ["unrelated live story"])
    ok, ev = asyncio.run(board.verify_c2(
        "The #1 story is \"An invented headline that was never on the page\".", _run_result()
    ))
    assert not ok, ev


def test_a_live_match_still_passes_when_nothing_rotated():
    """The original path must keep working."""
    board = _load_board()
    _stub_live_top(board, ["We have proof automation now"])
    ok, ev = asyncio.run(board.verify_c2(
        "The top story is \"We have proof automation now\".", _run_result(content="nothing useful")
    ))
    assert ok, ev
