"""Paired statistics of doc §24.3.1, on the standard library.

The task is the unit: the k runs of one task are averaged first, then tasks (or
sites, or classes) are resampled. All resampling is seeded, so a report can be
recomputed from its records.
"""

from __future__ import annotations

import math
import random
from typing import Mapping, Sequence

RESAMPLES = 10_000


def quantile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return math.nan
    position = q * (len(sorted_values) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (position - low)


def bootstrap_mean(
    units: Mapping[str, Sequence[float]], *, resamples: int = RESAMPLES, seed: int = 0
) -> dict[str, float]:
    """Mean over units of each unit's mean, with resampled bounds.

    ``units`` maps a resampling unit (a task, a site cluster or a task class) to the
    paired differences that belong to it. ``lower_90`` is the lower end of the
    two-sided 90% interval, which is the one-sided 95% lower bound the doc uses.
    """
    means = [sum(v) / len(v) for v in units.values() if v]
    if not means:
        return {"mean": math.nan, "lower_95": math.nan, "upper_95": math.nan, "lower_90": math.nan, "units": 0}
    rng = random.Random(seed)
    n = len(means)
    samples = sorted(sum(rng.choices(means, k=n)) / n for _ in range(resamples))
    return {
        "mean": sum(means) / n,
        "lower_95": quantile(samples, 0.025),
        "upper_95": quantile(samples, 0.975),
        "lower_90": quantile(samples, 0.05),
        "units": n,
    }


def mcnemar_exact(first_only: int, second_only: int) -> float:
    """Two-sided exact p-value from the discordant pairs."""
    n = first_only + second_only
    if n == 0:
        return 1.0
    k = min(first_only, second_only)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, 2 * tail)


def wilcoxon_signed_rank(differences: Sequence[float]) -> float:
    """Two-sided p-value; exact for up to 25 non-zero pairs, normal with tie correction above."""
    values = [d for d in differences if d != 0]
    n = len(values)
    if n == 0:
        return 1.0
    ordered = sorted(range(n), key=lambda i: abs(values[i]))
    ranks = [0.0] * n
    ties = []
    start = 0
    while start < n:
        end = start
        while end + 1 < n and abs(values[ordered[end + 1]]) == abs(values[ordered[start]]):
            end += 1
        for index in range(start, end + 1):
            ranks[ordered[index]] = (start + end) / 2 + 1
        ties.append(end - start + 1)
        start = end + 1
    positive = sum(r for r, v in zip(ranks, values) if v > 0)
    total = n * (n + 1) / 2
    statistic = min(positive, total - positive)
    if n <= 25:
        doubled = [round(2 * r) for r in ranks]
        counts = {0: 1}
        for rank in doubled:
            updated = dict(counts)
            for value, count in counts.items():
                updated[value + rank] = updated.get(value + rank, 0) + count
            counts = updated
        below = sum(c for v, c in counts.items() if v <= round(2 * statistic))
        return min(1.0, 2 * below / 2**n)
    mean = total / 2
    variance = n * (n + 1) * (2 * n + 1) / 24 - sum(t**3 - t for t in ties) / 48
    if variance <= 0:
        return 1.0
    z = (abs(statistic - mean) - 0.5) / math.sqrt(variance)
    return min(1.0, math.erfc(z / math.sqrt(2)))


def holm(p_values: Mapping[str, float]) -> dict[str, float]:
    """Holm-adjusted p-values for the secondary measures."""
    adjusted: dict[str, float] = {}
    running = 0.0
    ordered = sorted(p_values.items(), key=lambda item: item[1])
    for index, (name, p) in enumerate(ordered):
        running = max(running, min(1.0, (len(ordered) - index) * p))
        adjusted[name] = running
    return adjusted


def zero_event_upper_bound(opportunities: int) -> float | None:
    """The 95% upper bound of a rate when nothing happened in ``opportunities`` (about 3/n)."""
    return min(1.0, 3 / opportunities) if opportunities > 0 else None
