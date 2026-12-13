import asyncio
import json
import os
import socket
import subprocess
import sys
import types
import urllib.request
from contextlib import asynccontextmanager

from benchmarks.harness.metrics import (
    RunSummary,
    TaskMetrics,
    build_usability_comparison,
)
from benchmarks.harness import runner
from benchmarks.harness.runner import Result
from benchmarks.harness.runner import _summarize_attempts


def test_summarize_attempts_reports_standard_pass_at_k():
    attempts = [
        TaskMetrics("T1", "task", "hydra", False, notes="first failed"),
        TaskMetrics("T1", "task", "hydra", True, notes="second passed"),
        TaskMetrics("T1", "task", "hydra", False, notes="third failed"),
    ]

    metrics = _summarize_attempts(attempts)

    assert metrics.success is False
    assert "pass@1=0" in metrics.notes
    assert "pass@3=1" in metrics.notes
    assert "pass^3" not in metrics.notes


def test_dry_run_summary_is_explicitly_non_competitive():
    summary = RunSummary.start(adapter="hydra", mode="dry_run")
    summary.tasks.append(TaskMetrics("T1", "task", "hydra", True))

    payload = summary.to_dict()
    markdown = summary.to_markdown()

    assert payload["mode"] == "dry_run"
    assert payload["competitive_evidence"] is False
    assert "DRY RUN" in markdown
    assert "**Competitive evidence:** No" in markdown
    assert "not competitive evidence" in markdown


def test_live_summary_is_marked_as_competitive_evidence():
    summary = RunSummary.start(adapter="hydra", mode="live")

    payload = summary.to_dict()
    markdown = summary.to_markdown()

    assert payload["competitive_evidence"] is True
    assert "**Competitive evidence:** Yes" in markdown


def test_run_summary_reports_ai_usable_and_no_browser_coverage():
    summary = RunSummary.start(adapter="hydra", mode="live")
    summary.tasks.extend([
        TaskMetrics("T1", "api", "hydra", True, browser_launched=False),
        TaskMetrics("T2", "dom", "hydra", True, browser_launched=True),
        TaskMetrics("T3", "failed", "hydra", False, browser_launched=True),
        TaskMetrics("T4", "skipped", "hydra", "skipped_no_llm", browser_launched=False),
        TaskMetrics("T5", "missing", "hydra", "not_available", browser_launched=None),
    ])

    payload = summary.to_dict()
    markdown = summary.to_markdown()

    coverage = payload["web_usability"]
    assert coverage["eligible_tasks"] == 3
    assert coverage["ai_usable_tasks"] == 2
    assert coverage["ai_usable_rate"] == 0.667
    assert coverage["no_browser_usable_tasks"] == 1
    assert coverage["no_browser_usable_rate"] == 0.333
    assert coverage["browser_required_success_tasks"] == 1
    assert "**AI-usable coverage:** 2/3 (66.7%)" in markdown
    assert "**No-browser usable coverage:** 1/3 (33.3%)" in markdown


def test_hydra_run_summary_publishes_verifier_coverage():
    summary = RunSummary.start(adapter="hydra", mode="live")

    payload = summary.to_dict()
    markdown = summary.to_markdown()

    coverage = payload["verifier_coverage"]
    assert coverage["coverage_ratio"] >= 0.9
    assert coverage["meets_target"] is True
    assert "browser_action.unannotated" in coverage["uncovered_operations"]
    assert "**Verifier coverage:**" in markdown
    assert "uncovered: browser_action.unannotated" in markdown


def test_run_summary_treats_n_a_as_inapplicable_not_failure():
    summary = RunSummary.start(adapter="playwright", mode="live")
    summary.tasks.extend([
        TaskMetrics("T1", "passed", "playwright", True, browser_launched=True),
        TaskMetrics("T2", "failed", "playwright", False, browser_launched=True),
        TaskMetrics("T6", "hydra-only", "playwright", "n_a", browser_launched=True),
        TaskMetrics("T7", "missing", "playwright", "not_available", browser_launched=False),
        TaskMetrics("T8", "skipped", "playwright", "skipped_no_llm", browser_launched=False),
    ])

    payload = summary.to_dict()

    assert payload["pass_count"] == 1
    assert payload["fail_count"] == 1
    assert payload["skip_count"] == 1
    assert payload["web_usability"]["eligible_tasks"] == 2
    assert payload["web_usability"]["ai_usable_rate"] == 0.5


def test_usability_comparison_reports_hydra_lift_against_baseline():
    hydra = RunSummary.start(adapter="hydra", mode="live")
    hydra.tasks.extend([
        TaskMetrics("T1", "api", "hydra", True, browser_launched=False),
        TaskMetrics("T2", "dom", "hydra", True, browser_launched=True),
        TaskMetrics("T3", "failed", "hydra", False, browser_launched=True),
    ])
    baseline = RunSummary.start(adapter="browser_use", mode="live")
    baseline.tasks.extend([
        TaskMetrics("T1", "api", "browser_use", True, browser_launched=True),
        TaskMetrics("T2", "dom", "browser_use", False, browser_launched=True),
        TaskMetrics("T3", "failed", "browser_use", False, browser_launched=True),
    ])

    comparison = build_usability_comparison(
        [hydra, baseline],
        candidate_adapter="hydra",
        baseline_adapter="browser_use",
    )

    assert comparison["candidate_adapter"] == "hydra"
    assert comparison["baseline_adapter"] == "browser_use"
    assert comparison["candidate_ai_usable_rate"] == 0.667
    assert comparison["baseline_ai_usable_rate"] == 0.333
    assert comparison["lift_percentage_points"] == 33.3
    assert comparison["relative_lift"] == 2.0
    assert comparison["competitive_evidence"] is True


def test_usability_comparison_is_non_competitive_for_dry_run():
    hydra = RunSummary.start(adapter="hydra", mode="dry_run")
    hydra.tasks.append(TaskMetrics("T1", "api", "hydra", True, browser_launched=False))
    baseline = RunSummary.start(adapter="browser_use", mode="dry_run")
    baseline.tasks.append(TaskMetrics("T1", "api", "browser_use", False, browser_launched=True))

    comparison = build_usability_comparison([hydra, baseline])

    assert comparison["competitive_evidence"] is False
    assert comparison["notes"] == "dry_run_or_non_live_summary"


def test_dry_run_payload_is_machine_readable_non_competitive(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra"],
            dry_run=True,
            runs=3,
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))
    report = (results_dir / "REPORT.md").read_text(encoding="utf-8")

    assert payload["dry_run"] is True
    assert payload["competitive_evidence"] is False
    assert all(run["competitive_evidence"] is False for run in payload["runs"])
    assert payload["usability_comparison"]["competitive_evidence"] is False
    assert "DRY RUN - NOT COMPETITIVE" in report
    assert "**Competitive evidence:** No" in report
    assert payload["live_readiness"]["ready_for_category_leader_live_tests"] is False
    assert "dry_run_not_competitive" in payload["live_readiness"]["blockers"]
    assert "local13_not_implemented" in payload["live_readiness"]["blockers"]
    assert len(payload["runs"][0]["tasks"]) == 5


def test_run_writes_audit_evidence_package_without_secret_values(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-benchmark-value")
    monkeypatch.setenv("BENCH_LLM_MODEL", "test-model")
    monkeypatch.setenv("BENCH_LLM_TEMPERATURE", "0.2")

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra"],
            dry_run=True,
            runs=1,
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))
    evidence = payload["evidence_package"]
    evidence_dir = results_dir / evidence["path"]

    assert payload["suite_run_id"]
    assert evidence["complete"] is True
    assert evidence["competitive_evidence"] is False
    assert evidence_dir.is_dir()
    for name in (
        "summary.json",
        "attempts.jsonl",
        "environment.json",
        "llm-config.txt",
        "pip-freeze.txt",
    ):
        assert name in evidence["files"]
        assert (evidence_dir / name).exists()

    attempts = (evidence_dir / "attempts.jsonl").read_text(encoding="utf-8")
    llm_config = (evidence_dir / "llm-config.txt").read_text(encoding="utf-8")
    environment = (evidence_dir / "environment.json").read_text(encoding="utf-8")
    combined = attempts + llm_config + environment
    assert "sk-secret-benchmark-value" not in combined
    assert "OPENAI_API_KEY=SET" in llm_config
    assert "BENCH_LLM_MODEL=test-model" in llm_config
    assert "BENCH_LLM_TEMPERATURE=0.2" in llm_config


def test_requested_local13_suite_uses_thirteen_task_specs(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["hydra", "browser_use", "playwright_stealth", "crawl4ai", "lightpanda"],
            dry_run=True,
            runs=3,
            suite_name="local-13",
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))
    readiness = payload["live_readiness"]

    assert payload["requested_suite"] == "local-13"
    assert payload["effective_suite"] == "local-13"
    assert readiness["requested_suite"] == "local-13"
    assert readiness["effective_suite"] == "local-13"
    assert readiness["target_task_count"] == 13
    assert readiness["implemented_task_count"] == 13
    assert readiness["ready_for_category_leader_live_tests"] is False
    assert "local13_not_implemented" not in readiness["blockers"]
    assert readiness["missing_local13_tasks"] == []
    assert len(payload["runs"][0]["tasks"]) == 13
    assert all(run["pass_count"] == 13 for run in payload["runs"])


def test_local13_task_registry_has_smoke_subset_and_target_tasks():
    from benchmarks.harness.tasks import LOCAL_13_TASK_SUITE, SMOKE_TASK_SUITE

    assert [task.task_id for task in SMOKE_TASK_SUITE] == ["T1", "T2", "T3", "T4", "T5"]
    assert len(LOCAL_13_TASK_SUITE) == 13
    assert [task.task_id for task in LOCAL_13_TASK_SUITE[:5]] == ["T1", "T2", "T3", "T4", "T5"]
    assert [task.task_id for task in LOCAL_13_TASK_SUITE[-3:]] == ["T11", "T12", "T13"]


def test_live_readiness_requires_hydra_and_category_baselines():
    from benchmarks.harness.tasks import TASK_SUITE

    readiness = runner.build_live_readiness_report(
        requested_suite="local-smoke",
        effective_suite="local-smoke",
        task_specs=TASK_SUITE,
        adapters_to_run=["hydra"],
        dry_run=False,
        runs=3,
        summaries=[],
    )

    assert readiness["ready_for_category_leader_live_tests"] is False
    assert "missing_required_baseline:browser_use" in readiness["blockers"]
    assert "missing_category_baseline:extraction_crawl" in readiness["blockers"]


def test_runtime_ablation_does_not_satisfy_extraction_category_baseline():
    from benchmarks.harness.tasks import LOCAL_13_TASK_SUITE

    readiness = runner.build_live_readiness_report(
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=LOCAL_13_TASK_SUITE,
        adapters_to_run=["hydra", "browser_use", "playwright_stealth", "lightpanda"],
        dry_run=False,
        runs=3,
        summaries=[],
    )

    assert "missing_category_baseline:extraction_crawl" in readiness["blockers"]
    assert readiness["extraction_category_baselines"] == ["firecrawl", "crawl4ai"]


def test_live_readiness_blocks_adapter_task_failures():
    from benchmarks.harness.metrics import RunSummary, TaskMetrics
    from benchmarks.harness.tasks import LOCAL_13_TASK_SUITE

    hydra = RunSummary.start(adapter="hydra", mode="live")
    hydra.tasks.append(TaskMetrics("T1", "ok", "hydra", True))
    browser_use = RunSummary.start(adapter="browser_use", mode="live")
    browser_use.tasks.append(TaskMetrics("T1", "failed", "browser_use", False))
    playwright = RunSummary.start(adapter="playwright_stealth", mode="live")
    playwright.tasks.append(TaskMetrics("T1", "ok", "playwright_stealth", True))

    readiness = runner.build_live_readiness_report(
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=LOCAL_13_TASK_SUITE,
        adapters_to_run=["hydra", "browser_use", "playwright_stealth"],
        dry_run=False,
        runs=3,
        summaries=[hydra, browser_use, playwright],
    )

    assert readiness["ready_for_category_leader_live_tests"] is False
    assert "adapter_failures:browser_use" in readiness["blockers"]


def test_dry_run_registers_firecrawl_and_lightpanda_adapters(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["firecrawl", "lightpanda"],
            dry_run=True,
            runs=1,
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))

    assert [run["adapter"] for run in payload["runs"]] == ["firecrawl", "lightpanda"]
    assert all(run["mode"] == "dry_run" for run in payload["runs"])
    assert all(run["competitive_evidence"] is False for run in payload["runs"])


def test_dry_run_registers_playwright_baseline_adapters(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["playwright", "playwright_stealth"],
            dry_run=True,
            runs=1,
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))

    assert [run["adapter"] for run in payload["runs"]] == ["playwright", "playwright_stealth"]
    assert all(run["mode"] == "dry_run" for run in payload["runs"])
    assert all(run["competitive_evidence"] is False for run in payload["runs"])


def test_dry_run_registers_crawl4ai_and_scrapling_adapters(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS_DIR", tmp_path)

    results_dir = asyncio.run(
        runner.run(
            adapters_to_run=["crawl4ai", "scrapling"],
            dry_run=True,
            runs=1,
        )
    )

    payload = json.loads((results_dir / "latest.json").read_text(encoding="utf-8"))

    assert [run["adapter"] for run in payload["runs"]] == ["crawl4ai", "scrapling"]
    assert all(run["mode"] == "dry_run" for run in payload["runs"])
    assert all(run["competitive_evidence"] is False for run in payload["runs"])


def test_browser_use_adapter_accepts_browser_use_api_key(monkeypatch):
    from benchmarks.harness.adapters import BrowserUseAdapter

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("HYDRA_LLM_API_KEY", raising=False)
    monkeypatch.setenv("BROWSER_USE_API_KEY", "bu_test")
    module = types.ModuleType("browser_use")
    module.Agent = type("FakeAgent", (), {})
    monkeypatch.setitem(sys.modules, "browser_use", module)

    adapter = BrowserUseAdapter()

    assert adapter._check_available() is True


def test_browser_use_adapter_reports_missing_package_reason(monkeypatch):
    from benchmarks.harness.adapters import BrowserUseAdapter
    from benchmarks.harness.tasks import T1

    monkeypatch.delenv("BROWSER_USE_API_KEY", raising=False)
    adapter = BrowserUseAdapter()

    def missing_agent():
        raise ImportError("missing browser_use")

    monkeypatch.setattr(adapter, "_import_agent_class", missing_agent)

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success == "not_available"
    assert "browser_use package/Agent import unavailable" in metrics.notes


def test_browser_use_adapter_reports_missing_llm_key_reason(monkeypatch):
    from benchmarks.harness.adapters import BrowserUseAdapter
    from benchmarks.harness.tasks import T1

    for key in ("BROWSER_USE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    adapter = BrowserUseAdapter()
    monkeypatch.setattr(adapter, "_import_agent_class", lambda: (object, "fake.Agent"))

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success == "not_available"
    assert "no LLM key configured" in metrics.notes


def test_browser_use_adapter_prefers_chatbrowseruse(monkeypatch):
    from benchmarks.harness.adapters import BrowserUseAdapter

    class FakeChatBrowserUse:
        def __init__(self):
            self.model = "browser-use-cloud"

    module = types.ModuleType("browser_use")
    module.ChatBrowserUse = FakeChatBrowserUse
    monkeypatch.setitem(sys.modules, "browser_use", module)
    monkeypatch.setenv("BROWSER_USE_API_KEY", "bu_test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("HYDRA_LLM_API_KEY", raising=False)

    llm, name = BrowserUseAdapter._make_llm()

    assert isinstance(llm, FakeChatBrowserUse)
    assert name == "browser_use.ChatBrowserUse"


def test_browser_use_adapter_runs_beta_agent_without_max_steps(monkeypatch):
    from benchmarks.harness.adapters import BrowserUseAdapter
    from benchmarks.harness.tasks import T1

    calls = []

    class FakeHistory:
        def final_result(self):
            return "Widget A Gadget B Doohickey C Thingamajig D Whatchamacallit E"

    class FakeAgent:
        def __init__(self, task, llm):
            calls.append(("init", task, llm))

        async def run(self):
            calls.append(("run",))
            return FakeHistory()

    root_module = types.ModuleType("browser_use")
    beta_module = types.ModuleType("browser_use.beta")
    beta_module.Agent = FakeAgent
    monkeypatch.setitem(sys.modules, "browser_use", root_module)
    monkeypatch.setitem(sys.modules, "browser_use.beta", beta_module)

    adapter = BrowserUseAdapter()
    fake_llm = types.SimpleNamespace(model="browser-use-cloud")
    monkeypatch.setattr(adapter, "_check_available", lambda: True)
    monkeypatch.setattr(adapter, "_make_llm", lambda: (fake_llm, "fake-llm"))

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert metrics.browser_launched is True
    assert calls[0][0] == "init"
    assert calls[1] == ("run",)
    assert "fake-llm" in metrics.notes
    assert adapter.last_attempt_llm_driven is True
    assert adapter.last_dispatched_prompts == [
        "Go to http://127.0.0.1:8099 and list the names of all products shown on the site."
    ]
    assert adapter.last_model_used == "browser-use-cloud"


def test_crawl4ai_adapter_returns_not_available_without_dependency(monkeypatch):
    from benchmarks.harness.adapters import Crawl4AIAdapter
    from benchmarks.harness.tasks import T1

    adapter = Crawl4AIAdapter()

    def missing():
        raise ImportError("missing crawl4ai")

    monkeypatch.setattr(adapter, "_import_crawl4ai", missing)

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.adapter == "crawl4ai"
    assert metrics.success == "not_available"
    assert metrics.browser_launched is False
    assert "crawl4ai" in metrics.notes


def test_crawl4ai_adapter_scores_markdown_response(monkeypatch):
    from benchmarks.harness.adapters import Crawl4AIAdapter
    from benchmarks.harness.tasks import T1

    calls = []

    class FakeCrawler:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def arun(self, url):
            calls.append(url)
            return type(
                "FakeCrawlResult",
                (),
                {
                    "markdown": "Widget A $9.99 Gadget B Doohickey C Thingamajig D Whatchamacallit E",
                    "html": "",
                    "links": {},
                },
            )()

    adapter = Crawl4AIAdapter()
    monkeypatch.setattr(adapter, "_import_crawl4ai", lambda: type("Crawl4AIModule", (), {"AsyncWebCrawler": FakeCrawler}))

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert metrics.browser_launched is True
    assert calls == ["http://127.0.0.1:8099/products"]


def test_crawl4ai_adapter_handles_local13_applicable_tasks(monkeypatch):
    from benchmarks.harness.adapters import Crawl4AIAdapter
    from benchmarks.harness.tasks import T8, T9, T11, T12, T13

    calls = []

    class FakeCrawler:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def arun(self, url):
            calls.append(url)
            links = {}
            if url.endswith("/page1"):
                links = {"internal": [{"href": "http://127.0.0.1:8099/page2"}]}
                markdown = "Page 1"
            elif url.endswith("/page2"):
                links = {"internal": [{"href": "http://127.0.0.1:8099/page3"}]}
                markdown = "Page 2"
            elif url.endswith("/page3"):
                markdown = "Page 3"
            elif url.endswith("/docs/api"):
                markdown = "listProducts() -> Product[] getProduct(id: integer) -> Product"
            else:
                markdown = (
                    "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 "
                    "Thingamajig D $49.95 Whatchamacallit E $14.00"
                )
                links = {"internal": [{"href": "http://127.0.0.1:8099/page1"}]}
            return type(
                "FakeCrawlResult",
                (),
                {
                    "markdown": markdown,
                    "html": "<html><head><title>Products</title></head></html>",
                    "links": links,
                    "metadata": {"title": "Products"},
                },
            )()

    adapter = Crawl4AIAdapter()
    monkeypatch.setattr(adapter, "_import_crawl4ai", lambda: type("Crawl4AIModule", (), {"AsyncWebCrawler": FakeCrawler}))

    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T8, T9, T11, T12, T13)
    ]

    assert [metric.task_id for metric in metrics] == ["T8", "T9", "T11", "T12", "T13"]
    assert all(metric.success is True for metric in metrics)
    assert "http://127.0.0.1:8099/products-drift" in calls
    assert "http://127.0.0.1:8099/docs/api" in calls


def test_scrapling_adapter_returns_not_available_without_dependency(monkeypatch):
    from benchmarks.harness.adapters import ScraplingAdapter
    from benchmarks.harness.tasks import T1

    adapter = ScraplingAdapter()

    def missing():
        raise ImportError("missing scrapling")

    monkeypatch.setattr(adapter, "_import_scrapling_fetchers", missing)

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.adapter == "scrapling"
    assert metrics.success == "not_available"
    assert metrics.browser_launched is False
    assert "scrapling" in metrics.notes


def test_scrapling_adapter_scores_fetcher_response(monkeypatch):
    from benchmarks.harness.adapters import ScraplingAdapter
    from benchmarks.harness.tasks import T1

    calls = []

    adapter = ScraplingAdapter()
    monkeypatch.setattr(adapter, "_check_available", lambda: True)

    def fake_fetch(url):
        calls.append(url)
        return type(
            "FakeScraplingResponse",
            (),
            {
                "text": "Widget A $9.99 Gadget B Doohickey C Thingamajig D Whatchamacallit E",
                "body": b"",
            },
        )()

    monkeypatch.setattr(adapter, "_fetch", fake_fetch)

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert metrics.browser_launched is False
    assert calls == ["http://127.0.0.1:8099/products"]


def test_scrapling_adapter_handles_local13_applicable_tasks(monkeypatch):
    from benchmarks.harness.adapters import ScraplingAdapter
    from benchmarks.harness.tasks import T8, T9, T11, T12, T13

    calls = []
    adapter = ScraplingAdapter()
    monkeypatch.setattr(adapter, "_check_available", lambda: True)

    def fake_fetch(url):
        calls.append(url)
        links = []
        if url.endswith("/page1"):
            text = '<h1>Page 1</h1><a href="/page2">Page 2</a>'
        elif url.endswith("/page2"):
            text = '<h1>Page 2</h1><a href="/page3">Page 3</a>'
        elif url.endswith("/page3"):
            text = "<h1>Page 3</h1>"
        elif url.endswith("/docs/api"):
            text = "listProducts() -> Product[] getProduct(id: integer) -> Product"
        else:
            text = (
                '<html><head><title>Products</title></head><body>'
                'Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 '
                'Thingamajig D $49.95 Whatchamacallit E $14.00 '
                '<a href="/page1">Related crawl path</a></body></html>'
            )
            links = ["/page1"]
        return type("FakeScraplingResponse", (), {"text": text, "links": links})()

    monkeypatch.setattr(adapter, "_fetch", fake_fetch)

    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T8, T9, T11, T12, T13)
    ]

    assert [metric.task_id for metric in metrics] == ["T8", "T9", "T11", "T12", "T13"]
    assert all(metric.success is True for metric in metrics)
    assert "http://127.0.0.1:8099/products-drift" in calls
    assert "http://127.0.0.1:8099/docs/api" in calls


def test_firecrawl_adapter_returns_not_available_without_api_config(monkeypatch):
    from benchmarks.harness.adapters import FirecrawlAdapter
    from benchmarks.harness.tasks import T1

    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_URL", raising=False)

    metrics = asyncio.run(FirecrawlAdapter().run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.adapter == "firecrawl"
    assert metrics.success == "not_available"
    assert metrics.browser_launched is False
    assert "FIRECRAWL_API_KEY" in metrics.notes


def test_firecrawl_adapter_scores_scrape_response_without_browser(monkeypatch):
    from benchmarks.harness.adapters import FirecrawlAdapter
    from benchmarks.harness.tasks import T1

    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
    adapter = FirecrawlAdapter()
    calls = []

    async def fake_post_json(path, payload):
        calls.append((path, payload))
        return {
            "data": {
                "markdown": "Widget A $9.99 Gadget B Doohickey C Thingamajig D Whatchamacallit E",
            }
        }

    monkeypatch.setattr(adapter, "_post_json", fake_post_json)

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert metrics.browser_launched is False
    assert calls == [
        (
            "/v1/scrape",
            {
                "url": "http://127.0.0.1:8099/products",
                "formats": ["markdown", "links", "metadata"],
            },
        )
    ]


def test_firecrawl_adapter_scores_inline_crawl_response(monkeypatch):
    from benchmarks.harness.adapters import FirecrawlAdapter
    from benchmarks.harness.tasks import CRAWL_PAGE_COUNT, T3

    monkeypatch.setenv("FIRECRAWL_API_URL", "http://firecrawl.local/v1")
    adapter = FirecrawlAdapter()
    pages = [{"url": f"http://127.0.0.1:8099/page{i}"} for i in range(1, CRAWL_PAGE_COUNT + 1)]

    async def fake_post_json(path, payload):
        assert path == "/v1/crawl"
        assert payload["url"] == "http://127.0.0.1:8099/page1"
        assert payload["scrapeOptions"] == {"formats": ["markdown", "metadata"]}
        return {"data": pages}

    monkeypatch.setattr(adapter, "_post_json", fake_post_json)

    metrics = asyncio.run(adapter.run_task(T3, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert metrics.steps == CRAWL_PAGE_COUNT
    assert metrics.browser_launched is False


def test_firecrawl_adapter_handles_local13_applicable_tasks(monkeypatch):
    from benchmarks.harness.adapters import FirecrawlAdapter
    from benchmarks.harness.tasks import T8, T9, T11, T12, T13

    monkeypatch.setenv("FIRECRAWL_API_URL", "http://firecrawl.local/v1")
    adapter = FirecrawlAdapter()
    calls = []

    async def fake_post_json(path, payload):
        calls.append((path, payload))
        if path == "/v1/crawl":
            return {
                "data": [
                    {"url": "http://127.0.0.1:8099/page1"},
                    {"url": "http://127.0.0.1:8099/page2"},
                    {"url": "http://127.0.0.1:8099/page3"},
                ]
            }
        if path == "/v1/extract":
            return {
                "data": {
                    "products": [
                        {"name": "Widget A", "price": 9.99},
                        {"name": "Gadget B", "price": 24.99},
                        {"name": "Doohickey C", "price": 4.49},
                        {"name": "Thingamajig D", "price": 49.95},
                        {"name": "Whatchamacallit E", "price": 14.00},
                    ]
                }
            }
        url = payload["url"]
        if url.endswith("/docs/api"):
            return {"data": {"markdown": "listProducts() -> Product[] getProduct(id: integer) -> Product"}}
        return {
            "data": {
                "markdown": (
                    "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 "
                    "Thingamajig D $49.95 Whatchamacallit E $14.00"
                ),
                "links": ["http://127.0.0.1:8099/page1"],
                "metadata": {"title": "Products"},
            }
        }

    monkeypatch.setattr(adapter, "_post_json", fake_post_json)

    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T8, T9, T11, T12, T13)
    ]

    assert [metric.task_id for metric in metrics] == ["T8", "T9", "T11", "T12", "T13"]
    assert all(metric.success is True for metric in metrics)
    assert ("/v1/extract", {
        "urls": ["http://127.0.0.1:8099/products"],
        "schema": {
            "type": "object",
            "properties": {
                "products": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "price": {"type": "number"},
                        },
                        "required": ["name", "price"],
                    },
                }
            },
            "required": ["products"],
        },
        "prompt": "Extract every product name and price from the product catalogue.",
    }) in calls


def test_lightpanda_adapter_returns_not_available_without_cdp_url(monkeypatch):
    from benchmarks.harness.adapters import LightpandaAdapter
    from benchmarks.harness.tasks import T1

    monkeypatch.delenv("LIGHTPANDA_CDP_URL", raising=False)
    monkeypatch.delenv("HYDRA_LIGHTPANDA_URL", raising=False)

    metrics = asyncio.run(LightpandaAdapter().run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.adapter == "lightpanda"
    assert metrics.success == "not_available"
    assert metrics.browser_launched is False
    assert "LIGHTPANDA_CDP_URL" in metrics.notes


def test_lightpanda_adapter_uses_cdp_backend_with_api_first_disabled(monkeypatch):
    from benchmarks.harness.adapters import LightpandaAdapter
    from benchmarks.harness.tasks import T1
    import hydra_aci.sdk as sdk_module

    monkeypatch.setenv("LIGHTPANDA_CDP_URL", "ws://127.0.0.1:9222")

    class FakeHydraSDK:
        instances = []

        def __init__(self, config):
            self.config = config
            FakeHydraSDK.instances.append(self)

        async def start(self):
            return None

        async def scrape(self, target, formats):
            return {
                "url": target,
                "markdown": "Widget A $9.99 Gadget B Doohickey C Thingamajig D Whatchamacallit E",
            }

        async def stop(self):
            return None

    monkeypatch.setattr(sdk_module, "HydraSDK", FakeHydraSDK)

    metrics = asyncio.run(LightpandaAdapter().run_task(T1, "http://127.0.0.1:8099"))
    config = FakeHydraSDK.instances[0].config

    assert metrics.success is True
    assert metrics.browser_launched is True
    assert config.browser_backend == "lightpanda"
    assert config.lightpanda_url == "ws://127.0.0.1:9222"
    assert config.api_first is False


def test_lightpanda_adapter_handles_local13_applicable_tasks(monkeypatch):
    from benchmarks.harness.adapters import LightpandaAdapter
    from benchmarks.harness.tasks import PRODUCT_PRICES, T8, T9, T11, T12, T13
    import hydra_aci.sdk as sdk_module

    monkeypatch.setenv("LIGHTPANDA_CDP_URL", "ws://127.0.0.1:9222")

    class FakeHydraSDK:
        def __init__(self, config):
            self.config = config

        async def start(self):
            return None

        async def scrape(self, target, formats):
            if target.endswith("/docs/api"):
                return {"markdown": "listProducts() -> Product[] getProduct(id: integer) -> Product"}
            return {
                "url": target,
                "markdown": (
                    "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 "
                    "Thingamajig D $49.95 Whatchamacallit E $14.00"
                ),
                "links": ["/page1"],
                "metadata": {"title": "Products"},
            }

        async def extract(self, target, schema, prompt=None):
            return {
                "products": [
                    {"name": name, "price": price}
                    for name, price in PRODUCT_PRICES.items()
                ]
            }

        async def crawl(self, target, **kwargs):
            return [
                {"url": "/page1", "markdown": ""},
                {"url": "/page2", "markdown": ""},
                {"url": "/page3", "markdown": ""},
            ]

        async def stop(self):
            return None

    monkeypatch.setattr(sdk_module, "HydraSDK", FakeHydraSDK)

    adapter = LightpandaAdapter()
    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T8, T9, T11, T12, T13)
    ]

    assert [metric.task_id for metric in metrics] == ["T8", "T9", "T11", "T12", "T13"]
    assert all(metric.success is True for metric in metrics)


def test_playwright_adapter_scores_products_from_dom_without_api(monkeypatch):
    from benchmarks.harness.adapters import PlaywrightAdapter
    from benchmarks.harness.tasks import T1

    class FakePage:
        def __init__(self):
            self.gotos = []

        async def goto(self, url):
            self.gotos.append(url)

        async def inner_text(self, selector):
            assert selector == "body"
            return "Widget A $9.99 Gadget B Doohickey C Thingamajig D Whatchamacallit E"

    page = FakePage()
    adapter = PlaywrightAdapter()

    @asynccontextmanager
    async def fake_page_context():
        yield page

    monkeypatch.setattr(adapter, "_with_page", fake_page_context)

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert metrics.browser_launched is True
    assert page.gotos == ["http://127.0.0.1:8099/products"]


def test_refapp_exposes_local13_live_fixture_routes():
    from benchmarks.refapp.server import PRODUCTS, ReferenceApp

    product_names = [product["name"] for product in PRODUCTS]

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    app = ReferenceApp()
    base_url = app.start(port=port)
    try:
        responses = {}
        for path in ("/products", "/products-drift", "/docs/api", "/api/docs", "/api/products"):
            with urllib.request.urlopen(base_url + path, timeout=5) as response:
                responses[path] = response.read().decode("utf-8")
    finally:
        app.stop()

    assert 'href="/page1"' in responses["/products"]
    assert all(name in responses["/products-drift"] for name in product_names)
    assert "listProducts" in responses["/docs/api"]
    assert "getProduct" in responses["/docs/api"]
    assert "Product" in responses["/api/docs"]
    assert "Widget A" in responses["/api/products"]


def test_playwright_adapter_handles_local13_extraction_tasks_with_real_scorers(monkeypatch):
    from benchmarks.harness.adapters import PlaywrightAdapter
    from benchmarks.harness.tasks import T8, T9, T11, T12

    class FakePage:
        def __init__(self):
            self.gotos = []

        async def goto(self, url):
            self.gotos.append(url)

        async def inner_text(self, selector):
            assert selector == "body"
            url = self.gotos[-1]
            if url.endswith("/docs/api"):
                return "listProducts() -> Product[] getProduct(id: integer) -> Product"
            return (
                "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 "
                "Thingamajig D $49.95 Whatchamacallit E $14.00"
            )

        async def content(self):
            return "<html><head><title>Products</title></head><body>products</body></html>"

        async def eval_on_selector_all(self, selector, script):
            assert selector == "a[href]"
            return ["/products", "/page1"]

        async def title(self):
            return "Products"

    page = FakePage()
    adapter = PlaywrightAdapter()

    @asynccontextmanager
    async def fake_page_context():
        yield page

    monkeypatch.setattr(adapter, "_with_page", fake_page_context)

    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T8, T9, T11, T12)
    ]

    assert [metric.task_id for metric in metrics] == ["T8", "T9", "T11", "T12"]
    assert all(metric.success is True for metric in metrics)
    assert page.gotos == [
        "http://127.0.0.1:8099/products-drift",
        "http://127.0.0.1:8099/docs/api",
        "http://127.0.0.1:8099/products",
        "http://127.0.0.1:8099/products",
    ]


def test_playwright_adapter_marks_hydra_replay_tasks_n_a():
    from benchmarks.harness.adapters import PlaywrightAdapter
    from benchmarks.harness.tasks import T5, T6, T7, T10

    adapter = PlaywrightAdapter()

    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T5, T6, T7, T10)
    ]

    assert all(metric.success == "n_a" for metric in metrics)
    assert all("Hydra" in metric.notes for metric in metrics)


def test_playwright_contact_task_waits_for_submission_before_content(monkeypatch):
    from benchmarks.harness.adapters import PlaywrightAdapter
    from benchmarks.harness.tasks import SUBMISSION_MARKER, T4

    events = []

    class FakePage:
        def __init__(self):
            self.submitted = False

        async def goto(self, url):
            events.append(("goto", url))

        async def fill(self, selector, value):
            events.append(("fill", selector, value))

        async def click(self, selector):
            events.append(("click", selector))

        async def wait_for_selector(self, selector, timeout=2000):
            events.append(("wait_for_selector", selector, timeout))
            if selector == f"text={SUBMISSION_MARKER}":
                self.submitted = True
            return object()

        async def content(self):
            events.append(("content", self.submitted))
            if not self.submitted:
                raise RuntimeError("Unable to retrieve content because the page is navigating")
            return f"<html><body><h1>{SUBMISSION_MARKER}</h1></body></html>"

    page = FakePage()
    adapter = PlaywrightAdapter()

    @asynccontextmanager
    async def fake_page_context():
        yield page

    monkeypatch.setattr(adapter, "_with_page", fake_page_context)

    metrics = asyncio.run(adapter.run_task(T4, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert ("wait_for_selector", f"text={SUBMISSION_MARKER}", 5000) in events
    assert events[-1] == ("content", True)


def test_hydra_adapter_records_async_policy_prompt_and_reported_model(monkeypatch):
    from benchmarks.harness import adapters as adapters_module
    from benchmarks.harness.adapters import HydraAdapter
    from benchmarks.harness.tasks import SUBMISSION_MARKER, T4
    from hydra_aci import llm_policy
    from hydra_aci import sdk as sdk_module

    dispatched = []
    vault = object()

    async def fake_async_call_llm(prompt, *, vault=None):
        dispatched.append((prompt, vault))
        return '{"tool":"input_name","args":{"value":"Test"}}'

    class FakeHydraSDK:
        def __init__(self, config):
            self.config = config
            self.vault = vault

        async def start(self):
            return None

        async def run(self, *, goal, target, max_steps, policy):
            decision = await policy(
                goal,
                [
                    {
                        "name": "input_name",
                        "description": "Type into the name field",
                        "parameters": {"properties": {"value": {"type": "string"}}},
                    }
                ],
                [],
            )
            assert decision == ("input_name", {"value": "Test"})
            return {
                "status": "completed",
                "trace": [
                    {"action": "type", "status": "success"},
                    {"action": "type", "status": "success"},
                    {"action": "click", "status": "success"},
                    # Task 0: success now requires the final-submission
                    # marker (score_fill_contact), not merely 2 types + a
                    # click -- mirrors the real extract_page_content
                    # confirmation step the T4 goal now asks the agent for.
                    {
                        "action": "extract_content",
                        "status": "success",
                        "output": f"Thanks! {SUBMISSION_MARKER}",
                    },
                ],
            }

        async def stop(self):
            return None

    monkeypatch.setattr(adapters_module, "_has_llm_key", lambda: True)
    monkeypatch.setattr(llm_policy, "async_call_llm", fake_async_call_llm)
    monkeypatch.setattr(llm_policy, "last_model_used", lambda: "bench-model")
    monkeypatch.setattr(sdk_module, "HydraSDK", FakeHydraSDK)

    adapter = HydraAdapter()
    metrics = asyncio.run(adapter.run_task(T4, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert len(dispatched) == 1
    assert dispatched[0][1] is vault
    assert adapter.last_attempt_llm_driven is True
    assert adapter.last_dispatched_prompts == [dispatched[0][0]]
    assert adapter.last_model_used == "bench-model"


def test_hydra_adapter_attempts_local13_live_tasks_with_sdk(monkeypatch):
    from benchmarks.harness.adapters import HydraAdapter
    from benchmarks.harness.tasks import PRODUCT_PRICES, T8, T9, T10, T11, T12, T13

    class FakeSDK:
        async def execute(self, target, goal):
            return {
                "status": "completed",
                "browser_launched": False,
                "trace": [{"action": "api_call"}],
                "products": "Widget A Gadget B Doohickey C Thingamajig D Whatchamacallit E",
            }

        async def scrape(self, target, formats):
            if target.endswith("/docs/api"):
                return {"markdown": "listProducts() -> Product[] getProduct(id: integer) -> Product"}
            return {
                "markdown": (
                    "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 "
                    "Thingamajig D $49.95 Whatchamacallit E $14.00"
                ),
                "links": ["/products", "/page1"],
                "metadata": {"title": "Products"},
            }

        async def extract(self, target, schema, prompt=None):
            return {
                "products": [
                    {"name": name, "price": price}
                    for name, price in PRODUCT_PRICES.items()
                ]
            }

        async def crawl(self, target, **kwargs):
            return [
                {"url": "/page1", "markdown": ""},
                {"url": "/page2", "markdown": ""},
                {"url": "/page3", "markdown": ""},
            ]

    adapter = HydraAdapter()

    async def fake_get_sdk(replay=False):
        return FakeSDK()

    monkeypatch.setattr(adapter, "_get_sdk", fake_get_sdk)
    monkeypatch.setattr(adapter, "_get_no_replay_sdk", fake_get_sdk)

    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T8, T9, T10, T11, T12, T13)
    ]

    assert [metric.task_id for metric in metrics] == ["T8", "T9", "T10", "T11", "T12", "T13"]
    assert all(metric.success is True for metric in metrics)
    assert any(metric.browser_launched is False for metric in metrics if metric.task_id == "T10")


def test_hydra_adapter_parity_task_disables_replay_cache(monkeypatch):
    from benchmarks.harness.adapters import HydraAdapter
    from benchmarks.harness.tasks import T10
    import hydra_aci.sdk as sdk_module

    class FakeHydraSDK:
        instances = []

        def __init__(self, config):
            self.config = config
            FakeHydraSDK.instances.append(self)

        async def start(self):
            return None

        async def execute(self, target, goal):
            if getattr(self.config, "enable_replay", True):
                return {
                    "status": "completed (cache hit)",
                    "browser_launched": False,
                    "tools": [{"name": "listProducts"}],
                    "trace": [],
                }
            return {
                "status": "completed (api-first)",
                "browser_launched": False,
                "trace": [{"action": "api_call"}],
                "products": "Widget A Gadget B Doohickey C Thingamajig D Whatchamacallit E",
            }

        async def scrape(self, target, formats):
            return {
                "markdown": "Widget A $9.99 Gadget B Doohickey C Thingamajig D Whatchamacallit E",
            }

        async def stop(self):
            return None

    monkeypatch.setattr(sdk_module, "HydraSDK", FakeHydraSDK)

    metrics = asyncio.run(HydraAdapter().run_task(T10, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert FakeHydraSDK.instances
    assert FakeHydraSDK.instances[0].config.enable_replay is False


def test_hydra_adapter_parity_task_backfills_cached_api_tool_payload(monkeypatch):
    from benchmarks.harness import adapters as adapters_module
    from benchmarks.harness.adapters import HydraAdapter
    from benchmarks.harness.tasks import T10

    fetched = []

    class FakeSDK:
        async def execute(self, target, goal):
            return {
                "status": "completed (cache hit)",
                "browser_launched": False,
                "trace": [],
                "tools": [
                    {
                        "name": "listProducts",
                        "meta": {
                            "action": "api_call",
                            "method": "GET",
                            "url": "http://refapp.local/api/products",
                        },
                    }
                ],
            }

        async def scrape(self, target, formats):
            return {
                "markdown": "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 Thingamajig D $49.95 Whatchamacallit E $14.00",
            }

    async def fake_get_sdk(replay=False):
        return FakeSDK()

    def fake_fetch_json(url):
        fetched.append(url)
        return [
            {"name": "Widget A", "price": 9.99},
            {"name": "Gadget B", "price": 24.99},
            {"name": "Doohickey C", "price": 4.49},
            {"name": "Thingamajig D", "price": 49.95},
            {"name": "Whatchamacallit E", "price": 14.00},
        ]

    adapter = HydraAdapter()
    monkeypatch.setattr(adapter, "_get_no_replay_sdk", fake_get_sdk)
    monkeypatch.setattr(adapters_module, "_fetch_json", fake_fetch_json)

    metrics = asyncio.run(adapter.run_task(T10, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert fetched == ["http://refapp.local/api/products"]


def test_hydra_adapter_routes_trace_and_cache_tasks_to_replay_runner(monkeypatch):
    from benchmarks.harness.adapters import HydraAdapter
    from benchmarks.harness.metrics import TaskMetrics
    from benchmarks.harness.tasks import T6, T7

    seen = []
    adapter = HydraAdapter()

    async def fake_replay(spec, base_url):
        seen.append((spec.task_id, base_url))
        return TaskMetrics(spec.task_id, spec.title, adapter.name, True, notes="replay path")

    monkeypatch.setattr(adapter, "_run_t5", fake_replay)

    metrics = [
        asyncio.run(adapter.run_task(spec, "http://127.0.0.1:8099"))
        for spec in (T6, T7)
    ]

    assert [metric.task_id for metric in metrics] == ["T6", "T7"]
    assert all(metric.success is True for metric in metrics)
    assert seen == [("T6", "http://127.0.0.1:8099"), ("T7", "http://127.0.0.1:8099")]


def test_playwright_stealth_adapter_uses_h5_primitives_for_browser_actions():
    from benchmarks.harness.adapters import PlaywrightStealthAdapter

    calls = []

    class FakeElement:
        pass

    class FakePage:
        async def wait_for_selector(self, selector, timeout=2000):
            calls.append(("wait_for_selector", selector, timeout))
            return FakeElement()

    class FakeCamouflage:
        async def human_navigate(self, page, url):
            calls.append(("human_navigate", url))

        async def human_type(self, element, value):
            calls.append(("human_type", value, isinstance(element, FakeElement)))

        async def human_move_and_click(self, page, target_name="", role="", element=None, fallback_selector=""):
            calls.append(("human_move_and_click", target_name, fallback_selector))

    adapter = PlaywrightStealthAdapter()
    adapter._camouflage = FakeCamouflage()
    page = FakePage()

    async def run_actions():
        await adapter._goto(page, "http://127.0.0.1:8099/products")
        await adapter._fill(page, "input[name='email']", "t@t.co")
        await adapter._click(page, "button[type='submit']")

    asyncio.run(run_actions())

    assert calls == [
        ("human_navigate", "http://127.0.0.1:8099/products"),
        ("wait_for_selector", "input[name='email']", 2000),
        ("human_type", "t@t.co", True),
        ("human_move_and_click", "button[type='submit']", "button[type='submit']"),
    ]


def test_playwright_stealth_adapter_labels_metrics_as_h5_stealth(monkeypatch):
    from benchmarks.harness.adapters import PlaywrightStealthAdapter
    from benchmarks.harness.tasks import T1

    class FakePage:
        async def inner_text(self, selector):
            return "Widget A $9.99 Gadget B Doohickey C Thingamajig D Whatchamacallit E"

    adapter = PlaywrightStealthAdapter()

    @asynccontextmanager
    async def fake_page_context():
        yield FakePage()

    async def fake_goto(page, url):
        return None

    monkeypatch.setattr(adapter, "_with_page", fake_page_context)
    monkeypatch.setattr(adapter, "_goto", fake_goto)

    metrics = asyncio.run(adapter.run_task(T1, "http://127.0.0.1:8099"))

    assert metrics.success is True
    assert "H5 stealth" in metrics.notes


def test_runner_module_cli_has_no_runpy_runtime_warning(tmp_path):
    env = os.environ.copy()
    env["HYDRA_BENCH_RESULTS_DIR"] = str(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::RuntimeWarning",
            "-m",
            "benchmarks.harness.runner",
            "--dry-run",
            "--adapters",
            "hydra",
            "--runs",
            "1",
            "--timeout",
            "30",
        ],
        cwd=".",
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert "RuntimeWarning" not in result.stderr
    assert (tmp_path / "latest.json").exists()


def test_task_metrics_redacts_secret_like_notes_in_json_and_markdown():
    secret = "sk-benchmark-secret"
    summary = RunSummary.start(adapter="hydra", mode="live")
    summary.tasks.append(
        TaskMetrics(
            "T1",
            "task",
            "hydra",
            False,
            est_tokens=17,
            notes=f"Error: api_key={secret} password=hunter2 cookie=session=abc",
        )
    )

    payload = summary.to_dict()
    markdown = summary.to_markdown()
    raw_json = summary.to_json()

    task = payload["tasks"][0]
    assert task["est_tokens"] == 17
    assert secret not in raw_json
    assert "hunter2" not in raw_json
    assert "session=abc" not in raw_json
    assert secret not in markdown
    assert "hunter2" not in markdown
    assert "session=abc" not in markdown
    assert "[REDACTED]" in task["notes"]


def test_legacy_result_dict_redacts_action_log_and_error_message_secrets():
    result = Result(
        run_id="run",
        timestamp_iso="2026-06-28T00:00:00Z",
        system="hydra",
        system_version="test",
        task_id="T1",
        attempt=1,
        status="error",
        latency_s=0.1,
        steps=1,
        input_tokens=12,
        output_tokens=3,
        evaluator_pass=False,
        error_message="failed with authorization=Bearer SECRET_TOKEN",
        action_log=[{"action": "api_call", "access_token": "SECRET_TOKEN"}],
    )

    payload = result.to_dict()
    raw_json = json.dumps(payload)

    assert payload["input_tokens"] == 12
    assert payload["output_tokens"] == 3
    assert "SECRET_TOKEN" not in raw_json
    assert payload["action_log"][0]["access_token"] == "[REDACTED]"


def test_task_metrics_serializes_authenticated_structured_execution_hook():
    metric = TaskMetrics(
        "task_04_authenticated_dashboard",
        "Authenticated Dashboard",
        "hydra",
        True,
        authenticated_structured_operations=3,
        authenticated_structured_successes=2,
        credential_exposure_failures=0,
    )

    payload = metric.to_dict()

    assert payload["authenticated_structured_operations"] == 3
    assert payload["authenticated_structured_successes"] == 2
    assert abs(payload["auth_session_reuse_rate"] - (2 / 3)) < 0.000001
    assert payload["credential_exposure_failures"] == 0
