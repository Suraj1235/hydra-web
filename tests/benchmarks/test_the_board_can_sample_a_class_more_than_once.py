"""A board that samples each class ONCE cannot tell capability from variance.

MEASURED across four boards, all raw-web, all claude-code driver:

    C2    dump_grep / answered / fail / answered      (4 samples, 3 outcomes)
    C24   fail 22 / fail 17 / fail 22 / pass 17       and board 20 called it
                                                      "the sixth distinct outcome"
    C17d  pass 8 steps / fail 4 steps / fail 2 steps  (board 20 saw the 2-step fail;
                                                       a re-run at the SAME commit
                                                       passed with reached_confirm=True)

Three of 29 classes flip between samples at an unchanged HEAD. The board scores
every class from a single run -- `A board runs C14 once` is written into the
file at :1129 -- so a flip reads as a regression and gets attributed to code.
Two boards' worth of analysis has been spent on exactly that mistake.

The O3 harness already solved this: it runs each task k times and reports
pass@1 alongside pass@k. The board has no such notion. This adds one.

TWO PROPERTIES ARE LOAD-BEARING:

1. **`genuine_pass` keeps meaning pass@1.** Every historical board is a k=1
   sample and `genuine_pass` is the number quoted across the whole series, so
   the canonical record stays the FIRST attempt whatever k is. The DEFAULT k,
   however, is now 3 (council 2026-08-21: the noise floor is +/-3 and 24% of
   (sha, class) cells flip at UNCHANGED code, so a k=1 board cannot tell
   capability from variance and every single-run attribution was unsound). The
   spread is reported BESIDE pass@1 -- `genuine_pass_floor` (genuine on every
   sample) up to `genuine_pass_at_k` (genuine on any), and `class_spread` per
   class -- never in place of it. `--runs 1` is the escape hatch for a run that
   must be comparable with the historical k=1 files.
2. **`runs` must be a comparability stamp.** `compare_summaries` already
   REFUSES to diff a raw-web board against a curated one; a k=3 board against a
   k=1 board is the same category of false comparison.

`runs` is normalised to 1 when absent, and that asymmetry with `raw_web` is
deliberate: `raw_web`'s default INVERTED in 5993c13, so an old file's value is
genuinely unknowable and must be refused. No board could ever have sampled a
class more than once before this flag existed, so absence here means 1 -- a
fact, not a guess. Refusing on it would break every comparison against the
existing series for no truth gained.
"""

from __future__ import annotations

import pytest

from benchmarks.realsite_board import (
    _COMPARABILITY_STAMPS,
    IncomparableBoards,
    build_arg_parser,
    compare_summaries,
    summary_mode_fields,
)


def _args(argv):
    return build_arg_parser().parse_args(argv)


def test_runs_defaults_to_three_because_one_sample_cannot_see_variance() -> None:
    """24% of (sha, class) cells flip at unchanged code; k=1 is not a measurement."""
    assert _args([]).runs == 3


def test_runs_one_is_the_escape_hatch_for_the_historical_series() -> None:
    assert _args(["--runs", "1"]).runs == 1


def test_runs_is_settable() -> None:
    assert _args(["--runs", "3"]).runs == 3


def test_the_summary_stamps_how_many_times_each_class_was_sampled() -> None:
    assert summary_mode_fields(_args(["--runs", "1"]))["runs"] == 1
    assert summary_mode_fields(_args([]))["runs"] == 3


def test_runs_is_a_comparability_stamp() -> None:
    assert "runs" in _COMPARABILITY_STAMPS


def _summary(**over):
    # `driver` is a comparability stamp too (a mismatch fabricated ~11 phantom
    # regressions); two summaries with no driver are refused, so the fixture
    # carries one.
    base = {"raw_web": True, "max_wall_applied": 0, "runs": 1,
            "driver": "claude-code:claude-fable-5-1", "genuine_pass": 22}
    base.update(over)
    return base


def test_a_three_sample_board_is_not_diffed_against_a_one_sample_board() -> None:
    with pytest.raises(IncomparableBoards):
        compare_summaries(_summary(runs=1), _summary(runs=3))


def test_a_missing_runs_field_means_one_not_refusal() -> None:
    """Every board predating the flag sampled once. That is a fact, so the
    existing series stays comparable -- unlike `raw_web`, whose default
    inverted and whose absence really is unknowable."""
    old = _summary()
    del old["runs"]
    result = compare_summaries(old, _summary(runs=1))
    assert result is not None


def test_the_raw_web_refusal_is_untouched() -> None:
    """THE BOUND: this change must not soften the stamp that already works."""
    with pytest.raises(IncomparableBoards):
        compare_summaries(_summary(raw_web=True), _summary(raw_web=False))
    missing = _summary()
    del missing["raw_web"]
    with pytest.raises(IncomparableBoards):
        compare_summaries(missing, _summary())


# ---------------------------------------------------------------------------
# folding k samples into one record
# ---------------------------------------------------------------------------

from benchmarks.realsite_board import aggregate_attempts  # noqa: E402


def _rec(kind, correct, steps=1):
    return {"pass_kind": kind, "correct": correct, "steps": steps, "wall_s": 1.0}


def test_one_attempt_is_returned_unchanged() -> None:
    """k=1 is every historical board; the record must not grow new shape."""
    out = aggregate_attempts([_rec("answered", True)])
    assert out["pass_kind"] == "answered"
    assert "attempts" not in out
    assert "genuine_at_k" not in out


def test_the_first_attempt_stays_canonical() -> None:
    """THE BOUND: `genuine_pass` must keep meaning pass@1 or the whole series
    of historical numbers silently changes meaning."""
    out = aggregate_attempts([_rec("fail", False, steps=2), _rec("answered", True, steps=8)])
    assert out["pass_kind"] == "fail"
    assert out["correct"] is False


def test_a_class_that_passed_on_a_later_sample_is_recorded_as_such() -> None:
    out = aggregate_attempts([_rec("fail", False), _rec("answered", True)])
    assert out["genuine_at_k"] is True
    assert out["genuine_count"] == 1
    assert len(out["attempts"]) == 2


def test_a_class_that_disagrees_with_itself_is_named_unstable() -> None:
    """C2, C24 and C17d all do this at an unchanged HEAD."""
    out = aggregate_attempts([_rec("answered", True), _rec("fail", False), _rec("fail", False)])
    assert out["unstable"] is True
    assert out["genuine_count"] == 1


def test_a_consistent_class_is_not_flagged_unstable() -> None:
    for kind, correct in (("answered", True), ("fail", False)):
        out = aggregate_attempts([_rec(kind, correct)] * 3)
        assert out["unstable"] is False


def test_dump_grep_is_not_a_genuine_pass_at_k() -> None:
    """`correct` alone is the old instrument's mistake -- a dump that greps
    right is not a capability."""
    out = aggregate_attempts([_rec("dump_grep", True), _rec("dump_grep", True)])
    assert out["genuine_at_k"] is False


def test_no_attempts_is_an_error_not_a_silent_pass() -> None:
    with pytest.raises(ValueError):
        aggregate_attempts([])


# ---------------------------------------------------------------------------
# pass@1 with its spread, in summary.json
# ---------------------------------------------------------------------------

from benchmarks.realsite_board import build_summary  # noqa: E402


def _board_rec(n, *kinds):
    """A class sampled len(kinds) times, folded the way `main` folds it."""
    attempts = [{**_rec(k, k == "answered"), "n": n, "driver": None, "archive": None}
                for k in kinds]
    return aggregate_attempts(attempts)


def test_the_summary_reports_pass_at_1_with_its_floor_and_ceiling() -> None:
    results = [
        _board_rec("C1", "answered", "answered", "answered"),   # stable pass
        _board_rec("C2", "answered", "fail", "dump_grep"),      # passed first, flips
        _board_rec("C3", "fail", "answered", "fail"),           # failed first, flips
        _board_rec("C4", "fail", "fail", "fail"),               # stable fail
    ]
    s = build_summary(results, _args(["--runs", "3"]))
    assert s["genuine_pass"] == 2            # pass@1: C1, C2 -- the first attempt
    assert s["pass_at_1"] == s["genuine_pass"]
    assert s["genuine_pass_floor"] == 1      # genuine on EVERY sample: C1
    assert s["genuine_pass_at_k"] == 3       # genuine on ANY sample: C1, C2, C3
    assert s["unstable_classes"] == ["C2", "C3"]
    assert s["class_spread"] == {"C1": [3, 3], "C2": [1, 3], "C3": [1, 3], "C4": [0, 3]}


def test_a_one_sample_board_reads_exactly_as_before() -> None:
    """k=1: floor == pass@1 == at_k and the spread is trivially 1/1 or 0/1."""
    results = [_board_rec("C1", "answered"), _board_rec("C2", "fail")]
    s = build_summary(results, _args(["--runs", "1"]))
    assert s["genuine_pass"] == s["pass_at_1"] == s["genuine_pass_floor"] == s["genuine_pass_at_k"] == 1
    assert s["class_spread"] == {"C1": [1, 1], "C2": [0, 1]}
