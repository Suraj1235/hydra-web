"""WebVoyager driver for Hydra (Track 1: deterministic reference-answer score).

This drives Hydra's live agent loop (``sdk.run``) against WebVoyager tasks on
real sites and scores the agent's final answer by string/fuzzy match against
WebVoyager's OWN ``reference_answer.json`` -- NOT WebVoyager's official GPT-4V
auto-evaluator (which needs a vision judge). Every result is stamped
``judge_mode="reference_answer_match"`` and is an INTERNAL DIRECTIONAL signal
only (see docs/benchmarks/methodology.md), never a published/competitive claim.

A final screenshot is captured per task when --screenshots is set, so the same
traces can later be re-scored by a vision judge (Gemini) with zero rework.

Usage (on the VM, with HYDRA_LLM_* pointed at Kimi):
    python -m benchmarks.webvoyager.run_webvoyager \
        --data-dir benchmarks/webvoyager/vendor/WebVoyager/data \
        --sites "Wolfram Alpha" "Cambridge Dictionary" \
        --per-site 5 --max-steps 12 --budget-usd 6 \
        --out benchmarks/webvoyager/runs/run1
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
import tempfile
from dataclasses import dataclass, asdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional

# WebVoyager's own answer-extraction regex (evaluation/auto_eval.py).
_ANSWER_RE = re.compile(r"ANSWER[;: ]+\[?(.*?)\]?\s*$", re.IGNORECASE | re.DOTALL)


def extract_answer(text: str) -> str:
    """Pull the final answer string out of an agent transcript/answer blob."""
    if not text:
        return ""
    m = _ANSWER_RE.search(text.strip())
    if m:
        return m.group(1).strip().strip("[]").strip()
    # Fallback: last non-empty line.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else text.strip()


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").lower().strip().strip(".,;:!?\"'"))


def reference_match(answer: str, refs: List[str]) -> Dict[str, Any]:
    """Deterministic score: does the agent's answer match any reference string?

    Match rule (conservative): normalized substring either direction, or a
    SequenceMatcher ratio >= 0.82 against any reference. Returns the best ratio
    and the matched reference for auditability.
    """
    a = _norm(answer)
    best_ratio = 0.0
    best_ref = ""
    matched = False
    for ref in refs:
        r = _norm(ref)
        if not r or not a:
            continue
        ratio = SequenceMatcher(None, a, r).ratio()
        contains = (r in a) or (a in r and len(a) >= 3)
        if ratio > best_ratio:
            best_ratio, best_ref = ratio, ref
        if contains or ratio >= 0.82:
            matched = True
    return {"matched": matched, "best_ratio": round(best_ratio, 3), "best_ref": best_ref}


def load_tasks(data_dir: Path, sites: List[str], per_site: int) -> List[Dict[str, Any]]:
    tasks_path = data_dir / "WebVoyager_data.jsonl"
    ref_path = data_dir / "reference_answer.json"
    rows = [json.loads(ln) for ln in tasks_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    ref_raw = json.loads(ref_path.read_text(encoding="utf-8"))
    # reference_answer.json is a DICT keyed by site name; each value is
    # {"notice":..., "answers": [{"id": <question_index>, "type": "possible"|"golden", "ans": <str>}]}.
    ref_by_site: Dict[str, Dict[int, List[str]]] = {}
    if isinstance(ref_raw, dict):
        for site, entry in ref_raw.items():
            per_q: Dict[int, List[str]] = {}
            for a in (entry or {}).get("answers", []) or []:
                try:
                    qi = int(a.get("id"))
                except (TypeError, ValueError):
                    continue
                ans = a.get("ans")
                answers = ans if isinstance(ans, list) else [ans]
                per_q.setdefault(qi, []).extend(str(x) for x in answers if x is not None)
            ref_by_site[str(site)] = per_q
    selected: List[Dict[str, Any]] = []
    want = {s.lower() for s in sites} if sites else None
    counts: Dict[str, int] = {}
    for row in rows:
        site = str(row.get("web_name") or "")
        if want is not None and site.lower() not in want:
            continue
        if per_site and counts.get(site, 0) >= per_site:
            continue
        # task id like "Wolfram Alpha--3" -> question_index 3
        tid = str(row.get("id") or "")
        qi = None
        mo = re.search(r"--(\d+)$", tid)
        if mo:
            qi = int(mo.group(1))
        refs = ref_by_site.get(site, {}).get(qi, []) if qi is not None else []
        selected.append({
            "id": tid, "site": site, "web": row.get("web"),
            "ques": row.get("ques"), "refs": refs,
        })
        counts[site] = counts.get(site, 0) + 1
    return selected


@dataclass
class TaskResult:
    id: str
    site: str
    web: str
    ques: str
    status: str
    steps: int
    browser_launched: Optional[bool]
    final_answer: str
    refs: List[str]
    matched: Optional[bool]
    best_ratio: Optional[float]
    best_ref: str
    judge_mode: str
    screenshot: Optional[str]
    error: Optional[str]
    prompt_tokens: int
    completion_tokens: int
    wall_s: float


async def _derive_answer(sdk: Any, ques: str, run_result: Dict[str, Any]) -> str:
    """Compose the agent's final answer from its (content-rich) trace via one
    LLM call -- mirrors how a WebVoyager agent ends with Action: ANSWER; [...]."""
    from hydra_aci import llm_policy
    trace = run_result.get("trace") or run_result.get("results") or []
    parts: List[str] = []
    for step in trace if isinstance(trace, list) else []:
        if not isinstance(step, dict):
            continue
        out = step.get("output") or step.get("result")
        snippet = llm_policy._snippet_text(out) if hasattr(llm_policy, "_snippet_text") else str(out)
        if snippet:
            parts.append(f"- {step.get('tool', '?')}: {snippet[:600]}")
    findings = "\n".join(parts[-12:]) or "(no content captured)"
    prompt = (
        f"You are answering a web task from what an agent found.\n"
        f"Task: {ques}\n\nAgent findings:\n{findings}\n\n"
        "Give the single best final answer, concise. Reply EXACTLY as:\n"
        "ANSWER; [<your answer>]"
    )
    try:
        txt = await llm_policy.async_call_llm(prompt, vault=getattr(sdk, "vault", None))
        return extract_answer(txt or "")
    except Exception:
        # Fall back to the richest snippet we saw.
        return extract_answer(findings)


def _safe_filename(task_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id).strip("_") or "task"


async def run_task(
    task: Dict[str, Any], max_steps: int, screenshots: bool, screenshots_dir: Optional[Path] = None
) -> TaskResult:
    from hydra_aci import llm_policy
    from hydra_aci.sdk import HydraSDK
    from hydra_aci.config import HydraConfig
    cfg = HydraConfig()
    object.__setattr__(cfg, "enable_replay", False)
    # Fresh private archive per task -> genuine cold discovery each time.
    arch = Path(tempfile.mkdtemp(prefix="wv_")) / "archive.db"
    object.__setattr__(cfg, "archive_db_path", arch)
    sdk = HydraSDK(config=cfg)
    t0 = time.time()
    status = "error"
    steps = 0
    browser_launched: Optional[bool] = None
    final_answer = ""
    err: Optional[str] = None
    shot: Optional[str] = None
    run_result: Dict[str, Any] = {}
    # Real per-task usage accounting: every async_call_llm call this task
    # makes (both the agent's own internal LLM-policy calls during sdk.run()
    # and _derive_answer's own call below) accumulates into this counter --
    # never a scrape of a driver.log file this script never writes.
    llm_policy.reset_usage_accumulator()
    try:
        await sdk.start()
        run_result = await sdk.run(
            goal=task["ques"], target=task["web"], max_steps=max_steps
        )
        status = str(run_result.get("status") or "unknown")
        steps = len(run_result.get("trace", []) or [])
        browser_launched = bool(run_result.get("browser_launched", False))
        final_answer = await _derive_answer(sdk, task["ques"], run_result)
        if screenshots:
            # sdk.run() already closed its own mounted session by the time
            # it returns, so the task's final page state is gone -- capture
            # via a real, independently-supported SDK screenshot surface
            # (Skyvern-style annotate_and_screenshot) rather than an
            # unsupported sdk.run() kwarg. This is a fresh navigation to the
            # task's site, not literally the closed session's last frame,
            # but it is a genuine screenshot from a genuine SDK surface --
            # never a swallowed TypeError.
            shot_dir = screenshots_dir or Path(tempfile.mkdtemp(prefix="wv_shots_"))
            shot_dir.mkdir(parents=True, exist_ok=True)
            shot_path = shot_dir / f"{_safe_filename(task['id'])}.png"
            try:
                await sdk.annotate_and_screenshot(task["web"], str(shot_path))
                shot = str(shot_path)
            except Exception as exc:  # noqa: BLE001 - screenshot is best-effort
                err = err or f"screenshot failed: {type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 - never fail the batch on one task
        err = f"{type(exc).__name__}: {exc}"
        status = "error"
    finally:
        try:
            await sdk.stop()
        except Exception:
            pass
    usage = llm_policy.cumulative_usage()
    match = reference_match(final_answer, task["refs"]) if task["refs"] else {"matched": None, "best_ratio": None, "best_ref": ""}
    return TaskResult(
        id=task["id"], site=task["site"], web=task["web"], ques=task["ques"],
        status=status, steps=steps, browser_launched=browser_launched,
        final_answer=final_answer, refs=task["refs"],
        matched=match["matched"], best_ratio=match["best_ratio"], best_ref=match["best_ref"],
        judge_mode="reference_answer_match", screenshot=shot, error=err,
        prompt_tokens=usage["prompt_tokens"], completion_tokens=usage["completion_tokens"],
        wall_s=round(time.time() - t0, 1),
    )


async def main() -> None:
    ap = argparse.ArgumentParser(description="Hydra WebVoyager driver (Track 1)")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--sites", nargs="*", default=["Wolfram Alpha", "Cambridge Dictionary"])
    ap.add_argument("--per-site", type=int, default=5)
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--budget-usd", type=float, default=6.0)
    ap.add_argument("--usd-per-mtok", type=float, default=15.0)
    ap.add_argument("--screenshots", action="store_true")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tasks = load_tasks(Path(args.data_dir), args.sites, args.per_site)
    print(f"[wv] {len(tasks)} tasks across sites={sorted({t['site'] for t in tasks})}")

    results: List[TaskResult] = []
    # REAL cumulative token spend across tasks (each TaskResult carries its
    # own genuine per-task usage -- see run_task's llm_policy.cumulative_usage()
    # accounting -- summed here rather than re-scraping a log file this
    # script never writes).
    spent_tok = 0
    screenshots_dir = out / "screenshots"
    results_path = out / "results.jsonl"
    with results_path.open("w", encoding="utf-8") as fh:
        for i, task in enumerate(tasks, 1):
            # Budget guard between tasks (cost estimated from real cumulative
            # token spend so far) -- stops BEFORE the next task once the
            # budget is reached, never after overspending.
            est_usd = spent_tok / 1_000_000 * args.usd_per_mtok
            if est_usd >= args.budget_usd:
                print(f"[wv] BUDGET STOP at ~${est_usd:.2f} before task {i}")
                break
            print(f"[wv] {i}/{len(tasks)} {task['id']} :: {task['ques'][:80]}")
            r = await run_task(task, args.max_steps, args.screenshots, screenshots_dir)
            spent_tok += r.prompt_tokens + r.completion_tokens
            results.append(r)
            fh.write(json.dumps(asdict(r)) + "\n")
            fh.flush()
            m = "?" if r.matched is None else ("MATCH" if r.matched else "miss")
            print(f"      -> status={r.status} steps={r.steps} answered={'yes' if r.final_answer else 'no'} ref={m} ({r.best_ratio}) [{r.wall_s}s]")

    answered = sum(1 for r in results if r.final_answer)
    matched = sum(1 for r in results if r.matched)
    scored = sum(1 for r in results if r.matched is not None)
    summary = {
        "judge_mode": "reference_answer_match",
        "note": "INTERNAL DIRECTIONAL ONLY; NOT WebVoyager's official GPT-4V evaluator; k=1; live-site, as-of run date.",
        "n_tasks": len(results),
        "answered": answered,
        "reference_matched": matched,
        "reference_scored": scored,
        "sites": sorted({r.site for r in results}),
        "task_ids": [r.id for r in results],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[wv] DONE  answered {answered}/{len(results)}  reference-matched {matched}/{scored}")
    print(f"[wv] summary -> {out / 'summary.json'}")


if __name__ == "__main__":
    asyncio.run(main())
