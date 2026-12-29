"""Both baselines end to end against the served world, driven by the scripted model, so
the pipeline (browser over CDP, meter, person, secrets, judge) is proved without a model."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from benchmarks.testbed.baselines.perstep import parse_action
from benchmarks.testbed.baselines.scripted_model import ScriptedModel, browser_use_policy, perstep_policy
from benchmarks.testbed.baselines.systems import browser_use_python, resolve_system
from benchmarks.testbed.runner.adapter import instructions_for
from benchmarks.testbed.runner.browser import chromium_executable
from benchmarks.testbed.runner.runner import StudyConfig, run_study
from benchmarks.testbed.runner.taskset import load_tasks

TASKS = load_tasks()
BY_ID = {t.id: t for t in TASKS}
needs_browser = pytest.mark.skipif(chromium_executable() is None, reason="Chromium is not installed")


@pytest.mark.parametrize(
    "text, action",
    [
        ('{"action": "click", "index": 3}', {"action": "click", "index": 3}),
        ('<think>{"action": "x"}</think>```json\n{"action": "type", "args": {"index": 2, "text": "a"}}\n```',
         {"action": "type", "index": 2, "text": "a"}),
        ('{"action": "done", "done": {"answer": {"v": 1}}}', {"action": "done", "answer": {"v": 1}}),
        ("I will click the button.", None),
    ],
)
def test_per_step_replies_are_parsed_leniently(text, action):
    parsed = parse_action(text)
    if action is None:
        assert parsed is None
    else:
        assert {k: parsed[k] for k in action} == action


def test_every_system_gets_the_same_instructions():
    schema = BY_ID["read-shop-mug"].schema()
    text = instructions_for(schema)
    assert "Monday, 4 January 2027" in text and json.dumps(schema, separators=(",", ":")) in text
    assert '{"done": true}' in instructions_for({})


@needs_browser
@pytest.mark.asyncio
async def test_the_per_step_agent_reads_signs_in_fills_and_buys_with_consent(tmp_path):
    pytest.importorskip("playwright")
    chosen = [BY_ID[i] for i in ("read-shop-mug", "read-portal-balance", "form-shop-cart", "write-shop-mug")]
    results = await run_study(
        StudyConfig(chosen, [resolve_system("perstep", TASKS)], tmp_path, k=1, upstream=ScriptedModel(perstep_policy()))
    )
    records = {r["task_id"]: r for r in results["trials"]}
    assert {t: r["verdict"] for t, r in records.items()} == {t.id: "PASS" for t in chosen}, records
    assert all(r["model_calls"] >= 3 and r["input_tokens"] > 0 for r in records.values())
    assert records["write-shop-mug"]["approvals"] == 1
    assert not results["competitive_evidence"] and any("scripted" in r for r in results["reasons_not_evidence"])
    trials = Path(tmp_path / "trials")
    assert not any(trials.glob("*/state/job-*.json")), "job files carry the person token and are removed"


@needs_browser
# os.path.exists: under /root, Path.exists raises for every other user instead of saying no.
@pytest.mark.skipif(not os.path.exists(browser_use_python()), reason="browser-use venv is not installed")
@pytest.mark.asyncio
async def test_browser_use_runs_behind_the_same_adapter(tmp_path):
    results = await run_study(
        StudyConfig([BY_ID["read-shop-mug"]], [resolve_system("browser_use", TASKS)], tmp_path, k=1,
                    upstream=ScriptedModel(browser_use_policy()))
    )
    record = results["trials"][0]
    assert record["verdict"] == "PASS", record
    assert record["model_calls"] >= 2
