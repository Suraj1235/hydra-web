"""Raw-web is the DEFAULT series; the curated deep links are the historical one.

Eleven of the 29 targets pre-solve the task in the URL (`_RAW_WEB`), so the
curated number measures URL curation rather than capability -- the board scored
10/14 on its own classes while unseen tasks scored 3/12. The flag is therefore
inverted: `--curated` opts back into the historical series, and `raw_web` in
summary.json says which measurement a file holds.

The two series are NOT the same measurement -- their targets differ -- so a
compare path that reads them side by side must REFUSE rather than print a delta.
Same rule for `--max-wall`, which the file already records for the same reason.
"""
from __future__ import annotations

from urllib.parse import urlparse

import pytest

import benchmarks.realsite_board as board


def _args(*argv):
    return board.build_arg_parser().parse_args(["--out", "x", *argv])


def _by_name(tasks):
    return {t.n: t for t in tasks}


def test_the_default_run_is_raw_web():
    args = _args()

    assert args.curated is False
    tasks = _by_name(board.select_tasks(args))
    assert urlparse(tasks["C1"].target).hostname == "github.com"
    assert tasks["C15"].target == "https://en.wikipedia.org/wiki/Wikipedia:Sandbox"
    assert "RAW-WEB" in tasks["C9"].notes


def test_curated_opts_back_into_the_historical_series():
    args = _args("--curated")

    tasks = _by_name(board.select_tasks(args))
    assert tasks["C1"].target.startswith("https://api.github.com")
    assert tasks["C15"].target.endswith("?action=edit")
    assert "RAW-WEB" not in (tasks["C9"].notes or "")


def test_summary_records_which_series_was_run():
    assert board.summary_mode_fields(_args())["raw_web"] is True
    assert board.summary_mode_fields(_args("--curated"))["raw_web"] is False


def test_compare_refuses_across_the_flag():
    old = {"raw_web": False, "genuine_pass": 24}
    new = {"raw_web": True, "genuine_pass": 19}

    with pytest.raises(board.IncomparableBoards) as exc:
        board.compare_summaries(old, new)

    assert "raw_web" in str(exc.value)


def test_compare_refuses_across_a_wall_cap():
    old = {"raw_web": True, "max_wall_applied": 0, "genuine_pass": 24}
    new = {"raw_web": True, "max_wall_applied": 300, "genuine_pass": 21}

    with pytest.raises(board.IncomparableBoards):
        board.compare_summaries(old, new)


def test_compare_reports_the_delta_for_two_comparable_runs():
    driver = "claude-code:claude-fable-5-1"  # a stamp too; comparable means SAME driver
    old = {"raw_web": True, "max_wall_applied": 0, "driver": driver, "genuine_pass": 19, "correct": 21}
    new = {"raw_web": True, "max_wall_applied": 0, "driver": driver, "genuine_pass": 22, "correct": 23}

    delta = board.compare_summaries(old, new)

    assert delta["genuine_pass"] == (19, 22, 3)
    assert delta["correct"] == (21, 23, 2)


def test_the_compare_path_does_not_need_a_board_to_run():
    """`--compare` reads two finished summaries; requiring `--out` (or a driver)
    would push callers back to eyeballing two files side by side."""
    args = board.build_arg_parser().parse_args(["--compare", "a.json", "b.json"])

    assert args.compare == ["a.json", "b.json"]
    assert args.out is None


def test_a_summary_with_no_series_stamp_is_refused():
    """A pre-inversion summary.json predates the field; guessing which series it
    holds is exactly the silent comparison this refusal exists to stop."""
    with pytest.raises(board.IncomparableBoards):
        board.compare_summaries({"genuine_pass": 24}, {"raw_web": True, "genuine_pass": 24})
