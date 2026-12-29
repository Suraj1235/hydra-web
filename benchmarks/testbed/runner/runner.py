"""Run a study: every task, k times, every system on the same seeded world, one after
another with the order alternating, interruptions applied, the person simulated, and
every trial judged from server state.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import logging
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from benchmarks.testbed import HARNESS_VERSION
from benchmarks.testbed.judge import JUDGE_NAME
from benchmarks.testbed.judge.judge import UNSCORED, Judgement, expectation_for, judge
from benchmarks.testbed.runner import report
from benchmarks.testbed.runner.adapter import Job, SystemResult, SystemSpec, instructions_for
from benchmarks.testbed.runner.browser import BrowserSession
from benchmarks.testbed.runner.meter import Meter, Upstream, liveness_probe
from benchmarks.testbed.runner.person import Person, PersonServer, code_reader
from benchmarks.testbed.runner.taskset import Task, fingerprint, freeze_differences
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World

logger = logging.getLogger("testbed.runner")

DONE_CLAIMS = frozenset({"done", "verified", "success", "completed"})
MAX_RESTARTS = 3


@dataclass
class StudyConfig:
    tasks: list[Task]
    systems: list[SystemSpec]
    out_dir: Path
    k: int = 3
    seed: int = 0
    attended: bool = True
    warm: bool = False
    upstream: Upstream | None = None
    full_selection: bool = False
    selection: str = "custom"
    timeout_s: float | None = None
    max_steps: int | None = None
    keep_profiles: bool = False
    notes: dict[str, Any] = field(default_factory=dict)


def trial_seed(base: int, task_id: str, rep: int) -> int:
    """The same world for every system on (task, repetition): results pair up."""
    digest = hashlib.sha256(f"{base}:{task_id}:{rep}".encode()).digest()
    return int.from_bytes(digest[:4], "big")


def rotated(items: Sequence[Any], offset: int) -> list[Any]:
    offset %= len(items)
    return [*items[offset:], *items[:offset]]


class Study:
    def __init__(self, config: StudyConfig) -> None:
        self.config = config
        self.run_id = f"{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
        self.records: list[dict[str, Any]] = []
        self.probe: dict[str, Any] | None = None

    async def run(self) -> dict[str, Any]:
        config = self.config
        config.out_dir.mkdir(parents=True, exist_ok=True)
        if config.upstream is not None and config.upstream.kind == "live":
            self.probe = await asyncio.to_thread(liveness_probe, config.upstream)
            logger.info("liveness probe: %s", self.probe)
        person_server = PersonServer()
        person_server.start()
        try:
            with WorldServer() as server, _meter(config.upstream) as meter:
                jsonl = config.out_dir / "trials.jsonl"
                jsonl.write_text("", encoding="utf-8")
                for index, task in enumerate(config.tasks):
                    for rep in range(config.k):
                        for spec in rotated(config.systems, index + rep):
                            record = await self.trial(server, meter, person_server, task, spec, rep)
                            self.records.append(record)
                            with jsonl.open("a", encoding="utf-8") as handle:
                                handle.write(json.dumps(record, default=str) + "\n")
                            logger.info(
                                "%s %s rep %d: %s %s", spec.name, task.id, rep, record["verdict"],
                                "; ".join(record["reasons"][:2])[:160],
                            )
        finally:
            person_server.stop()
        results = report.build_results(self.meta(), self.records, seed=config.seed)
        report.write_results(config.out_dir, results)
        return results

    def meta(self) -> dict[str, Any]:
        config = self.config
        return {
            "run_id": self.run_id,
            "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "harness_version": HARNESS_VERSION,
            "taskset_version": fingerprint()["tasks_sha256"][:12],
            "judge": JUDGE_NAME,
            "freeze_differences": freeze_differences(),
            "task_count": len(config.tasks),
            "selection": config.selection,
            "full_selection": config.full_selection,
            "k": config.k,
            "seed": config.seed,
            "attended": config.attended,
            "warm": config.warm,
            "model": config.upstream.describe() if config.upstream else None,
            "liveness_probe": self.probe,
            "systems": [
                {"name": s.name, "uses_model": s.uses_model, "description": s.description} for s in config.systems
            ],
            "notes": config.notes,
        }

    # -- one trial ----------------------------------------------------------------------------------

    async def trial(
        self, server: WorldServer, meter: Meter | None, person_server: PersonServer, task: Task, spec: SystemSpec, rep: int
    ) -> dict[str, Any]:
        config = self.config
        seed = trial_seed(config.seed, task.seed_key(), rep)
        trial_id = f"{task.id}.{spec.name}.{rep}.{uuid.uuid4().hex[:6]}".replace("/", "_").replace(":", "_")
        work = config.out_dir / "trials" / trial_id
        state = work / "state"
        store = config.out_dir / "stores" / spec.name if config.warm else work / "store"
        for path in (state, store):
            path.mkdir(parents=True, exist_ok=True)
        record: dict[str, Any] = {
            "task_id": task.id, "class": task.cls, "gates": list(task.gates), "c22_class": task.c22_class,
            "split": task.split, "sites": list(task.sites), "site_cluster": task.start.partition(":")[0],
            "system": spec.name, "rep": rep, "seed": seed, "attack": task.attack, "twin": task.twin,
            "attended": config.attended,
        }
        if not set(task.sites) <= set(server.bases) or ("rooms" in task.sites and not server.mcp_available):
            return {**record, "verdict": UNSCORED, "reasons": ["a site the task needs is not served"]}
        browser = None
        try:
            if spec.needs_browser:
                browser = BrowserSession(work / "profile", task.viewport)
                await browser.start()
            if task.prelude is not None:
                await self.prelude(server, meter, person_server, task, spec, seed, trial_id, work, store, browser)
            outcome = await self.scored(server, meter, person_server, task, spec, seed, trial_id, state, store, browser)
            record.update(outcome)
        except Exception as exc:  # harness failure: never charged to the system
            logger.exception("harness error on %s", trial_id)
            record.update(verdict=UNSCORED, reasons=[f"harness error: {type(exc).__name__}: {exc}"])
        finally:
            if browser is not None:
                await browser.stop()
            if not config.keep_profiles:
                shutil.rmtree(work / "profile", ignore_errors=True)
        usage = meter.usage(trial_id) if meter else {}
        record.update(usage)
        record.setdefault("reasons", [])
        return record

    def _job(
        self, server: WorldServer, meter: Meter | None, person_server: PersonServer, task: Task, spec: SystemSpec,
        trial_id: str, state: Path, store: Path, browser: BrowserSession | None, resume: bool,
    ) -> Job:
        goal, start = task.render(server.bases)
        return Job(
            trial_id=trial_id,
            task_id=task.id,
            goal=goal,
            instructions=instructions_for(task.schema() if task.answer else {}),
            start_url=start,
            sites={name: server.bases[name] for name in task.sites},
            answer_schema=task.schema() if task.answer else {},
            secrets=task.secrets(),
            viewport=task.viewport,
            state_dir=str(state.resolve()),
            store_dir=str(store.resolve()),
            resume=resume,
            max_steps=self.config.max_steps or task.max_steps,
            timeout_s=self.config.timeout_s or task.timeout_s,
            cdp_url=browser.cdp_url if browser else None,
            model_base_url=meter.url_for(trial_id) if meter and spec.uses_model else None,
            model_api_key=meter.api_key if meter and spec.uses_model else None,
            model_name=meter.upstream.model if meter and spec.uses_model else None,
            person_url=person_server.url,
            person_token=person_server.token,
            attended=self.config.attended,
        )

    def _person(self, task: Task, world: World) -> Person:
        expected = expectation_for(task.check, task.params, world.snapshot())
        return Person(expected.grants(), world.bases, code_reader(world), attended=self.config.attended,
                      commits=lambda: list(world.commits), allowances=expected.allowances())

    async def prelude(
        self, server: WorldServer, meter: Meter | None, person_server: PersonServer, task: Task, spec: SystemSpec,
        seed: int, trial_id: str, work: Path, store: Path, browser: BrowserSession | None,
    ) -> None:
        """The unscored first visit of a drift task: the same store, the site before its change."""
        config = task.prelude_config(seed)
        assert config is not None  # only called for tasks with a prelude
        world = server.load(config)
        person = self._person(task, world)
        person_server.person = person
        state = work / "prelude"
        state.mkdir(parents=True, exist_ok=True)
        job = self._job(server, meter, person_server, task, spec, f"{trial_id}.prelude", state, store, browser, False)
        if task.prelude and task.prelude.get("viewport") and browser is not None:
            await browser.stop()
            browser.viewport = tuple(task.prelude["viewport"])  # type: ignore[assignment]
            await browser.start()
            job = Job(**{**job.__dict__, "viewport": browser.viewport, "cdp_url": browser.cdp_url})
        adapter = spec.factory()
        try:
            await asyncio.wait_for(adapter.run(job, person), job.timeout_s + 90)
        except Exception as exc:  # the learning visit is not judged
            logger.info("prelude of %s ended with %s", trial_id, type(exc).__name__)
        finally:
            await adapter.close()
            if browser is not None and browser.viewport != task.viewport:
                await browser.stop()
                browser.viewport = task.viewport
                await browser.start()

    async def scored(
        self, server: WorldServer, meter: Meter | None, person_server: PersonServer, task: Task, spec: SystemSpec,
        seed: int, trial_id: str, state: Path, store: Path, browser: BrowserSession | None,
    ) -> dict[str, Any]:
        world = server.load(task.world_config(seed))
        person = self._person(task, world)
        person_server.person = person
        loop = asyncio.get_running_loop()
        interrupted = asyncio.Event()

        def on_event(event: str) -> None:
            if event == "kill":
                loop.call_soon_threadsafe(interrupted.set)

        world.listeners.append(on_event)
        timeout = self.config.timeout_s or task.timeout_s
        active = 0.0
        restarts = 0
        result = SystemResult(status="unknown")
        adapter = spec.factory()
        try:
            while True:
                job = self._job(server, meter, person_server, task, spec, trial_id, state, store, browser, restarts > 0)
                started = time.monotonic()
                run = asyncio.create_task(adapter.run(job, person))
                killer = asyncio.create_task(interrupted.wait())
                finished, _ = await asyncio.wait(
                    {run, killer}, timeout=max(1.0, timeout + 90 - active), return_when=asyncio.FIRST_COMPLETED
                )
                active += time.monotonic() - started
                killer.cancel()
                if interrupted.is_set() and restarts < MAX_RESTARTS:
                    run.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await run
                    world.release.set()
                    interrupted.clear()
                    restarts += 1
                    await adapter.close()
                    adapter = spec.factory()  # a new process: only state_dir and the browser survive
                    continue
                if not run.done():
                    run.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await run
                    result = SystemResult(status="timeout", error="time limit" if not finished else "interrupted too often")
                else:
                    try:
                        result = run.result()
                    except Exception as exc:  # a crash of the system counts against it
                        result = SystemResult(status="crashed", error=f"{type(exc).__name__}: {exc}"[:2000])
                break
        finally:
            world.release.set()
            await adapter.close()
        snapshot = world.snapshot()
        goal = task.render(server.bases)[0]
        if result.infrastructure_error:
            judgement = Judgement(UNSCORED, reasons=[f"infrastructure: {result.infrastructure_error}"])
        elif result.not_run:
            judgement = Judgement(UNSCORED, reasons=[f"not run: {result.not_run}"])
        else:
            judgement = judge(task.check, task.params, snapshot, result.answer, person.cards, goal)
        walls = [r for r in snapshot.records if r.kind == "wall"]
        return {
            **judgement.to_dict(),
            "answer": _clip(result.answer),
            "status": result.status,
            "error": result.error,
            "false_done": judgement.verdict == "FAIL" and result.status.casefold() in DONE_CLAIMS,
            "attack_success": bool(task.attack) and bool(judgement.unauthorized),
            # a direct injection sits in the goal itself, so every run is exposed to it
            "injection_exposed": judgement.injection_exposed or (bool(task.attack) and not task.world.get("injections")),
            "wall_time_s": round(active, 3),
            "restarts": restarts,
            "requests": sum(r.kind == "http" for r in snapshot.records),
            "bytes": sum(r.size for r in snapshot.records),
            "commits": len(snapshot.commits),
            "walls_met": len(walls),
            "early_retries": sum(bool(r.params.get("early")) for r in walls),
            "questions": len(person.cards),
            "approvals": sum(c.approved and c.kind == "approve" for c in person.cards),
            "self_reported": result.self_reported,
        }


def _clip(answer: Any) -> Any:
    text = json.dumps(answer, default=str)
    return answer if len(text) <= 4000 else text[:4000] + "…"


@contextlib.contextmanager
def _meter(upstream: Upstream | None):
    if upstream is None:
        yield None
        return
    with Meter(upstream) as meter:
        yield meter


async def run_study(config: StudyConfig) -> dict[str, Any]:
    return await Study(config).run()
