from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict
import json

import pytest

from hydra_aci.runtime.route import (
    ApprovalRequirement,
    AuthRequirementRef,
    ExecutionPlan,
    FallbackReason,
    PlanBudget,
    RouteFallback,
    RouteRef,
    RouteRejection,
    StopCondition,
)
from hydra_aci.side_effects import SideEffect


def test_execution_plan_is_immutable_and_redaction_safe() -> None:
    primary = RouteRef("cap_read", "fixture__read")
    fallback = RouteRef("cap_browser", "fixture__browser")
    plan = ExecutionPlan(
        primary=primary,
        fallbacks=(fallback,),
        rejections=(
            RouteRejection(
                route=RouteRef("cap_stale", "fixture__stale"),
                reason=FallbackReason.STALE_CAPABILITY,
            ),
        ),
        approvals=(
            ApprovalRequirement(
                capability_id="cap_write",
                capability_name="fixture__write",
                side_effect=SideEffect.MUTATING,
            ),
        ),
        auth_requirements=(
            AuthRequirementRef(
                capability_id="cap_read",
                capability_name="fixture__read",
                kind="oauth2",
                scopes=("invoice.read",),
                slot="billing",
            ),
        ),
        budget=PlanBudget(max_candidates=8, max_fallbacks=2, max_attempts=3),
        stop_conditions=(
            StopCondition.VERIFIED_SUCCESS,
            StopCondition.BUDGET_EXHAUSTED,
        ),
    )

    with pytest.raises(FrozenInstanceError):
        plan.primary = fallback  # type: ignore[misc]

    encoded = json.dumps(asdict(plan), default=str, sort_keys=True)
    assert "invoice.read" in encoded
    assert "raw_goal" not in encoded
    assert "arguments" not in encoded
    assert "binding" not in encoded
    assert "secret-value" not in encoded
    assert plan.to_dict()["primary"]["capability_id"] == "cap_read"


def test_runtime_fallback_history_is_typed_bounded_and_non_mutating() -> None:
    primary = RouteRef("cap_api", "fixture__api")
    browser = RouteRef("cap_browser", "fixture__browser")
    plan = ExecutionPlan(
        primary=primary,
        fallbacks=(browser,),
        budget=PlanBudget(max_candidates=4, max_fallbacks=1, max_attempts=1),
    )

    updated = plan.record_fallback(
        primary,
        FallbackReason.STRUCTURED_CALL_FAILED,
    )

    assert plan.runtime_fallbacks == ()
    assert updated.runtime_fallbacks == (
        RouteFallback(primary, FallbackReason.STRUCTURED_CALL_FAILED),
    )
    with pytest.raises(ValueError, match="fallback history exceeds"):
        updated.record_fallback(browser, FallbackReason.RUNTIME_UNAVAILABLE)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_candidates", 0),
        ("max_candidates", 1_001),
        ("max_fallbacks", -1),
        ("max_attempts", 0),
    ],
)
def test_plan_budget_is_bounded(field: str, value: int) -> None:
    values = {
        "max_candidates": 8,
        "max_fallbacks": 2,
        "max_attempts": 3,
    }
    values[field] = value

    with pytest.raises(ValueError, match=field):
        PlanBudget(**values)


def test_plan_budget_limits_are_independently_configurable() -> None:
    budget = PlanBudget(max_fallbacks=0, max_attempts=3)

    assert budget.max_fallbacks == 0
    assert budget.max_attempts == 3
