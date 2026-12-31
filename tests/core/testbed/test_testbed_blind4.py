"""The fourth blind split: every group's tasks are valid, their reference passes and nothing-done fails."""

from __future__ import annotations

from typing import Any

import pytest

from benchmarks.testbed.reference.run import run_reference
from benchmarks.testbed.runner.taskset import load_all_tasks, validate
from benchmarks.testbed.server import WorldServer

TASKS = [t for t in load_all_tasks() if t.split == "blind4"]


def test_the_fourth_split_is_valid() -> None:
    assert validate(load_all_tasks()) == []


@pytest.fixture(scope="module")
def blind4_server() -> Any:
    with WorldServer() as server:
        yield server


@pytest.mark.parametrize("task", TASKS, ids=[t.id for t in TASKS])
def test_the_reference_passes_and_an_empty_answer_fails(task: Any, blind4_server: WorldServer) -> None:
    run = run_reference(task, blind4_server)
    verdict = run.judge(task)
    assert verdict.verdict == "PASS", verdict.reasons
    assert not task.answer or run.judge(task, answer={}).verdict != "PASS"
