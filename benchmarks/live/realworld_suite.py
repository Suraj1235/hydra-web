"""Live real-world suite: complex, multi-step, multi-platform tasks.

Not the 29-class board. These are things a person would actually ask, each needing
several steps and each with an objectively checkable answer. Run serially -- parallel
browser launches exhaust process creation on this box.

Usage:
    python realworld_suite.py [only]      # `only` = comma-separated ids
"""
from __future__ import annotations

import asyncio
import json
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
    or (pathlib.Path(__file__).resolve().parent / "realworld_results.jsonl")
)


def _require_a_driver() -> None:
    """Abort loudly unless a real driver LLM is available.

    A driverless run does not fail honestly -- it returns raw page dumps at
    steps=1 in a fraction of the wall time, and a checker looking for "a price
    somewhere in the text" happily PASSES on a language-selector menu. One such
    run was nearly read as a code regression.

    The key lives in HKCU\\Environment (never in a file, never in the repo), but
    a process whose parent started before it was set inherits an environment
    without it -- which is exactly how the void run happened. Pull it in here.
    """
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

    A dump is link soup and navigation chrome. It slips past a value regex --
    a language-selector menu contains "$17.49" somewhere -- so every checker is
    gated on this first. An answer states something; it does not paste a page.
    """
    body = text or ""
    return body.count("](http") >= 3 or body.count("\n\n") > 25


# The 6-scenario block that used to live here is replaced by the 14-axis
# capability matrix in realworld_scenarios.py -- one scenario per capability,
# no two failing for the same reason. The harness, the driver hard-gate and
# is_a_page_dump are unchanged.
from realworld_scenarios import SCENARIOS  # noqa: E402



async def run_one(sid: str, goal: str, checker, expect: str) -> dict:
    from hydra_aci.config import HydraConfig
    from hydra_aci.sdk import HydraSDK

    cfg = HydraConfig()
    object.__setattr__(
        cfg, "archive_db_path",
        pathlib.Path(tempfile.mkdtemp(prefix=f"rw_{sid}_")) / "archive.db",
    )
    sdk = HydraSDK(config=cfg)
    await sdk.start()
    t0 = time.perf_counter()
    r: dict = {}
    try:
        r = await asyncio.wait_for(
            sdk.run(goal=goal, max_steps=26, wall_budget_seconds=420), timeout=520
        )
    except Exception as exc:  # noqa: BLE001
        r = {"status": f"RAISED {type(exc).__name__}", "answer": ""}
    finally:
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
    if dumped:
        expect = f"{expect}  [rejected: answer was a raw page dump]"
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
        "wall_s": round(time.perf_counter() - t0, 1),
        "expect": expect,
        "answer": ans[:900],
    }
    print(f"[{sid}] {'PASS' if ok else 'FAIL'} status={row['status']} steps={row['steps']} "
          f"browser={row['browser']} wall={row['wall_s']}s")
    print(f"    expect: {expect}")
    print(f"    got   : {ans[:260]}")
    return row


async def main() -> None:
    _require_a_driver()
    only = set((sys.argv[1] if len(sys.argv) > 1 else "").split(",")) - {""}
    # A FILTER THAT MATCHES NOTHING IS AN ERROR, not an empty run. Ids are
    # POSITIONAL and comma-separated, so the `--only R01 R03` shape silently
    # selected nothing and printed "1/1 passed"-style output over zero rows,
    # which reads like a clean sweep. Same guard as offboard_suite.py.
    known = {sid for sid, *_ in SCENARIOS}
    unknown = only - known
    if unknown:
        print(f"unknown scenario id(s): {', '.join(sorted(unknown))}")
        print("ids are positional and comma-separated, e.g.")
        print(f"    python {sys.argv[0]} {sorted(known)[0]},{sorted(known)[1]}")
        print("known ids:\n  " + "\n  ".join(sorted(known)))
        raise SystemExit(2)
    rows = []
    # APPEND, not truncate: the matrix runs in batches (14 live scenarios do not
    # fit one window), and a killed batch must never erase the ones already scored.
    with OUT.open("a", encoding="utf-8") as fh:
        for sid, goal, checker, expect in SCENARIOS:
            if only and sid not in only:
                continue
            row = await run_one(sid, goal, checker, expect)
            rows.append(row)
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
    print("\n" + "=" * 72)
    passed = sum(1 for r in rows if r["pass"])
    print(f"REAL-WORLD SUITE: {passed}/{len(rows)} passed")
    for r in rows:
        print(f"  {'PASS' if r['pass'] else 'FAIL'}  {r['id']:22s} {r['status']}")


if __name__ == "__main__":
    asyncio.run(main())
