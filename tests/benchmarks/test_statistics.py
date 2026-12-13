"""Tests for benchmarks.harness.statistics (Track C Wave 2 implementation).

pass_at_k/bootstrap_ci/paired_delta are now real, deterministic, pure-Python
(stdlib only) implementations. These tests pin down: the unbiased pass@k
combinatorial estimator against known inputs, a bootstrap CI that brackets a
known mean and is exactly reproducible for a fixed seed, and a paired delta
whose CI excludes zero for a clearly-separated comparison and includes zero
for a tied one.
"""
from __future__ import annotations


import pytest

from benchmarks.harness.statistics import bootstrap_ci, paired_delta, pass_at_k


# ---------------------------------------------------------------------------
# pass_at_k
# ---------------------------------------------------------------------------


def test_pass_at_k_matches_the_unbiased_estimator_for_k_equals_one():
    # n=5 attempts, c=1 passed, k=1 -> the unbiased estimator reduces to the
    # naive pass rate 1/5 exactly when k == 1.
    outcomes = [True, False, False, False, False]
    assert pass_at_k(outcomes, k=1) == pytest.approx(0.2)


def test_pass_at_k_is_one_when_every_attempt_passed():
    outcomes = [True, True, True, True, True]
    assert pass_at_k(outcomes, k=1) == pytest.approx(1.0)


def test_pass_at_k_is_zero_when_every_attempt_failed():
    outcomes = [False, False, False]
    assert pass_at_k(outcomes, k=1) == pytest.approx(0.0)


def test_pass_at_k_with_k_greater_than_one_is_at_least_the_naive_rate():
    # With c=2 of n=5 passing, pass@2 must be >= pass@1 (monotonic in k).
    outcomes = [True, True, False, False, False]
    pass1 = pass_at_k(outcomes, k=1)
    pass2 = pass_at_k(outcomes, k=2)
    assert pass2 >= pass1


def test_pass_at_k_matches_hand_computed_combinatorial_value_for_k_equals_two():
    # n=5, c=2 -> 1 - C(3,2)/C(5,2) = 1 - 3/10 = 0.7
    outcomes = [True, True, False, False, False]
    assert pass_at_k(outcomes, k=2) == pytest.approx(0.7)


def test_pass_at_k_is_one_when_failures_are_fewer_than_k():
    # n=4, c=3 (only 1 failure) -> any size-2 sample must include a pass.
    outcomes = [True, True, True, False]
    assert pass_at_k(outcomes, k=2) == pytest.approx(1.0)


def test_pass_at_k_rejects_k_greater_than_n():
    with pytest.raises(ValueError):
        pass_at_k([True, False], k=3)


def test_pass_at_k_rejects_k_less_than_one():
    with pytest.raises(ValueError):
        pass_at_k([True, False], k=0)


def test_pass_at_k_rejects_empty_outcomes():
    with pytest.raises(ValueError):
        pass_at_k([], k=1)


# ---------------------------------------------------------------------------
# bootstrap_ci
# ---------------------------------------------------------------------------


def test_bootstrap_ci_is_deterministic_for_a_fixed_seed():
    samples = [1.0, 0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0]
    first = bootstrap_ci(samples, iters=500, confidence=0.95, seed=7)
    second = bootstrap_ci(samples, iters=500, confidence=0.95, seed=7)
    assert first == second


def test_bootstrap_ci_differs_for_a_different_seed():
    samples = [1.0, 0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0]
    a = bootstrap_ci(samples, iters=500, confidence=0.95, seed=1)
    b = bootstrap_ci(samples, iters=500, confidence=0.95, seed=2)
    assert a != b


def test_bootstrap_ci_brackets_the_sample_mean():
    samples = [1.0, 0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0]
    low, high = bootstrap_ci(samples, iters=2000, confidence=0.95, seed=7)
    mean = sum(samples) / len(samples)
    assert low <= mean <= high


def test_bootstrap_ci_low_never_exceeds_high():
    samples = [0.3, 0.9, 0.1, 0.7, 0.5, 0.2]
    low, high = bootstrap_ci(samples, iters=1000, confidence=0.9, seed=42)
    assert low <= high


def test_bootstrap_ci_collapses_to_the_single_value_for_one_sample():
    low, high = bootstrap_ci([0.42], iters=1000, seed=0)
    assert low == pytest.approx(0.42)
    assert high == pytest.approx(0.42)


def test_bootstrap_ci_is_a_point_for_constant_samples():
    low, high = bootstrap_ci([1.0, 1.0, 1.0, 1.0], iters=500, seed=0)
    assert low == pytest.approx(1.0)
    assert high == pytest.approx(1.0)


def test_bootstrap_ci_rejects_empty_samples():
    with pytest.raises(ValueError):
        bootstrap_ci([], iters=100, seed=0)


def test_bootstrap_ci_rejects_non_positive_iters():
    with pytest.raises(ValueError):
        bootstrap_ci([1.0, 0.0], iters=0, seed=0)


def test_bootstrap_ci_rejects_out_of_range_confidence():
    with pytest.raises(ValueError):
        bootstrap_ci([1.0, 0.0], iters=100, confidence=1.5, seed=0)


# ---------------------------------------------------------------------------
# paired_delta
# ---------------------------------------------------------------------------


def test_paired_delta_reports_mean_ci_and_sample_size():
    candidate = [1.0, 1.0, 1.0, 0.0, 1.0]
    baseline = [0.0, 1.0, 0.0, 0.0, 0.0]
    result = paired_delta(candidate, baseline, seed=3)
    assert result["n"] == 5
    assert result["mean_delta"] == pytest.approx(0.6)
    assert "ci_low" in result and "ci_high" in result


def test_paired_delta_ci_excludes_zero_for_a_clear_win():
    candidate = [1.0] * 20
    baseline = [0.0] * 20
    result = paired_delta(candidate, baseline, seed=1)
    assert result["ci_excludes_zero"] is True


def test_paired_delta_ci_does_not_exclude_zero_for_a_tied_comparison():
    candidate = [1.0, 0.0, 1.0, 0.0]
    baseline = [1.0, 0.0, 1.0, 0.0]
    result = paired_delta(candidate, baseline, seed=1)
    assert result["ci_excludes_zero"] is False


def test_paired_delta_is_deterministic_for_a_fixed_seed():
    candidate = [1.0, 0.0, 1.0, 1.0, 0.0]
    baseline = [0.0, 0.0, 1.0, 0.0, 0.0]
    first = paired_delta(candidate, baseline, seed=5)
    second = paired_delta(candidate, baseline, seed=5)
    assert first == second


def test_paired_delta_rejects_mismatched_lengths():
    with pytest.raises(ValueError):
        paired_delta([1.0, 0.0], [1.0], seed=0)


def test_paired_delta_rejects_empty_inputs():
    with pytest.raises(ValueError):
        paired_delta([], [], seed=0)
