"""Run the live tasks and record pass, seconds, model calls and requests.

``python -m benchmarks.live.run --out results.jsonl [--task ID]...`` with the model in
``HYDRA_LLM_BASE_URL``. Tasks already in the file are not run again. Hydra goes as
itself, obeys robots.txt, keeps to one request a second per host and can write nothing.
``--check-only`` runs the checkers alone, with no model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from hydra_aci.core import api
from hydra_aci.core.collect import collect
from hydra_aci.core.ports import RunOptions
from hydra_aci.core.watch import ReadOnlyGate

from .tasks import TASKS, Task

AGENT = "HydraLiveCheck/1.0 (read-only evaluation)"
_last: dict[str, float] = {}
_robots: dict[str, RobotFileParser] = {}


def _fetch(url: str) -> str:
    host = urlsplit(url).netloc
    time.sleep(max(0.0, 1.0 - (time.monotonic() - _last.get(host, 0.0))))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=30) as got:
            return str(got.read().decode("utf-8", "replace"))
    finally:
        _last[host] = time.monotonic()


def get(url: str) -> str:
    """The checker's own read: only what robots.txt allows."""

    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if origin not in _robots:
        rules = _robots[origin] = RobotFileParser()
        try:
            rules.parse(_fetch(origin + "/robots.txt").splitlines())
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            rules.parse([])
    if not _robots[origin].can_fetch(AGENT, url):
        raise PermissionError(f"robots.txt disallows the checker: {url}")
    return _fetch(url)


def _norm(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).casefold().replace("£", "").strip().strip("\"'“”.")
    return " ".join(re.sub(r"[“”]", "", text).split())


def right_value(expected: str, values: list[Any]) -> bool:
    """One returned value states the answer, without much else around it."""

    want = _norm(expected)
    for value in values:
        got = _norm(value)
        if got == want or (len(got) <= len(want) + 40 and re.search(rf"(?<![\w.]){re.escape(want)}(?![\w]|\.\d)", got)):
            return True
    return False


def score(expected: list[dict[str, str]], rows: list[dict[str, Any]]) -> tuple[float, float]:
    """Precision and recall of whole records, matched on the expected fields by position of their values."""

    want = [sorted(_norm(v) for v in record.values()) for record in expected]
    got = [sorted(_norm(v) for v in row.values() if v is not None) for row in rows]
    left, hit = list(want), 0
    for record in got:
        match = next((w for w in left if all(v in record for v in w)), None)
        if match is not None:
            left.remove(match)
            hit += 1
    return hit / max(1, len(got)), hit / max(1, len(want))


async def run_task(task: Task, timeout_s: float) -> dict[str, Any]:
    model = api.model_from_env()
    if model is None:
        raise SystemExit("set HYDRA_LLM_BASE_URL (handoff/serve_model.sh)")
    out: dict[str, Any] = {"id": task.id, "passed": False, "status": "error", "model_calls": 0, "requests": 0}
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as folder:
        hydra = api.Hydra(model, store_path=Path(folder) / "core.db", gate=ReadOnlyGate())
        try:
            async with hydra:
                hydra.egress.crawl = True  # robots rules bind every request of this run
                async with asyncio.timeout(timeout_s):
                    if task.collect:
                        found = await collect(hydra, task.goal, task.url)
                        out.update(status=found.status, model_calls=found.model_calls, detail=found.reason,
                                   got=[row["values"] for row in found.rows])
                    else:
                        result = await hydra.run(task.goal, task.url, RunOptions(read_only=True))
                        values = result.answer.values if result.answer else ()
                        out.update(status=result.status.value, model_calls=result.cost.model_calls,
                                   got=[v.model_dump(mode="json")["value"] for v in values],
                                   answer=result.answer.text if result.answer else "",
                                   detail="; ".join(c.detail for c in result.causes))
        except TimeoutError:
            out["detail"] = f"no result in {timeout_s:.0f} s"
        except Exception as error:  # noqa: BLE001 - a crash is a failed task, and is reported
            out["detail"] = f"{type(error).__name__}: {error}"[:300]
        out["seconds"] = round(time.monotonic() - started, 1)
        out["requests"] = hydra.timings.requests
    try:
        expected = task.expect(get)
    except Exception as error:  # noqa: BLE001
        out["checker_error"] = f"{type(error).__name__}: {error}"[:300]
        return out
    out["expected"] = expected
    if isinstance(expected, list):
        precision, recall = score(expected, out.get("got", []))
        out.update(precision=round(precision, 3), recall=round(recall, 3),
                   passed=precision >= 0.98 and recall >= 0.98)
    else:
        out["passed"] = out["status"] == "verified" and right_value(str(expected), out.get("got", []))
    return out


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    parser.add_argument("--task", action="append")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    tasks = [t for t in TASKS if not args.task or t.id in args.task]
    if args.check_only:
        for task in tasks:
            try:
                expected = task.expect(get)
                print(task.id, f"{len(expected)} records" if isinstance(expected, list) else repr(expected))
            except Exception as error:  # noqa: BLE001
                print(task.id, "CHECKER ERROR", type(error).__name__, error)
        return
    if args.out is None:
        parser.error("--out FILE")
    done = {json.loads(line)["id"] for line in args.out.read_text().splitlines()} if args.out.exists() else set()
    for task in tasks:
        if task.id not in done:
            result = await run_task(task, args.timeout)
            with args.out.open("a", encoding="utf-8") as file:
                file.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")
            print(task.id, "PASS" if result["passed"] else "FAIL", result["status"], result["seconds"], "s",
                  result["model_calls"], "calls", result["requests"], "requests", flush=True)
    rows = [json.loads(line) for line in args.out.read_text().splitlines()]
    print(f"passed {sum(r['passed'] for r in rows)}/{len(rows)}, {sum(r['seconds'] for r in rows):.0f} s, "
          f"{sum(r['model_calls'] for r in rows)} model calls, {sum(r['requests'] for r in rows)} requests")


if __name__ == "__main__":
    asyncio.run(main())
