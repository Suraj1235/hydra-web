"""Task 0 regression: ``build_live_readiness_report`` recognizes local-14 as
its OWN target suite (not permanently blocked by a hardcoded local-13
equality check), and a local-14 run missing/failing any task never reports
``ready_for_category_leader_live_tests=True``.
"""
from __future__ import annotations

from benchmarks.harness.runner import (
    EXTRACTION_CATEGORY_BASELINES,
    LOCAL_14_TASK_IDS,
    REQUIRED_CATEGORY_BASELINES,
    build_live_readiness_report,
)


class _Metric:
    def __init__(self, passed=True, not_available=False, eligible_for_usability=True,
                 success=True, skipped=False):
        self.passed = passed
        self.not_available = not_available
        self.eligible_for_usability = eligible_for_usability
        self.success = success
        self.skipped = skipped


class _Summary:
    def __init__(self, adapter, tasks):
        self.adapter = adapter
        self.tasks = tasks


def _adapters():
    return ["hydra", REQUIRED_CATEGORY_BASELINES[0], EXTRACTION_CATEGORY_BASELINES[0]]


def test_local14_with_all_tasks_passing_is_recognized_as_its_own_target():
    n = len(LOCAL_14_TASK_IDS)
    task_specs = [object() for _ in range(n)]
    adapters = _adapters()
    summaries = [
        _Summary(name, [_Metric() for _ in range(n)]) for name in adapters
    ]

    report = build_live_readiness_report(
        requested_suite="local-14",
        effective_suite="local-14",
        task_specs=task_specs,
        adapters_to_run=adapters,
        dry_run=False,
        runs=3,
        summaries=summaries,
    )

    assert "local14_not_implemented" not in report["blockers"]
    assert report["target_suite"] == "local-14"
    assert report["target_task_count"] == n
    assert report["implemented_task_count"] == n
    assert report["ready_for_category_leader_live_tests"] is True, report["blockers"]


def test_local14_missing_a_task_never_reports_ready():
    """implemented_count < target_count (e.g. T14 not genuinely implemented
    yet) -- must report the local14_not_implemented blocker and never claim
    readiness."""
    n = len(LOCAL_14_TASK_IDS)
    task_specs = [object() for _ in range(n - 1)]  # one short -- T14 missing
    adapters = _adapters()
    summaries = [
        _Summary(name, [_Metric() for _ in range(n - 1)]) for name in adapters
    ]

    report = build_live_readiness_report(
        requested_suite="local-14",
        effective_suite="local-14",
        task_specs=task_specs,
        adapters_to_run=adapters,
        dry_run=False,
        runs=3,
        summaries=summaries,
    )

    assert "local14_not_implemented" in report["blockers"]
    assert report["ready_for_category_leader_live_tests"] is False


def test_local14_with_a_failing_task_never_reports_ready():
    """All 14 tasks present, but hydra fails one -- must never report ready
    even though the task COUNT is complete."""
    n = len(LOCAL_14_TASK_IDS)
    task_specs = [object() for _ in range(n)]
    adapters = _adapters()
    hydra_tasks = [_Metric() for _ in range(n)]
    hydra_tasks[-1] = _Metric(passed=False, success=False)  # T14 fails
    summaries = [
        _Summary("hydra", hydra_tasks),
        _Summary(REQUIRED_CATEGORY_BASELINES[0], [_Metric() for _ in range(n)]),
        _Summary(EXTRACTION_CATEGORY_BASELINES[0], [_Metric() for _ in range(n)]),
    ]

    report = build_live_readiness_report(
        requested_suite="local-14",
        effective_suite="local-14",
        task_specs=task_specs,
        adapters_to_run=adapters,
        dry_run=False,
        runs=3,
        summaries=summaries,
    )

    assert "local14_not_implemented" not in report["blockers"]
    assert any(b.startswith("adapter_failures:hydra") for b in report["blockers"])
    assert report["ready_for_category_leader_live_tests"] is False


def test_local13_request_is_unaffected_by_the_local14_generalization():
    """Existing local-13 behavior stays byte-identical."""
    from benchmarks.harness.runner import LOCAL_13_TASK_IDS

    n = len(LOCAL_13_TASK_IDS)
    task_specs = [object() for _ in range(n)]
    adapters = _adapters()
    summaries = [
        _Summary(name, [_Metric() for _ in range(n)]) for name in adapters
    ]

    report = build_live_readiness_report(
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=task_specs,
        adapters_to_run=adapters,
        dry_run=False,
        runs=3,
        summaries=summaries,
    )

    assert "local13_not_implemented" not in report["blockers"]
    assert report["target_suite"] == "local-13"
    assert report["target_task_count"] == n
    assert report["missing_local13_tasks"] == []
