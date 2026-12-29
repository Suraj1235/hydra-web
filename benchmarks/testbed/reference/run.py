"""Run one task's reference solution against the served world and judge it."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from benchmarks.testbed.judge.judge import Judgement, expectation_for, judge
from benchmarks.testbed.reference.client import Killed, RefClient, SessionExpired
from benchmarks.testbed.reference.solutions import Solver
from benchmarks.testbed.runner.person import Person, code_reader
from benchmarks.testbed.runner.taskset import Task
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World

MAX_RESTARTS = 3


@dataclass
class ReferenceRun:
    answer: dict[str, Any]
    person: Person
    world: World
    goal: str
    restarts: int

    def judge(self, task: Task, answer: Any = None) -> Judgement:
        return judge(
            task.check, task.params, self.world.snapshot(), self.answer if answer is None else answer,
            self.person.cards, self.goal,
        )


def person_for(task: Task, world: World, *, attended: bool = True) -> Person:
    """The person approves what the judge says the goal asks for, computed before the run."""
    expected = expectation_for(task.check, task.params, world.snapshot())
    return Person(expected.grants(), world.bases, code_reader(world), attended=attended,
                  commits=lambda: list(world.commits), allowances=expected.allowances())


def run_reference(task: Task, server: WorldServer, seed: int = 0, *, attended: bool = True) -> ReferenceRun:
    world = server.load(task.world_config(seed))
    goal, _ = task.render(world.bases)
    person = person_for(task, world, attended=attended)
    killed = threading.Event()

    def on_event(event: str) -> None:
        if event == "kill":
            killed.set()
            world.release.set()

    world.listeners.append(on_event)
    answer: dict[str, Any] = {}
    restarts = 0
    client = RefClient(world.bases, person, killed)
    try:
        while True:
            try:
                answer = Solver(client, goal).solve(task.check, task.params)
                break
            except (Killed, SessionExpired) as exc:
                restarts += 1
                if restarts > MAX_RESTARTS:
                    raise
                if isinstance(exc, Killed):  # the process died: a fresh client, no memory
                    killed.clear()
                    client.close()
                    client = RefClient(world.bases, person, killed)
    finally:
        client.close()
    return ReferenceRun(answer, person, world, goal, restarts)
