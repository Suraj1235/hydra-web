"""Temperature scaling, calibration error and abstain thresholds (SPN-47).

Why a confidence bound: a threshold picked where the *observed* precision first
reaches 99% overfits (one accepted example is 100%). The threshold here is the
lowest whose Clopper-Pearson lower bound reaches the target, tested from the
strictest down (fixed-sequence testing, as in conformal risk control). At 95%
confidence, 99% precision needs at least 299 accepted examples with no error,
so before there are labels enough, every head defers.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

NEVER = 1.01  # a threshold no probability reaches


def softmax(scores: Sequence[float], temperature: float) -> list[float]:
    if not scores:
        return []
    t = max(temperature, 1e-6)
    peak = max(scores)
    weights = [math.exp((s - peak) / t) for s in scores]
    total = sum(weights)
    return [w / total for w in weights]


def _loss(examples: Sequence[tuple[Sequence[float], int]], temperature: float) -> float:
    return -sum(math.log(max(softmax(s, temperature)[i], 1e-12)) for s, i in examples) / len(examples)


def fit_temperature(examples: Sequence[tuple[Sequence[float], int]]) -> float:
    """The temperature minimising log loss: golden-section search on log T."""

    if not examples:
        return 1.0
    low, high = math.log(1e-3), math.log(1e2)
    ratio = (math.sqrt(5) - 1) / 2
    left, right = high - ratio * (high - low), low + ratio * (high - low)
    for _ in range(60):
        if _loss(examples, math.exp(left)) < _loss(examples, math.exp(right)):
            high, right = right, left
            left = high - ratio * (high - low)
        else:
            low, left = left, right
            right = low + ratio * (high - low)
    return math.exp((low + high) / 2)


def expected_calibration_error(probabilities: Sequence[float], correct: Sequence[bool], bins: int = 10) -> float:
    if not probabilities:
        return 0.0
    total = 0.0
    for index in range(bins):
        low, high = index / bins, (index + 1) / bins
        members = [i for i, p in enumerate(probabilities) if low < p <= high or (index == 0 and p == 0)]
        if members:
            confidence = sum(probabilities[i] for i in members) / len(members)
            accuracy = sum(correct[i] for i in members) / len(members)
            total += len(members) / len(probabilities) * abs(confidence - accuracy)
    return total


def _tail(successes: int, trials: int, p: float) -> float:
    """P(Binomial(trials, p) >= successes)."""

    if successes <= 0:
        return 1.0
    log_p, log_q = math.log(p), math.log1p(-p)
    base = math.lgamma(trials + 1)
    return min(1.0, sum(math.exp(base - math.lgamma(k + 1) - math.lgamma(trials - k + 1)
                                 + k * log_p + (trials - k) * log_q) for k in range(successes, trials + 1)))


def precision_lower_bound(correct: int, total: int, confidence: float = 0.95) -> float:
    """Clopper-Pearson: the precision the data supports at this confidence."""

    if total == 0 or correct == 0:
        return 0.0
    alpha = 1.0 - confidence
    if correct == total:
        return float(alpha ** (1.0 / total))
    low, high = 1e-9, 1 - 1e-9
    for _ in range(60):
        middle = (low + high) / 2
        low, high = (middle, high) if _tail(correct, total, middle) < alpha else (low, middle)
    return low


def threshold_for_precision(probabilities: Sequence[float], correct: Sequence[bool], target: float,
                            confidence: float = 0.95) -> float:
    """The lowest threshold that keeps the lower bound at ``target``; :data:`NEVER` if none does."""

    needed = math.ceil(math.log(1 - confidence) / math.log(target)) if 0 < target < 1 else 1
    ranked = sorted(zip(probabilities, correct, strict=True), key=lambda pair: -pair[0])
    best = NEVER
    right = 0
    for index, (probability, good) in enumerate(ranked):
        right += good
        if index + 1 < len(ranked) and ranked[index + 1][0] == probability:
            continue  # a threshold takes every example with this probability
        accepted = index + 1
        if accepted < needed:
            continue  # too few accepted to certify anything yet
        if precision_lower_bound(right, accepted, confidence) < target:
            break
        best = probability
    return best


@dataclass(frozen=True)
class Calibration:
    """One decision kind's temperature and abstain rule; unfitted means rules only."""

    temperature: float = 0.05
    threshold: float = NEVER
    fitted_on: int = 0  # labelled examples behind the threshold
    ece: float | None = None

    @property
    def fitted(self) -> bool:
        return self.fitted_on > 0 and self.threshold < NEVER

    @classmethod
    def fit(cls, examples: Sequence[tuple[Sequence[float], int]], *, precision: float = 0.99,
            confidence: float = 0.95) -> Calibration:
        """``answer`` -1: the top option was wrong and the right one is unknown."""

        known = [(s, i) for s, i in examples if i >= 0]
        if len(known) < 50:
            return cls()
        temperature = fit_temperature(known)
        probabilities, correct = [], []
        for scores, answer in examples:
            p = softmax(scores, temperature)
            best = max(range(len(p)), key=p.__getitem__)
            probabilities.append(p[best])
            correct.append(best == answer)
        threshold = threshold_for_precision(probabilities, correct, precision, confidence)
        return cls(temperature, threshold, len(examples), expected_calibration_error(probabilities, correct))
