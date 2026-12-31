"""Run the frozen subsets for Hydra and browser-use, one JSON line per task and system.

    with_bedrock.py aside.sh python -m benchmarks.external.run --out DIR [--jobs 6]

It needs ``HYDRA_LLM_BASE_URL``/``HYDRA_LLM_API_KEY``/``HYDRA_MODEL``. A task that already has a
scored line in ``DIR/results.jsonl`` is skipped, so the same command is run again until it says
nothing is left. No task is started that could outlast ``--chunk-seconds``. Both systems get a
task next to each other, taking turns to go first.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from playwright.async_api import async_playwright

from benchmarks.testbed.runner.browser import BrowserSession

from . import report, score, subsets
from .common import instructions
from .meter import Meter

SYSTEMS = ("hydra", "browser_use")
REPO = Path(__file__).resolve().parents[2]
BU_PYTHON = os.environ.get("TESTBED_BROWSER_USE_PYTHON", "/root/.cache/hydra-venvs/bu10/bin/python")
VIEWPORT = (1280, 800)  # Hydra's wide screen, so both see pages at one size
#: Time a task may take past its limit: the worker is then killed, and the answer is judged.
GRACE_S = 90.0
AFTER_S = 150.0


async def work(command: list[str], job: dict[str, Any], folder: Path, env: dict[str, str]) -> dict[str, Any]:
    """Run one worker in its own process group and read what it wrote."""

    job_path, result_path = folder / "job.json", folder / "result.json"
    job_path.write_text(json.dumps(job), encoding="utf-8")
    job_path.chmod(0o600)
    with open(folder / "system.log", "ab") as log:
        process = await asyncio.create_subprocess_exec(
            *command, str(job_path), str(result_path), stdout=log, stderr=log, env=env, cwd=str(folder),
            start_new_session=True)
        try:
            await asyncio.wait_for(process.wait(), job["timeout_s"] + GRACE_S)
        except asyncio.TimeoutError:
            return {"answer": "", "status": "timeout", "error": "killed at the time limit"}
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)  # nothing a task started outlives it
            await process.wait()
            job_path.unlink(missing_ok=True)
    if not result_path.exists():
        tail = (folder / "system.log").read_text(encoding="utf-8", errors="replace")[-800:]
        return {"answer": "", "status": "crashed", "error": f"exit {process.returncode}: {tail}"}
    return json.loads(result_path.read_text(encoding="utf-8"))


async def photograph_browser(session: BrowserSession, path: Path) -> str | None:
    """The page browser-use was on when it finished, from the runner's own browser."""

    front = await session.current_url()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(session.cdp_url or "")
        pages = [p for c in browser.contexts for p in c.pages if p.url.startswith("http")]
        if not pages:
            return None
        page = next((p for p in pages if p.url == front), pages[-1])
        await page.screenshot(path=str(path), timeout=20_000)
        return page.url


async def photograph_url(url: str, path: Path) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": VIEWPORT[0], "height": VIEWPORT[1]})
        await page.goto(url, timeout=45_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3_000)
        await page.screenshot(path=str(path), timeout=20_000)
        await browser.close()


class Runner:
    def __init__(self, out: Path, meter: Meter, model: str, timeout_s: float, commit: str) -> None:
        self.out, self.meter, self.model, self.timeout_s, self.commit = out, meter, model, timeout_s, commit

    async def one(self, task: subsets.Task, system: str) -> dict[str, Any]:
        stamp = int(time.time() * 1000)
        folder = self.out / "runs" / f"{task.bench}-{task.id}-{system}-{stamp}".replace(" ", "_")
        folder.mkdir(parents=True)
        tag = f"t{stamp}-{system}-{task.id}".replace(" ", "_")
        today = date.today()
        shot = folder / "final.png"
        job = {"goal": task.goal, "start_url": task.start_url, "instructions": instructions(task.bench, today),
               "today": today.isoformat(), "timeout_s": self.timeout_s, "state_dir": str(folder / "state"),
               "screenshot": str(shot)}
        (folder / "state").mkdir()
        started, at = time.monotonic(), datetime.now(timezone.utc).isoformat(timespec="seconds")
        if system == "hydra":
            env = {**os.environ, "PYTHONPATH": str(REPO), "HYDRA_LLM_BASE_URL": self.meter.base(tag),
                   "HYDRA_LLM_API_KEY": self.meter.key, "HYDRA_LLM_MODEL": self.model, "HYDRA_LLM_IMAGES": "1"}
            result = await work([sys.executable, "-m", "benchmarks.external.hydra_worker"], job, folder, env)
            seconds = time.monotonic() - started
        else:
            session = BrowserSession(folder / "profile", VIEWPORT)
            await session.start()
            try:
                started = time.monotonic()
                job.update(cdp_url=session.cdp_url, model_base_url=self.meter.base(tag),
                           model_api_key=self.meter.key, model_name=self.model)
                result = await work([BU_PYTHON, str(Path(__file__).with_name("bu_worker.py"))], job, folder,
                                    {**os.environ, "PYTHONPATH": ""})
                seconds = time.monotonic() - started
                try:
                    result["final_url"] = await photograph_browser(session, shot)
                except Exception as error:  # noqa: BLE001 - judged without a picture, and recorded
                    result["screenshot_error"] = type(error).__name__
            finally:
                await session.stop()
        if not shot.exists() and str(result.get("final_url") or "").startswith("http"):
            try:  # Hydra answered from a fetched page, or a browser was killed: show the judge that address
                await photograph_url(result["final_url"], shot)
                result["screenshot_of_url"] = True
            except Exception as error:  # noqa: BLE001
                result["screenshot_error"] = type(error).__name__
        usage = self.meter.take(tag)
        line = {"bench": task.bench, "id": task.id, "site": task.site, "system": system, "success": None,
                "score": None, "seconds": round(seconds, 1), **usage.record(),
                "status": result.get("status"), "answer": str(result.get("answer") or "")[:4000],
                "error": result.get("error"), "final_url": result.get("final_url"),
                "screenshot": shot.exists(), "screenshot_of_url": bool(result.get("screenshot_of_url")),
                "cards": result.get("cards", []), "timeout_s": self.timeout_s, "model": self.model,
                "commit": self.commit, "at": at, "run_dir": folder.name,
                "infrastructure": bool(usage.model_errors and not result.get("answer"))}
        if not line["infrastructure"]:
            try:
                await self.judge(task, line, shot, f"judge-{tag}")
            except Exception as error:  # noqa: BLE001 - unscored: the task is run again next time
                line.update(infrastructure=True, error=f"scoring: {type(error).__name__}: {error}"[:600])
        judged = self.meter.take(f"judge-{tag}")
        line.update(judge_calls=judged.model_calls, judge_usd=judged.usd)
        return line

    async def judge(self, task: subsets.Task, line: dict[str, Any], shot: Path, tag: str) -> None:
        if task.bench == "webvoyager":
            png = shot.read_bytes() if shot.exists() else None
            passed, words = await asyncio.to_thread(
                score.judge, self.meter.base(tag), self.meter.key, self.model, task.goal, line["answer"], png)
            line.update(success=passed, score=None if passed is None else float(passed), judge=words[:2000])
        else:
            [(accuracy, answered)] = await asyncio.to_thread(score.assistantbench, [(line["answer"], task.gold)])
            line.update(success=accuracy >= 0.999, score=round(accuracy, 4), answered=bool(answered))


def queue(benches: list[str], systems: list[str], pilot: bool, only: list[str],
          data: Path = subsets.DATA) -> list[tuple[subsets.Task, str]]:
    """Every (task, system): benchmarks interleaved, both systems side by side, taking turns to go first."""

    per_bench = [[t for t in subsets.load(b, pilot=pilot, data=data) if not only or t.id in only]
                 for b in benches]
    tasks = [b[i] for i in range(max(map(len, per_bench), default=0)) for b in per_bench if i < len(b)]
    return [(task, system) for i, task in enumerate(tasks)
            for system in (systems if i % 2 == 0 else systems[::-1])]


async def run(args: argparse.Namespace) -> None:
    out: Path = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    results = out / "results.jsonl"
    done = {report.key(r) for r in report.scored(report.read(out))}
    pending = [(t, s) for t, s in queue(args.bench or list(subsets.BENCHES), args.system or list(SYSTEMS),
                                        args.pilot, args.task or [])
               if (t.bench, t.id, s) not in done]
    commit = subprocess.run(["git", "describe", "--always", "--dirty", "--abbrev=12"], cwd=REPO,
                            capture_output=True, text=True).stdout.strip()
    begun = time.monotonic()
    spent = sum(r["usd"] + r["judge_usd"] for r in report.read(out))
    print(f"{len(pending)} to run, {len(done)} already scored, ${spent:.2f} spent in {out}", flush=True)
    with Meter(os.environ["HYDRA_LLM_BASE_URL"], os.environ["HYDRA_LLM_API_KEY"]) as meter:
        runner = Runner(out, meter, os.environ["HYDRA_MODEL"], args.timeout, commit)

        async def worker() -> None:
            nonlocal spent
            while pending:
                if time.monotonic() - begun + args.timeout + GRACE_S + AFTER_S > args.chunk_seconds:
                    return
                if spent >= args.max_usd:
                    return
                task, system = pending.pop(0)
                try:
                    line = await runner.one(task, system)
                except Exception as error:  # noqa: BLE001 - the harness failed, not the system: run it again
                    print(f"harness error {task.bench} {task.id} {system}: {type(error).__name__}: {error}",
                          flush=True)
                    continue
                spent += line["usd"] + line["judge_usd"]
                with results.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(line) + "\n")
                print(f"{line['bench']:14} {line['id']:28} {system:11} success={line['success']} "
                      f"{line['seconds']:.0f}s {line['model_calls']} calls ${line['usd']:.2f} "
                      f"total ${spent:.2f}" + (" INFRASTRUCTURE" if line["infrastructure"] else ""), flush=True)

        await asyncio.gather(*(worker() for _ in range(args.jobs)))
    print(report.summary(report.read(out)))
    (out / "summary.md").write_text(report.summary(report.read(out)), encoding="utf-8")
    left = len(pending)
    why = f"spending limit ${args.max_usd:.0f} reached" if spent >= args.max_usd else "chunk time used up"
    print(f"{left} not started ({why}); run the same command again" if left else "nothing left to start")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--bench", action="append", choices=subsets.BENCHES)
    parser.add_argument("--system", action="append", choices=SYSTEMS)
    parser.add_argument("--task", action="append", help="only these task ids")
    parser.add_argument("--pilot", action="store_true", help="run tasks outside the frozen subsets")
    parser.add_argument("--jobs", type=int, default=6, help="tasks run at once")
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds per task, for both systems")
    parser.add_argument("--chunk-seconds", type=float, default=1650.0)
    parser.add_argument("--max-usd", type=float, default=30.0, help="start no task once this much is spent")
    asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    main()
