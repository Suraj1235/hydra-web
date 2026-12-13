"""The off-board suite -- the plan's headline instrument -- carries the same
comparability stamps as the board, and can sample a scenario more than once.

The 2026-08-21 council found the board's number noise-dominated (+/-3; 24% of
cells flip at an unchanged HEAD) and named two reasons a number could not be
compared with another: a driver mismatch alone fabricated ~11 phantom
regressions, and a warm archive passed a guard axis on provably unfixed code.
25ec83d stamped every BOARD row and summary with driver + archive state and
809465d gave the board `--runs`. The off-board suite -- twelve real-world
scenarios, the number the revised plan grades on -- had neither: a row could
not say which driver produced it, and "7/12" was always one sample.

Rows reuse the board's `driver_stamp` / `archive_stamp` and `GIT_SHA` rather
than a second copy; the summary reports pass@1 (attempt 0, the number that is
comparable with every earlier 7/12), the floor (passed every attempt) and at_k
(passed any attempt), and names the unstable scenarios.
"""
from __future__ import annotations

import pathlib
import sys

import pytest

_LIVE = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "live"
if str(_LIVE) not in sys.path:
    sys.path.insert(0, str(_LIVE))

import offboard_suite  # noqa: E402


def _row(sid: str, ok: bool, attempt: int, runs: int, pre_existed: bool = False) -> dict:
    return offboard_suite.build_result_row(
        sid=sid, ok=ok, result={"status": "completed", "trace": [{}] * 3, "browser_launched": False},
        answer="x", wall_s=1.0, expect="e", attempt=attempt, runs=runs,
        archive={"path": f"/tmp/ob_{sid}/archive.db", "pre_existed": pre_existed},
    )


def test_a_row_is_stamped_like_a_board_row():
    row = _row("OB01", True, attempt=0, runs=1)
    assert row["attempt"] == 0 and row["runs"] == 1
    assert row["git_sha"] == offboard_suite.GIT_SHA
    assert set(row["driver"]) == {"provider", "model"}
    assert row["archive"] == {"path": "/tmp/ob_OB01/archive.db", "pre_existed": False}


def test_the_summary_reports_pass_at_1_floor_and_at_k_and_names_the_unstable():
    rows = []
    for a in range(3):
        rows.append(_row("OB01", True, a, 3))            # 3/3
        rows.append(_row("OB02", a == 1, a, 3))          # 1/3, and NOT on attempt 0
        rows.append(_row("OB03", False, a, 3))           # 0/3
        rows.append(_row("OB04", a != 2, a, 3))          # 2/3, passing attempt 0
    s = offboard_suite.build_summary(rows, runs=3)
    assert s["series"] == "offboard"
    assert s["runs"] == 3 and s["scenarios"] == 4
    assert s["passed_first_attempt"] == 2          # OB01, OB04
    assert s["passed_floor"] == 1                  # OB01
    assert s["passed_at_k"] == 3                   # OB01, OB02, OB04
    assert s["unstable"] == ["OB02", "OB04"]
    assert s["per_scenario"]["OB02"] == {"attempts": 3, "passes": 1, "pass_first_attempt": False, "pass_floor": False, "pass_at_k": True}
    assert s["git_sha"] == offboard_suite.GIT_SHA
    assert s["archive_state"] == "cold"
    assert "driver" in s


def test_a_single_run_summary_has_floor_equal_to_pass_at_1():
    rows = [_row("OB01", True, 0, 1), _row("OB02", False, 0, 1)]
    s = offboard_suite.build_summary(rows, runs=1)
    assert s["passed_first_attempt"] == s["passed_floor"] == s["passed_at_k"] == 1
    assert s["unstable"] == []


def test_a_warm_archive_is_stamped_as_such():
    rows = [_row("OB01", True, 0, 1, pre_existed=True), _row("OB02", True, 0, 1)]
    assert offboard_suite.build_summary(rows, runs=1)["archive_state"] == "mixed"


def test_a_row_says_whether_it_failed_on_content_or_on_length():
    """MEASURED 2026-09-02: a run scored 2/12 while 9 of 12 answers were correct
    and 595-812 chars long -- every checker is gated by `terse(a, N)`. The bar
    stays; the row now says which bar fell."""
    import offboard_scenarios as scenarios_mod
    long_but_right = "Florida is the third most populous state. " * 20  # ~860 chars
    checker = lambda a: scenarios_mod.terse(a, 400) and "florida" in (a or "").lower()  # noqa: E731
    assert bool(checker(long_but_right)) is False
    assert offboard_suite.content_correct_ignoring_length(checker, long_but_right) is True
    assert offboard_suite.content_correct_ignoring_length(checker, "Texas is third.") is False
    # the module's terse is restored afterwards
    assert scenarios_mod.terse(long_but_right, 400) is False and scenarios_mod.terse("short", 400) is True


def test_the_summary_counts_content_correct_and_names_length_only_failures():
    rows = [
        _row("OB01", False, 0, 1), _row("OB02", True, 0, 1), _row("OB03", False, 0, 1),
    ]
    rows[0]["content_correct"] = True    # right answer, too long
    rows[1]["content_correct"] = True    # right and terse
    rows[2]["content_correct"] = False   # wrong
    s = offboard_suite.build_summary(rows, runs=1)
    assert s["passed_first_attempt"] == 1
    assert s["content_correct_first_attempt"] == 2
    assert s["failed_on_length_only"] == ["OB01"]


def test_a_row_carries_content_correct_when_measured():
    row = offboard_suite.build_result_row(
        sid="OB05", ok=False, result={"status": "completed", "trace": [{}]}, answer="x", wall_s=1.0,
        expect="e", content_correct=True,
    )
    assert row["content_correct"] is True
    assert _row("OB05", True, 0, 1)["content_correct"] is None


def test_a_spend_limited_driver_makes_the_row_unscored_not_failed():
    """MEASURED 2026-09-02: the claude-code driver hit the operator's spend limit
    mid-suite (114 x 'LLM call failed ... spend limit'); the suite scored the
    starved run 2/12. The board's never-consulted detector cannot see a driver
    that died after one turn; the suite listens to the driver's own log."""
    import logging
    counter = offboard_suite.DriverFailureCounter().attach()
    try:
        log = logging.getLogger("hydra_aci.llm_policy")
        log.warning("llm_policy: LLM call failed (attempt 1/3): claude CLI failed (exit 1): You've hit your individual spend limit")
        log.warning("llm_policy: LLM call failed (attempt 2/3): claude CLI failed (exit 1): You've hit your individual spend limit")
        log.info("llm_policy: LLM signalled done")
    finally:
        counter.detach()
    assert counter.failures == 2 and counter.spend_limited is True
    verdict = offboard_suite.driver_verdict({"status": "completed", "trace": [{}], "completion_tokens": 40}, counter)
    assert verdict == {"absent": True, "failures": 2, "spend_limited": True, "unscored": True}
    # a healthy run with tokens and steps: present
    quiet = offboard_suite.DriverFailureCounter()
    assert offboard_suite.driver_verdict({"status": "completed", "trace": [{}], "completion_tokens": 40}, quiet)["unscored"] is False
    # the board's own rule still applies: zero steps AND zero tokens = never consulted
    assert offboard_suite.driver_verdict({"status": "failed", "trace": [], "completion_tokens": 0, "prompt_tokens": 0}, quiet)["absent"] is True


def test_the_summary_reports_unscored_rows_beside_the_headline_not_inside_it():
    rows = [_row("OB01", True, 0, 1), _row("OB02", False, 0, 1), _row("OB03", False, 0, 1)]
    rows[2]["driver_absent"] = True
    rows[2]["content_correct"] = False
    s = offboard_suite.build_summary(rows, runs=1)
    assert s["unscored_driver_absent"] == ["OB03"]
    assert s["scored_scenarios"] == 2
    assert s["passed_first_attempt"] == 1
    assert "OB03" not in s["failed_on_length_only"]


def test_a_row_carries_the_driver_verdict():
    row = offboard_suite.build_result_row(
        sid="OB08", ok=False, result={"status": "failed", "trace": []}, answer="", wall_s=1.0, expect="e",
        driver_verdict_={"absent": True, "failures": 3, "spend_limited": True, "unscored": True},
    )
    assert row["driver_absent"] is True and row["driver_failures"] == 3 and row["driver_spend_limited"] is True
    assert _row("OB01", True, 0, 1)["driver_absent"] is False


def test_the_cli_takes_runs_and_only():
    ns = offboard_suite.parse_args(["OB01,OB05", "--runs", "3"])
    assert ns.only == {"OB01", "OB05"} and ns.runs == 3
    ns = offboard_suite.parse_args([])
    assert ns.only == set() and ns.runs == 1


def test_runs_below_one_is_a_usage_error():
    with pytest.raises(SystemExit):
        offboard_suite.parse_args(["--runs", "0"])
