"""
Statistics contracts for the Hydra benchmark harness (Track C).

Why this module exists
-----------------------
benchmarks/harness/runner.py._summarize_attempts already computes an ad hoc
"N/k runs passed (pass@1=.., pass@k=..)" note from k repeated attempts. That
is a naive pass@k (fraction of attempts that ever passed), not the
unbiased Codex-style estimator, and there is no confidence interval or
paired comparison anywhere in the harness. This module declares the real
interfaces so a later Track C wave can wire them into
``_summarize_attempts`` / ``build_live_readiness_report`` without another
round of interface bikeshedding.

Determinism
-----------
The runtime this harness executes under forbids nondeterministic sources of
randomness in orchestration scripts (no ``Math.random``/``Date.now``
equivalents). The Python implementations that fill in these stubs may use
``random``, but only a *seeded* ``random.Random`` instance — every function
that resamples data takes an explicit ``seed`` parameter so a benchmark run
is exactly reproducible from its recorded inputs.
"""
from __future__ import annotations

import math
import random
from typing import Any, Dict, Sequence, Tuple

__all__ = ["pass_at_k", "bootstrap_ci", "paired_delta"]


def pass_at_k(outcomes: Sequence[bool], k: int) -> float:
    """Unbiased pass@k estimator over independent attempts of ONE task.

    ``outcomes`` is the full set of ``n >= k`` independent attempt results
    (``True``/``False``) for a single task/adapter pair. Uses the standard
    combinatorial estimator (Chen et al., 2021 / Codex):
    ``1 - C(n - c, k) / C(n, k)`` where ``n = len(outcomes)`` and ``c`` is
    the number of passing attempts — NOT the naive "did at least one of the
    first k attempts pass" the harness currently reports in
    ``_summarize_attempts``. Purely combinatorial: no randomness, no seed
    parameter needed.

    Parameters
    ----------
    outcomes:
        Boolean pass/fail results for every independent attempt recorded.
    k:
        The k in pass@k; must satisfy ``1 <= k <= len(outcomes)``.

    Returns
    -------
    float
        Estimated probability that at least one of k sampled attempts (drawn
        without replacement from ``outcomes``) passes, in ``[0.0, 1.0]``.

    Raises
    ------
    ValueError
        If ``outcomes`` is empty, or ``k`` is not in ``[1, len(outcomes)]``.
    """
    n = len(outcomes)
    if n == 0:
        raise ValueError("pass_at_k requires at least one outcome")
    if not (1 <= k <= n):
        raise ValueError(
            f"k must satisfy 1 <= k <= len(outcomes) ({n}); got k={k!r}"
        )
    c = sum(1 for outcome in outcomes if outcome)
    # 1 - C(n-c, k) / C(n, k): probability that a size-k sample drawn
    # without replacement from the n attempts contains at least one pass.
    # If fewer than k attempts failed (n - c < k), every possible sample of
    # size k must include a pass, so the estimator is exactly 1.0.
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))


def bootstrap_ci(
    samples: Sequence[float],
    iters: int = 10_000,
    confidence: float = 0.95,
    *,
    seed: int = 0,
) -> Tuple[float, float]:
    """Percentile bootstrap confidence interval for the mean of ``samples``.

    Parameters
    ----------
    samples:
        Observed values to resample (e.g. per-attempt 0/1 pass indicators,
        or per-attempt wall-clock seconds).
    iters:
        Number of bootstrap resamples to draw.
    confidence:
        Confidence level in ``(0, 1)``, e.g. ``0.95`` for a 95% CI.
    seed:
        Seed for the internal ``random.Random`` instance driving resampling
        — required so a reported CI is exactly reproducible from the same
        ``samples``/``iters``/``confidence``/``seed`` tuple.

    Returns
    -------
    Tuple[float, float]
        ``(low, high)`` bounds of the confidence interval.

    Raises
    ------
    ValueError
        If ``samples`` is empty, ``iters < 1``, or ``confidence`` is not in
        ``(0, 1)``.
    """
    n = len(samples)
    if n == 0:
        raise ValueError("bootstrap_ci requires at least one sample")
    if iters < 1:
        raise ValueError(f"iters must be >= 1; got {iters!r}")
    if not (0.0 < confidence < 1.0):
        raise ValueError(f"confidence must be in (0, 1); got {confidence!r}")

    if n == 1:
        # A single observation has no resampling variance: every bootstrap
        # resample is that same value, so the interval collapses to it.
        value = float(samples[0])
        return (value, value)

    rng = random.Random(seed)
    resampled_means = []
    for _ in range(iters):
        resample_sum = 0.0
        for _ in range(n):
            resample_sum += samples[rng.randrange(n)]
        resampled_means.append(resample_sum / n)
    resampled_means.sort()

    alpha = 1.0 - confidence
    low_index = int(math.floor((alpha / 2.0) * iters))
    high_index = int(math.floor((1.0 - alpha / 2.0) * iters)) - 1
    low_index = min(max(low_index, 0), iters - 1)
    high_index = min(max(high_index, low_index), iters - 1)
    return (resampled_means[low_index], resampled_means[high_index])


def paired_delta(
    candidate: Sequence[float],
    baseline: Sequence[float],
    *,
    seed: int = 0,
) -> Dict[str, Any]:
    """Paired comparison of a candidate adapter's per-task outcomes against
    a baseline adapter's, on the same tasks (indices must line up).

    Intended to back claims like "Hydra beats browser_use by N points" with
    a bootstrap CI on the delta (via :func:`bootstrap_ci` on
    ``candidate[i] - baseline[i]`` pairs) rather than a bare point estimate,
    so ``scripts/render_claims.py`` can gate a claim on
    ``ci_excludes_zero`` (see benchmarks/claims.schema.json).

    Parameters
    ----------
    candidate:
        Per-task outcome values for the candidate adapter.
    baseline:
        Per-task outcome values for the baseline adapter, same length and
        task order as ``candidate``.
    seed:
        Seed forwarded to the internal :func:`bootstrap_ci` call for
        reproducibility.

    Returns
    -------
    Dict[str, Any]
        Expected keys (finalized when implemented): ``"mean_delta"``,
        ``"ci_low"``, ``"ci_high"``, ``"ci_excludes_zero"``, ``"n"``.

    Raises
    ------
    ValueError
        If ``candidate`` and ``baseline`` have different lengths, or either
        is empty.
    """
    if len(candidate) != len(baseline):
        raise ValueError(
            "candidate and baseline must have the same length "
            f"(got {len(candidate)} and {len(baseline)})"
        )
    n = len(candidate)
    if n == 0:
        raise ValueError("paired_delta requires at least one paired sample")

    deltas = [c - b for c, b in zip(candidate, baseline)]
    mean_delta = sum(deltas) / n
    ci_low, ci_high = bootstrap_ci(deltas, seed=seed)
    ci_excludes_zero = (ci_low > 0.0) or (ci_high < 0.0)
    return {
        "mean_delta": mean_delta,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "ci_excludes_zero": ci_excludes_zero,
        "n": n,
    }
