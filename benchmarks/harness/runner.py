"""
Benchmark harness runner.

TWO entry points in one module:

1.  Legacy YAML-based benchmark runner (existing interface — kept for backwards
    compatibility with the adapter files in benchmarks/harness/adapters/).

    Usage:
        python -m benchmarks.harness.runner \\
            --systems hydra browser_use \\
            --tasks task_01_static_extraction \\
            --runs 5 \\
            --output benchmarks/results/

2.  Local task-suite runner.

    Usage:
        python -m benchmarks.harness.runner          # no args -> local-smoke
        python -m benchmarks.harness.runner --suite local-13
        python -m benchmarks.harness.runner --dry-run

    Output:
        benchmarks/results/latest.json
        benchmarks/results/REPORT.md
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime
import hashlib
import json
import logging
import os
import pathlib
import platform
import subprocess
import sys
import time
import traceback
import uuid
from abc import ABC, abstractmethod
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, MutableMapping, Optional

from benchmarks.harness import statistics as bench_statistics
from benchmarks.harness import verifiers as bench_verifiers
from benchmarks.harness.metrics import TaskMetrics, sanitize_benchmark_value
from benchmarks.harness.verifiers import VerifierContext, VerifierOutcome

logger = logging.getLogger("bench.runner")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TASK_DEFINITIONS_PATH = pathlib.Path(__file__).parent.parent / "tasks" / "tasks.yaml"
TIMEOUT_PER_ATTEMPT_S: float = 120.0
DEFAULT_RUNS: int = 5

KNOWN_SYSTEMS = [
    "hydra",
    "claude_connector",
    "browser_use",
    "playwright",
    "playwright_stealth",
    "crawl4ai",
    "scrapling",
    "firecrawl",
    "lightpanda",
    "skyvern",
    "lavague",
    "agentql",
    "stagehand",
]

LOCAL_SMOKE_SUITE = "local-smoke"
LOCAL_13_SUITE = "local-13"

LOCAL_13_TASK_IDS = [
    "task_01_static_extraction",
    "task_02_api_discovery",
    "task_03_multistep_form",
    "task_04_authenticated_dashboard",
    "task_05_spa_lazy_load",
    "task_06_trace_replay",
    "task_07_cache_warmup",
    "task_08_layout_drift",
    "task_09_docs_extraction",
    "task_10_adapter_parity",
    "task_11_scrape",
    "task_12_extract",
    "task_13_crawl",
]

LOCAL_14_SUITE = "local-14"
# local-14 = local-13 plus the MCP zero-config task (T14).
LOCAL_14_TASK_IDS = LOCAL_13_TASK_IDS + ["task_14_mcp_zero_config"]

REQUIRED_CATEGORY_BASELINES = ("browser_use",)
EXTRACTION_CATEGORY_BASELINES = ("firecrawl", "crawl4ai")

# Results directory (relative to repo root unless an isolated harness/test run
# explicitly redirects it).
_DEFAULT_RESULTS_DIR = pathlib.Path(__file__).parent.parent.parent / "benchmarks" / "results"
_RESULTS_DIR = pathlib.Path(
    os.environ.get("HYDRA_BENCH_RESULTS_DIR", str(_DEFAULT_RESULTS_DIR))
)


# ---------------------------------------------------------------------------
# Data model (LEGACY — kept for adapter imports)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Task:
    """A single benchmark task loaded from tasks.yaml."""

    task_id: str
    title: str
    tier: str
    target_service: Any  # str or list[str]
    target_url_env: str
    prompt_template: str
    evaluator: str
    ground_truth_ref: Optional[str]
    hydra_only: bool
    notes: str

    def resolve_prompt(self) -> str:
        """Substitute {target_url} from environment variables into the prompt."""
        target_url = os.environ.get(self.target_url_env, f"http://localhost:[{self.target_url_env}_NOT_SET]")
        return self.prompt_template.format(target_url=target_url)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Task":
        return cls(
            task_id=d["task_id"],
            title=d["title"],
            tier=d["tier"],
            target_service=d.get("target_service", ""),
            target_url_env=d.get("target_url_env", ""),
            prompt_template=d.get("prompt", ""),
            evaluator=d.get("evaluator", "exact_match"),
            ground_truth_ref=d.get("ground_truth_ref"),
            hydra_only=bool(d.get("hydra_only", False)),
            notes=d.get("notes", ""),
        )


@dataclasses.dataclass
class HydraMetadata:
    """Hydra-specific metrics populated by HydraAdapter. Null for all other systems."""

    compile_time_s: float = 0.0
    cache_hit: bool = False
    cache_miss_reason: Optional[str] = None
    drift_detected: bool = False
    tools_compiled: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class Result:
    """A single benchmark attempt result. Serialises to the schema in results.schema.json."""

    run_id: str
    timestamp_iso: str
    system: str
    system_version: str
    task_id: str
    attempt: int
    status: str  # "success" | "failure" | "timeout" | "error"
    latency_s: float
    steps: int
    input_tokens: int
    output_tokens: int
    evaluator_pass: bool
    error_message: Optional[str] = None
    action_log: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    hydra_metadata: Optional[HydraMetadata] = None

    def to_dict(self) -> Dict[str, Any]:
        d = dataclasses.asdict(self)
        if self.hydra_metadata is not None:
            d["hydra_metadata"] = self.hydra_metadata.to_dict()
        else:
            d["hydra_metadata"] = None
        return sanitize_benchmark_value(d)


# ---------------------------------------------------------------------------
# Abstract adapter base (LEGACY)
# ---------------------------------------------------------------------------


class SystemAdapter(ABC):
    """
    Abstract base class for all system adapters.

    Every system under test is wrapped in a concrete subclass.  The harness
    calls ``run(task)`` and measures wall-clock latency independently of the
    adapter — do not time yourself.
    """

    system_name: str = NotImplemented  # type: ignore[assignment]
    version: str = "unknown"

    @abstractmethod
    async def run(self, task: Task) -> Result: ...

    def _make_result(
        self,
        run_id: str,
        task: Task,
        attempt: int,
        *,
        status: str,
        latency_s: float,
        steps: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        evaluator_pass: bool = False,
        error_message: Optional[str] = None,
        action_log: Optional[List[Dict[str, Any]]] = None,
        hydra_metadata: Optional[HydraMetadata] = None,
    ) -> Result:
        return Result(
            run_id=run_id,
            timestamp_iso=datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            system=self.system_name,
            system_version=self.version,
            task_id=task.task_id,
            attempt=attempt,
            status=status,
            latency_s=latency_s,
            steps=steps,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            evaluator_pass=evaluator_pass,
            error_message=error_message,
            action_log=action_log or [],
            hydra_metadata=hydra_metadata,
        )


# ---------------------------------------------------------------------------
# Task loader (LEGACY)
# ---------------------------------------------------------------------------


def load_tasks(path: pathlib.Path = TASK_DEFINITIONS_PATH) -> List[Task]:
    """Load and parse task definitions from tasks.yaml."""
    try:
        import yaml  # type: ignore[import]
    except ImportError as exc:
        raise ImportError("PyYAML is required: pip install pyyaml") from exc
    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    return [Task.from_dict(t) for t in raw.get("tasks", [])]


def filter_tasks(
    tasks: List[Task],
    task_ids: Optional[List[str]],
    system_name: str,
) -> List[Task]:
    result = []
    for task in tasks:
        if task_ids and task.task_id not in task_ids:
            continue
        if task.hydra_only and system_name != "hydra":
            logger.debug("Skipping hydra-only task %s for system %s", task.task_id, system_name)
            continue
        result.append(task)
    return result


# ---------------------------------------------------------------------------
# Adapter registry (LEGACY)
# ---------------------------------------------------------------------------


def load_adapter(system_name: str) -> SystemAdapter:
    import importlib

    module_path = f"benchmarks.harness.adapters.{system_name}_adapter"
    class_name = "".join(part.capitalize() for part in system_name.split("_")) + "Adapter"

    try:
        mod = importlib.import_module(module_path)
        cls = getattr(mod, class_name)
        return cls()
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(
            f"Could not load adapter for system '{system_name}'. "
            f"Expected module '{module_path}' with class '{class_name}'. "
            f"Original error: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# N-run loop (LEGACY)
# ---------------------------------------------------------------------------


async def run_n_attempts(
    adapter: SystemAdapter,
    task: Task,
    run_id: str,
    n_runs: int,
    output_dir: pathlib.Path,
) -> List[Result]:
    results: List[Result] = []

    for attempt_idx in range(1, n_runs + 1):
        logger.info(
            "run_id=%s system=%s task=%s attempt=%d/%d",
            run_id, adapter.system_name, task.task_id, attempt_idx, n_runs,
        )
        t_start = time.perf_counter()
        timestamp_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

        try:
            result = await asyncio.wait_for(
                adapter.run(task),
                timeout=TIMEOUT_PER_ATTEMPT_S,
            )
            result.run_id = run_id
            result.timestamp_iso = timestamp_iso
            result.attempt = attempt_idx
            result.latency_s = time.perf_counter() - t_start

        except asyncio.TimeoutError:
            result = Result(
                run_id=run_id,
                timestamp_iso=timestamp_iso,
                system=adapter.system_name,
                system_version=adapter.version,
                task_id=task.task_id,
                attempt=attempt_idx,
                status="timeout",
                latency_s=TIMEOUT_PER_ATTEMPT_S,
                steps=0,
                input_tokens=0,
                output_tokens=0,
                evaluator_pass=False,
                error_message=f"Exceeded {TIMEOUT_PER_ATTEMPT_S}s timeout.",
            )
        except Exception as exc:  # noqa: BLE001
            latency = time.perf_counter() - t_start
            logger.error(
                "Harness-level error for system=%s task=%s attempt=%d: %s",
                adapter.system_name, task.task_id, attempt_idx, exc,
                exc_info=True,
            )
            result = Result(
                run_id=run_id,
                timestamp_iso=timestamp_iso,
                system=adapter.system_name,
                system_version=adapter.version,
                task_id=task.task_id,
                attempt=attempt_idx,
                status="error",
                latency_s=latency,
                steps=0,
                input_tokens=0,
                output_tokens=0,
                evaluator_pass=False,
                error_message=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
            )

        results.append(result)
        _append_result(output_dir, result)

    return results


# ---------------------------------------------------------------------------
# Results I/O (LEGACY)
# ---------------------------------------------------------------------------


def _append_result(output_dir: pathlib.Path, result: Result) -> None:
    results_path = output_dir / "results.json"
    existing: List[Dict[str, Any]] = []
    if results_path.exists():
        try:
            with open(results_path, "r", encoding="utf-8") as fh:
                existing = json.load(fh)
        except (json.JSONDecodeError, OSError):
            logger.warning("Could not read existing results.json; starting fresh.")
    existing.append(result.to_dict())
    with open(results_path, "w", encoding="utf-8") as fh:
        json.dump(existing, fh, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Main orchestration (LEGACY)
# ---------------------------------------------------------------------------


async def run_benchmark(
    systems: List[str],
    task_ids: Optional[List[str]],
    n_runs: int,
    output_base: pathlib.Path,
) -> pathlib.Path:
    run_id = str(uuid.uuid4())
    output_dir = output_base / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info("Starting benchmark run_id=%s output=%s", run_id, output_dir)

    all_tasks = load_tasks()

    for system_name in systems:
        if system_name not in KNOWN_SYSTEMS:
            logger.warning("Unknown system '%s' — skipping. Known: %s", system_name, KNOWN_SYSTEMS)
            continue

        logger.info("Loading adapter for system=%s", system_name)
        try:
            adapter = load_adapter(system_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load adapter for %s: %s — skipping system.", system_name, exc)
            continue

        system_tasks = filter_tasks(all_tasks, task_ids, system_name)
        logger.info("System %s: %d tasks to run", system_name, len(system_tasks))

        for task in system_tasks:
            await run_n_attempts(
                adapter=adapter,
                task=task,
                run_id=run_id,
                n_runs=n_runs,
                output_dir=output_dir,
            )

    logger.info("Benchmark run complete. Results written to %s", output_dir / "results.json")
    return output_dir


# ===========================================================================
# Local task-suite runner
# ===========================================================================


def _summarize_attempts(attempts: List["TaskMetrics"]) -> "TaskMetrics":
    """Collapse k attempts into the first-attempt row plus pass@k notes.

    The row's ``success`` remains the first attempt's result, so summary counts
    reflect pass@1. The notes add standard pass@k: at least one successful
    attempt within the k independent attempts.
    """

    metrics = attempts[0]
    if len(attempts) > 1 and all(isinstance(a.success, bool) for a in attempts):
        kk = len(attempts)
        n_pass = sum(1 for a in attempts if a.success is True)
        pass1 = 1 if attempts[0].success is True else 0
        passk = 1 if n_pass > 0 else 0
        extra = f"{n_pass}/{kk} runs passed (pass@1={pass1}, pass@{kk}={passk})"
        metrics.notes = f"{metrics.notes} | {extra}" if metrics.notes else extra
        metrics.wall_clock_seconds = sum(a.wall_clock_seconds for a in attempts) / kk

        # Track C Wave 2: additionally record the unbiased combinatorial
        # pass@k estimator + a bootstrap CI on the per-attempt pass rate,
        # beside (not instead of) the naive pass@1/pass@k note format above,
        # which test_summarize_attempts_reports_standard_pass_at_k pins down.
        outcomes = [a.success is True for a in attempts]
        try:
            estimate = bench_statistics.pass_at_k(outcomes, kk)
            ci_low, ci_high = bench_statistics.bootstrap_ci(
                [1.0 if o else 0.0 for o in outcomes]
            )
            metrics.pass_at_k_stats = {
                "k": kk,
                "n": kk,
                "pass_at_k": estimate,
                "ci_low": ci_low,
                "ci_high": ci_high,
            }
        except ValueError:
            metrics.pass_at_k_stats = None
    return metrics


def _normalize_suite_name(suite_name: Optional[str]) -> str:
    if suite_name in (None, "", "suite", "smoke", "local", "T1-T5", "t1-t5"):
        return LOCAL_SMOKE_SUITE
    normalized = str(suite_name).strip().lower().replace("_", "-")
    if normalized in {"local-smoke", "smoke-5", "t1-t5"}:
        return LOCAL_SMOKE_SUITE
    if normalized in {"local-13", "local13", "competitive", "category"}:
        return LOCAL_13_SUITE
    if normalized in {"local-14", "local14", "full"}:
        return LOCAL_14_SUITE
    raise ValueError(
        f"Unknown benchmark suite {suite_name!r}; expected local-smoke, local-13, or local-14"
    )


def _bench_nonce(*, suite_run_id: Optional[str], adapter_name: str, task_id: str, attempt_index: int) -> str:
    """Mint a per-attempt nonce that is unique across (suite, adapter, task, attempt)."""
    return f"{suite_run_id or 'adhoc'}-{adapter_name}-{task_id}-a{attempt_index}-{uuid.uuid4().hex[:8]}"


#: How long an adapter gets to tear itself down before the suite moves on.
#: Generous -- a browser really can take seconds to close, and killing a healthy
#: teardown early would leak the process this bound exists to reclaim.
_ADAPTER_CLOSE_TIMEOUT_S = 60.0


async def _close_adapter_bounded(adapter: Any, timeout: float = _ADAPTER_CLOSE_TIMEOUT_S) -> None:
    """Tear an adapter down without letting it take the measurement with it.

    MEASURED, and it cost a real run: a confirming local-13 suite froze after
    crawl4ai's final task -- output dead, process alive, ten minutes, no
    `Results written` -- and had to be killed. Because `latest.json` and
    `REPORT.md` are written AFTER the adapter loop, that run produced NO
    ARTIFACT AT ALL: twenty-six minutes of live measurement lost to a teardown.

    The old code caught exceptions from `close()` but awaited it unbounded, and
    a teardown that never RETURNS is not an exception, so nothing caught it.
    Every per-task call was already bounded (`run_single_task_with_verification`
    via `asyncio.wait_for`); teardown was the one unbounded await left.

    crawl4ai's playwright teardown hanging on Windows is upstream's problem.
    Losing our own measurement to it is ours, so the bound lives here where it
    covers every adapter, present and future.

    A timeout is logged, never silent -- a measurement that quietly loses its
    teardown is how the next hang goes undiagnosed.
    """
    close = getattr(adapter, "close", None)
    if close is None:
        return
    name = getattr(adapter, "name", getattr(adapter, "system_name", "unknown"))
    try:
        await asyncio.wait_for(close(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(
            "Adapter %s close() did not return within %.0fs; abandoning teardown so "
            "the run can still write its results (a leaked browser is cheaper than "
            "a lost measurement)",
            name, timeout,
        )
    except Exception as exc:  # noqa: BLE001 - teardown must never end the run
        logger.warning("Adapter %s close() failed: %s", name, exc)


#: The two variables the loopback grant owns. Named once so the grant and its
#: scoped restore can never disagree about which keys to put back.
_LOOPBACK_GRANT_KEYS = ("HYDRA_EGRESS_ALLOW_HOSTS", "HYDRA_EGRESS_ALLOW_NETWORKS")


def _grant_loopback_egress(env: MutableMapping[str, str]) -> None:
    """Let Hydra reach the loopback reference app this harness starts.

    `EgressGrant.from_env` (hydra_aci/egress.py:136) is the operator's opt-in
    escape hatch, and its own docstring names this case: "granting a loopback
    target for local benchmarking". For this suite the harness IS the operator
    -- it picks the port, starts the server on 127.0.0.1 and owns the target
    URL -- so leaving the grant to whoever types the command means every
    competitor number is silently wrong unless they happen to know. It was.

    Scoped to loopback ONLY: no public target's SSRF protection is relaxed. An
    operator who already set a grant meant it, so this ADDS to their value
    rather than replacing it, and is idempotent.
    """
    wanted = dict(zip(_LOOPBACK_GRANT_KEYS, (
        ("127.0.0.1", "localhost", "::1"),
        ("127.0.0.0/8",),
    )))
    for key, additions in wanted.items():
        existing = [
            part.strip()
            for part in str(env.get(key, "") or "").replace(";", ",").split(",")
            if part.strip()
        ]
        for value in additions:
            if value not in existing:
                existing.append(value)
        env[key] = ",".join(existing)


def _grant_loopback_egress_scoped(env: MutableMapping[str, str]) -> Callable[[], None]:
    """Apply the loopback grant and return a callable that undoes it EXACTLY.

    Separate from :func:`_grant_loopback_egress`, which stays the single owner of
    *what* is granted (and has its own test); this owns *how long for*.

    Restoration is by snapshot, not by deletion, because an operator who already
    set a grant meant it -- `_grant_loopback_egress` adds to their value, so
    unsetting the variable afterwards would silently revoke a grant this harness
    never made. A key that was absent goes back to absent; a key that had a value
    goes back to that value.
    """
    before = {key: env.get(key) for key in _LOOPBACK_GRANT_KEYS}
    _grant_loopback_egress(env)

    def _restore() -> None:
        for key, value in before.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value

    return _restore


def _bench_reset(base_url: str, nonce: str, *, timeout: float = 5.0) -> bool:
    """Best-effort call to the reference app's ``/__bench__/reset``.

    Activates *nonce* as the server's "current attempt nonce" so every
    request the adapter makes during this attempt — even adapters that
    cannot be made to send a custom header — is bucketed under it (see
    benchmarks/refapp/server.py). Swallows connection errors: callers that
    point at a reference app that isn't running (e.g. unit tests exercising
    an adapter in isolation) simply get an empty request log rather than a
    crash — an empty log correctly fails RequestLogVerifier.
    """
    url = f"{base_url.rstrip('/')}/__bench__/reset?nonce={urllib.parse.quote(nonce)}"
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _bench_request_log(base_url: str, nonce: str, *, timeout: float = 5.0) -> List[Dict[str, Any]]:
    """Best-effort fetch of the reference app's per-nonce request log."""
    url = f"{base_url.rstrip('/')}/__bench__/requestlog?nonce={urllib.parse.quote(nonce)}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return []


def combine_scorer_and_verifier(scorer_passed: bool, verifier_outcome: "VerifierOutcome") -> bool:
    """Two-part success: ``hard_pass = scorer_passed AND verifier_outcome.passed is True``.

    A scorer pass is necessary but never sufficient once a task declares a
    ``verifier_ref``. ``verifier_outcome.passed is None`` ("unverified", no
    evidence to check) must NOT silently upgrade to a pass — only an
    explicit ``True`` does.
    """
    if not scorer_passed:
        return False
    return verifier_outcome.passed is True


async def run_single_task_with_verification(
    adapter: Any,
    spec: Any,
    base_url: str,
    *,
    attempt_index: int = 1,
    suite_run_id: Optional[str] = None,
    timeout: float = 180.0,
) -> "TaskMetrics":
    """Run one (adapter, task) attempt and additively apply two-part success.

    This is the ONLY place a :class:`benchmarks.harness.verifiers.TaskVerifier`
    is invoked. It always runs strictly *after* the adapter returns, so a
    verifier can never be satisfied merely by the adapter's own return value
    (see benchmarks/harness/verifiers.py module docstring).

    Behavior for a task with no ``verifier_ref`` is byte-for-byte the legacy
    scorer-only behavior: the adapter's own ``success`` is returned unchanged.
    Behavior for a task WITH a ``verifier_ref`` only ever narrows a scorer
    pass to a fail (never widens a scorer fail, and never upgrades on
    "unverified" evidence) — skipped_no_llm / not_available / n_a rows are
    left untouched since they are not boolean scorer outcomes.
    """
    adapter_name = getattr(adapter, "name", getattr(adapter, "system_name", "unknown"))
    nonce = _bench_nonce(
        suite_run_id=suite_run_id, adapter_name=adapter_name,
        task_id=spec.task_id, attempt_index=attempt_index,
    )

    if getattr(spec, "nonce_required", False):
        _bench_reset(base_url, nonce)

    try:
        m = await asyncio.wait_for(adapter.run_task(spec, base_url), timeout=timeout)
    except asyncio.TimeoutError:
        m = TaskMetrics(
            task_id=spec.task_id, task_title=spec.title,
            adapter=adapter_name, success=False,
            notes=f"Timed out after {timeout}s",
        )
    except Exception as exc:  # noqa: BLE001
        m = TaskMetrics(
            task_id=spec.task_id, task_title=spec.title,
            adapter=adapter_name, success=False,
            notes=f"Unhandled error: {exc}",
        )

    verifier_ref = getattr(spec, "verifier_ref", None)
    if verifier_ref and isinstance(m.success, bool):
        m.scorer_passed = m.success
        verifier_cls = bench_verifiers.VERIFIER_REGISTRY.get(verifier_ref)
        if verifier_cls is None:
            outcome = VerifierOutcome(
                passed=None, reason=f"unknown verifier_ref {verifier_ref!r}",
            )
        else:
            request_log = (
                _bench_request_log(base_url, nonce)
                if getattr(spec, "nonce_required", False) else []
            )
            ctx = VerifierContext(
                task_id=spec.task_id,
                adapter=adapter_name,
                nonce=nonce if getattr(spec, "nonce_required", False) else None,
                result=getattr(m, "_raw", None),
                request_log=request_log,
                artifacts={},
            )
            outcome = verifier_cls().verify(ctx)

        hard_pass = combine_scorer_and_verifier(m.success, outcome)
        m.verifier_outcome = {
            "verifier_ref": verifier_ref,
            "passed": outcome.passed,
            "reason": outcome.reason,
            "evidence": list(outcome.evidence),
        }
        evidence_note = (
            f"two-part success: scorer={m.scorer_passed} "
            f"verifier[{verifier_ref}]={outcome.passed} ({outcome.reason})"
        )
        m.notes = f"{m.notes} | {evidence_note}" if m.notes else evidence_note
        m.success = hard_pass

    return m


def _attempt_was_proven(metric: Any) -> bool:
    """Did an independent verifier confirm this attempt really did the work?

    `RequestLogVerifier` mints a per-attempt nonce, resets the reference app's
    request log under it, and afterwards checks the app actually observed a
    request carrying that nonce. A `passed` outcome is therefore positive proof
    the adapter reached the target -- so a scored failure alongside it is a
    genuine capability result rather than a silent no-op.

    Absence of evidence is NOT evidence of an attempt: a task with no verifier,
    or a verifier that saw nothing, returns False and keeps the blocker.
    """
    outcome = getattr(metric, "verifier_outcome", None)
    if not isinstance(outcome, dict):
        return False
    return outcome.get("passed") is True


def build_live_readiness_report(
    *,
    requested_suite: str,
    effective_suite: str,
    task_specs: List[Any],
    adapters_to_run: List[str],
    dry_run: bool,
    runs: int,
    summaries: Optional[List[Any]] = None,
    fair_contract_report: Optional[Dict[str, Any]] = None,
    model_pin_report: Optional[Dict[str, Any]] = None,
    n_a_audit_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return a machine-readable gate for category-leader live testing.

    This does not decide whether a smoke run is useful. It decides whether the
    run is strong enough to support competitive claims against category leaders.
    """

    requested = list(adapters_to_run)
    requested_set = set(requested)
    implemented_count = len(task_specs)
    # Backward-compatible field: always computed against the local-13 task
    # list, exactly as before, for existing consumers of
    # ``missing_local13_tasks``/the local-13 gate.
    target_count_13 = len(LOCAL_13_TASK_IDS)
    missing_local13_tasks = LOCAL_13_TASK_IDS[min(implemented_count, target_count_13):]

    # Generalized target: local-14 is recognized as its OWN target suite
    # (not permanently blocked by a hardcoded local-13 equality check) when
    # explicitly requested; any other/unknown requested suite keeps the
    # pre-existing local-13 competitive bar as the default target, byte-
    # identical to prior behavior.
    if requested_suite == LOCAL_14_SUITE:
        target_suite = LOCAL_14_SUITE
        target_task_ids = LOCAL_14_TASK_IDS
    else:
        target_suite = LOCAL_13_SUITE
        target_task_ids = LOCAL_13_TASK_IDS
    target_count = len(target_task_ids)
    missing_target_tasks = target_task_ids[min(implemented_count, target_count):]

    blockers: List[str] = []
    warnings: List[str] = []

    if dry_run:
        blockers.append("dry_run_not_competitive")
    if requested_suite != target_suite or effective_suite != target_suite or implemented_count < target_count:
        blockers.append(f"{target_suite.replace('-', '')}_not_implemented")
    if runs < 3:
        blockers.append("insufficient_runs:k<3")
    if "hydra" not in requested_set:
        blockers.append("missing_subject_adapter:hydra")
    for baseline in REQUIRED_CATEGORY_BASELINES:
        if baseline not in requested_set:
            blockers.append(f"missing_required_baseline:{baseline}")
    if not any(name in requested_set for name in EXTRACTION_CATEGORY_BASELINES):
        blockers.append("missing_category_baseline:extraction_crawl")

    summary_by_adapter = {
        getattr(summary, "adapter", ""): summary
        for summary in (summaries or [])
    }
    adapter_status: Dict[str, Any] = {}
    for adapter in requested:
        summary = summary_by_adapter.get(adapter)
        if summary is None:
            adapter_status[adapter] = {
                "requested": True,
                "ran": False,
                "available_for_live": False,
                "eligible_tasks": 0,
                "not_available_tasks": 0,
                "n_a_tasks": 0,
                "passed_tasks": 0,
            }
            if not dry_run:
                blockers.append(f"adapter_not_run:{adapter}")
            continue

        tasks = list(getattr(summary, "tasks", []) or [])
        not_available = sum(1 for metric in tasks if getattr(metric, "not_available", False))
        n_a = sum(1 for metric in tasks if getattr(metric, "success", None) == "n_a")
        eligible = sum(1 for metric in tasks if getattr(metric, "eligible_for_usability", False))
        passed = sum(1 for metric in tasks if getattr(metric, "passed", False))
        failed_metrics = [
            metric for metric in tasks
            if not getattr(metric, "passed", False)
            and not getattr(metric, "skipped", False)
            and not getattr(metric, "not_available", False)
            and getattr(metric, "success", None) != "n_a"
        ]
        failed = len(failed_metrics)
        # A failure the verifier PROVES was a genuine attempt -- the reference
        # app observed a request carrying this attempt's nonce -- is a RESULT.
        # Results are what a benchmark produces; they cannot invalidate it, and
        # blocking on them made the gate cheaper to pass by attempting LESS
        # (an `n_a` dodge cost only a warning). A failure without that evidence
        # is indistinguishable from a broken or misconfigured adapter, and
        # claiming victory over a broken baseline is the dishonesty this gate
        # exists to prevent -- so those still block.
        proven_failures = [m for m in failed_metrics if _attempt_was_proven(m)]
        unproven_failures = [m for m in failed_metrics if not _attempt_was_proven(m)]
        available = bool(tasks) and not (not_available == len(tasks))
        adapter_status[adapter] = {
            "requested": True,
            "ran": True,
            "available_for_live": available and not dry_run,
            "eligible_tasks": eligible,
            "not_available_tasks": not_available,
            "n_a_tasks": n_a,
            "passed_tasks": passed,
            "failed_tasks": failed,
        }
        if not dry_run and not available:
            blockers.append(f"adapter_not_available:{adapter}")
        if not dry_run and len(tasks) < implemented_count:
            blockers.append(f"adapter_incomplete_task_count:{adapter}")
        if not dry_run and unproven_failures:
            blockers.append(f"adapter_failures:{adapter}")
        if not dry_run and proven_failures:
            # Reported, never silent: not blocking must not mean not mentioning.
            warnings.append(f"adapter_task_failures:{adapter}:{len(proven_failures)}")
        if n_a:
            warnings.append(f"adapter_has_n_a_tasks:{adapter}:{n_a}")

    # Task 20 §7.2/§7.3 fairness spine: a scorer/adapter run being "complete"
    # (the checks above) is necessary but not sufficient for a competitive
    # claim -- the run must ALSO have used byte-identical prompts across
    # adapters (fair_contract_report) and the pinned BENCH_LLM_MODEL for every
    # LLM-driven adapter (model_pin_report). Both are hard blockers when a
    # violation is reported; a "convenient n_a" (n_a_audit_report) is only a
    # warning, since some n_a rows are genuinely inapplicable capability
    # tests, not gaming -- see audit_convenient_n_a's docstring.
    if fair_contract_report is not None and not fair_contract_report.get("fair_contract_passed", True):
        for violation in fair_contract_report.get("violations", []):
            blockers.append(f"fair_contract_violation:{violation.get('task_id')}")
    if model_pin_report is not None and not model_pin_report.get("model_pin_passed", True):
        for violation in model_pin_report.get("violations", []):
            # A non-reproducible PIN belongs to no adapter and no task, so the
            # per-attempt template would render `model_pin_violation::` -- a
            # blocker nobody can act on. Name the offending pin instead.
            if violation.get("reason") == "non_reproducible_pinned_model":
                blockers.append(
                    f"non_reproducible_model_pin:{violation.get('pinned_model')}"
                )
                continue
            blockers.append(
                f"model_pin_violation:{violation.get('adapter')}:{violation.get('task_id')}"
            )
    if n_a_audit_report is not None:
        for flag in n_a_audit_report.get("flags", []):
            label = f"{flag.get('adapter')}:{flag.get('task_id')}"
            # Dodging a task the task's OWN AUTHOR declared this adapter capable
            # of is `audit_convenient_n_a`'s "strongest evidence of convenience",
            # and it is the half of this gate that used to be free. It blocks
            # now -- and it is the regression guard for `d5586bc`, where
            # browser-use was dodging three tasks its spec declared.
            if flag.get("declared_applicable"):
                blockers.append(f"convenient_n_a_declared_applicable:{label}")
            else:
                warnings.append(f"convenient_n_a:{label}")

    deduped_blockers = list(dict.fromkeys(blockers))
    deduped_warnings = list(dict.fromkeys(warnings))
    return {
        "ready_for_category_leader_live_tests": not deduped_blockers,
        "requested_suite": requested_suite,
        "effective_suite": effective_suite,
        "implemented_task_count": implemented_count,
        "target_suite": target_suite,
        "target_task_count": target_count,
        "missing_local13_tasks": missing_local13_tasks,
        "missing_target_tasks": missing_target_tasks,
        "requested_adapters": requested,
        "required_baselines": list(REQUIRED_CATEGORY_BASELINES),
        "extraction_category_baselines": list(EXTRACTION_CATEGORY_BASELINES),
        # Compatibility key retained for existing result consumers. Runtime
        # variants no longer satisfy this category-baseline requirement.
        "runtime_or_extraction_baselines": list(EXTRACTION_CATEGORY_BASELINES),
        "adapter_status": adapter_status,
        "fair_contract_passed": (
            fair_contract_report.get("fair_contract_passed") if fair_contract_report else None
        ),
        "model_pin_passed": (
            model_pin_report.get("model_pin_passed") if model_pin_report else None
        ),
        "convenient_n_a_found": (
            n_a_audit_report.get("convenient_n_a_found") if n_a_audit_report else None
        ),
        "blockers": deduped_blockers,
        "warnings": deduped_warnings,
        "next_action": (
            "finish_local13_suite_and_live_adapter_smokes"
            if deduped_blockers
            else "run_category_leader_live_matrix"
        ),
    }


CATEGORY_GATE_CANDIDATE_ADAPTER = "hydra"
CATEGORY_GATE_BASELINE_ADAPTER = "browser_use"
CATEGORY_GATE_MIN_PAIRED_SAMPLES = 3
AGENTIC_GATE_TASK_IDS = ("T1", "T2", "T3", "T4")
EXTRACTION_CRAWL_GATE_TASK_IDS = ("T11", "T12", "T13")
ADAPTER_DISPLAY_LABELS = {
    "hydra": "Hydra",
    "browser_use": "browser-use",
    "firecrawl": "Firecrawl",
    "crawl4ai": "Crawl4AI",
    "playwright": "Playwright",
    "playwright_stealth": "Playwright-H5",
    "lightpanda": "Hydra-Lightpanda",
}
RUNTIME_ABLATION_COMPARISONS = (
    ("playwright_stealth", "playwright"),
    ("lightpanda", "hydra"),
)


def _attempt_success(record: Dict[str, Any]) -> Any:
    metrics = record.get("metrics")
    if isinstance(metrics, dict):
        return metrics.get("success")
    return record.get("success")


def _paired_attempt_series(
    attempt_records: List[Dict[str, Any]],
    *,
    candidate_adapter: str,
    baseline_adapter: str,
    task_ids: Optional[tuple] = None,
) -> Dict[str, Any]:
    """Pair boolean outcomes by suite, task, and attempt index."""
    allowed = set(task_ids) if task_ids is not None else None
    candidate_by_key: Dict[Any, bool] = {}
    baseline_by_key: Dict[Any, bool] = {}

    for record in attempt_records:
        if record.get("mode", "live") != "live":
            continue
        task_id = str(record.get("task_id", ""))
        if allowed is not None and task_id not in allowed:
            continue
        success = _attempt_success(record)
        if not isinstance(success, bool):
            continue
        key = (
            str(record.get("suite_run_id", "")),
            task_id,
            record.get("attempt"),
        )
        adapter = record.get("adapter")
        if adapter == candidate_adapter:
            candidate_by_key[key] = success
        elif adapter == baseline_adapter:
            baseline_by_key[key] = success

    common_keys = set(candidate_by_key) & set(baseline_by_key)
    task_order = {task_id: index for index, task_id in enumerate(task_ids or ())}
    ordered_keys = sorted(
        common_keys,
        key=lambda key: (
            key[0],
            task_order.get(key[1], len(task_order)),
            key[1],
            str(key[2]),
        ),
    )
    paired_samples_by_task: Dict[str, int] = {}
    for _, task_id, _ in ordered_keys:
        paired_samples_by_task[task_id] = paired_samples_by_task.get(task_id, 0) + 1

    return {
        "candidate": [1.0 if candidate_by_key[key] else 0.0 for key in ordered_keys],
        "baseline": [1.0 if baseline_by_key[key] else 0.0 for key in ordered_keys],
        "task_ids": list(paired_samples_by_task),
        "paired_samples_by_task": paired_samples_by_task,
    }


def _build_paired_comparison(
    summaries_by_adapter: Dict[str, Any],
    attempt_records: Optional[List[Dict[str, Any]]],
    *,
    lane: str,
    classification: str,
    candidate_adapter: str,
    baseline_adapter: str,
    task_ids: Optional[tuple],
) -> Dict[str, Any]:
    blockers: List[str] = []
    candidate_summary = summaries_by_adapter.get(candidate_adapter)
    baseline_summary = summaries_by_adapter.get(baseline_adapter)
    if candidate_summary is None:
        blockers.append(f"missing_subject_adapter:{candidate_adapter}")
    elif not candidate_summary.competitive_evidence:
        blockers.append(f"dry_run_not_competitive:{candidate_adapter}")
    if baseline_summary is None:
        blockers.append(f"missing_required_baseline:{baseline_adapter}")
    elif not baseline_summary.competitive_evidence:
        blockers.append(f"dry_run_not_competitive:{baseline_adapter}")

    paired: Dict[str, Any] = {
        "candidate": [],
        "baseline": [],
        "task_ids": [],
        "paired_samples_by_task": {},
    }
    if attempt_records is None:
        blockers.append(
            f"missing_attempt_evidence:{lane}:{candidate_adapter}:{baseline_adapter}"
        )
    elif not blockers:
        paired = _paired_attempt_series(
            attempt_records,
            candidate_adapter=candidate_adapter,
            baseline_adapter=baseline_adapter,
            task_ids=task_ids,
        )

    candidate_series = paired["candidate"]
    baseline_series = paired["baseline"]
    n = len(candidate_series)
    if not blockers and n < CATEGORY_GATE_MIN_PAIRED_SAMPLES:
        blockers.append(
            f"insufficient_paired_samples:{lane}:{baseline_adapter}:"
            f"n={n}<{CATEGORY_GATE_MIN_PAIRED_SAMPLES}"
        )

    comparison: Dict[str, Any] = {
        "gate": "task_pass_rate",
        "metric": "pass_rate",
        "sample_unit": "paired_attempt",
        "lane": lane,
        "classification": classification,
        "candidate_adapter": candidate_adapter,
        "candidate_label": ADAPTER_DISPLAY_LABELS.get(candidate_adapter, candidate_adapter),
        "baseline_adapter": baseline_adapter,
        "baseline_label": ADAPTER_DISPLAY_LABELS.get(baseline_adapter, baseline_adapter),
        "task_ids": paired["task_ids"],
        "paired_samples_by_task": paired["paired_samples_by_task"],
        "n": n,
        "candidate": None,
        "hydra": None,
        "baseline": None,
        "delta": None,
        "ci": None,
        "ci_excludes_zero": False,
        "statistics_available": False,
        "passed": False,
        "blockers": blockers,
    }
    if blockers:
        return comparison

    delta = bench_statistics.paired_delta(candidate_series, baseline_series)
    candidate_rate = round(sum(candidate_series) / n, 3)
    baseline_rate = round(sum(baseline_series) / n, 3)
    comparison.update({
        "candidate": candidate_rate,
        "hydra": candidate_rate,
        "baseline": baseline_rate,
        "delta": delta["mean_delta"],
        "ci": [delta["ci_low"], delta["ci_high"]],
        "ci_excludes_zero": delta["ci_excludes_zero"],
        "statistics_available": True,
        "passed": bool(delta["ci_excludes_zero"] and delta["mean_delta"] > 0.0),
    })
    return comparison


def build_category_gate_report(
    summaries: List[Any],
    *,
    attempt_records: Optional[List[Dict[str, Any]]] = None,
    candidate_adapter: str = CATEGORY_GATE_CANDIDATE_ADAPTER,
    baseline_adapter: str = CATEGORY_GATE_BASELINE_ADAPTER,
) -> Dict[str, Any]:
    """Build fair category lanes from every paired live attempt.

    Agentic tasks compare Hydra only with browser-use. Extraction/crawl tasks
    compare Hydra only with Firecrawl/Crawl4AI, excluding any task/attempt that
    either side did not actually complete. Runtime variants are reported as
    ablations and never count toward the category gate.
    """
    by_adapter = {getattr(summary, "adapter", ""): summary for summary in summaries}

    agentic_comparison = _build_paired_comparison(
        by_adapter,
        attempt_records,
        lane="agentic",
        classification="category_comparison",
        candidate_adapter=candidate_adapter,
        baseline_adapter=baseline_adapter,
        task_ids=AGENTIC_GATE_TASK_IDS,
    )
    agentic_lane: Dict[str, Any] = {
        "lane": "agentic",
        "label": "Agentic (T1-T4)",
        "classification": "category_comparison",
        "counts_toward_category_gate": True,
        "task_ids": list(AGENTIC_GATE_TASK_IDS),
        "comparisons": [agentic_comparison],
        "blockers": list(agentic_comparison["blockers"]),
        "passed": bool(agentic_comparison["passed"]),
    }

    extraction_baselines = [
        adapter for adapter in EXTRACTION_CATEGORY_BASELINES if adapter in by_adapter
    ]
    extraction_comparisons = [
        _build_paired_comparison(
            by_adapter,
            attempt_records,
            lane="extraction_crawl",
            classification="category_comparison",
            candidate_adapter=candidate_adapter,
            baseline_adapter=adapter,
            task_ids=EXTRACTION_CRAWL_GATE_TASK_IDS,
        )
        for adapter in extraction_baselines
    ]
    extraction_blockers: List[str] = []
    if not extraction_baselines:
        extraction_blockers.append("missing_category_baseline:extraction_crawl")
    for comparison in extraction_comparisons:
        extraction_blockers.extend(comparison["blockers"])
    extraction_lane: Dict[str, Any] = {
        "lane": "extraction_crawl",
        "label": "Extraction and crawl",
        "classification": "category_comparison",
        "counts_toward_category_gate": True,
        "task_ids": list(EXTRACTION_CRAWL_GATE_TASK_IDS),
        "comparisons": extraction_comparisons,
        "blockers": list(dict.fromkeys(extraction_blockers)),
        "passed": bool(
            extraction_comparisons
            and not extraction_blockers
            and all(comparison["passed"] for comparison in extraction_comparisons)
        ),
    }

    ablations: List[Dict[str, Any]] = []
    runtime_blockers: List[str] = []
    for ablation_adapter, runtime_baseline in RUNTIME_ABLATION_COMPARISONS:
        if ablation_adapter not in by_adapter:
            continue
        comparison = _build_paired_comparison(
            by_adapter,
            attempt_records,
            lane="runtime_ablations",
            classification="runtime_ablation",
            candidate_adapter=ablation_adapter,
            baseline_adapter=runtime_baseline,
            task_ids=None,
        )
        ablations.append(comparison)
        runtime_blockers.extend(comparison["blockers"])
    runtime_lane: Dict[str, Any] = {
        "lane": "runtime_ablations",
        "label": "Runtime ablations",
        "classification": "runtime_ablation",
        "counts_toward_category_gate": False,
        "task_ids": sorted({task_id for item in ablations for task_id in item["task_ids"]}),
        "comparisons": ablations,
        "blockers": list(dict.fromkeys(runtime_blockers)),
        "passed": None,
    }

    category_lanes: List[Dict[str, Any]] = [agentic_lane, extraction_lane]
    blockers = [
        blocker
        for lane in category_lanes
        for blocker in lane["blockers"]
    ]
    deduped_blockers = list(dict.fromkeys(blockers))
    gates = [
        comparison
        for lane in category_lanes
        for comparison in lane["comparisons"]
        if comparison["statistics_available"]
    ]
    category_gates_passed = bool(
        gates
        and not deduped_blockers
        and all(lane["passed"] for lane in category_lanes)
    )
    return {
        "category_gates_passed": category_gates_passed,
        "candidate_adapter": candidate_adapter,
        "baseline_adapter": baseline_adapter,
        "lanes": [*category_lanes, runtime_lane],
        "gates": gates,
        "ablations": ablations,
        "adapter_roles": {
            "playwright_stealth": {
                "label": "Playwright-H5",
                "classification": "runtime_ablation",
            },
            "lightpanda": {
                "label": "Hydra-Lightpanda",
                "classification": "runtime_ablation",
            },
        },
        "blockers": deduped_blockers,
    }


# ---------------------------------------------------------------------------
# Fairness spine (Task 20 §7.2): fair-contract + model-pin + convenient-n_a
# ---------------------------------------------------------------------------
#
# These helpers are deliberately pure functions over already-recorded data
# (attempt_records / RunSummary lists) so they are testable in isolation,
# without a live LLM/browser/reference-app. ``run()`` wires them in
# additively (see below): every existing payload key is unchanged, these are
# new keys plus new blockers/warnings appended to
# ``build_live_readiness_report``'s output.


def compute_prompt_hash(prompt: str) -> str:
    """SHA-256 hex digest of the exact UTF-8 bytes of a task prompt/instruction.

    This is the unit the fair-contract check compares: two adapters attempting
    "the same task" must have been given byte-identical instruction text, not
    merely a task_id that happens to match.
    """
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _reset_adapter_attempt_evidence(adapter: Any) -> None:
    reset = getattr(adapter, "reset_attempt_evidence", None)
    if callable(reset):
        reset()


def _adapter_attempt_evidence(adapter: Any) -> Dict[str, Any]:
    """Canonicalize adapter-reported LLM telemetry without persisting prompt text."""
    raw_prompts = getattr(adapter, "last_dispatched_prompts", []) or []
    prompts = [prompt for prompt in raw_prompts if isinstance(prompt, str)]
    prompt_hashes = [compute_prompt_hash(prompt) for prompt in prompts]
    if not prompt_hashes:
        prompt_hash = None
    elif len(prompt_hashes) == 1:
        prompt_hash = prompt_hashes[0]
    else:
        canonical_prompts = json.dumps(
            prompts,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        prompt_hash = compute_prompt_hash(canonical_prompts)

    # THE FAIR-CONTRACT UNIT IS THE INSTRUCTION, NOT THE DISPATCHED PROMPT.
    # These are different facts and overloading one field for both made the
    # check unsatisfiable: browser-use's adapter records the task it was given
    # (its Agent composes its own internal prompts, which the adapter never
    # sees), while Hydra recorded its composed per-step planner text -- tool
    # list, history and JSON contract included. Two hashes that could never
    # match however identical the task.
    #
    # `last_dispatched_prompts` therefore stays truthful to its name (and to
    # test_hydra_adapter_records_async_policy_prompt_and_reported_model), and
    # the comparison uses `last_instruction` when an adapter reports one.
    instruction = getattr(adapter, "last_instruction", None)
    if isinstance(instruction, str) and instruction.strip():
        prompt_hash = compute_prompt_hash(instruction)

    model_used = getattr(adapter, "last_model_used", None)
    if not isinstance(model_used, str) or not model_used.strip():
        model_used = None
    llm_driven = bool(
        getattr(adapter, "last_attempt_llm_driven", False)
        or prompts
        or model_used
    )
    return {
        "llm_driven": llm_driven,
        "prompt_hash": prompt_hash,
        "prompt_hashes": prompt_hashes,
        "prompt_count": len(prompt_hashes),
        "model_used": model_used,
    }


def audit_fair_contract(attempt_records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Assert every adapter received byte-identical prompt bytes for a task.

    Each ``attempt_record`` MAY carry a ``prompt_hash`` (see
    :func:`compute_prompt_hash`) recorded by the caller at dispatch time.
    Records without one are ignored -- absence of the field is not itself a
    violation, it just means that attempt isn't checked. For every
    ``task_id`` where more than one DISTINCT ``prompt_hash`` was recorded
    across adapters, this is a fair-contract violation: the candidate system
    was not compared to baselines using the same prompt bytes, so any
    resulting comparison is not honest competitive evidence.
    """
    by_attempt: Dict[Any, Dict[str, set]] = {}
    tasks_checked = set()
    violations: List[Dict[str, Any]] = []
    for record in attempt_records:
        prompt_hash = record.get("prompt_hash")
        if not prompt_hash:
            if record.get("mode", "live") == "live" and record.get("llm_driven") is True:
                violations.append({
                    "adapter": record.get("adapter", ""),
                    "task_id": record.get("task_id", ""),
                    "attempt": record.get("attempt"),
                    "reason": "missing_prompt_evidence",
                })
            continue
        task_id = record.get("task_id", "")
        attempt = record.get("attempt")
        adapter = record.get("adapter", "")
        tasks_checked.add(task_id)
        by_attempt.setdefault((task_id, attempt), {}).setdefault(prompt_hash, set()).add(adapter)

    for (task_id, attempt), hash_to_adapters in sorted(by_attempt.items()):
        if len(hash_to_adapters) > 1:
            violations.append({
                "task_id": task_id,
                "attempt": attempt,
                "distinct_prompt_hashes": len(hash_to_adapters),
                "adapters_by_hash": {h: sorted(a) for h, a in hash_to_adapters.items()},
                "reason": "prompt_mismatch",
            })
    return {
        "fair_contract_passed": not violations,
        "tasks_checked": len(tasks_checked),
        "violations": violations,
    }


def audit_model_pin(
    attempt_records: List[Dict[str, Any]],
    pinned_model: str,
) -> Dict[str, Any]:
    """Flag any recorded attempt whose LLM-driven adapter used a model other
    than the pinned ``BENCH_LLM_MODEL``.

    Each ``attempt_record`` MAY carry a ``model_used`` string (populated by
    ``run()`` from an adapter's optional ``last_model_used`` attribute --
    adapters that don't set it simply report no model info, which is NOT a
    violation: not every task/adapter path is LLM-driven). Any attempt that
    DOES report a model different from ``pinned_model`` is a violation, and
    the caller (``run()``) forces ``competitive_evidence=False`` for the
    whole suite run when any violation is found -- a benchmark can't claim to
    compare "Hydra vs category leaders" if one side quietly ran a different,
    possibly stronger or cheaper, model.

    The PIN ITSELF is audited too. A ``-latest`` alias resolves to whatever the
    provider currently points it at, so two runs weeks apart can compare two
    different models while both report the same pin. That is reported as
    ``non_reproducible_pinned_model`` even when every attempt matches the pin
    exactly, because the defect is the configuration, not the attempt.
    """
    violations: List[Dict[str, Any]] = []
    # A `-latest` alias is not a pin: the provider can repoint it between two
    # runs, so an A/B across time silently compares two different models and
    # the competitive claim stops being reproducible. Emitted ONCE -- the
    # defect belongs to the run's configuration, not to each attempt, and a
    # row per attempt would bury every other finding in the blocker list.
    if pinned_model and pinned_model.endswith("-latest"):
        violations.append({
            "adapter": "",
            "task_id": "",
            "attempt": None,
            "model_used": None,
            "pinned_model": pinned_model,
            "reason": "non_reproducible_pinned_model",
        })
    for record in attempt_records:
        if record.get("mode", "live") != "live":
            continue
        model_used = record.get("model_used")
        llm_driven = record.get("llm_driven") is True or bool(model_used)
        if not llm_driven:
            continue
        base_violation = {
            "adapter": record.get("adapter", ""),
            "task_id": record.get("task_id", ""),
            "attempt": record.get("attempt"),
            "model_used": model_used,
            "pinned_model": pinned_model,
        }
        if not model_used:
            violations.append({
                **base_violation,
                "reason": "missing_model_evidence",
            })
        elif not pinned_model:
            violations.append({
                **base_violation,
                "reason": "missing_pinned_model",
            })
        elif model_used != pinned_model:
            violations.append({
                **base_violation,
                "reason": "model_mismatch",
            })
    return {
        "model_pin_passed": not violations,
        "pinned_model": pinned_model,
        "violations": violations,
    }


def audit_convenient_n_a(
    summaries: List[Any],
    task_specs: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """Flag an adapter marking a task ``n_a`` when a peer adapter completed it.

    ``n_a`` ("not applicable") is legitimate for genuinely adapter-specific
    capability tests (e.g. a Hydra-only replay task with no browser-use
    analogue) -- it must NOT be penalized as a failure (see
    ``TaskMetrics.inapplicable`` / ``RunSummary.fail_count``). But an adapter
    that COULD attempt a task and instead takes the ``n_a`` escape hatch on a
    task a same-category peer actually completed (pass or fail -- any real
    boolean outcome counts as "completed") is dodging the comparison, not
    reporting a genuine incapability.

    When ``task_specs`` is supplied, a flag additionally records whether the
    task's ``TaskSpec.applicability`` explicitly names the ``n_a`` adapter as
    capable (``declared_applicable``) -- that is the strongest evidence of
    convenience, since the task's own author declared the adapter should be
    able to attempt it.
    """
    applicability_by_task: Dict[str, List[str]] = {}
    for spec in task_specs or []:
        applicability_by_task[spec.task_id] = list(getattr(spec, "applicability", []) or [])

    task_outcomes: Dict[str, Dict[str, Any]] = {}
    for summary in summaries:
        adapter = getattr(summary, "adapter", "")
        for metric in getattr(summary, "tasks", []) or []:
            task_outcomes.setdefault(metric.task_id, {})[adapter] = metric.success

    flags: List[Dict[str, Any]] = []
    for task_id, by_adapter in sorted(task_outcomes.items()):
        n_a_adapters = sorted(a for a, s in by_adapter.items() if s == "n_a")
        completed_adapters = sorted(a for a, s in by_adapter.items() if isinstance(s, bool))
        if not n_a_adapters or not completed_adapters:
            continue
        applicability = applicability_by_task.get(task_id, [])
        for adapter in n_a_adapters:
            flags.append({
                "task_id": task_id,
                "adapter": adapter,
                "completed_by": completed_adapters,
                "declared_applicable": adapter in applicability,
            })
    return {
        "convenient_n_a_found": bool(flags),
        "flags": flags,
    }


# ---------------------------------------------------------------------------
# Budget preflight (Task 20 §7.3): per-suite USD ESTIMATE + hard-cap gate
# ---------------------------------------------------------------------------
#
# NOTHING in this section measures real spend or calls a billing API. Every
# number produced here is a plausibility ESTIMATE (task_count x runs x
# est_tokens_per_attempt x pinned-model list price) for an owner to review
# BEFORE authorizing a live run -- see scripts/bench_budget.py, the CLI an
# owner actually runs for sign-off. The live run itself stays owner-gated
# (LLM keys, self-hosted Firecrawl, Lightpanda, Docker, real USD budget); nothing
# here flips that gate open.

# Nominal task-row counts for the Task 20 §7.2 corpora suites
# (benchmarks/corpora/{fixtures-50,public-200,validation-500}.json --
# owner-gated corpus build, out of this module's scope). fixtures-50 is the
# free/self-hosted baseline; public-200 is documented as ~4x that row count,
# validation-500 as ~10x -- these constants exist purely to make the CLI
# estimate table match that documented ratio, not to assert the corpora files
# exist.
BUDGET_SUITE_TASK_COUNTS: Dict[str, int] = {
    "fixtures-50": 50,
    "public-200": 200,
    "validation-500": 500,
}

# Conservative flat list-price estimate, USD per 1,000,000 tokens, and a
# per-attempt token estimate. Both are ROUGH PLACEHOLDERS an owner overrides
# via scripts/bench_budget.py CLI flags once BENCH_LLM_MODEL is pinned to a
# real, priced model -- never treat these as an authoritative price sheet.
DEFAULT_PRICE_PER_MILLION_TOKENS_USD: float = 3.0
DEFAULT_EST_TOKENS_PER_TASK_ATTEMPT: int = 8_000


@dataclasses.dataclass
class BudgetEstimate:
    """A single suite's plausibility USD estimate. NEVER measured spend."""

    suite: str
    task_count: int
    runs: int
    est_tokens_per_attempt: int
    price_per_million_tokens_usd: float
    total_attempts: int
    total_tokens: int
    estimated_usd: float

    def to_dict(self) -> Dict[str, Any]:
        d = dataclasses.asdict(self)
        d["label"] = "ESTIMATE (not measured spend)"
        return d


def estimate_suite_cost_usd(
    suite: str,
    *,
    runs: int = DEFAULT_RUNS,
    est_tokens_per_attempt: int = DEFAULT_EST_TOKENS_PER_TASK_ATTEMPT,
    price_per_million_tokens_usd: float = DEFAULT_PRICE_PER_MILLION_TOKENS_USD,
    task_count: Optional[int] = None,
) -> BudgetEstimate:
    """A plausibility USD estimate for one suite -- NEVER measured spend.

    ``estimated_usd = task_count * runs * est_tokens_per_attempt *
    (price_per_million_tokens_usd / 1e6)``. ``task_count`` defaults to the
    documented row count for a known ``suite`` name
    (:data:`BUDGET_SUITE_TASK_COUNTS`) but may be overridden by a caller that
    knows the actual number of task rows it is about to run (e.g. ``run()``'s
    budget-preflight, which passes the real local-suite task/adapter count).
    """
    if task_count is None:
        task_count = BUDGET_SUITE_TASK_COUNTS.get(suite)
        if task_count is None:
            raise ValueError(
                f"Unknown budget suite {suite!r}; expected one of "
                f"{sorted(BUDGET_SUITE_TASK_COUNTS)} or an explicit task_count="
            )
    total_attempts = task_count * max(1, runs)
    total_tokens = total_attempts * est_tokens_per_attempt
    estimated_usd = (total_tokens / 1_000_000.0) * price_per_million_tokens_usd
    return BudgetEstimate(
        suite=suite,
        task_count=task_count,
        runs=runs,
        est_tokens_per_attempt=est_tokens_per_attempt,
        price_per_million_tokens_usd=price_per_million_tokens_usd,
        total_attempts=total_attempts,
        total_tokens=total_tokens,
        estimated_usd=round(estimated_usd, 2),
    )


def budget_preflight_report(
    *,
    runs: int = DEFAULT_RUNS,
    est_tokens_per_attempt: int = DEFAULT_EST_TOKENS_PER_TASK_ATTEMPT,
    price_per_million_tokens_usd: float = DEFAULT_PRICE_PER_MILLION_TOKENS_USD,
) -> Dict[str, Any]:
    """Per-suite USD ESTIMATE table for owner sign-off before ANY live run.

    Prints (via the caller, see scripts/bench_budget.py) fixtures-50 as the
    baseline, with public-200 and validation-500 scaling by their documented
    row-count ratio -- never a measured number.
    """
    estimates = {
        suite: estimate_suite_cost_usd(
            suite,
            runs=runs,
            est_tokens_per_attempt=est_tokens_per_attempt,
            price_per_million_tokens_usd=price_per_million_tokens_usd,
        ).to_dict()
        for suite in BUDGET_SUITE_TASK_COUNTS
    }
    return {
        "label": "ESTIMATE (not measured spend) -- owner sign-off required before a live run",
        "pinned_model_price_per_million_tokens_usd": price_per_million_tokens_usd,
        "runs": runs,
        "est_tokens_per_attempt": est_tokens_per_attempt,
        "suites": estimates,
    }


def check_budget_exhausted(
    estimated_usd: float,
    *,
    hard_cap_usd: float,
) -> Dict[str, Any]:
    """Typed hard per-run budget gate.

    Returns ``status="budget_exhausted"`` when ``estimated_usd`` exceeds
    ``hard_cap_usd``, ``status="within_budget"`` otherwise. This is a typed
    signal a caller must act on (``run()`` uses it to abort BEFORE any live
    adapter/browser/LLM call or reference-app start) -- it never silently
    authorizes spend by itself.
    """
    exhausted = estimated_usd > hard_cap_usd
    return {
        "status": "budget_exhausted" if exhausted else "within_budget",
        "estimated_usd": round(estimated_usd, 2),
        "hard_cap_usd": hard_cap_usd,
        "over_by_usd": round(max(0.0, estimated_usd - hard_cap_usd), 2),
    }


async def run(
    port: int = 8099,
    adapters_to_run: Optional[List[str]] = None,
    dry_run: bool = False,
    timeout_per_task: float = 180.0,
    runs: int = 3,
    suite_name: Optional[str] = None,
    budget_hard_cap_usd: Optional[float] = None,
) -> pathlib.Path:
    """
    Run the requested local task suite against the reference app.

    Parameters
    ----------
    port:
        TCP port for the reference app server (default 8099).
    adapters_to_run:
        List of adapter names to run.  Defaults to ["hydra", "browser_use"].
    dry_run:
        If True, skip all SDK/browser calls; run only the deterministic
        self-tests (import checks + scorer dry-runs) and write a stub result.
    timeout_per_task:
        Per-task wall-clock timeout in seconds.
    budget_hard_cap_usd:
        Task 20 §7.3 budget preflight. When set and this is a LIVE run
        (``dry_run=False``), a plausibility USD estimate is computed for the
        requested (suite, adapters, runs) BEFORE the reference app is started
        or any adapter is instantiated. If the estimate exceeds this cap, the
        run aborts immediately and writes a ``status="budget_exhausted"``
        payload instead of running anything -- no live adapter/browser/LLM
        call is ever made. ``None`` (default) never blocks a run; dry-run
        never spends money so the cap is not checked in that mode.

    Returns
    -------
    pathlib.Path
        The directory that was written (contains latest.json and REPORT.md).
    """
    from benchmarks.harness.adapters import (
        BrowserUseAdapter,
        ClaudeConnectorAdapter,
        Crawl4AIAdapter,
        FirecrawlAdapter,
        HydraAdapter,
        LightpandaAdapter,
        PlaywrightAdapter,
        PlaywrightStealthAdapter,
        ScraplingAdapter,
    )
    from benchmarks.harness.metrics import (
        RunSummary,
        WallTimer,
        build_usability_comparison,
    )
    from benchmarks.harness.tasks import (
        LOCAL_13_TASK_SUITE,
        LOCAL_14_TASK_SUITE,
        SMOKE_TASK_SUITE,
    )

    if adapters_to_run is None:
        adapters_to_run = ["hydra", "browser_use"]
    requested_suite = _normalize_suite_name(suite_name)
    if requested_suite == LOCAL_14_SUITE:
        effective_suite = LOCAL_14_SUITE
        task_suite = LOCAL_14_TASK_SUITE
    elif requested_suite == LOCAL_13_SUITE:
        effective_suite = LOCAL_13_SUITE
        task_suite = LOCAL_13_TASK_SUITE
    else:
        effective_suite = LOCAL_SMOKE_SUITE
        task_suite = SMOKE_TASK_SUITE

    # Task 20 §7.3 budget preflight: check the hard per-run USD cap BEFORE
    # starting the reference app or touching any adapter. dry-run never
    # spends money, so the cap only applies to a live run.
    if budget_hard_cap_usd is not None and not dry_run:
        budget_estimate = estimate_suite_cost_usd(
            effective_suite,
            runs=runs,
            task_count=len(task_suite) * max(1, len(adapters_to_run)),
        )
        budget_gate = check_budget_exhausted(budget_estimate.estimated_usd, hard_cap_usd=budget_hard_cap_usd)
        if budget_gate["status"] == "budget_exhausted":
            results_dir = _RESULTS_DIR
            results_dir.mkdir(parents=True, exist_ok=True)
            generated_at = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            budget_exhausted_payload: Dict[str, Any] = {
                "schema_version": "1.0",
                "status": "budget_exhausted",
                "generated_at": generated_at,
                "requested_suite": requested_suite,
                "effective_suite": effective_suite,
                "mode": "live",
                "dry_run": False,
                "competitive_evidence": False,
                "budget_estimate": budget_estimate.to_dict(),
                "budget_gate": budget_gate,
            }
            latest_json = results_dir / "latest.json"
            with open(latest_json, "w", encoding="utf-8") as fh:
                json.dump(budget_exhausted_payload, fh, indent=2, ensure_ascii=False)
            report_md = results_dir / "REPORT.md"
            with open(report_md, "w", encoding="utf-8") as fh:
                fh.write(
                    "# Hydra Benchmark Report (BUDGET EXHAUSTED — run aborted before any live call)\n\n"
                    f"Generated: {generated_at}\n\n"
                    f"Estimated cost ${budget_estimate.estimated_usd:.2f} exceeds the hard cap "
                    f"${budget_hard_cap_usd:.2f} for suite `{effective_suite}` "
                    f"({budget_estimate.task_count} tasks x {budget_estimate.runs} runs). "
                    "No reference app, adapter, browser, or LLM call was made. "
                    "Raise --hard-cap-usd or narrow the suite/adapters/runs after owner sign-off.\n"
                )
            logger.warning(
                "Budget preflight aborted the run: estimated $%.2f exceeds hard cap $%.2f",
                budget_estimate.estimated_usd, budget_hard_cap_usd,
            )
            return results_dir

    # A8: self-isolate the benchmark from the real archive and from prior runs.
    # Use a fresh temp archive + auth file unless the caller pinned them, so a
    # benchmark invocation never reads/writes the user's hydra_archive.db and
    # starts from clean state (prevents cross-run cache/replay contamination).
    import os as _os
    import tempfile as _tempfile
    _os.environ.setdefault("HYDRA_ARCHIVE_DB", _tempfile.mktemp(suffix="_bench_archive.db"))
    _os.environ.setdefault("HYDRA_AUTH_FILE", _tempfile.mktemp(suffix="_bench_auth.json"))
    _os.environ.setdefault("HYDRA_HEADLESS", "1")

    # -- Start the reference app ------------------------------------------
    from benchmarks.refapp.server import ReferenceApp  # type: ignore[import]

    # Grant egress to the loopback target we are about to start ourselves.
    # MEASURED on local-smoke at equal driver, the ONLY difference between the
    # legs being these two variables:
    #     without   T1..T5 all fail  -> 0/5   ("Error: Egress policy denied the request")
    #     with      T1..T5 all pass  -> 5/5
    # Hydra blocks private/loopback addresses as SSRF protection -- correctly,
    # and that default is untouched here. The reference app runs on 127.0.0.1,
    # so Hydra was refusing the very target this harness had just started for
    # it, and every competitor comparison drawn from these runs measured the
    # SSRF guard rather than capability.
    # SCOPED TO THIS RUN, not written into the process for good. Applied as the
    # first statement inside the try below and undone in its finally.
    #
    # This used to be `_grant_loopback_egress(os.environ)` right here, with no
    # restore. `EgressGrant.from_env()` is read afresh on every EgressPolicy
    # construction, so one harness run permanently granted loopback to every
    # policy built later in the same process. Hydra is a LIBRARY: an application
    # that ran the harness in-process then lost its loopback SSRF protection for
    # the rest of its life.
    #
    # It also made the test suite's own result depend on the partition -- running
    # tests/test_benchmark_runner_truthfulness.py (which calls run() in-process)
    # before tests/security turned five security tests red with no code change.
    # Found by a halving search over all 206 root test files.

    app = ReferenceApp()
    if not dry_run:
        base_url = app.start(port=port)
        logger.info("Reference app started at %s", base_url)
    else:
        base_url = f"http://127.0.0.1:{port}"
        logger.info("Dry-run mode: reference app not started; base_url=%s", base_url)

    _adapter_map = {
        "hydra": HydraAdapter,
        "claude_connector": ClaudeConnectorAdapter,
        "browser_use": BrowserUseAdapter,
        "playwright": PlaywrightAdapter,
        "playwright_stealth": PlaywrightStealthAdapter,
        "crawl4ai": Crawl4AIAdapter,
        "scrapling": ScraplingAdapter,
        "firecrawl": FirecrawlAdapter,
        "lightpanda": LightpandaAdapter,
    }

    summaries: List[RunSummary] = []
    attempt_records: List[Dict[str, Any]] = []
    suite_run_id = str(uuid.uuid4())

    try:
        # Grant egress to the loopback target this harness starts itself.
        # MEASURED on local-smoke at equal driver, the ONLY difference between
        # the legs being these two variables:
        #     without   T1..T5 all fail -> 0/5 ("Egress policy denied the request")
        #     with      T1..T5 all pass -> 5/5
        # Hydra blocks private/loopback addresses as SSRF protection, correctly,
        # and that default is untouched: the grant lasts exactly as long as this
        # run and is undone in the finally below.
        _restore_loopback_grant = _grant_loopback_egress_scoped(os.environ)

        for adapter_name in adapters_to_run:
            if adapter_name not in _adapter_map:
                logger.warning("Unknown adapter %r — skipping", adapter_name)
                continue

            adapter_cls = _adapter_map[adapter_name]
            adapter_instance = adapter_cls()
            summary = RunSummary.start(
                adapter=adapter_name,
                mode="dry_run" if dry_run else "live",
            )
            logger.info("Running %d tasks with adapter=%s", len(task_suite), adapter_name)

            for spec in task_suite:
                logger.info("  Task %s (%s) ...", spec.task_id, spec.title)

                # A5: run each task k times for statistical validity, then report
                # pass@1 (first attempt) and pass@k (any successful attempt). Tasks whose
                # result is non-boolean (skipped_no_llm / not_available / n_a) are
                # run once — repeating them would be wasteful and meaningless.
                k = 1 if dry_run else max(1, runs)
                attempts: List[TaskMetrics] = []
                for _attempt in range(k):
                    attempt_index = _attempt + 1
                    _reset_adapter_attempt_evidence(adapter_instance)
                    if dry_run:
                        m = _dry_run_task(spec, adapter_name)
                    else:
                        # Track C Wave 2: run_single_task_with_verification is
                        # the ONLY place a TaskSpec.verifier_ref is invoked —
                        # it mints a per-attempt nonce, resets the reference
                        # app's request log under it, calls the adapter, then
                        # additively narrows a scorer pass to a hard fail if
                        # the independent verifier finds no evidence. Tasks
                        # without a verifier_ref are unaffected (legacy
                        # scorer-only behavior, byte-for-byte).
                        timer = WallTimer()
                        with timer:
                            m = await run_single_task_with_verification(
                                adapter_instance, spec, base_url,
                                attempt_index=attempt_index,
                                suite_run_id=suite_run_id,
                                timeout=timeout_per_task,
                            )
                        m.wall_clock_seconds = timer.elapsed
                    attempts.append(m)
                    dispatch_evidence = _adapter_attempt_evidence(adapter_instance)
                    attempt_records.append({
                        "suite_run_id": suite_run_id,
                        "adapter": adapter_name,
                        "task_id": spec.task_id,
                        "task_title": spec.title,
                        "attempt": attempt_index,
                        "mode": "dry_run" if dry_run else "live",
                        # Hash only prompts actually dispatched by this attempt;
                        # raw prompt text is intentionally omitted from artifacts.
                        **dispatch_evidence,
                        "metrics": m.to_dict(),
                    })
                    if not isinstance(m.success, bool):
                        break  # skipped / not_available / n_a — don't repeat

                metrics = _summarize_attempts(attempts)

                summary.tasks.append(metrics)
                status_str = str(metrics.success)
                logger.info(
                    "    %s: success=%s, wall=%.2fs, steps=%d, notes=%s",
                    spec.task_id, status_str, metrics.wall_clock_seconds,
                    metrics.steps, metrics.notes[:80],
                )

            summaries.append(summary)

            # Close adapter resources, BOUNDED -- see _close_adapter_bounded.
            await _close_adapter_bounded(adapter_instance)

    finally:
        # The grant dies with the run. Restored FIRST so a failure stopping the
        # app can never leave this process permissively configured.
        _restore_loopback_grant()
        if not dry_run:
            app.stop()
            logger.info("Reference app stopped.")

    # -- Write outputs --------------------------------------------------------
    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)

    usability_comparison = build_usability_comparison(summaries)

    # Task 20 §7.2 fairness spine: run BEFORE build_live_readiness_report so
    # any violation surfaces as a typed blocker there too.
    fair_contract_report = audit_fair_contract(attempt_records)
    model_pin_report = audit_model_pin(attempt_records, os.environ.get("BENCH_LLM_MODEL", ""))
    n_a_audit_report = audit_convenient_n_a(summaries, task_suite)

    live_readiness = build_live_readiness_report(
        requested_suite=requested_suite,
        effective_suite=effective_suite,
        task_specs=task_suite,
        adapters_to_run=adapters_to_run,
        dry_run=dry_run,
        runs=runs,
        summaries=summaries,
        fair_contract_report=fair_contract_report,
        model_pin_report=model_pin_report,
        n_a_audit_report=n_a_audit_report,
    )
    category_gate_report = build_category_gate_report(
        summaries,
        attempt_records=attempt_records,
    )

    # A run can only claim competitive evidence when it is live AND both hard
    # fairness gates pass — a prompt-bytes mismatch or a non-pinned model
    # invalidates any "Hydra vs category leader" comparison even if it ran
    # live. A "convenient n_a" is a warning, not a hard gate (see
    # audit_convenient_n_a's docstring).
    competitive_evidence = (
        not dry_run
        and fair_contract_report["fair_contract_passed"]
        and model_pin_report["model_pin_passed"]
    )

    # Build combined JSON payload
    payload: Dict[str, Any] = {
        "schema_version": "1.0",
        "suite_run_id": suite_run_id,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "requested_suite": requested_suite,
        "effective_suite": effective_suite,
        "mode": "dry_run" if dry_run else "live",
        "dry_run": dry_run,
        "competitive_evidence": competitive_evidence,
        "live_readiness": live_readiness,
        "category_gate_report": category_gate_report,
        "usability_comparison": usability_comparison,
        "fair_contract_report": fair_contract_report,
        "model_pin_report": model_pin_report,
        "n_a_audit_report": n_a_audit_report,
        "runs": [s.to_dict() for s in summaries],
    }
    payload["evidence_package"] = _write_evidence_package(
        results_dir,
        suite_run_id=suite_run_id,
        payload=payload,
        attempt_records=attempt_records,
        adapters_to_run=adapters_to_run,
        base_url=base_url,
        dry_run=dry_run,
        runs=runs,
        timeout_per_task=timeout_per_task,
        requested_suite=requested_suite,
        effective_suite=effective_suite,
        live_readiness=live_readiness,
    )

    latest_json = results_dir / "latest.json"
    with open(latest_json, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    logger.info("Wrote %s", latest_json)

    # Build combined Markdown report
    report_title = (
        "# Hydra Benchmark Report (DRY RUN - NOT COMPETITIVE)"
        if dry_run
        else "# Hydra Benchmark Report"
    )
    report_lines: List[str] = [report_title, ""]
    report_lines.append(f"Generated: {payload['generated_at']}")
    report_lines.append(f"Requested suite: `{requested_suite}`")
    report_lines.append(f"Effective suite: `{effective_suite}`")
    report_lines.append(
        f"Competitive evidence: {'Yes' if payload['competitive_evidence'] else 'No'}"
    )
    report_lines.append(
        "Ready for category-leader live tests: "
        f"{'Yes' if live_readiness['ready_for_category_leader_live_tests'] else 'No'}"
    )
    if live_readiness["blockers"]:
        report_lines.append(
            "Readiness blockers: " + ", ".join(live_readiness["blockers"])
        )
    report_lines.append("")
    report_lines.append("## Usability Coverage")
    report_lines.append("")
    report_lines.append(
        f"Candidate: `{usability_comparison['candidate_adapter']}`; "
        f"baseline: `{usability_comparison['baseline_adapter']}`"
    )
    if usability_comparison.get("candidate_ai_usable_rate") is None:
        report_lines.append(
            f"Comparison unavailable: {usability_comparison.get('notes', 'not_available')}"
        )
    else:
        report_lines.append(
            "AI-usable lift: "
            f"{usability_comparison['lift_percentage_points']} percentage points "
            f"(relative lift: {usability_comparison['relative_lift']})"
        )
        report_lines.append(
            "Competitive evidence: "
            f"{'Yes' if usability_comparison['competitive_evidence'] else 'No'}"
        )
        if usability_comparison.get("notes"):
            report_lines.append(f"Notes: {usability_comparison['notes']}")
    report_lines.append("")
    report_lines.append("## Category-Leader Gate Report")
    report_lines.append("")
    report_lines.append(
        "Category gates passed: "
        f"{'Yes' if category_gate_report['category_gates_passed'] else 'No'}"
    )
    if category_gate_report["blockers"]:
        report_lines.append(
            "Category-gate blockers: " + ", ".join(category_gate_report["blockers"])
        )
    for gate in category_gate_report["gates"]:
        report_lines.append(
            f"- `{gate['gate']}`: hydra={gate['hydra']} baseline={gate['baseline']} "
            f"delta={gate['delta']:.3f} ci=[{gate['ci'][0]:.3f}, {gate['ci'][1]:.3f}] "
            f"n={gate['n']} passed={gate['passed']}"
        )
    report_lines.append("")
    report_lines.append("## Fairness Audit")
    report_lines.append("")
    report_lines.append(
        "Fair-contract (identical prompt bytes per task): "
        f"{'Pass' if fair_contract_report['fair_contract_passed'] else 'FAIL'}"
    )
    report_lines.append(
        "Model pin (BENCH_LLM_MODEL enforced): "
        f"{'Pass' if model_pin_report['model_pin_passed'] else 'FAIL'}"
    )
    if n_a_audit_report["convenient_n_a_found"]:
        report_lines.append(
            "Convenient-n_a warning: "
            + ", ".join(f"{f['adapter']}/{f['task_id']}" for f in n_a_audit_report["flags"])
        )
    report_lines.append("")
    for s in summaries:
        report_lines.append(s.to_markdown())
        report_lines.append("")

    report_md = results_dir / "REPORT.md"
    with open(report_md, "w", encoding="utf-8") as fh:
        fh.write("\n".join(report_lines))
    logger.info("Wrote %s", report_md)

    return results_dir


def _sha256_hex(data: bytes) -> str:
    """Content-addressed hash of a byte string (used for evidence checksums)."""
    return hashlib.sha256(data).hexdigest()


def _build_verifier_summary(attempt_records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate independent-verifier outcomes across every recorded attempt.

    Additive evidence for Track C Wave 3: a claim like "secrets never leave
    agent context" must be backed by RedactionAuditVerifier evidence, not a
    hand-typed assertion — this summary is what scripts/render_claims.py
    reads to check that gate. ``redaction_audit_clean`` is True only when the
    RedactionAuditVerifier ran at least once and never recorded a failure;
    absence of the verifier (0 passed, 0 failed) is NOT clean, it is
    unverified, and must not satisfy a claim's gate.
    """
    totals = {"verified_pass": 0, "verified_fail": 0, "unverified": 0, "no_verifier": 0}
    by_verifier_ref: Dict[str, Dict[str, int]] = {}
    for record in attempt_records:
        outcome = (record.get("metrics") or {}).get("verifier_outcome")
        if not outcome:
            totals["no_verifier"] += 1
            continue
        ref = outcome.get("verifier_ref", "unknown")
        bucket = by_verifier_ref.setdefault(ref, {"passed": 0, "failed": 0, "unverified": 0})
        passed = outcome.get("passed")
        if passed is True:
            totals["verified_pass"] += 1
            bucket["passed"] += 1
        elif passed is False:
            totals["verified_fail"] += 1
            bucket["failed"] += 1
        else:
            totals["unverified"] += 1
            bucket["unverified"] += 1

    redaction = by_verifier_ref.get("RedactionAuditVerifier", {"passed": 0, "failed": 0, "unverified": 0})
    redaction_audit_clean = redaction["failed"] == 0 and redaction["passed"] > 0

    return {
        "totals": totals,
        "by_verifier_ref": by_verifier_ref,
        "redaction_audit_clean": redaction_audit_clean,
    }


def _build_statistics_summary(attempt_records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate pass@k / bootstrap-CI statistics recorded per (adapter, task).

    ``min_n_observed`` is the smallest number of independent attempts backing
    any pass@k estimate in this run — the real floor a claim's ``min_k``
    requirement can be checked against (see scripts/render_claims.py), rather
    than a hand-typed "we ran k=3" assumption.
    """
    entries: Dict[tuple, Dict[str, Any]] = {}
    for record in attempt_records:
        stats = (record.get("metrics") or {}).get("pass_at_k_stats")
        if stats:
            key = (record.get("adapter"), record.get("task_id"))
            entries[key] = stats

    n_values: List[int] = []
    for stats in entries.values():
        n_candidate = stats.get("n")
        if isinstance(n_candidate, int):
            n_values.append(n_candidate)
    return {
        "tasks_with_pass_at_k": len(entries),
        "min_n_observed": min(n_values) if n_values else None,
        "entries": [
            {"adapter": adapter, "task_id": task_id, **stats}
            for (adapter, task_id), stats in sorted(entries.items())
        ],
    }


def _write_evidence_package(
    results_dir: pathlib.Path,
    *,
    suite_run_id: str,
    payload: Dict[str, Any],
    attempt_records: List[Dict[str, Any]],
    adapters_to_run: List[str],
    base_url: str,
    dry_run: bool,
    runs: int,
    timeout_per_task: float,
    requested_suite: str,
    effective_suite: str,
    live_readiness: Dict[str, Any],
) -> Dict[str, Any]:
    """Write a run-specific, redaction-safe benchmark evidence package.

    Track C Wave 3 additively extends this package with: a per-file sha256
    checksums block (content-addressed integrity — a caller can prove which
    bytes a claim was rendered from without re-running the benchmark),
    ``verifier_summary`` (independent-verifier outcomes, see
    :func:`_build_verifier_summary`), and ``statistics_summary`` (pass@k/CI
    coverage, see :func:`_build_statistics_summary`). Every existing key
    (``path``, ``files``, ``complete``, ``competitive_evidence``) is
    unchanged.
    """

    evidence_dir = results_dir / suite_run_id
    evidence_dir.mkdir(parents=True, exist_ok=True)

    files: List[str] = []
    checksums: Dict[str, str] = {}

    def _write_and_hash(path: pathlib.Path, data: bytes) -> None:
        with open(path, "wb") as fh:
            fh.write(data)
        files.append(path.name)
        checksums[path.name] = _sha256_hex(data)

    summary_path = evidence_dir / "summary.json"
    summary_bytes = json.dumps(
        sanitize_benchmark_value(payload), indent=2, ensure_ascii=False
    ).encode("utf-8")
    _write_and_hash(summary_path, summary_bytes)

    attempts_path = evidence_dir / "attempts.jsonl"
    attempts_bytes = "".join(
        json.dumps(sanitize_benchmark_value(record), ensure_ascii=False) + "\n"
        for record in attempt_records
    ).encode("utf-8")
    _write_and_hash(attempts_path, attempts_bytes)

    environment_path = evidence_dir / "environment.json"
    environment = _benchmark_environment_snapshot(
        suite_run_id=suite_run_id,
        adapters_to_run=adapters_to_run,
        base_url=base_url,
        dry_run=dry_run,
        runs=runs,
        timeout_per_task=timeout_per_task,
        requested_suite=requested_suite,
        effective_suite=effective_suite,
        live_readiness=live_readiness,
    )
    environment_bytes = json.dumps(
        sanitize_benchmark_value(environment), indent=2, ensure_ascii=False
    ).encode("utf-8")
    _write_and_hash(environment_path, environment_bytes)

    llm_path = evidence_dir / "llm-config.txt"
    _write_and_hash(llm_path, _benchmark_llm_config_snapshot().encode("utf-8"))

    freeze_path = evidence_dir / "pip-freeze.txt"
    _write_and_hash(freeze_path, _pip_freeze_snapshot().encode("utf-8"))

    verifier_summary = _build_verifier_summary(attempt_records)
    statistics_summary = _build_statistics_summary(attempt_records)

    return {
        "path": suite_run_id,
        "files": files,
        "complete": all((evidence_dir / name).exists() for name in files),
        "competitive_evidence": not dry_run,
        "checksums": checksums,
        "payload_sha256": checksums["summary.json"],
        "verifier_summary": verifier_summary,
        "statistics_summary": statistics_summary,
    }


def _benchmark_environment_snapshot(
    *,
    suite_run_id: str,
    adapters_to_run: List[str],
    base_url: str,
    dry_run: bool,
    runs: int,
    timeout_per_task: float,
    requested_suite: str,
    effective_suite: str,
    live_readiness: Dict[str, Any],
) -> Dict[str, Any]:
    key_names = [
        "BROWSER_USE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "FIRECRAWL_API_KEY",
        "FIRECRAWL_API_URL",
        "LIGHTPANDA_CDP_URL",
        "SCRAPLING_FETCHER",
        "HYDRA_ARCHIVE_DB",
        "HYDRA_AUTH_FILE",
    ]
    return {
        "suite_run_id": suite_run_id,
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "cwd": str(pathlib.Path.cwd()),
        "adapters": list(adapters_to_run),
        "requested_suite": requested_suite,
        "effective_suite": effective_suite,
        "live_readiness": sanitize_benchmark_value(live_readiness),
        "base_url": base_url,
        "mode": "dry_run" if dry_run else "live",
        "dry_run": dry_run,
        "runs": runs,
        "timeout_per_task": timeout_per_task,
        "env": {name: "SET" if os.environ.get(name) else "UNSET" for name in key_names},
    }


def _benchmark_llm_config_snapshot() -> str:
    lines = [
        "# Hydra benchmark LLM configuration",
        f"BENCH_LLM_MODEL={os.environ.get('BENCH_LLM_MODEL', 'UNSET')}",
        f"BENCH_LLM_TEMPERATURE={os.environ.get('BENCH_LLM_TEMPERATURE', 'UNSET')}",
    ]
    for name in (
        "BROWSER_USE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "HYDRA_LLM_API_KEY",
    ):
        lines.append(f"{name}={'SET' if os.environ.get(name) else 'UNSET'}")
    return "\n".join(lines) + "\n"


def _pip_freeze_snapshot() -> str:
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "freeze"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        return f"# pip freeze unavailable: {type(exc).__name__}: {exc}\n"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return f"# pip freeze failed with exit {result.returncode}: {detail[:500]}\n"
    return result.stdout


# ---------------------------------------------------------------------------
# Dry-run task scorer (import-check + synthetic scorer)
# ---------------------------------------------------------------------------


def _dry_run_task(spec: "Any", adapter_name: str) -> "Any":
    """
    Execute a dry-run for a task: import-check modules and run the
    deterministic scorer against synthetic inputs.

    NO browser is launched; NO reference app is contacted.
    """
    from benchmarks.harness.metrics import TaskMetrics
    from benchmarks.harness.tasks import (
        PRODUCT_NAMES,
        SUBMISSION_MARKER,
        PRODUCT_PRICES,
        score_crawl_site,
        score_docs_extraction,
        score_extract_price,
        score_fill_contact,
        score_list_products,
        score_replay,
        score_scrape_result,
        score_structured_extract,
    )

    tid = spec.task_id
    notes = "dry-run self-test"
    success: Any = False
    synthetic: Any
    run1: Dict[str, Any]
    run2: Dict[str, Any]

    if tid == "T1":
        # Synthetic input: a dict containing all product names
        synthetic = {"products": " ".join(PRODUCT_NAMES)}
        success = score_list_products(synthetic)
        notes = f"dry-run: scorer result={success}"

    elif tid == "T2":
        # Synthetic input: markdown containing Widget A's price
        synthetic = {"markdown": "Widget A $9.99"}
        success = score_extract_price(synthetic)
        notes = f"dry-run: scorer result={success}"

    elif tid == "T3":
        # Synthetic: distinct page dicts matching the refapp crawl fixture
        synthetic_pages = [
            {"url": "/page1", "markdown": ""},
            {"url": "/page2", "markdown": ""},
            {"url": "/page3", "markdown": ""},
        ]
        success = score_crawl_site(synthetic_pages)
        notes = f"dry-run: scorer result={success}"

    elif tid == "T4":
        # Synthetic: response containing SUBMISSION_MARKER
        synthetic = SUBMISSION_MARKER
        success = score_fill_contact(synthetic)
        notes = f"dry-run: scorer result={success}"

    elif tid == "T5":
        # Synthetic: run2 with status='replayed'
        run1 = {"status": "completed", "cache_hit": False}
        run2 = {"status": "replayed",  "cache_hit": False}
        success = score_replay(run1, run2)
        notes = f"dry-run: scorer result={success}"

    elif tid == "T6":
        run1 = {"status": "completed", "trace": [{"action": "api_call"}]}
        run2 = {"status": "replayed", "trace": [{"action": "replay"}]}
        success = score_replay(run1, run2)
        notes = f"dry-run: trace replay scorer result={success}"

    elif tid == "T7":
        run1 = {"status": "completed", "cache_hit": False}
        run2 = {"status": "completed", "cache_hit": True}
        success = score_replay(run1, run2)
        notes = f"dry-run: cache warmup scorer result={success}"

    elif tid == "T8":
        synthetic = {"products": " ".join(PRODUCT_NAMES), "layout": "drifted"}
        success = score_list_products(synthetic)
        notes = f"dry-run: layout drift scorer result={success}"

    elif tid == "T9":
        synthetic = {
            "methods": [
                {"method_name": "listProducts", "parameters": [], "return_type": "Product[]"},
                {"method_name": "getProduct", "parameters": [{"name": "id", "type": "integer"}], "return_type": "Product"},
            ]
        }
        success = score_docs_extraction(synthetic)
        notes = f"dry-run: docs extraction scorer result={success}"

    elif tid == "T10":
        synthetic = {"adapter": "mcp", "products": " ".join(PRODUCT_NAMES)}
        success = score_list_products(synthetic)
        notes = f"dry-run: adapter parity scorer result={success}"

    elif tid == "T11":
        synthetic = {
            "markdown": " ".join(PRODUCT_NAMES),
            "links": ["/products", "/page1"],
            "metadata": {"title": "Products"},
        }
        success = score_scrape_result(synthetic)
        notes = f"dry-run: scrape scorer result={success}"

    elif tid == "T12":
        synthetic = {
            "products": [
                {"name": name, "price": price}
                for name, price in PRODUCT_PRICES.items()
            ]
        }
        success = score_structured_extract(synthetic)
        notes = f"dry-run: structured extract scorer result={success}"

    elif tid == "T13":
        synthetic_pages = [
            {"url": "/page1", "markdown": ""},
            {"url": "/page2", "markdown": ""},
            {"url": "/page3", "markdown": ""},
        ]
        success = score_crawl_site(synthetic_pages)
        notes = f"dry-run: crawl scorer result={success}"

    else:
        notes = f"dry-run: unknown task_id {tid}"

    return TaskMetrics(
        task_id=spec.task_id,
        task_title=spec.title,
        adapter=adapter_name,
        success=success,
        steps=0,
        browser_launched=False,
        est_tokens=0,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# CLI entry points
# ---------------------------------------------------------------------------


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Hydra benchmark harness.\n\n"
            "Default (no args): run local-smoke suite against local reference app.\n"
            "Legacy mode: --systems / --all-systems for YAML-based run."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # --- New suite mode args (defaults) ---
    parser.add_argument(
        "--suite",
        nargs="?",
        const=LOCAL_SMOKE_SUITE,
        default=LOCAL_SMOKE_SUITE,
        choices=[LOCAL_SMOKE_SUITE, LOCAL_13_SUITE, LOCAL_14_SUITE],
        help=(
            "Benchmark suite to request. local-smoke runs the current T1-T5 "
            "reference suite; local-13 runs the 13-task registry; local-14 adds "
            "T14 (MCP zero-config). Still requires live adapter/target coverage "
            "before competitive claims."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Import-check + scorer self-test only; do not launch browser or reference app.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8099,
        help="Port for the local reference app server (default: 8099).",
    )
    parser.add_argument(
        "--adapters",
        nargs="+",
        default=["hydra", "browser_use"],
        metavar="ADAPTER",
        help="Adapters to run (default: hydra browser_use).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="Per-task timeout in seconds (default: 180).",
    )
    parser.add_argument(
        "--budget-usd",
        type=float,
        default=None,
        help=(
            "Task 20 §7.3 hard budget cap in USD. On a LIVE run, a plausibility "
            "cost estimate for (suite x adapters x runs) is computed BEFORE any "
            "reference app / adapter / LLM call; if it exceeds this cap the run "
            "aborts with status=budget_exhausted. Omit to disable the cap."
        ),
    )

    # --- Legacy mode args ---
    parser.add_argument(
        "--systems",
        nargs="+",
        metavar="SYSTEM",
        choices=KNOWN_SYSTEMS,
        help="[Legacy] One or more system names to benchmark via tasks.yaml.",
    )
    parser.add_argument(
        "--all-systems",
        action="store_true",
        help="[Legacy] Run all known systems via tasks.yaml.",
    )
    parser.add_argument(
        "--tasks",
        nargs="+",
        metavar="TASK_ID",
        help="[Legacy] Specific task IDs from tasks.yaml.",
    )
    parser.add_argument(
        "--all-tasks",
        action="store_true",
        help="[Legacy] Run all tasks from tasks.yaml.",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=DEFAULT_RUNS,
        help=f"[Legacy] Number of independent attempts per (system, task) pair (default: {DEFAULT_RUNS}).",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=pathlib.Path("benchmarks/results"),
        help="[Legacy] Base directory for result output.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity.",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    )

    # Determine mode: legacy if --systems/--all-systems given, else suite
    legacy_mode = bool(args.systems or args.all_systems)

    if legacy_mode:
        # ---- Legacy YAML-based benchmark ----
        if not (args.systems or args.all_systems):
            print("Legacy mode requires --systems or --all-systems.")
            raise SystemExit(1)
        if not (args.tasks or args.all_tasks):
            print("Legacy mode requires --tasks or --all-tasks.")
            raise SystemExit(1)

        systems = KNOWN_SYSTEMS if args.all_systems else args.systems
        task_ids = None if args.all_tasks else args.tasks

        output_dir = asyncio.run(
            run_benchmark(
                systems=systems,
                task_ids=task_ids,
                n_runs=args.runs,
                output_base=args.output,
            )
        )
        print(f"Results written to: {output_dir}")
    else:
        # ---- Local suite runner ----
        results_dir = asyncio.run(
            run(
                port=args.port,
                adapters_to_run=args.adapters,
                dry_run=args.dry_run,
                timeout_per_task=args.timeout,
                runs=args.runs,
                suite_name=args.suite,
                budget_hard_cap_usd=args.budget_usd,
            )
        )
        print(f"Results written to: {results_dir}")
        print(f"  JSON:     {results_dir / 'latest.json'}")
        print(f"  Markdown: {results_dir / 'REPORT.md'}")


if __name__ == "__main__":
    main()
