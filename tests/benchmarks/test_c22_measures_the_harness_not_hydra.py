"""C22 tests the HARNESS, not Hydra -- so it cannot count toward `genuine_pass`.

`run_c22` bypasses `sdk.run` entirely: the board itself takes a screenshot, the
board itself calls Gemini with a rubber-stamp prompt ("Does the page show at
least one photo that plausibly matches ...? Reply with YES or NO"), and the board
itself scores `"yes" in answer[:20]`. No Hydra decision is exercised. A pass says
the harness's own vision call worked (council 2026-08-21: "C22 tests the HARNESS
not Hydra").

It is still recorded -- the vision credential and the screenshot path are worth
knowing about -- under its OWN summary key, `harness_vision_pass`, and excluded
from `genuine_pass` and `legacy_28_genuine_pass` until vision routes through
`sdk.run`.
"""
from __future__ import annotations

import argparse

import benchmarks.realsite_board as board


def _args(**over):
    ns = argparse.Namespace(curated=False, max_wall=0.0, runs=1)
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


def _rec(n, pass_kind, correct, **extra):
    r = {"n": n, "pass_kind": pass_kind, "correct": correct,
         "prompt_tokens": 0, "completion_tokens": 0}
    r.update(extra)
    return r


def test_a_yes_from_the_vlm_is_not_an_answered_pass() -> None:
    correct, kind = board._c22_verdict("YES -- a black Leica in the second row")
    assert correct is True
    assert kind != "answered", "a harness-scored vision call is not a Hydra pass"
    assert kind == "harness_vision"


def test_a_no_from_the_vlm_is_a_fail() -> None:
    assert board._c22_verdict("NO, only silver cameras") == (False, "fail")
    assert board._c22_verdict("") == (False, "fail")


def test_the_headline_excludes_c22_and_reports_it_apart() -> None:
    results = [
        _rec("C1", "answered", True),
        _rec("C22", board._c22_verdict("YES, a black camera")[1], True),
        _rec("C26", "answered", True),
        _rec("C9", "fail", False),
    ]
    summary = board.build_summary(results, _args())

    assert summary["genuine_pass"] == 2, summary  # C1 + C26, never C22
    assert summary["legacy_28_genuine_pass"] == 1, summary  # C1 only
    assert summary["genuine_pass_at_k"] == 2, summary
    assert summary["harness_vision_pass"] == 1
    assert summary["harness_vision_classes"] == ["C22"]
    # `correct` is the historical headline and keeps its historical meaning.
    assert summary["correct"] == 3


def test_a_failed_c22_is_a_plain_fail_and_not_a_harness_pass() -> None:
    results = [_rec("C22", board._c22_verdict("NO")[1], False)]
    summary = board.build_summary(results, _args())
    assert summary["harness_vision_pass"] == 0
    assert summary["harness_vision_classes"] == []
    assert summary["genuine_pass"] == 0
