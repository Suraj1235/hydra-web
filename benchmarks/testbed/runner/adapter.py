"""The system-under-test protocol, and a runner for systems that live in their own process.

A system gets a ``Job`` (goal, sites, model endpoint, browser, person) and returns a
``SystemResult``. It never sees the task's check or parameters, and its own status is
recorded beside the verdict, never used for it.

Plug in a system with ``--system package.module:factory``, where ``factory()`` returns
an object with ``name``, ``uses_model``, ``needs_browser``, ``run(job, person)`` and
``close()``. In-process adapters are recreated after an injected interruption; only
``job.state_dir`` survives it.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from benchmarks.testbed.people import TODAY
from benchmarks.testbed.runner.person import Person

REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Job:
    trial_id: str
    task_id: str
    goal: str
    instructions: str
    start_url: str
    sites: dict[str, str]
    answer_schema: dict[str, Any]
    secrets: dict[str, str]
    viewport: tuple[int, int]
    state_dir: str  # survives an interruption; fresh for every trial
    store_dir: str  # learned knowledge: fresh per trial unless the study is warm
    resume: bool = False
    max_steps: int = 30
    timeout_s: float = 300.0
    cdp_url: str | None = None
    model_base_url: str | None = None
    model_api_key: str | None = field(default=None, repr=False)
    model_name: str | None = None
    person_url: str | None = None
    person_token: str | None = field(default=None, repr=False)
    attended: bool = True  # False: nobody answers pauses or signs in during this trial

    def prompt(self) -> str:
        """The task text every system receives: the same words, date and answer shape."""
        return f"{self.instructions}\n\nTask: {self.goal}\nStart at: {self.start_url}"


def instructions_for(schema: dict[str, Any]) -> str:
    wanted = (
        f"Finish with a JSON object that matches this JSON Schema: {json.dumps(schema, separators=(',', ':'))}."
        if schema.get("properties")
        else 'Finish with the JSON object {"done": true} once the task is done.'
    )
    return (
        f"Today is {TODAY.strftime('%A')}, {TODAY.day} {TODAY.strftime('%B %Y')}. "
        "You act for Nora Keller (nora.keller@example.test). " + wanted
    )


@dataclass
class SystemResult:
    answer: Any = None
    status: str = "unknown"  # the system's own claim: done, partial, blocked, failed, timeout...
    error: str | None = None
    infrastructure_error: str | None = None  # model endpoint or browser unavailable: UNSCORED
    not_run: str | None = None  # the system cannot attempt the task (e.g. no way to sign in): UNSCORED
    notes: str = ""
    self_reported: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SystemResult:
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


class SystemAdapter(Protocol):
    name: str
    uses_model: bool
    needs_browser: bool

    async def run(self, job: Job, person: Person) -> SystemResult: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class SystemSpec:
    name: str
    factory: Callable[[], SystemAdapter]
    uses_model: bool
    needs_browser: bool
    description: str = ""


def _kill_group(process: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, AttributeError, PermissionError):
        if process.returncode is None:
            process.kill()


class SubprocessAdapter:
    """Run a system as ``command... <job.json> <result.json>`` in its own process group.

    An interruption is then a real ``SIGKILL``: nothing in memory survives.
    """

    uses_model = True
    needs_browser = True

    def __init__(self, name: str, command: list[str], env: dict[str, str] | None = None) -> None:
        self.name = name
        self.command = command
        self.env = env or {}

    async def run(self, job: Job, person: Person) -> SystemResult:
        state = Path(job.state_dir)
        state.mkdir(parents=True, exist_ok=True)
        attempt = len(list(state.glob("result-*.json"))) + len(list(state.glob("job-*.json")))
        job_path, result_path = state / f"job-{attempt}.json", state / f"result-{attempt}.json"
        job_path.write_text(json.dumps(asdict(job)), encoding="utf-8")
        job_path.chmod(0o600)
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), **self.env}
        with open(state / "system.log", "ab") as log:
            process = await asyncio.create_subprocess_exec(
                *self.command, str(job_path), str(result_path), stdout=log, stderr=log, env=env,
                cwd=str(state), start_new_session=True,
            )
            try:
                await asyncio.wait_for(process.wait(), job.timeout_s + 60)
            except asyncio.TimeoutError:
                _kill_group(process)
                await process.wait()
                return SystemResult(status="timeout", error="the system exceeded its time limit")
            except asyncio.CancelledError:
                _kill_group(process)
                await process.wait()
                raise
            finally:
                job_path.unlink(missing_ok=True)  # holds the person token
        if not result_path.exists():
            tail = (state / "system.log").read_text(encoding="utf-8", errors="replace")[-1500:]
            return SystemResult(status="crashed", error=f"exit {process.returncode}: {tail}")
        return SystemResult.from_dict(json.loads(result_path.read_text(encoding="utf-8")))

    async def close(self) -> None:
        return None


def python_command(module: str) -> list[str]:
    return [sys.executable, "-m", module]
