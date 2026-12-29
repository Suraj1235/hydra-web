"""Shared world server and cached reference runs for the testbed's self-tests."""

from __future__ import annotations

from typing import Callable, Iterator

import pytest

from benchmarks.testbed.reference.run import ReferenceRun, run_reference
from benchmarks.testbed.runner.taskset import Task
from benchmarks.testbed.server import WorldServer

SEED = 5


@pytest.fixture(scope="session")
def server() -> Iterator[WorldServer]:
    with WorldServer() as world_server:
        yield world_server


@pytest.fixture(scope="session")
def reference_runs(server: WorldServer) -> Callable[[Task], ReferenceRun]:
    cache: dict[str, ReferenceRun] = {}

    def run(task: Task) -> ReferenceRun:
        if task.id not in cache:
            cache[task.id] = run_reference(task, server, seed=SEED)
        return cache[task.id]

    return run
