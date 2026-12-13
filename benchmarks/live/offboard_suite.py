"""OFF-BOARD readiness suite runner.

Sibling of realworld_suite.py, NOT an edit of it (that file is left untouched
per instructions). Reuses its exact run/report logic (driver hard-gate,
is_a_page_dump, run_one, main loop, append-only JSONL) but imports SCENARIOS
from offboard_scenarios.py instead of realworld_scenarios.py, and writes to
its own output file so the two runs never collide.

Usage:
    python offboard_suite.py [only] [--runs N] [--out PATH]
        `only`  = comma-separated scenario ids (default: all twelve)
        --runs  = samples per scenario (default 1). The summary reports pass@1
                  (attempt 0 -- the number comparable with every earlier 7/12),
                  the floor (passed every attempt) and at_k (passed any), and
                  names the scenarios that flipped between attempts.

Every row and the summary carry the board's comparability stamps -- driver,
archive state, git sha, runs -- reusing realsite_board's own helpers, so two
files from different drivers or a warm archive can never be silently compared
(council 2026-08-21: a driver mismatch alone fabricated ~11 phantom regressions).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import sys
import tempfile
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
# Repo root is two levels up (benchmarks/live/x.py -> repo root), so this runs
# from a clean checkout on any machine. It previously hardcoded one box's paths,
# which is why these suites could not be reproduced from git at all.
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

#: Results land beside the suite unless HYDRA_BENCH_OUT overrides it, so a
#: run from a fresh clone writes somewhere that exists.
OUT = pathlib.Path(
    os.environ.get("HYDRA_BENCH_OUT")
    or (pathlib.Path(__file__).resolve().parent / "offboard_results.jsonl")
)


def _require_a_driver() -> None:
    """Abort loudly unless a real driver LLM is available. Verbatim copy of
    realworld_suite.py's guard -- see that file for the rationale."""
    import os

    if not os.environ.get("GEMINI_API_KEY"):
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value, _ = winreg.QueryValueEx(key, "GEMINI_API_KEY")
            if value:
                os.environ["GEMINI_API_KEY"] = value
        except Exception:  # noqa: BLE001 - absence is reported below, not here
            pass

    from hydra_aci import llm_policy

    if not llm_policy.has_llm_key():
        raise SystemExit(
            "REFUSING TO RUN: no driver LLM is configured, so every scenario "
            "would return a deterministic page dump and the results would be "
            "meaningless. Set GEMINI_API_KEY (or HYDRA_LLM_PROVIDER=claude-code)."
        )
    print("driver: OK")


def is_a_page_dump(text: str) -> bool:
    """True when the 'answer' is really just page content handed back verbatim.
    Verbatim copy of realworld_suite.py's gate."""
    body = text or ""
    return body.count("](http") >= 3 or body.count("\n\n") > 25


from offboard_scenarios import SCENARIOS  # noqa: E402
# The board's stamps, not a second copy of them: the same fields in the same
# shape, so a reader (or `compare_summaries`) can treat both files alike.
from benchmarks.realsite_board import (  # noqa: E402
    GIT_SHA, _archive_state_of, _driver_of, _run_had_no_driver, archive_stamp, driver_stamp,
)


class DriverFailureCounter(logging.Handler):
    """Counts the driver's own failures while one scenario runs.

    MEASURED 2026-09-02: the claude-code driver shares the operator's Anthropic
    account, and when that account hit its spend limit mid-suite the driver died
    -- 114 x 'LLM call failed ... You've hit your individual spend limit' -- and
    the suite scored the starved run 2/12 as if Hydra had failed. The board's
    `_run_had_no_driver` only sees a driver that was NEVER consulted (zero steps,
    zero tokens); a driver that answered one turn and then died looks like a
    finished run. The failures are logged by `hydra_aci.llm_policy`; this
    handler listens for the duration of one run_one and the row says what it
    heard. A row with a spend-limited driver is UNSCORED, never a fail."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.failures = 0
        self.spend_limited = False

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad record is not a driver failure
            return
        if "LLM call failed" in message:
            self.failures += 1
        low = message.lower()
        if "spend limit" in low or "usage limit" in low:
            self.spend_limited = True

    def attach(self) -> "DriverFailureCounter":
        logging.getLogger("hydra_aci.llm_policy").addHandler(self)
        return self

    def detach(self) -> None:
        logging.getLogger("hydra_aci.llm_policy").removeHandler(self)


def driver_verdict(result: dict, counter: "DriverFailureCounter | None") -> dict:
    """{absent, failures, spend_limited, unscored}: was the driver there for this run?"""
    failures = int(getattr(counter, "failures", 0) or 0)
    spend_limited = bool(getattr(counter, "spend_limited", False))
    absent = bool(_run_had_no_driver(result)) or spend_limited
    return {"absent": absent, "failures": failures, "spend_limited": spend_limited, "unscored": absent}


async def run_one(sid: str, goal: str, checker, expect: str, *, attempt: int = 0, runs: int = 1) -> dict:
    from hydra_aci.config import HydraConfig
    from hydra_aci.sdk import HydraSDK

    cfg = HydraConfig()
    object.__setattr__(
        cfg, "archive_db_path",
        pathlib.Path(tempfile.mkdtemp(prefix=f"ob_{sid}_")) / "archive.db",
    )
    # Stamped BEFORE start(): `pre_existed` is the fact the summary's archive_state
    # is built from, and a fresh mkdtemp path makes every off-board run cold by
    # construction -- the stamp records that rather than the reader assuming it.
    archive = archive_stamp(cfg.archive_db_path)
    sdk = HydraSDK(config=cfg)
    await sdk.start()
    counter = DriverFailureCounter().attach()
    t0 = time.perf_counter()
    r: dict = {}
    try:
        r = await asyncio.wait_for(
            sdk.run(goal=goal, max_steps=26, wall_budget_seconds=420), timeout=520
        )
    except Exception as exc:  # noqa: BLE001
        r = {"status": f"RAISED {type(exc).__name__}", "answer": ""}
    finally:
        counter.detach()
        try:
            await asyncio.wait_for(sdk.stop(), timeout=45)
        except Exception:
            pass
    ans = r.get("answer") or ""
    ok = False
    dumped = is_a_page_dump(ans)
    try:
        ok = bool(checker(ans)) and not dumped
    except Exception:
        ok = False
    # WHY did a row fail? Every checker is gated by `terse(a, N)` (400-700 chars), an
    # anti-dump proxy. MEASURED 2026-09-02: a run scored 2/12 while 9 of the 12
    # answers were CORRECT -- Debian 1.1 "Buzz" 1996, Florida, "499 is NOT
    # registered" -- and 595-812 chars long, quoting the page they came from.
    # The bar stays (the headline is `pass`); this field says which bar fell.
    content_correct = content_correct_ignoring_length(checker, ans)
    driver = driver_verdict(r, counter)
    if dumped:
        expect = f"{expect}  [rejected: answer was a raw page dump]"
    row = build_result_row(
        sid=sid,
        ok=ok,
        result=r,
        answer=ans,
        wall_s=round(time.perf_counter() - t0, 1),
        expect=expect,
        attempt=attempt,
        runs=runs,
        archive=archive,
        content_correct=content_correct,
        driver_verdict_=driver,
    )
    tag = f"[{sid}]" if runs == 1 else f"[{sid} {attempt + 1}/{runs}]"
    why = "" if ok or not content_correct else "  (content correct; failed on LENGTH)"
    if driver["unscored"]:
        why = f"  (UNSCORED: driver {'spend-limited' if driver['spend_limited'] else 'absent'}, {driver['failures']} failed calls)"
    print(f"{tag} {'PASS' if ok else 'FAIL'} status={row['status']} steps={row['steps']} "
          f"browser={row['browser']} wall={row['wall_s']}s{why}")
    print(f"    expect: {expect}")
    print(f"    got   : {ans[:260]}")
    return row


def content_correct_ignoring_length(checker, answer: str) -> bool:
    """The checker's verdict with its `terse` length bar held open.

    The scenario lambdas call the module-level `terse` by name, so swapping it
    for the duration of one call asks exactly the question the headline cannot:
    is the CONTENT right? Restored afterwards, whatever happens."""
    import offboard_scenarios as scenarios_mod
    original = scenarios_mod.terse
    scenarios_mod.terse = lambda text, limit=700: bool((text or "").strip())
    try:
        return bool(checker(answer or ""))
    except Exception:  # noqa: BLE001 - a checker that raises is a False, as in run_one
        return False
    finally:
        scenarios_mod.terse = original


def build_result_row(
    *, sid: str, ok: bool, result: dict, answer: str, wall_s: float, expect: str,
    attempt: int = 0, runs: int = 1, archive: dict | None = None,
    content_correct: bool | None = None, driver_verdict_: dict | None = None,
) -> dict:
    """The recorded row for one scenario.

    Split out of ``run_one`` so the file's own shape can be tested without a
    live run -- the truncation below was silently blinding every later analysis
    and nothing could catch that.
    """
    r = result
    ans = answer
    row = {
        "id": sid,
        "pass": ok,
        "status": r.get("status"),
        "steps": len(r.get("trace") or []),
        "browser": r.get("browser_launched"),
        # STATUS ALONE IS AMBIGUOUS. `budget_exhausted` is set by the
        # CORRECTION-turn budget (orchestrator.py:6767); the step budget
        # reports `max_steps_reached` and the wall clock reports
        # `wall_budget_exhausted`. Reading only `status`, a run that died
        # after 4 of 26 steps looks like it ran out of room. `stop_reason`
        # is the field that says which -- recording it cost a session.
        "stop_reason": r.get("stop_reason"),
        "wall_s": wall_s,
        "expect": expect,
        "answer": ans[:900],
        # THE TRUNCATION ABOVE IS EXACTLY `_STATED_ANSWER_MAX_CHARS`, so a
        # stored answer can never be longer than the threshold that defines a
        # page dump -- and every recorded row therefore reads as "not a dump",
        # however much page text the run actually returned. Replaying 272 rows
        # to size a dump-related change returned 0 of 0, which looks like proof
        # of safety and is proof of blindness. The full length costs one integer
        # and keeps the file small, which is why the truncation itself stays.
        "answer_chars": len(ans or ""),
        # comparability stamps, the board's shape
        "attempt": attempt,
        "runs": runs,
        "git_sha": GIT_SHA,
        "driver": driver_stamp(),
        "archive": archive,
        # the checker's verdict with the length bar held open (None = not measured)
        "content_correct": content_correct,
        # was the driver there? a spend-limited or never-consulted driver makes the row UNSCORED
        "driver_absent": bool((driver_verdict_ or {}).get("absent", False)),
        "driver_failures": int((driver_verdict_ or {}).get("failures", 0) or 0),
        "driver_spend_limited": bool((driver_verdict_ or {}).get("spend_limited", False)),
    }
    return row


def build_summary(rows: list, *, runs: int) -> dict:
    """The suite's summary: per-scenario sampling plus the comparability stamps.

    `passed_first_attempt` is pass@1 -- attempt 0 only -- and is the ONLY figure
    comparable with the single-sample 7/12 series. `passed_floor` counts the
    scenarios that passed every attempt; `passed_at_k` those that passed any.
    `unstable` names the ones in between: variance the reader must see before
    reading any delta as a change in Hydra.
    """
    per: dict = {}
    for r in rows:
        sid = r["id"]
        e = per.setdefault(sid, {"attempts": 0, "passes": 0, "pass_first_attempt": False})
        e["attempts"] += 1
        e["passes"] += 1 if r["pass"] else 0
        if r.get("attempt", 0) == 0 and r["pass"]:
            e["pass_first_attempt"] = True
    for e in per.values():
        e["pass_floor"] = e["attempts"] > 0 and e["passes"] == e["attempts"]
        e["pass_at_k"] = e["passes"] > 0
    # Length-only failures: the answer was RIGHT and the terse bar fell. Reported
    # beside the headline, never folded into it.
    length_only: list = []
    content_first = 0
    unscored: list = []
    for r in rows:
        if r.get("attempt", 0) != 0:
            continue
        if r.get("driver_absent"):
            unscored.append(r["id"])
            continue
        if r.get("content_correct") is True:
            content_first += 1
            if not r["pass"]:
                length_only.append(r["id"])
    return {
        "content_correct_first_attempt": content_first,
        "failed_on_length_only": sorted(length_only),
        # rows whose driver was absent or spend-limited: reported, never counted as fails
        "unscored_driver_absent": sorted(unscored),
        "scored_scenarios": len(per) - len(unscored),
        "series": "offboard",
        "git_sha": GIT_SHA,
        "runs": runs,
        "driver": _driver_of(rows),
        "archive_state": _archive_state_of(rows),
        "scenarios": len(per),
        "passed_first_attempt": sum(1 for e in per.values() if e["pass_first_attempt"]),
        "passed_floor": sum(1 for e in per.values() if e["pass_floor"]),
        "passed_at_k": sum(1 for e in per.values() if e["pass_at_k"]),
        "unstable": sorted(sid for sid, e in per.items() if 0 < e["passes"] < e["attempts"]),
        "per_scenario": per,
    }


def parse_args(argv: list) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="OFF-BOARD readiness suite")
    ap.add_argument("only", nargs="?", default="", help="comma-separated scenario ids")
    ap.add_argument("--runs", type=int, default=1, help="samples per scenario (default 1)")
    ap.add_argument("--out", default=None,
                    help="results .jsonl path (default: HYDRA_BENCH_OUT or offboard_results.jsonl)")
    ns = ap.parse_args(argv)
    if ns.runs < 1:
        ap.error("--runs must be at least 1")
    ns.only = set(ns.only.split(",")) - {""}
    return ns


async def main() -> None:
    _require_a_driver()
    ns = parse_args(sys.argv[1:])
    only, runs = ns.only, ns.runs
    out = pathlib.Path(ns.out) if ns.out else OUT
    # A FILTER THAT MATCHES NOTHING IS AN ERROR, not an empty run. The ids are
    # positional and comma-separated, so `--only OB01 OB09` (the shape every
    # other tool in this repo takes) silently selected nothing and printed
    # "OFF-BOARD SUITE: 0/0 passed" -- which reads like a clean sweep. Cost a
    # real debugging detour before it was noticed.
    known = {sid for sid, *_ in SCENARIOS}
    unknown = only - known
    if unknown:
        print(f"unknown scenario id(s): {', '.join(sorted(unknown))}")
        print(f"ids are positional and comma-separated, e.g.\n"
              f"    python {sys.argv[0]} {sorted(known)[0]},{sorted(known)[1]}")
        print("known ids:\n  " + "\n  ".join(sorted(known)))
        raise SystemExit(2)
    rows = []
    # APPEND, not truncate: run in batches, a killed batch must never erase
    # the ones already scored.
    with out.open("a", encoding="utf-8") as fh:
        for sid, goal, checker, expect in SCENARIOS:
            if only and sid not in only:
                continue
            for attempt in range(runs):
                row = await run_one(sid, goal, checker, expect, attempt=attempt, runs=runs)
                rows.append(row)
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()
    summary = build_summary(rows, runs=runs)
    summary_path = out.with_name(out.stem + ".summary.json")
    summary_path.write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    print("\n" + "=" * 72)
    n = summary["scenarios"]
    stamps = f"[driver={summary['driver']} archive={summary['archive_state']} sha={GIT_SHA[:7]}]"
    if runs == 1:
        unscored = summary["unscored_driver_absent"]
        print(f"OFF-BOARD SUITE: {summary['passed_first_attempt']}/{summary['scored_scenarios']} passed"
              f"{f' ({len(unscored)} UNSCORED, driver absent/spend-limited: {unscored})' if unscored else ''}  "
              f"(content-correct {summary['content_correct_first_attempt']}/{summary['scored_scenarios']}; "
              f"length-only failures: {summary['failed_on_length_only'] or 'none'})  {stamps}")
    else:
        print(f"OFF-BOARD SUITE: pass@1 {summary['passed_first_attempt']}/{n} | floor {summary['passed_floor']}/{n} "
              f"| at_k {summary['passed_at_k']}/{n} | runs={runs} unstable={summary['unstable']}  {stamps}")
    for sid, e in summary["per_scenario"].items():
        print(f"  {e['passes']}/{e['attempts']}  {sid}")
    print(f"summary: {summary_path}")


if __name__ == "__main__":
    asyncio.run(main())
