"""
Metrics dataclass and aggregation helpers for the Hydra benchmark harness.

Each task execution produces a TaskMetrics record.  The module also provides
helpers for serialising metrics to JSON and generating a human-readable table.
"""
from __future__ import annotations

import dataclasses
import datetime
import json
import re
import time
from typing import Any, Dict, List, Optional

from hydra_aci.verifier import TraceVerifier


_REDACTED = "[REDACTED]"
_TOKEN_COUNT_KEYS = {
    "est_tokens",
    "input_tokens",
    "output_tokens",
    "total_est_tokens",
}
_SENSITIVE_EXACT_KEYS = {
    "authorization",
    "cookie",
    "set-cookie",
    "password",
    "secret",
    "api_key",
    "apikey",
    "x-api-key",
    "vault_key",
}
_SECRET_KEY_TEXT = (
    r"authorization|cookie|set-cookie|password|secret|"
    r"api[_-]?key|apikey|x-api-key|vault_key|"
    r"access[_-]?token|refresh[_-]?token|bearer[_-]?token|token"
)
_AUTH_BEARER_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*Bearer\s+)[^\s,;|]+"
)
_KEY_VALUE_SECRET_RE = re.compile(
    rf"(?i)\b({_SECRET_KEY_TEXT})(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;|]+)"
)
_QUERY_SECRET_RE = re.compile(
    rf"(?i)([?&](?:{_SECRET_KEY_TEXT})=)[^&#\s]+"
)


def _is_sensitive_benchmark_key(key: str) -> bool:
    lower = key.lower()
    if lower in _TOKEN_COUNT_KEYS:
        return False
    if lower in _SENSITIVE_EXACT_KEYS:
        return True
    if lower.endswith("_token") or lower.endswith("-token") or lower == "token":
        return True
    if "api_key" in lower or "apikey" in lower or "x-api-key" in lower:
        return True
    return False


def _redact_secret_text(text: str) -> str:
    text = _QUERY_SECRET_RE.sub(r"\1" + _REDACTED, text)
    text = _AUTH_BEARER_RE.sub(r"\1" + _REDACTED, text)
    return _KEY_VALUE_SECRET_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{_REDACTED}",
        text,
    )


def sanitize_benchmark_value(value: Any) -> Any:
    """Redact secret-like benchmark output without hiding token count metrics."""
    if isinstance(value, dict):
        return {
            k: _REDACTED if _is_sensitive_benchmark_key(str(k)) else sanitize_benchmark_value(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_benchmark_value(item) for item in value]
    if isinstance(value, str):
        return _redact_secret_text(value)
    return value


def _safe_rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 3)


def _percent(rate: float) -> str:
    return f"{rate * 100:.1f}%"


# ---------------------------------------------------------------------------
# Per-task metrics
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class TaskMetrics:
    """Metrics captured for a single task run."""

    # Identity
    task_id: str                          # "T1" … "T5"
    task_title: str                       # human-readable title
    adapter: str                          # "hydra" | "browser_use" | …

    # Outcome
    success: Any                          # True | False | "skipped_no_llm" | "not_available" | str
    steps: int = 0                        # discrete steps / tool-calls executed
    browser_launched: Optional[bool] = None  # None = unknown / N/A

    # Timing
    wall_clock_seconds: float = 0.0       # harness-measured wall clock

    # Token estimate (0 for LLM-free paths)
    est_tokens: int = 0

    # Extra notes (e.g. replay_status, error message)
    notes: str = ""

    # Hydra-only authenticated structured execution hook (§7-E / §7-F).
    authenticated_structured_operations: int = 0
    authenticated_structured_successes: int = 0
    credential_exposure_failures: int = 0

    # Track C Wave 2: two-part success bookkeeping. verifier_outcome holds the
    # independent TaskVerifier's result (None when the task has no
    # verifier_ref, or hasn't been verified yet); scorer_passed records the
    # pre-verification scorer result so a report can show both halves of
    # `hard_pass = scorer_passed AND verifier_outcome.passed is True`.
    scorer_passed: Optional[bool] = None
    verifier_outcome: Optional[Dict[str, Any]] = None

    # Track C Wave 2: pass@k + bootstrap CI recorded by
    # benchmarks.harness.runner._summarize_attempts once >1 attempt with
    # boolean outcomes is available. None for single-attempt/non-boolean rows.
    pass_at_k_stats: Optional[Dict[str, Any]] = None

    # Raw SDK result — not serialised to the summary table
    _raw: Any = dataclasses.field(default=None, repr=False, compare=False)

    # ------------------------------------------------------------------ #
    # Convenience properties                                               #
    # ------------------------------------------------------------------ #

    @property
    def passed(self) -> bool:
        """True only for a hard success (not skipped or not_available)."""
        return self.success is True

    @property
    def skipped(self) -> bool:
        return isinstance(self.success, str) and self.success.startswith("skipped")

    @property
    def not_available(self) -> bool:
        return self.success == "not_available"

    @property
    def inapplicable(self) -> bool:
        return self.success == "n_a"

    @property
    def eligible_for_usability(self) -> bool:
        """True when a row represents a real attempted task outcome."""
        return not self.skipped and not self.not_available and not self.inapplicable

    @property
    def auth_session_reuse_rate(self) -> Optional[float]:
        """Fraction of eligible structured operations that reused H6 auth."""
        if self.authenticated_structured_operations <= 0:
            return None
        return (
            self.authenticated_structured_successes
            / self.authenticated_structured_operations
        )

    # ------------------------------------------------------------------ #
    # Serialisation                                                        #
    # ------------------------------------------------------------------ #

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-safe dict (excludes _raw)."""
        return sanitize_benchmark_value({
            "task_id": self.task_id,
            "task_title": self.task_title,
            "adapter": self.adapter,
            "success": self.success,
            "steps": self.steps,
            "browser_launched": self.browser_launched,
            "wall_clock_seconds": round(self.wall_clock_seconds, 3),
            "est_tokens": self.est_tokens,
            "notes": self.notes,
            "authenticated_structured_operations": self.authenticated_structured_operations,
            "authenticated_structured_successes": self.authenticated_structured_successes,
            "auth_session_reuse_rate": (
                round(self.auth_session_reuse_rate, 6)
                if self.auth_session_reuse_rate is not None else None
            ),
            "credential_exposure_failures": self.credential_exposure_failures,
            "scorer_passed": self.scorer_passed,
            "verifier_outcome": self.verifier_outcome,
            "pass_at_k_stats": self.pass_at_k_stats,
        })


# ---------------------------------------------------------------------------
# Run summary
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class RunSummary:
    """Aggregated results for one benchmark run."""

    run_id: str
    timestamp_iso: str
    adapter: str
    mode: str = "live"
    tasks: List[TaskMetrics] = dataclasses.field(default_factory=list)

    # Computed lazily
    _pass_count: Optional[int] = dataclasses.field(default=None, repr=False, compare=False)

    @classmethod
    def start(cls, adapter: str, mode: str = "live") -> "RunSummary":
        import uuid
        return cls(
            run_id=str(uuid.uuid4()),
            timestamp_iso=datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            adapter=adapter,
            mode=mode,
        )

    # ------------------------------------------------------------------ #
    # Aggregate metrics                                                    #
    # ------------------------------------------------------------------ #

    @property
    def pass_count(self) -> int:
        return sum(1 for m in self.tasks if m.passed)

    @property
    def skip_count(self) -> int:
        return sum(1 for m in self.tasks if m.skipped)

    @property
    def fail_count(self) -> int:
        return sum(
            1 for m in self.tasks
            if not m.passed
            and not m.skipped
            and not m.not_available
            and not m.inapplicable
        )

    @property
    def total_wall_seconds(self) -> float:
        return sum(m.wall_clock_seconds for m in self.tasks)

    @property
    def total_est_tokens(self) -> int:
        return sum(m.est_tokens for m in self.tasks)

    @property
    def competitive_evidence(self) -> bool:
        """True only for live benchmark runs that may be used in score tables."""
        return self.mode == "live"

    @property
    def eligible_task_count(self) -> int:
        return sum(1 for m in self.tasks if m.eligible_for_usability)

    @property
    def no_browser_usable_count(self) -> int:
        return sum(1 for m in self.tasks if m.passed and m.browser_launched is False)

    @property
    def browser_required_success_count(self) -> int:
        return sum(1 for m in self.tasks if m.passed and m.browser_launched is True)

    @property
    def unknown_browser_success_count(self) -> int:
        return sum(1 for m in self.tasks if m.passed and m.browser_launched is None)

    @property
    def web_usability(self) -> Dict[str, Any]:
        eligible = self.eligible_task_count
        return {
            "eligible_tasks": eligible,
            "ai_usable_tasks": self.pass_count,
            "ai_usable_rate": _safe_rate(self.pass_count, eligible),
            "no_browser_usable_tasks": self.no_browser_usable_count,
            "no_browser_usable_rate": _safe_rate(self.no_browser_usable_count, eligible),
            "browser_required_success_tasks": self.browser_required_success_count,
            "browser_required_success_rate": _safe_rate(self.browser_required_success_count, eligible),
            "unknown_browser_success_tasks": self.unknown_browser_success_count,
        }

    @property
    def verifier_coverage(self) -> Optional[Dict[str, Any]]:
        """Hydra-only deterministic replay verifier coverage for reports."""
        if self.adapter != "hydra":
            return None
        return TraceVerifier().coverage()

    # ------------------------------------------------------------------ #
    # Serialisation                                                        #
    # ------------------------------------------------------------------ #

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "timestamp_iso": self.timestamp_iso,
            "adapter": self.adapter,
            "mode": self.mode,
            "competitive_evidence": self.competitive_evidence,
            "pass_count": self.pass_count,
            "skip_count": self.skip_count,
            "fail_count": self.fail_count,
            "total_wall_seconds": round(self.total_wall_seconds, 3),
            "total_est_tokens": self.total_est_tokens,
            "web_usability": self.web_usability,
            "verifier_coverage": self.verifier_coverage,
            "tasks": [m.to_dict() for m in self.tasks],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    def to_markdown(self) -> str:
        """Generate a readable Markdown report table."""
        lines: List[str] = []
        lines.append("# Hydra Benchmark Results")
        lines.append("")
        lines.append(f"**Run ID:** `{self.run_id}`")
        lines.append(f"**Timestamp:** {self.timestamp_iso}")
        lines.append(f"**Adapter:** {self.adapter}")
        lines.append(f"**Mode:** {self.mode}")
        lines.append(
            f"**Competitive evidence:** {'Yes' if self.competitive_evidence else 'No'}"
        )
        if self.mode == "dry_run":
            lines.append(
                "**DRY RUN:** synthetic scorer/import checks only; not competitive evidence."
            )
        lines.append("")
        lines.append(
            f"**Summary:** {self.pass_count} passed, "
            f"{self.skip_count} skipped, "
            f"{self.fail_count} failed "
            f"out of {len(self.tasks)} tasks"
        )
        lines.append(f"**Total wall-clock:** {self.total_wall_seconds:.2f}s")
        lines.append(f"**Est. tokens:** {self.total_est_tokens}")
        coverage = self.web_usability
        lines.append(
            "**AI-usable coverage:** "
            f"{coverage['ai_usable_tasks']}/{coverage['eligible_tasks']} "
            f"({_percent(coverage['ai_usable_rate'])})"
        )
        lines.append(
            "**No-browser usable coverage:** "
            f"{coverage['no_browser_usable_tasks']}/{coverage['eligible_tasks']} "
            f"({_percent(coverage['no_browser_usable_rate'])})"
        )
        verifier_coverage = self.verifier_coverage
        if verifier_coverage is not None:
            lines.append(
                "**Verifier coverage:** "
                f"{_percent(verifier_coverage['coverage_ratio'])} "
                f"(target {_percent(verifier_coverage['target_ratio'])}, "
                f"uncovered: {', '.join(verifier_coverage['uncovered_operations'])})"
            )
        lines.append("")
        lines.append(
            "| Task | Title | Success | Steps | Browser | "
            "Wall (s) | Est. Tokens | Notes |"
        )
        lines.append(
            "| ---- | ----- | ------- | ----- | ------- | "
            "-------- | ----------- | ----- |"
        )
        for m in self.tasks:
            browser_str = (
                "N/A" if m.browser_launched is None
                else ("Yes" if m.browser_launched else "No")
            )
            success_str = str(m.success)
            safe_notes = str(sanitize_benchmark_value(m.notes))
            notes_str = safe_notes.replace("|", "\\|").replace("\n", " ")[:80]
            lines.append(
                f"| {m.task_id} "
                f"| {m.task_title} "
                f"| {success_str} "
                f"| {m.steps} "
                f"| {browser_str} "
                f"| {m.wall_clock_seconds:.3f} "
                f"| {m.est_tokens} "
                f"| {notes_str} |"
            )
        lines.append("")
        return "\n".join(lines)


def build_usability_comparison(
    summaries: List[RunSummary],
    *,
    candidate_adapter: str = "hydra",
    baseline_adapter: str = "browser_use",
) -> Dict[str, Any]:
    """Compare AI-usable coverage between two adapter summaries.

    The result is intentionally derived only from benchmark rows in the current
    payload. Dry-run or missing-adapter comparisons are marked non-competitive so
    they cannot be mistaken for public evidence.
    """
    by_adapter = {summary.adapter: summary for summary in summaries}
    candidate = by_adapter.get(candidate_adapter)
    baseline = by_adapter.get(baseline_adapter)
    base: Dict[str, Any] = {
        "candidate_adapter": candidate_adapter,
        "baseline_adapter": baseline_adapter,
        "competitive_evidence": False,
        "candidate_ai_usable_rate": None,
        "baseline_ai_usable_rate": None,
        "lift_percentage_points": None,
        "relative_lift": None,
        "notes": "",
    }
    if candidate is None or baseline is None:
        base["notes"] = "missing_candidate_or_baseline"
        return base

    candidate_cov = candidate.web_usability
    baseline_cov = baseline.web_usability
    candidate_eligible = int(candidate_cov["eligible_tasks"])
    baseline_eligible = int(baseline_cov["eligible_tasks"])
    candidate_raw = (
        candidate.pass_count / candidate_eligible
        if candidate_eligible else 0.0
    )
    baseline_raw = (
        baseline.pass_count / baseline_eligible
        if baseline_eligible else 0.0
    )
    base.update({
        "competitive_evidence": candidate.competitive_evidence and baseline.competitive_evidence,
        "candidate_ai_usable_rate": _safe_rate(candidate.pass_count, candidate_eligible),
        "baseline_ai_usable_rate": _safe_rate(baseline.pass_count, baseline_eligible),
        "candidate_eligible_tasks": candidate_eligible,
        "baseline_eligible_tasks": baseline_eligible,
        "lift_percentage_points": round((candidate_raw - baseline_raw) * 100, 1),
        "relative_lift": (
            round(candidate_raw / baseline_raw, 3)
            if baseline_raw > 0
            else None
        ),
    })
    if not base["competitive_evidence"]:
        base["notes"] = "dry_run_or_non_live_summary"
    return base


# ---------------------------------------------------------------------------
# Timer context-manager helper
# ---------------------------------------------------------------------------


class WallTimer:
    """Simple context manager that records elapsed wall-clock seconds."""

    def __init__(self) -> None:
        self._start: float = 0.0
        self.elapsed: float = 0.0

    def __enter__(self) -> "WallTimer":
        self._start = time.perf_counter()
        return self

    def __exit__(self, *_: Any) -> None:
        self.elapsed = time.perf_counter() - self._start
