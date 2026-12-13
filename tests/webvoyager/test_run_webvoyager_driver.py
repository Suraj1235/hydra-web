"""Task 0 regression: the WebVoyager driver.

(a) --screenshots drives a real supported SDK screenshot surface (no
    TypeError from an unsupported sdk.run() kwarg) and produces a screenshot
    path.
(b) the budget meter accumulates REAL per-run token usage (not a scrape of a
    driver.log file the script never writes) and stops before the next task
    once budget-usd is reached, verified with a fake LLM call returning
    known usage.
(c) `ruff check benchmarks/webvoyager/run_webvoyager.py` reports zero
    unused-import (F401) findings.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.webvoyager import run_webvoyager as wv


class _FakeSDK:
    vault = None
    annotate_calls: list = []

    def __init__(self, config=None):
        self.config = config

    async def start(self):
        pass

    async def stop(self):
        pass

    async def run(self, goal, target, max_steps=10, policy=None):
        assert "capture_final_screenshot" not in {}  # nothing to swallow
        return {
            "status": "completed",
            "browser_launched": True,
            "trace": [{"tool": "read_page", "output": "some page content"}],
        }

    async def annotate_and_screenshot(self, target, image_path, cdp_url=None, browserbase_api_key=None):
        type(self).annotate_calls.append((target, image_path))
        Path(image_path).write_bytes(b"fake-png-bytes")
        return {}


@pytest.mark.asyncio
async def test_screenshots_flag_uses_a_real_sdk_surface_and_produces_a_path(monkeypatch, tmp_path):
    import hydra_aci.sdk as sdk_module

    _FakeSDK.annotate_calls = []
    monkeypatch.setattr(sdk_module, "HydraSDK", _FakeSDK)

    async def fake_async_call_llm(prompt, *, vault=None):
        return "ANSWER; [42]"

    import hydra_aci.llm_policy as llm_policy
    monkeypatch.setattr(llm_policy, "async_call_llm", fake_async_call_llm)

    task = {"id": "TestSite--0", "site": "TestSite", "web": "https://test.example", "ques": "what is 6*7", "refs": ["42"]}

    result = await wv.run_task(task, max_steps=4, screenshots=True, screenshots_dir=tmp_path / "shots")

    assert result.error is None or "screenshot failed" not in result.error
    assert result.screenshot is not None
    assert Path(result.screenshot).exists()
    assert _FakeSDK.annotate_calls, "annotate_and_screenshot must actually have been called"


@pytest.mark.asyncio
async def test_budget_meter_uses_real_usage_and_stops_before_next_task(monkeypatch, tmp_path):
    import hydra_aci.sdk as sdk_module
    import hydra_aci.llm_policy as llm_policy

    monkeypatch.setattr(sdk_module, "HydraSDK", _FakeSDK)

    async def fake_async_call_llm(prompt, *, vault=None):
        # Simulate a real provider reporting real usage for this call --
        # exactly what _call_openai/_call_gemini/_call_anthropic now do via
        # llm_policy._record_usage (Task 0 fix).
        llm_policy._record_usage(500, 300)
        return "ANSWER; [42]"

    monkeypatch.setattr(llm_policy, "async_call_llm", fake_async_call_llm)

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rows = [
        {"id": f"TestSite--{i}", "web_name": "TestSite", "web": "https://test.example", "ques": f"q{i}"}
        for i in range(3)
    ]
    (data_dir / "WebVoyager_data.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows), encoding="utf-8"
    )
    (data_dir / "reference_answer.json").write_text(
        json.dumps({"TestSite": {"answers": [{"id": i, "ans": "42"} for i in range(3)]}}),
        encoding="utf-8",
    )

    out_dir = tmp_path / "out"
    argv = [
        "run_webvoyager.py",
        "--data-dir", str(data_dir),
        "--sites", "TestSite",
        "--per-site", "3",
        "--max-steps", "4",
        "--budget-usd", "0.001",
        "--usd-per-mtok", "1000000",
        "--out", str(out_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    await wv.main()

    results_lines = (out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    # 800 tokens/task * $1,000,000/Mtok = $0.80/task, vastly over the
    # $0.001 budget -- the meter must stop BEFORE the second task, i.e.
    # exactly one task ran.
    assert len(results_lines) == 1
    first = json.loads(results_lines[0])
    assert first["prompt_tokens"] == 500
    assert first["completion_tokens"] == 300

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["n_tasks"] == 1


def test_ruff_reports_zero_unused_imports_on_the_driver():
    # Absolute path: the relative form silently depended on the process CWD being the
    # repo root, which is not guaranteed for a test.
    #
    # timeout 180 (was 60): this FAILED once inside a 1098-test sweep that took 565s
    # and PASSED in an otherwise identical sweep that took 423s, while taking 7.5s in
    # isolation and reporting "All checks passed!" when run by hand. That pattern is
    # consistent with the 60s subprocess bound being exceeded under machine load, not
    # with a lint violation. Stated as INFERRED -- the original stdout was not
    # captured, so this is hardening against the most consistent explanation rather
    # than a proven root cause. A false red here is costly because the full-tree sweep
    # is the regression gate, and a spurious failure in it can mask a real one.
    driver = Path(__file__).resolve().parents[2] / "benchmarks" / "webvoyager" / "run_webvoyager.py"
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", str(driver)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert "F401" not in result.stdout, result.stdout
    assert result.returncode == 0, f"ruff failed:\n{result.stdout}\n{result.stderr}"
