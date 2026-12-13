import pytest

from hydra_aci.runtime.budgets import BudgetExceeded, RuntimeBudgets


def test_budget_usage_is_bounded_and_snapshotted():
    budgets = RuntimeBudgets(requests=2, bytes=10, events=3)

    budgets.consume("requests")
    budgets.consume("bytes", 7)

    assert budgets.snapshot().usage == {"requests": 1, "bytes": 7, "events": 0}
    with pytest.raises(BudgetExceeded, match="bytes"):
        budgets.consume("bytes", 4)
    assert budgets.snapshot().usage["bytes"] == 7


def test_unknown_budget_cannot_be_consumed():
    budgets = RuntimeBudgets()
    with pytest.raises(KeyError):
        budgets.consume("unknown")
