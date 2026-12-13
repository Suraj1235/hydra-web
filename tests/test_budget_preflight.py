"""
Task 20 §7.3 budget preflight: per-suite USD ESTIMATE + hard per-run cap.

Every assertion here treats the numbers as plausibility ESTIMATES, never
measured spend — see benchmarks/harness/runner.py's budget-preflight section
and scripts/bench_budget.py (the owner-facing CLI) for the full contract.
"""
import asyncio
import json
import subprocess
import sys

from benchmarks.harness import runner
from benchmarks.harness.runner import (
    BUDGET_SUITE_TASK_COUNTS,
    budget_preflight_report,
    check_budget_exhausted,
    estimate_suite_cost_usd,
)


# ---------------------------------------------------------------------------
# estimate_suite_cost_usd
# ---------------------------------------------------------------------------


def test_estimate_suite_cost_scales_with_task_count_runs_and_price():
    baseline = estimate_suite_cost_usd("fixtures-50", runs=1)
    more_runs = estimate_suite_cost_usd("fixtures-50", runs=3)
    pricier = estimate_suite_cost_usd(
        "fixtures-50", runs=1, price_per_million_tokens_usd=baseline.price_per_million_tokens_usd * 2,
    )

    assert baseline.task_count == 50
    assert baseline.estimated_usd > 0
    assert more_runs.estimated_usd == round(baseline.estimated_usd * 3, 2)
    assert pricier.estimated_usd == round(baseline.estimated_usd * 2, 2)


def test_estimate_suite_cost_documents_the_4x_and_10x_ratios():
    fixtures = estimate_suite_cost_usd("fixtures-50", runs=1)
    public = estimate_suite_cost_usd("public-200", runs=1)
    validation = estimate_suite_cost_usd("validation-500", runs=1)

    assert BUDGET_SUITE_TASK_COUNTS["fixtures-50"] == 50
    assert BUDGET_SUITE_TASK_COUNTS["public-200"] == 200
    assert BUDGET_SUITE_TASK_COUNTS["validation-500"] == 500
    assert public.estimated_usd == round(fixtures.estimated_usd * 4, 2)
    assert validation.estimated_usd == round(fixtures.estimated_usd * 10, 2)


def test_estimate_suite_cost_accepts_an_explicit_task_count_override():
    estimate = estimate_suite_cost_usd("fixtures-50", runs=1, task_count=13)

    assert estimate.task_count == 13


def test_estimate_suite_cost_rejects_unknown_suite_without_explicit_count():
    try:
        estimate_suite_cost_usd("mystery-suite", runs=1)
        raised = False
    except ValueError:
        raised = True

    assert raised is True


def test_estimate_to_dict_is_labeled_as_an_estimate():
    estimate = estimate_suite_cost_usd("fixtures-50", runs=1)

    payload = estimate.to_dict()

    assert payload["label"] == "ESTIMATE (not measured spend)"
    assert payload["suite"] == "fixtures-50"


# ---------------------------------------------------------------------------
# budget_preflight_report
# ---------------------------------------------------------------------------


def test_budget_preflight_report_prints_a_plausible_estimate_for_every_suite():
    report = budget_preflight_report(runs=1)

    assert set(report["suites"]) == {"fixtures-50", "public-200", "validation-500"}
    assert "ESTIMATE" in report["label"]
    for suite_name, suite_estimate in report["suites"].items():
        assert suite_estimate["estimated_usd"] >= 0
        assert suite_estimate["suite"] == suite_name


# ---------------------------------------------------------------------------
# check_budget_exhausted
# ---------------------------------------------------------------------------


def test_check_budget_exhausted_triggers_at_the_cap():
    within = check_budget_exhausted(9.99, hard_cap_usd=10.0)
    at_cap = check_budget_exhausted(10.0, hard_cap_usd=10.0)
    over_cap = check_budget_exhausted(10.01, hard_cap_usd=10.0)

    assert within["status"] == "within_budget"
    assert at_cap["status"] == "within_budget"  # inclusive cap: exactly at cap is not exhausted
    assert over_cap["status"] == "budget_exhausted"
    assert over_cap["over_by_usd"] == 0.01


def test_check_budget_exhausted_reports_zero_overage_when_within_budget():
    gate = check_budget_exhausted(5.0, hard_cap_usd=10.0)

    assert gate["over_by_usd"] == 0.0


# ---------------------------------------------------------------------------
# runner.run() budget-preflight wiring: aborts BEFORE any live call
# ---------------------------------------------------------------------------


def test_run_aborts_with_budget_exhausted_status_before_any_live_call(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra"],
            dry_run=False,
            runs=3,
            suite_name="local-13",
            budget_hard_cap_usd=0.0001,  # implausibly tiny -- always exceeded
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))
    report = (results_dir / "REPORT.md").read_text(encoding="utf-8")

    assert payload["status"] == "budget_exhausted"
    assert payload["competitive_evidence"] is False
    assert payload["budget_gate"]["status"] == "budget_exhausted"
    assert payload["budget_estimate"]["estimated_usd"] > 0.0001
    assert "runs" not in payload  # no adapter ever ran
    assert "BUDGET EXHAUSTED" in report


def test_run_proceeds_normally_when_budget_hard_cap_is_not_exceeded(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra"],
            dry_run=True,  # dry-run never checked against the cap
            runs=1,
            suite_name="local-smoke",
            budget_hard_cap_usd=0.0001,
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))

    assert payload.get("status") != "budget_exhausted"
    assert "runs" in payload
    assert len(payload["runs"]) == 1


def test_run_with_a_generous_hard_cap_is_not_exhausted(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra"],
            dry_run=True,
            runs=1,
            suite_name="local-smoke",
            budget_hard_cap_usd=1_000_000.0,
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))

    assert payload.get("status") != "budget_exhausted"


# ---------------------------------------------------------------------------
# scripts/bench_budget.py CLI
# ---------------------------------------------------------------------------


def test_bench_budget_cli_prints_full_table_and_exits_zero():
    result = subprocess.run(
        [sys.executable, "-m", "scripts.bench_budget"],
        cwd=".",
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "ESTIMATE ONLY" in result.stdout
    assert "fixtures-50" in result.stdout
    assert "public-200" in result.stdout
    assert "validation-500" in result.stdout


def test_bench_budget_cli_exits_nonzero_when_suite_exceeds_hard_cap():
    result = subprocess.run(
        [
            sys.executable, "-m", "scripts.bench_budget",
            "--suite", "validation-500",
            "--hard-cap-usd", "0.0001",
        ],
        cwd=".",
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1
    assert "BUDGET EXHAUSTED" in result.stdout


def test_bench_budget_cli_exits_zero_when_suite_is_within_hard_cap():
    result = subprocess.run(
        [
            sys.executable, "-m", "scripts.bench_budget",
            "--suite", "fixtures-50",
            "--hard-cap-usd", "1000000",
        ],
        cwd=".",
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "within_budget" in result.stdout
