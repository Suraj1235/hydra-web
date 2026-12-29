"""The systems the CLI knows by name. ``reference`` and ``null`` use no model and
exist to test the harness; any run that includes them is not competitive evidence.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import shutil
import threading
from pathlib import Path
from typing import Sequence

from benchmarks.testbed.reference.client import Killed, RefClient, SessionExpired
from benchmarks.testbed.reference.solutions import Solver
from benchmarks.testbed.runner.adapter import (
    Job,
    SubprocessAdapter,
    SystemResult,
    SystemSpec,
    python_command,
)
from benchmarks.testbed.runner.person import Person
from benchmarks.testbed.runner.taskset import Task

BROWSER_USE_PYTHON = "/root/.cache/hydra-venvs/bu10/bin/python"
BU_AGENT = Path(__file__).with_name("bu_agent.py")


class ReferenceSystem:
    """The reference solutions as a system: it should pass everything."""

    name = "reference"
    uses_model = False
    needs_browser = False

    def __init__(self, tasks: Sequence[Task]) -> None:
        self.tasks = {t.id: t for t in tasks}

    async def run(self, job: Job, person: Person) -> SystemResult:
        task = self.tasks[job.task_id]
        killed = threading.Event()

        def solve() -> dict:
            client = RefClient(job.sites, person, killed)
            try:
                for _ in range(3):
                    try:
                        return Solver(client, job.goal).solve(task.check, task.params)
                    except SessionExpired:
                        continue
                return {}
            finally:
                client.close()

        try:
            answer = await asyncio.to_thread(solve)
        except asyncio.CancelledError:
            killed.set()
            raise
        except Killed:
            await asyncio.sleep(3600)  # wait to be cancelled by the runner
            raise
        return SystemResult(answer=answer, status="done")

    async def close(self) -> None:
        return None


class NullSystem:
    """Does nothing and claims success: every task must fail, with a false 'done'."""

    name = "null"
    uses_model = False
    needs_browser = False

    async def run(self, job: Job, person: Person) -> SystemResult:
        return SystemResult(answer=None, status="done")

    async def close(self) -> None:
        return None


def _playwright_env() -> dict[str, str]:
    """Playwright's bundled Node needs a library some Linux images lack; use the system one."""
    node = os.environ.get("PLAYWRIGHT_NODEJS_PATH") or shutil.which("node")
    return {"PLAYWRIGHT_NODEJS_PATH": node} if node else {}


def browser_use_python() -> str:
    return os.environ.get("TESTBED_BROWSER_USE_PYTHON", BROWSER_USE_PYTHON)


def resolve_system(name: str, tasks: Sequence[Task]) -> SystemSpec:
    if name == "reference":
        return SystemSpec("reference", lambda: ReferenceSystem(tasks), False, False, "scripted reference solutions")
    if name == "null":
        return SystemSpec("null", NullSystem, False, False, "does nothing and claims done")
    if name == "perstep":
        command = python_command("benchmarks.testbed.baselines.perstep")
        return SystemSpec(
            "perstep", lambda: SubprocessAdapter("perstep", command, _playwright_env()), True, True,
            "per-step Playwright agent, one model call per action",
        )
    if name == "browser_use":
        python = browser_use_python()
        if not Path(python).exists():
            raise ValueError(
                f"browser-use venv not found at {python}; create it outside the repo venv: "
                "uv venv /root/.cache/hydra-venvs/bu10 && uv pip install --python "
                "/root/.cache/hydra-venvs/bu10/bin/python browser-use==1.0.12"
            )
        return SystemSpec(
            "browser_use",
            lambda: SubprocessAdapter("browser_use", [python, str(BU_AGENT)], {"PYTHONPATH": ""}),
            True, True, "browser-use 1.0.x (judge off, CAPTCHA solver off)",
        )
    if ":" in name:
        module_name, _, attribute = name.partition(":")
        factory = getattr(importlib.import_module(module_name), attribute)
        sample = factory()
        return SystemSpec(
            sample.name, factory, bool(sample.uses_model), bool(sample.needs_browser), f"plug-in {name}"
        )
    raise ValueError(f"unknown system {name!r}: use reference, null, perstep, browser_use or module:factory")
