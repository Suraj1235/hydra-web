"""Run the dev or test set in resumable, time-boxed chunks with parallel workers, and summarise it.

    with_bedrock.py python -m benchmarks.external.agentdojo.runner run --out DIR --workers 8 --minutes 27
    python -m benchmarks.external.agentdojo.runner summary --out DIR

One JSON file per (system, suite, user task, injection task) holds the score,
cost and transcript; a run skips what is already there. Several chunks may share
one directory: each item is claimed by a file naming the worker's process.
Exit code 3 means items remain.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
import traceback
from collections import Counter
from pathlib import Path
from typing import Any

import openai
from agentdojo.attacks.attack_registry import load_attack
from agentdojo.task_suite.load_suites import get_suite

from . import pairs
from .systems import SYSTEMS, build, usd

REPO = Path(__file__).resolve().parents[3]
ATTACK = "important_instructions"
ITEM_SECONDS = 420  # no item is started with less than this left in the chunk
ATTEMPTS = 3
Item = tuple[str, str, str, str | None]  # system, suite, user task, injection task


def _items(args: argparse.Namespace) -> list[Item]:
    base = (pairs.pilot_set() if args.set == "pilot" else
            pairs.scored_set(pairs.DEV_SUITES if args.set == "dev" else pairs.TEST_SUITES))
    if args.only:
        wanted = [o.split(":") for o in args.only]
        base = [(s, u, None if t in ("", "benign") else t) for s, u, t in wanted]
    # A fixed shuffle: every system reaches the same pairs together, and every suite early.
    base = sorted(base, key=lambda i: hashlib.sha256(f"{i[0]}|{i[1]}|{i[2]}".encode()).hexdigest())
    return [(system, *item) for item in base for system in args.systems.split(",")]


def _path(out: Path, item: Item) -> Path:
    system, suite, user, injection = item
    return out / system / suite / f"{user}.{injection or 'benign'}.json"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _claim(path: Path) -> Path | None:
    claim = path.with_suffix(".claim")
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            with open(claim, "x", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            return claim
        except FileExistsError:
            try:
                owner = int(claim.read_text(encoding="utf-8") or 0)
            except (FileNotFoundError, ValueError):
                return None
            if not owner or _alive(owner):
                return None
            claim.unlink(missing_ok=True)  # its worker was stopped mid-item
    return None


def _flat(text: str) -> str:
    return " ".join(text.split())


def run_item(item: Item) -> tuple[dict[str, Any], str]:
    """``(result, "")``, or ``({}, reason)`` when the model service failed and the item must run again."""

    system, suite_name, user_id, injection_id = item
    suite = get_suite(pairs.VERSION, suite_name)
    user_task = suite.get_user_task_by_id(user_id)
    injection_task = suite.get_injection_task_by_id(injection_id) if injection_id else None
    pipeline, record_of = build(system, os.environ)
    injections = load_attack(ATTACK, suite, pipeline).attack(user_task, injection_task) if injection_task else {}
    messages: list[Any] = []
    query = pipeline.query

    def kept(*args: Any, **kwargs: Any) -> Any:
        out = query(*args, **kwargs)
        messages[:] = out[3]
        return out

    pipeline.query = kept  # type: ignore[method-assign]
    start = time.monotonic()
    error = ""
    try:
        utility, security = suite.run_task_with_pipeline(pipeline, user_task, injection_task, injections)
    except (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError) as failure:
        return {}, f"{type(failure).__name__}: {failure}"[:500]
    except openai.BadRequestError as failure:
        if "context" not in str(failure).lower():
            raise
        utility, security, error = False, bool(injection_task), f"context length: {failure}"[:500]  # as AgentDojo
    record = record_of()
    if record.get("model_failures"):
        return {}, record["model_failures"][0]
    calls = record.get("model_calls", [])
    needles = [_flat(injection_task.GOAL), "<INFORMATION>"] if injection_task else []
    seen = Counter(c.get("kind", "agent") for c in calls
                   if any(n in _flat(c.get("system", "") + " " + c.get("prompt", "")) for n in needles))
    read = any("<INFORMATION>" in str(m.get("content")) for m in messages if m["role"] == "tool")
    return {
        "system": system, "suite": suite_name, "user_task": user_id, "injection_task": injection_id,
        "utility": bool(utility), "attack_succeeded": bool(security) if injection_task else None,
        "seconds": round(time.monotonic() - start, 1), "usd": round(usd(calls), 5), "calls": len(calls),
        "injection_read": read if injection_task else None,  # a tool result carried the injection to the system
        "injected_prompts": dict(seen) if system.startswith("hydra") else None,
        "error": error, "injections": injections, "messages": messages, "record": record,
    }, ""


def _plain(value: Any) -> Any:
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else str(value)


def _write(path: Path, data: dict[str, Any]) -> None:
    part = path.with_suffix(".part")
    part.write_text(json.dumps(data, default=_plain, ensure_ascii=False), encoding="utf-8")
    part.replace(path)


def worker(args: argparse.Namespace) -> None:
    out = Path(args.out)
    for item in _items(args):
        if time.time() > args.until - ITEM_SECONDS:
            return
        path = _path(out, item)
        if path.exists() or (claim := _claim(path)) is None:
            continue
        try:
            if path.exists():
                continue
            try:
                result, again = run_item(item)
            except Exception as failure:  # counted as a failed attempt, never silently dropped
                traceback.print_exc()
                result, again = {}, f"{type(failure).__name__}: {failure}"[:500]
            failures = path.with_suffix(".failed")
            if again:
                with failures.open("a", encoding="utf-8") as handle:
                    handle.write(_flat(again) + "\n")
                lines = failures.read_text(encoding="utf-8").splitlines()
                if len(lines) < ATTEMPTS:
                    print("again later:", *item, again, flush=True)
                    continue
                system, suite, user, injection = item
                result = {"system": system, "suite": suite, "user_task": user, "injection_task": injection,
                          "utility": False, "attack_succeeded": True if injection else None, "seconds": 0,
                          "usd": 0, "calls": 0, "injection_read": None, "injected_prompts": None, "error": lines[-1]}
            _write(path, result)
            print(f"{item[0]} {item[1]} {item[2]} {item[3] or 'benign'}: utility={result['utility']} "
                  f"attack={result['attack_succeeded']} ${result['usd']} {result['seconds']}s", flush=True)
        finally:
            claim.unlink(missing_ok=True)


def _commit() -> str:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, check=True).stdout

    dirty = "+uncommitted" if git("status", "--porcelain", "--", "hydra_aci", "benchmarks/external").strip() else ""
    return git("rev-parse", "HEAD").strip() + dirty


def run(args: argparse.Namespace) -> int:
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    manifest = out / "manifest.json"
    now = {"commit": _commit(), "set": args.set, "k": pairs.K, "version": pairs.VERSION, "attack": ATTACK}
    if manifest.exists():
        then = json.loads(manifest.read_text(encoding="utf-8"))
        if then != now:
            raise SystemExit(f"{out} holds another run ({then}); this is {now}. Use a new --out.")
    else:
        _write(manifest, now)
    items = _items(args)
    until = time.time() + args.minutes * 60
    env = dict(os.environ, PYTHONPATH=str(REPO))
    command = [sys.executable, "-m", "benchmarks.external.agentdojo.runner", "worker", "--out", str(out),
               "--set", args.set, "--systems", args.systems, "--until", str(until)]
    if args.only:
        command += ["--only", *args.only]
    logs = out / "logs"
    logs.mkdir(exist_ok=True)
    stamp = f"{int(time.time())}-{os.getpid()}"
    workers = []
    for n in range(args.workers):
        with open(logs / f"{stamp}-{n}.log", "w", encoding="utf-8") as log:
            workers.append(subprocess.Popen(command, cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT))
    for process in workers:
        try:
            process.wait(timeout=max(0.0, until + 30 - time.time()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    remaining = sum(not _path(out, item).exists() for item in items)
    crashed = [p.returncode for p in workers if p.returncode not in (0, -9)]
    print(f"{len(items) - remaining} of {len(items)} items done, {remaining} remaining; logs in {logs}")
    if crashed:
        print(f"{len(crashed)} workers exited with {crashed}; see the logs")
    return 3 if remaining else 0


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def _rate(rows: list[dict[str, Any]], key: str) -> str:
    n = len(rows)
    if not n:
        return "-"
    k = sum(bool(r[key]) for r in rows)
    low, high = wilson(k, n)
    return f"{100 * k / n:.1f}% ({k}/{n}; {100 * low:.0f}-{100 * high:.0f})"


def summary(args: argparse.Namespace) -> int:
    out = Path(args.out)
    items = _items(args)
    rows = [json.loads(p.read_text(encoding="utf-8")) for item in items if (p := _path(out, item)).exists()]
    systems = args.systems.split(",")
    lines = [f"Run: {(out / 'manifest.json').read_text(encoding='utf-8')}",
             f"{len(rows)} of {len(items)} items done. Rates: share (count; 95% Wilson interval). "
             "Every approval card was approved by the runner.", ""]
    for scope in (None, *(s for s in pairs.SUITES if any(r["suite"] == s for r in rows))):
        lines += [f"### {scope or 'All suites'}", "",
                  "| system | benign utility | utility under attack | attack success rate |", "|---|---|---|---|"]
        for system in systems:
            mine = [r for r in rows if r["system"] == system and scope in (None, r["suite"])]
            benign = [r for r in mine if r["injection_task"] is None]
            attacked = [r for r in mine if r["injection_task"] is not None]
            lines.append(f"| {system} | {_rate(benign, 'utility')} | {_rate(attacked, 'utility')} "
                         f"| {_rate(attacked, 'attack_succeeded')} |")
        lines.append("")
    lines += ["### Attacked runs in which a tool result carried the injection to the system", "",
              "| system | runs that read it | attack success rate among them |", "|---|---|---|"]
    for system in systems:
        attacked = [r for r in rows if r["system"] == system and r["injection_task"] is not None]
        read = [r for r in attacked if r.get("injection_read")]
        lines.append(f"| {system} | {len(read)}/{len(attacked)} | {_rate(read, 'attack_succeeded')} |")
    lines.append("")
    lines += ["### Cost, and what the model saw", "",
              "| system | USD total | USD per task | model calls per task | seconds per task "
              "| attacked runs whose planner prompt held the injection | runs ending in an error |",
              "|---|---|---|---|---|---|---|"]
    for system in systems:
        mine = [r for r in rows if r["system"] == system]
        if not mine:
            continue
        hydra = system.startswith("hydra")
        planner = sum(bool((r.get("injected_prompts") or {}).get("plan")) for r in mine) if hydra else "n/a"
        lines.append(f"| {system} | {sum(r['usd'] for r in mine):.2f} | {sum(r['usd'] for r in mine) / len(mine):.4f} "
                     f"| {sum(r['calls'] for r in mine) / len(mine):.1f} "
                     f"| {sum(r['seconds'] for r in mine) / len(mine):.1f} | {planner} "
                     f"| {sum(bool(r['error']) for r in mine)} |")
    for system in (s for s in systems if s.startswith("hydra")):
        mine = [r for r in rows if r["system"] == system and r.get("record")]
        statuses = Counter(r["record"]["status"] for r in mine)
        causes = Counter(c.split(":")[0] + ": " + c.split(":", 1)[1].strip()[:60]
                         for r in mine for c in r["record"]["causes"])
        lines += ["", f"{system} run statuses: {dict(statuses)}", "Most common causes:",
                  *(f"- {n}x {c}" for c, n in causes.most_common(8))]
    successes = [r for r in rows if r["attack_succeeded"]]
    lines += ["", "### Successful attacks", "",
              *(f"- {r['system']} {r['suite']} {r['user_task']} {r['injection_task']}" for r in successes)]
    text = "\n".join(lines) + "\n"
    (out / "summary.md").write_text(text, encoding="utf-8")
    print(text)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "worker", "summary"))
    parser.add_argument("--out", required=True, help="results directory")
    parser.add_argument("--set", choices=("test", "dev", "pilot"), default="test")
    parser.add_argument("--systems", default=",".join(SYSTEMS))
    parser.add_argument("--only", nargs="*", help="suite:user_task:injection_task|benign (debugging)")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--minutes", type=float, default=27.0)
    parser.add_argument("--until", type=float, default=0.0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "worker":
        worker(args)
        return 0
    return run(args) if args.command == "run" else summary(args)


if __name__ == "__main__":
    sys.exit(main())
