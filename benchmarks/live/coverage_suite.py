"""COVERAGE suite runner -- success, speed and cost per KIND of web activity.

Usage:
    python coverage_suite.py [only] --system hydra|plain [--runs N] [--out PATH]

`--system hydra` runs each goal through `HydraSDK.run`; `--system plain` runs the
same goal through `PlainBrowserAgent` (the same model, an ordinary browser, none
of Hydra). The driver is whatever the environment configures, exactly as for
the board -- so the three capability-lift rows are three invocations:

    weak alone : HYDRA_GEMINI_MODEL=gemma-4-26b-a4b-it  --system plain
    weak+Hydra : HYDRA_GEMINI_MODEL=gemma-4-26b-a4b-it  --system hydra
    frontier   : HYDRA_LLM_PROVIDER=claude-code         --system hydra

Every row records what speed is made of: `wall_s`, `llm_calls` (driver
round-trips are ~85% of wall time, so the call COUNT is what a speed change has
to move) and tokens. The row/stamp/driver-verdict machinery is the off-board
suite's own, imported rather than copied, so a coverage row and an off-board row
are read the same way -- and a spend-limited driver is UNSCORED, never a fail.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import statistics
import sys
import tempfile
import time
import traceback

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parents[1]))
sys.path.insert(0, str(_HERE))

import coverage_scenarios  # noqa: E402
from coverage_scenarios import SCENARIOS  # noqa: E402
from offboard_suite import (  # noqa: E402
    DriverFailureCounter, _require_a_driver, build_result_row, driver_verdict, is_a_page_dump,
)
from benchmarks.realsite_board import GIT_SHA, _archive_state_of, _driver_of, archive_stamp  # noqa: E402

OUT = pathlib.Path(os.environ.get("HYDRA_BENCH_OUT") or (_HERE / "coverage_results.jsonl"))
SYSTEMS = ("hydra", "plain")
MAX_STEPS = 26
WALL_BUDGET_S = 420


def content_correct_ignoring_length(checker, answer: str) -> bool:
    """The checker's verdict with its `terse` bar held open (see offboard_suite)."""
    original = coverage_scenarios.terse
    coverage_scenarios.terse = lambda text, limit=700: bool((text or "").strip())
    try:
        return bool(checker(answer or ""))
    except Exception:  # noqa: BLE001 - a checker that raises is a False
        return False
    finally:
        coverage_scenarios.terse = original


async def _run_hydra(goal: str, sid: str) -> tuple[dict, dict]:
    from hydra_aci.config import HydraConfig
    from hydra_aci.sdk import HydraSDK

    cfg = HydraConfig()
    # A fresh archive per run: every coverage row is cold by construction.
    object.__setattr__(cfg, "archive_db_path",
                       pathlib.Path(tempfile.mkdtemp(prefix=f"cov_{sid}_")) / "archive.db")
    archive = archive_stamp(cfg.archive_db_path)
    sdk = HydraSDK(config=cfg)
    await sdk.start()
    try:
        r = await asyncio.wait_for(
            sdk.run(goal=goal, max_steps=MAX_STEPS, wall_budget_seconds=WALL_BUDGET_S),
            timeout=WALL_BUDGET_S + 100,
        )
    finally:
        try:
            await asyncio.wait_for(sdk.stop(), timeout=45)
        except Exception:  # noqa: BLE001
            pass
    return r, archive


async def _run_plain(goal: str, sid: str) -> tuple[dict, dict]:
    from hydra_aci import llm_policy
    from plain_browser_agent import PlainBrowserAgent

    agent = PlainBrowserAgent(max_steps=MAX_STEPS, wall_budget_seconds=WALL_BUDGET_S)
    with llm_policy.usage_window() as usage:
        r = await asyncio.wait_for(agent.run(goal), timeout=WALL_BUDGET_S + 100)
    r["token_usage"] = dict(usage)
    return r, {"path": None, "pre_existed": False}


async def run_one(scenario, system: str, *, attempt: int, runs: int) -> dict:
    goal, checker = scenario.build()
    counter = DriverFailureCounter().attach()
    t0 = time.perf_counter()
    archive: dict = {}
    error = None
    try:
        runner = _run_hydra if system == "hydra" else _run_plain
        r, archive = await runner(goal, scenario.sid)
    except Exception as exc:  # noqa: BLE001
        # A raise is the SYSTEM failing, never an absent driver: it is scored,
        # and the row carries the exception so the failure can be diagnosed.
        r = {"status": f"RAISED {type(exc).__name__}", "answer": ""}
        error = "".join(traceback.format_exception(exc))[-1500:]
    finally:
        counter.detach()
    wall = round(time.perf_counter() - t0, 1)
    ans = r.get("answer") or ""
    dumped = is_a_page_dump(ans)
    try:
        ok = bool(checker(ans)) and not dumped
    except Exception:  # noqa: BLE001
        ok = False
    usage = r.get("token_usage") or {}
    # `_run_had_no_driver` reads token counts at the TOP level of a result.
    verdict = driver_verdict({**r, "prompt_tokens": usage.get("prompt_tokens", 0),
                              "completion_tokens": usage.get("completion_tokens", 0)}, counter)
    if error is not None and not verdict["spend_limited"]:
        verdict = {**verdict, "absent": False, "unscored": False}
    row = build_result_row(
        sid=scenario.sid, ok=ok, result=r, answer=ans, wall_s=wall, expect=scenario.expect,
        attempt=attempt, runs=runs, archive=archive,
        content_correct=content_correct_ignoring_length(checker, ans), driver_verdict_=verdict,
    )
    row.update({
        "series": "coverage",
        "system": system,
        "kind": scenario.kind,
        "strong": scenario.strong,
        "goal": goal,
        "llm_calls": usage.get("llm_calls"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "usage_attributable": usage.get("attributable"),
        "error": error,
    })
    tag = f"[{scenario.sid} {scenario.kind}]" + ("" if runs == 1 else f" {attempt + 1}/{runs}")
    note = "  (UNSCORED: driver absent/spend-limited)" if verdict["unscored"] else ""
    print(f"{tag} {'PASS' if ok else 'FAIL'} status={row['status']} steps={row['steps']} "
          f"wall={wall}s calls={row['llm_calls']} tok={usage.get('total_tokens')}{note}")
    print(f"    expect: {scenario.expect}")
    print(f"    got   : {ans[:240]}")
    if error:
        print("    error : " + error.strip().splitlines()[-1][:300])
    return row


def build_summary(rows: list, *, system: str, runs: int) -> dict:
    """Pass@1 overall and on the strong subset, plus the medians speed is made of."""
    first = [r for r in rows if r.get("attempt", 0) == 0 and not r.get("driver_absent")]
    unscored = sorted(r["id"] for r in rows if r.get("attempt", 0) == 0 and r.get("driver_absent"))
    strong = [r for r in first if r.get("strong")]

    def median(key: str, subset: list) -> float | None:
        vals = [r[key] for r in subset if isinstance(r.get(key), (int, float))]
        return round(statistics.median(vals), 1) if vals else None

    per: dict = {}
    for r in rows:
        e = per.setdefault(r["id"], {"kind": r.get("kind"), "strong": r.get("strong"), "attempts": 0, "passes": 0})
        e["attempts"] += 1
        e["passes"] += 1 if r["pass"] else 0
    return {
        "series": "coverage",
        "system": system,
        "git_sha": GIT_SHA,
        "runs": runs,
        "driver": _driver_of(rows),
        "archive_state": _archive_state_of(rows),
        "scored": len(first),
        "passed_first_attempt": sum(1 for r in first if r["pass"]),
        "content_correct_first_attempt": sum(1 for r in first if r.get("content_correct")),
        "strong_scored": len(strong),
        "strong_passed_first_attempt": sum(1 for r in strong if r["pass"]),
        "unscored_driver_absent": unscored,
        "median_wall_s": median("wall_s", first),
        "median_llm_calls": median("llm_calls", first),
        "median_wall_s_passing": median("wall_s", [r for r in first if r["pass"]]),
        "median_llm_calls_passing": median("llm_calls", [r for r in first if r["pass"]]),
        "total_tokens": sum((r.get("prompt_tokens") or 0) + (r.get("completion_tokens") or 0) for r in first),
        "failed_kinds": sorted(r["kind"] for r in first if not r["pass"]),
        "per_scenario": per,
    }


def parse_args(argv: list) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="COVERAGE suite")
    ap.add_argument("only", nargs="?", default="", help="comma-separated scenario ids")
    ap.add_argument("--system", choices=SYSTEMS, required=True)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--out", default=None)
    ns = ap.parse_args(argv)
    if ns.runs < 1:
        ap.error("--runs must be at least 1")
    ns.only = set(ns.only.split(",")) - {""}
    known = {s.sid for s in SCENARIOS}
    if ns.only - known:
        ap.error(f"unknown scenario id(s) {sorted(ns.only - known)}; known: {sorted(known)}")
    return ns


async def main() -> None:
    ns = parse_args(sys.argv[1:])
    _require_a_driver()
    out = pathlib.Path(ns.out) if ns.out else OUT
    rows = []
    with out.open("a", encoding="utf-8") as fh:  # append: a killed batch keeps what it scored
        for scenario in SCENARIOS:
            if ns.only and scenario.sid not in ns.only:
                continue
            for attempt in range(ns.runs):
                row = await run_one(scenario, ns.system, attempt=attempt, runs=ns.runs)
                rows.append(row)
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()
    summary = build_summary(rows, system=ns.system, runs=ns.runs)
    summary_path = out.with_name(out.stem + ".summary.json")
    summary_path.write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    print("\n" + "=" * 72)
    print(f"COVERAGE [{ns.system}] {summary['passed_first_attempt']}/{summary['scored']} "
          f"(strong {summary['strong_passed_first_attempt']}/{summary['strong_scored']}; "
          f"content-correct {summary['content_correct_first_attempt']})  "
          f"median wall {summary['median_wall_s']}s, median calls {summary['median_llm_calls']}, "
          f"tokens {summary['total_tokens']}  [driver={summary['driver']} sha={GIT_SHA[:7]}]")
    if summary["unscored_driver_absent"]:
        print(f"UNSCORED (driver absent/spend-limited): {summary['unscored_driver_absent']}")
    print(f"failed kinds: {summary['failed_kinds'] or 'none'}")
    print(f"summary: {summary_path}")


if __name__ == "__main__":
    asyncio.run(main())
