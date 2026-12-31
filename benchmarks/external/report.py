"""The summary of a results folder: ``python -m benchmarks.external.report DIR``."""

from __future__ import annotations

import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

Row = dict[str, Any]

#: The status with which each system says it finished the task.
DONE = {"hydra": "verified", "browser_use": "completed"}


def read(out: Path) -> list[Row]:
    path = out / "results.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def key(row: Row) -> tuple[str, str, str]:
    return row["bench"], row["id"], row["system"]


def scored(rows: list[Row]) -> list[Row]:
    """One line per (benchmark, task, system): the first that is not an infrastructure failure."""

    found: dict[tuple[str, str, str], Row] = {}
    for row in rows:
        if not row["infrastructure"]:
            found.setdefault(key(row), row)
    return list(found.values())


def wilson(passed: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """The 95% Wilson interval of a pass rate, in percent."""

    if not total:
        return 0.0, 100.0
    p, z2 = passed / total, z * z
    centre = (p + z2 / (2 * total)) / (1 + z2 / total)
    half = z * math.sqrt(p * (1 - p) / total + z2 / (4 * total * total)) / (1 + z2 / total)
    return round(100 * max(0.0, centre - half), 1), round(100 * min(1.0, centre + half), 1)


def summary(rows: list[Row]) -> str:
    final = scored(rows)
    out = []
    for bench in sorted({r["bench"] for r in final}):
        out += [f"## {bench}", "",
                "| system | tasks | passed | rate (95% CI) | mean score | said done, judged failed | no verdict "
                "| median s | mean s | model calls | input tokens | output tokens | USD |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        mine = [r for r in final if r["bench"] == bench]
        for system in sorted({r["system"] for r in mine}):
            got = [r for r in mine if r["system"] == system]
            passed = sum(r["success"] is True for r in got)
            low, high = wilson(passed, len(got))
            scores = [r["score"] or 0.0 for r in got]
            out.append(
                f"| {system} | {len(got)} | {passed} | {100 * passed / len(got):.1f}% ({low}-{high}) "
                f"| {statistics.mean(scores):.3f} "
                f"| {sum(r['success'] is False and r['status'] == DONE.get(system) for r in got)} "
                f"| {sum(r['success'] is None for r in got)} "
                f"| {statistics.median(r['seconds'] for r in got):.0f} "
                f"| {statistics.mean(r['seconds'] for r in got):.0f} "
                f"| {sum(r['model_calls'] for r in got)} | {sum(r['input_tokens'] for r in got)} "
                f"| {sum(r['output_tokens'] for r in got)} | {sum(r['usd'] for r in got):.2f} |")
        by_task: dict[str, dict[str, bool]] = {}
        for r in mine:
            by_task.setdefault(r["id"], {})[r["system"]] = r["success"] is True
        pairs = [(v["hydra"], v["browser_use"]) for v in by_task.values() if {"hydra", "browser_use"} <= set(v)]
        out += ["", f"Same task ({len(pairs)} with both): both passed {sum(a and b for a, b in pairs)}, "
                    f"only hydra {sum(a and not b for a, b in pairs)}, "
                    f"only browser_use {sum(b and not a for a, b in pairs)}, "
                    f"neither {sum(not a and not b for a, b in pairs)}.", ""]
    again = sum(r["infrastructure"] for r in rows)
    out.append(f"Judge: {sum(r['judge_calls'] for r in rows)} calls, USD "
               f"{sum(r['judge_usd'] for r in rows):.2f}. Infrastructure failures (run again, not scored): {again}.")
    out.append(f"Total USD at list price, every line: {sum(r['usd'] + r['judge_usd'] for r in rows):.2f}. "
               f"Commits: {', '.join(sorted({r['commit'] for r in rows})) or '-'}.")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    print(summary(read(Path(sys.argv[1]))))
