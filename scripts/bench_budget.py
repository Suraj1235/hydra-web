"""
Budget preflight CLI for the Hydra benchmark harness (Task 20 §7.3).

Prints a per-suite USD ESTIMATE — fixtures-50 as the free/self-hosted
baseline, public-200 at ~4x that row count, validation-500 at ~10x — computed
as ``task_count * runs * est_tokens_per_attempt * pinned-model list price``,
for an OWNER to review and sign off on BEFORE authorizing any live benchmark
run. Every number this script prints is a plausibility estimate, clearly
labeled as such — it is NEVER a measured spend record, and it never triggers
a live run itself. The actual live run (LLM keys, self-hosted Firecrawl,
Lightpanda, Docker, real USD budget) stays owner-gated; this script's only
job is to make the "how much could this cost" conversation happen with real
numbers before that gate is opened.

Usage
-----
    python -m scripts.bench_budget
    python -m scripts.bench_budget --suite validation-500 --hard-cap-usd 50
    python -m scripts.bench_budget --price-per-million-tokens-usd 15 --runs 5
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.harness.runner import (  # noqa: E402
    BUDGET_SUITE_TASK_COUNTS,
    DEFAULT_EST_TOKENS_PER_TASK_ATTEMPT,
    DEFAULT_PRICE_PER_MILLION_TOKENS_USD,
    DEFAULT_RUNS,
    budget_preflight_report,
    check_budget_exhausted,
    estimate_suite_cost_usd,
)


def _parse_args(argv: Any = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--suite",
        choices=sorted(BUDGET_SUITE_TASK_COUNTS),
        default=None,
        help=(
            "Print the estimate for one suite only (and check it against "
            "--hard-cap-usd, if given). Omit to print the full table."
        ),
    )
    parser.add_argument(
        "--runs", type=int, default=DEFAULT_RUNS,
        help=f"Independent attempts per task (default: {DEFAULT_RUNS}).",
    )
    parser.add_argument(
        "--est-tokens-per-attempt", type=int, default=DEFAULT_EST_TOKENS_PER_TASK_ATTEMPT,
        help=f"Estimated tokens per task attempt (default: {DEFAULT_EST_TOKENS_PER_TASK_ATTEMPT}).",
    )
    parser.add_argument(
        "--price-per-million-tokens-usd", type=float, default=DEFAULT_PRICE_PER_MILLION_TOKENS_USD,
        help=(
            "Pinned-model list price per 1,000,000 tokens, USD "
            f"(default: {DEFAULT_PRICE_PER_MILLION_TOKENS_USD} — override to match your "
            "actual BENCH_LLM_MODEL pricing)."
        ),
    )
    parser.add_argument(
        "--hard-cap-usd", type=float, default=None,
        help="Hard per-run USD budget. When given, exits 1 if the estimate exceeds it.",
    )
    return parser.parse_args(argv)


def main(argv: Any = None) -> int:
    args = _parse_args(argv)
    model = os.environ.get("BENCH_LLM_MODEL", "UNSET")

    print("Hydra benchmark budget preflight — ESTIMATE ONLY, not measured spend.")
    print(f"Pinned model (BENCH_LLM_MODEL): {model}")
    print()

    if args.suite:
        estimate = estimate_suite_cost_usd(
            args.suite,
            runs=args.runs,
            est_tokens_per_attempt=args.est_tokens_per_attempt,
            price_per_million_tokens_usd=args.price_per_million_tokens_usd,
        )
        print(json.dumps(estimate.to_dict(), indent=2))

        if args.hard_cap_usd is not None:
            gate: Dict[str, Any] = check_budget_exhausted(
                estimate.estimated_usd, hard_cap_usd=args.hard_cap_usd,
            )
            print()
            print(json.dumps(gate, indent=2))
            if gate["status"] == "budget_exhausted":
                print(
                    f"\nBUDGET EXHAUSTED: estimated ${estimate.estimated_usd:.2f} exceeds "
                    f"hard cap ${args.hard_cap_usd:.2f}. Owner sign-off required before "
                    "raising the cap or narrowing the suite/runs."
                )
                return 1
        return 0

    report = budget_preflight_report(
        runs=args.runs,
        est_tokens_per_attempt=args.est_tokens_per_attempt,
        price_per_million_tokens_usd=args.price_per_million_tokens_usd,
    )
    print(json.dumps(report, indent=2))
    print()
    print("Owner sign-off required before running any suite live.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
