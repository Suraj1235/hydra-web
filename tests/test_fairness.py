"""
Task 20 §7.2 fairness spine: fair-contract (identical prompt bytes) +
model-pin enforcement + convenient-n_a audit.

These are pure-function unit tests over synthetic attempt_records /
RunSummary data — no live LLM/browser/reference-app needed. See
benchmarks/harness/runner.py for the implementations under test.
"""
import asyncio
import json

from benchmarks.harness import runner
from benchmarks.harness.metrics import RunSummary, TaskMetrics
from benchmarks.harness.runner import (
    audit_convenient_n_a,
    audit_fair_contract,
    audit_model_pin,
    build_category_gate_report,
    build_live_readiness_report,
    compute_prompt_hash,
)
from benchmarks.harness.tasks import LOCAL_13_TASK_SUITE, T1


# ---------------------------------------------------------------------------
# compute_prompt_hash
# ---------------------------------------------------------------------------


def test_compute_prompt_hash_is_deterministic_and_sensitive_to_bytes():
    h1 = compute_prompt_hash("Go to /products and list them.")
    h2 = compute_prompt_hash("Go to /products and list them.")
    h3 = compute_prompt_hash("Go to /products and list them!")

    assert h1 == h2
    assert h1 != h3
    assert len(h1) == 64  # sha256 hex digest


# ---------------------------------------------------------------------------
# audit_fair_contract
# ---------------------------------------------------------------------------


def test_fair_contract_passes_when_every_adapter_shares_one_prompt_hash():
    shared_hash = compute_prompt_hash("identical prompt bytes")
    records = [
        {"task_id": "T1", "adapter": "hydra", "prompt_hash": shared_hash},
        {"task_id": "T1", "adapter": "browser_use", "prompt_hash": shared_hash},
        {"task_id": "T1", "adapter": "playwright", "prompt_hash": shared_hash},
    ]

    report = audit_fair_contract(records)

    assert report["fair_contract_passed"] is True
    assert report["violations"] == []
    assert report["tasks_checked"] == 1


def test_fair_contract_detects_a_prompt_bytes_mismatch():
    hash_a = compute_prompt_hash("Go to /products and list them.")
    hash_b = compute_prompt_hash("Go to /products-drift and list them.")
    records = [
        {"task_id": "T1", "adapter": "hydra", "prompt_hash": hash_a},
        {"task_id": "T1", "adapter": "browser_use", "prompt_hash": hash_b},
    ]

    report = audit_fair_contract(records)

    assert report["fair_contract_passed"] is False
    assert len(report["violations"]) == 1
    violation = report["violations"][0]
    assert violation["task_id"] == "T1"
    assert violation["distinct_prompt_hashes"] == 2
    assert set(violation["adapters_by_hash"][hash_a]) == {"hydra"}
    assert set(violation["adapters_by_hash"][hash_b]) == {"browser_use"}


def test_fair_contract_ignores_records_without_a_prompt_hash():
    records = [
        {"task_id": "T1", "adapter": "hydra"},
        {"task_id": "T1", "adapter": "browser_use"},
    ]

    report = audit_fair_contract(records)

    assert report["fair_contract_passed"] is True
    assert report["tasks_checked"] == 0


def test_fair_contract_rejects_missing_prompt_evidence_for_llm_driven_live_attempt():
    records = [
        {
            "task_id": "T4",
            "adapter": "hydra",
            "attempt": 2,
            "mode": "live",
            "llm_driven": True,
            "prompt_hash": None,
        }
    ]

    report = audit_fair_contract(records)

    assert report["fair_contract_passed"] is False
    assert report["violations"] == [
        {
            "adapter": "hydra",
            "task_id": "T4",
            "attempt": 2,
            "reason": "missing_prompt_evidence",
        }
    ]


# ---------------------------------------------------------------------------
# audit_model_pin
# ---------------------------------------------------------------------------


def test_model_pin_passes_when_every_llm_adapter_used_the_pinned_model():
    records = [
        {"adapter": "hydra", "task_id": "T4", "attempt": 1, "model_used": "claude-sonnet-4-5"},
        {"adapter": "browser_use", "task_id": "T4", "attempt": 1, "model_used": "claude-sonnet-4-5"},
        {"adapter": "playwright", "task_id": "T1", "attempt": 1},  # no model info -- not LLM-driven
    ]

    report = audit_model_pin(records, "claude-sonnet-4-5")

    assert report["model_pin_passed"] is True
    assert report["violations"] == []


def test_model_pin_detects_a_model_pin_violation():
    records = [
        {"adapter": "hydra", "task_id": "T4", "attempt": 1, "model_used": "claude-sonnet-4-5"},
        {"adapter": "browser_use", "task_id": "T4", "attempt": 1, "model_used": "gpt-4o-mini"},
    ]

    report = audit_model_pin(records, "claude-sonnet-4-5")

    assert report["model_pin_passed"] is False
    assert len(report["violations"]) == 1
    violation = report["violations"][0]
    assert violation["adapter"] == "browser_use"
    assert violation["task_id"] == "T4"
    assert violation["model_used"] == "gpt-4o-mini"
    assert violation["pinned_model"] == "claude-sonnet-4-5"


def test_model_pin_ignores_non_llm_records_without_model_info():
    records = [
        {
            "adapter": "playwright",
            "task_id": "T1",
            "attempt": 1,
            "mode": "live",
            "llm_driven": False,
        }
    ]

    report = audit_model_pin(records, "claude-sonnet-4-5")

    assert report["model_pin_passed"] is True


def test_model_pin_rejects_missing_model_evidence_for_llm_driven_live_attempt():
    records = [
        {
            "adapter": "browser_use",
            "task_id": "T1",
            "attempt": 3,
            "mode": "live",
            "llm_driven": True,
            "model_used": None,
        }
    ]

    report = audit_model_pin(records, "claude-sonnet-4-5")

    assert report["model_pin_passed"] is False
    assert report["violations"] == [
        {
            "adapter": "browser_use",
            "task_id": "T1",
            "attempt": 3,
            "model_used": None,
            "pinned_model": "claude-sonnet-4-5",
            "reason": "missing_model_evidence",
        }
    ]


def test_model_pin_does_not_require_model_evidence_for_dry_run():
    records = [
        {
            "adapter": "browser_use",
            "task_id": "T1",
            "attempt": 1,
            "mode": "dry_run",
            "llm_driven": True,
            "model_used": None,
        }
    ]

    report = audit_model_pin(records, "claude-sonnet-4-5")

    assert report["model_pin_passed"] is True


# ---------------------------------------------------------------------------
# audit_convenient_n_a
# ---------------------------------------------------------------------------


def test_convenient_n_a_flags_an_adapter_that_dodges_a_task_a_peer_completed():
    hydra = RunSummary.start(adapter="hydra", mode="live")
    hydra.tasks.append(TaskMetrics("T1", "list_products", "hydra", True))
    dodger = RunSummary.start(adapter="dodging_adapter", mode="live")
    dodger.tasks.append(TaskMetrics("T1", "list_products", "dodging_adapter", "n_a"))

    report = audit_convenient_n_a([hydra, dodger])

    assert report["convenient_n_a_found"] is True
    assert len(report["flags"]) == 1
    flag = report["flags"][0]
    assert flag["task_id"] == "T1"
    assert flag["adapter"] == "dodging_adapter"
    assert flag["completed_by"] == ["hydra"]


def test_convenient_n_a_records_declared_applicable_from_task_specs():
    hydra = RunSummary.start(adapter="hydra", mode="live")
    hydra.tasks.append(TaskMetrics("T1", "list_products", "hydra", True))
    dodger = RunSummary.start(adapter="browser_use", mode="live")
    dodger.tasks.append(TaskMetrics("T1", "list_products", "browser_use", "n_a"))

    report = audit_convenient_n_a([hydra, dodger], task_specs=[T1])

    flag = report["flags"][0]
    # T1.applicability explicitly names browser_use as capable.
    assert flag["declared_applicable"] is True


def test_convenient_n_a_is_not_flagged_when_no_peer_completed_the_task():
    hydra = RunSummary.start(adapter="hydra", mode="live")
    hydra.tasks.append(TaskMetrics("T6", "trace_replay", "hydra", True))
    playwright = RunSummary.start(adapter="playwright", mode="live")
    playwright.tasks.append(TaskMetrics("T6", "trace_replay", "playwright", "n_a"))
    scrapling = RunSummary.start(adapter="scrapling", mode="live")
    scrapling.tasks.append(TaskMetrics("T6", "trace_replay", "scrapling", "n_a"))

    # Remove hydra so NO adapter completed T6 -- an n_a with no completing
    # peer must not be flagged as "convenient".
    report = audit_convenient_n_a([playwright, scrapling])

    assert report["convenient_n_a_found"] is False
    assert report["flags"] == []


def test_convenient_n_a_is_not_flagged_when_every_adapter_marks_n_a():
    # Sanity: genuinely-inapplicable tasks (all adapters n_a, none completed)
    # never produce a flag regardless of order/count of adapters.
    summaries = []
    for adapter in ("playwright", "scrapling", "crawl4ai"):
        s = RunSummary.start(adapter=adapter, mode="live")
        s.tasks.append(TaskMetrics("T10", "adapter_parity", adapter, "n_a"))
        summaries.append(s)

    report = audit_convenient_n_a(summaries)

    assert report["convenient_n_a_found"] is False


# ---------------------------------------------------------------------------
# build_category_gate_report lanes + paired attempt evidence
# ---------------------------------------------------------------------------


def _live_summary(adapter: str) -> RunSummary:
    return RunSummary.start(adapter=adapter, mode="live")


def _attempt_record(
    adapter: str,
    task_id: str,
    attempt: int,
    success,
) -> dict:
    return {
        "suite_run_id": "suite-1",
        "adapter": adapter,
        "task_id": task_id,
        "attempt": attempt,
        "mode": "live",
        "metrics": {"success": success},
    }


def test_category_gates_use_all_paired_attempts_in_separate_fair_lanes():
    summaries = [
        _live_summary("hydra"),
        _live_summary("browser_use"),
        _live_summary("firecrawl"),
        _live_summary("crawl4ai"),
    ]
    records = []
    for task_id in ("T1", "T2", "T3", "T4"):
        for attempt in (1, 2, 3):
            records.append(_attempt_record("hydra", task_id, attempt, True))
            records.append(_attempt_record("browser_use", task_id, attempt, False))

    # T5 would reverse the agentic result if unrelated tasks leaked into it.
    for attempt in (1, 2, 3):
        records.append(_attempt_record("hydra", "T5", attempt, False))
        records.append(_attempt_record("browser_use", "T5", attempt, True))

    for baseline in ("firecrawl", "crawl4ai"):
        for task_id in ("T11", "T12", "T13"):
            for attempt in (1, 2, 3):
                records.append(_attempt_record("hydra", task_id, attempt, True))
                baseline_success = "n_a" if baseline == "firecrawl" and task_id == "T12" else False
                records.append(_attempt_record(baseline, task_id, attempt, baseline_success))

    report = build_category_gate_report(summaries, attempt_records=records)
    lanes = {lane["lane"]: lane for lane in report["lanes"]}

    agentic = lanes["agentic"]
    assert agentic["classification"] == "category_comparison"
    assert agentic["task_ids"] == ["T1", "T2", "T3", "T4"]
    assert len(agentic["comparisons"]) == 1
    agentic_gate = agentic["comparisons"][0]
    assert agentic_gate["baseline_adapter"] == "browser_use"
    assert agentic_gate["n"] == 12
    assert agentic_gate["paired_samples_by_task"] == {
        "T1": 3,
        "T2": 3,
        "T3": 3,
        "T4": 3,
    }

    extraction = lanes["extraction_crawl"]
    assert extraction["classification"] == "category_comparison"
    comparisons = {item["baseline_adapter"]: item for item in extraction["comparisons"]}
    assert set(comparisons) == {"firecrawl", "crawl4ai"}
    assert comparisons["firecrawl"]["task_ids"] == ["T11", "T13"]
    assert comparisons["firecrawl"]["n"] == 6
    assert comparisons["crawl4ai"]["task_ids"] == ["T11", "T12", "T13"]
    assert comparisons["crawl4ai"]["n"] == 9


def test_runtime_variants_are_labeled_as_non_gating_ablations():
    summaries = [
        _live_summary("hydra"),
        _live_summary("browser_use"),
        _live_summary("firecrawl"),
        _live_summary("playwright"),
        _live_summary("playwright_stealth"),
        _live_summary("lightpanda"),
    ]
    records = []
    for task_id in ("T1", "T2", "T3", "T4"):
        for attempt in (1, 2, 3):
            records.append(_attempt_record("hydra", task_id, attempt, True))
            records.append(_attempt_record("browser_use", task_id, attempt, False))
    for task_id in ("T11", "T12", "T13"):
        for attempt in (1, 2, 3):
            records.append(_attempt_record("hydra", task_id, attempt, True))
            records.append(_attempt_record("firecrawl", task_id, attempt, False))
    for attempt in (1, 2, 3):
        records.append(_attempt_record("playwright", "T1", attempt, False))
        records.append(_attempt_record("playwright_stealth", "T1", attempt, True))
        records.append(_attempt_record("lightpanda", "T1", attempt, False))

    report = build_category_gate_report(summaries, attempt_records=records)
    runtime_lane = next(lane for lane in report["lanes"] if lane["lane"] == "runtime_ablations")

    assert runtime_lane["classification"] == "runtime_ablation"
    assert runtime_lane["counts_toward_category_gate"] is False
    labels = {item["candidate_adapter"]: item["candidate_label"] for item in runtime_lane["comparisons"]}
    assert labels == {
        "playwright_stealth": "Playwright-H5",
        "lightpanda": "Hydra-Lightpanda",
    }
    assert all(item["classification"] == "runtime_ablation" for item in report["ablations"])
    assert all(item not in report["gates"] for item in report["ablations"])


# ---------------------------------------------------------------------------
# build_live_readiness_report wiring
# ---------------------------------------------------------------------------


def test_live_readiness_blocks_on_fair_contract_violation():
    fair_contract_report = {
        "fair_contract_passed": False,
        "violations": [{"task_id": "T1", "distinct_prompt_hashes": 2, "adapters_by_hash": {}}],
    }

    readiness = build_live_readiness_report(
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=LOCAL_13_TASK_SUITE,
        adapters_to_run=["hydra", "browser_use"],
        dry_run=False,
        runs=3,
        summaries=[],
        fair_contract_report=fair_contract_report,
    )

    assert readiness["ready_for_category_leader_live_tests"] is False
    assert readiness["fair_contract_passed"] is False
    assert "fair_contract_violation:T1" in readiness["blockers"]


def test_live_readiness_blocks_on_model_pin_violation():
    model_pin_report = {
        "model_pin_passed": False,
        "violations": [{"adapter": "browser_use", "task_id": "T4"}],
    }

    readiness = build_live_readiness_report(
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=LOCAL_13_TASK_SUITE,
        adapters_to_run=["hydra", "browser_use"],
        dry_run=False,
        runs=3,
        summaries=[],
        model_pin_report=model_pin_report,
    )

    assert readiness["ready_for_category_leader_live_tests"] is False
    assert readiness["model_pin_passed"] is False
    assert "model_pin_violation:browser_use:T4" in readiness["blockers"]


def test_live_readiness_surfaces_convenient_n_a_as_a_warning_not_a_blocker():
    n_a_audit_report = {
        "convenient_n_a_found": True,
        "flags": [{"task_id": "T1", "adapter": "browser_use", "completed_by": ["hydra"]}],
    }

    readiness = build_live_readiness_report(
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=LOCAL_13_TASK_SUITE,
        adapters_to_run=["hydra"],
        dry_run=False,
        runs=3,
        summaries=[],
        n_a_audit_report=n_a_audit_report,
    )

    assert readiness["convenient_n_a_found"] is True
    assert "convenient_n_a:browser_use:T1" in readiness["warnings"]
    assert not any(b.startswith("convenient_n_a") for b in readiness["blockers"])


def test_live_readiness_reports_none_for_fairness_fields_when_not_supplied():
    readiness = build_live_readiness_report(
        requested_suite="local-smoke",
        effective_suite="local-smoke",
        task_specs=[],
        adapters_to_run=["hydra"],
        dry_run=True,
        runs=1,
        summaries=[],
    )

    assert readiness["fair_contract_passed"] is None
    assert readiness["model_pin_passed"] is None
    assert readiness["convenient_n_a_found"] is None


# ---------------------------------------------------------------------------
# End-to-end (dry-run) evidence: prompt_hash / model_used recorded, fairness
# reports present in the payload, and dry-run competitive_evidence unaffected
# by the fairness gates (dry-run is already non-competitive regardless).
# ---------------------------------------------------------------------------


def test_dry_run_payload_does_not_claim_prompt_or_model_dispatch_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra", "browser_use"],
            dry_run=True,
            runs=1,
            suite_name="local-smoke",
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))

    assert payload["fair_contract_report"]["fair_contract_passed"] is True
    assert payload["model_pin_report"]["model_pin_passed"] is True
    assert payload["n_a_audit_report"]["convenient_n_a_found"] is False
    assert payload["competitive_evidence"] is False  # dry-run stays non-competitive

    evidence = payload["evidence_package"]
    evidence_dir = results_dir / evidence["path"]
    attempts = [
        json.loads(line)
        for line in (evidence_dir / "attempts.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert attempts
    for record in attempts:
        assert record["llm_driven"] is False
        assert record["prompt_hash"] is None
        assert record["prompt_hashes"] == []
        assert record["model_used"] is None
    assert payload["fair_contract_report"]["tasks_checked"] == 0


def test_live_attempt_record_hashes_the_prompt_the_adapter_actually_dispatched(tmp_path, monkeypatch):
    from benchmarks.harness import adapters as adapters_module
    from benchmarks.refapp import server as refapp_server

    class FakeReferenceApp:
        def start(self, port):
            return f"http://127.0.0.1:{port}"

        def stop(self):
            return None

    class FakeHydraAdapter:
        name = "hydra"

        def __init__(self):
            self.reset_attempt_evidence()

        def reset_attempt_evidence(self):
            self.last_attempt_llm_driven = False
            self.last_dispatched_prompts = []
            self.last_model_used = None

        async def run_task(self, spec, base_url):
            if spec.task_id == "T4":
                self.last_attempt_llm_driven = True
                self.last_dispatched_prompts = [f"ACTUAL POLICY PROMPT for {base_url}/contact"]
                self.last_model_used = "bench-model"
            return TaskMetrics(spec.task_id, spec.title, self.name, True)

        async def close(self):
            return None

    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(runner, "_bench_reset", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(runner, "_bench_request_log", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(adapters_module, "HydraAdapter", FakeHydraAdapter)
    monkeypatch.setattr(refapp_server, "ReferenceApp", FakeReferenceApp)
    monkeypatch.setenv("BENCH_LLM_MODEL", "bench-model")

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra"],
            dry_run=False,
            runs=1,
            suite_name="local-smoke",
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))
    evidence_dir = results_dir / payload["evidence_package"]["path"]
    attempts = [
        json.loads(line)
        for line in (evidence_dir / "attempts.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    t4 = next(record for record in attempts if record["task_id"] == "T4")
    t5 = next(record for record in attempts if record["task_id"] == "T5")
    actual_prompt = "ACTUAL POLICY PROMPT for http://127.0.0.1:8099/contact"

    assert t4["llm_driven"] is True
    assert t4["prompt_hash"] == compute_prompt_hash(actual_prompt)
    assert t4["prompt_hashes"] == [compute_prompt_hash(actual_prompt)]
    assert t4["prompt_hash"] != compute_prompt_hash(
        next(spec.description for spec in LOCAL_13_TASK_SUITE if spec.task_id == "T4")
    )
    assert t4["model_used"] == "bench-model"
    assert t5["llm_driven"] is False
    assert t5["prompt_hash"] is None
    assert t5["model_used"] is None
