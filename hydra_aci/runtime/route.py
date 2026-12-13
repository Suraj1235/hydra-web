"""Immutable, redaction-safe contracts for planned execution routes."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from enum import Enum

from hydra_aci.side_effects import SideEffect


class FallbackReason(str, Enum):
    NO_SURFACE = "no_surface"
    GOAL_MISMATCH = "goal_mismatch"
    MISSING_ARGUMENTS = "missing_arguments"
    AUTH_REQUIRED = "auth_required"
    AUTH_FAILED = "auth_failed"
    LOW_CONFIDENCE = "low_confidence"
    STALE_CAPABILITY = "stale_capability"
    POLICY_DENIED = "policy_denied"
    VERIFIER_UNAVAILABLE = "verifier_unavailable"
    STRUCTURED_CALL_FAILED = "structured_call_failed"
    RUNTIME_UNAVAILABLE = "runtime_unavailable"
    CHALLENGE_REQUIRED = "challenge_required"
    BUDGET_EXHAUSTED = "budget_exhausted"
    OUTPUT_INVALID = "output_invalid"
    OUT_OF_SCOPE = "out_of_scope"
    UNTRUSTED = "untrusted"
    MUTATION_ALREADY_ATTEMPTED = "mutation_already_attempted"


RejectionReason = FallbackReason


class StopCondition(str, Enum):
    VERIFIED_SUCCESS = "verified_success"
    FALLBACKS_EXHAUSTED = "fallbacks_exhausted"
    BUDGET_EXHAUSTED = "budget_exhausted"
    POLICY_DENIED = "policy_denied"
    CHALLENGE_REQUIRED = "challenge_required"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class RouteRef:
    capability_id: str
    capability_name: str

    def __post_init__(self) -> None:
        if not self.capability_id.strip():
            raise ValueError("capability_id is required")
        if not self.capability_name.strip():
            raise ValueError("capability_name is required")


@dataclass(frozen=True, slots=True)
class RouteRejection:
    route: RouteRef
    reason: FallbackReason


@dataclass(frozen=True, slots=True)
class RouteFallback:
    route: RouteRef
    reason: FallbackReason


@dataclass(frozen=True, slots=True)
class ApprovalRequirement:
    capability_id: str
    capability_name: str
    side_effect: SideEffect


@dataclass(frozen=True, slots=True)
class AuthRequirementRef:
    capability_id: str
    capability_name: str
    kind: str
    scopes: tuple[str, ...] = ()
    slot: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "scopes", tuple(self.scopes))


@dataclass(frozen=True, slots=True)
class PlanBudget:
    max_candidates: int = 128
    max_fallbacks: int = 8
    max_attempts: int = 9
    max_requests: int = 64
    max_bytes: int = 8 * 1024 * 1024
    max_latency_ms: int = 30_000

    def __post_init__(self) -> None:
        bounds = {
            "max_candidates": (self.max_candidates, 1, 1_000),
            "max_fallbacks": (self.max_fallbacks, 0, 128),
            "max_attempts": (self.max_attempts, 1, 129),
            "max_requests": (self.max_requests, 1, 100_000),
            "max_bytes": (self.max_bytes, 1, 1024 * 1024 * 1024),
            "max_latency_ms": (self.max_latency_ms, 1, 3_600_000),
        }
        for name, (value, lower, upper) in bounds.items():
            if isinstance(value, bool) or not lower <= value <= upper:
                raise ValueError(f"{name} must be between {lower} and {upper}")


DEFAULT_STOP_CONDITIONS = (
    StopCondition.VERIFIED_SUCCESS,
    StopCondition.FALLBACKS_EXHAUSTED,
    StopCondition.BUDGET_EXHAUSTED,
    StopCondition.POLICY_DENIED,
    StopCondition.CHALLENGE_REQUIRED,
    StopCondition.CANCELLED,
)


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    primary: RouteRef | None
    fallbacks: tuple[RouteRef, ...] = ()
    rejections: tuple[RouteRejection, ...] = ()
    runtime_fallbacks: tuple[RouteFallback, ...] = ()
    approvals: tuple[ApprovalRequirement, ...] = ()
    auth_requirements: tuple[AuthRequirementRef, ...] = ()
    budget: PlanBudget = field(default_factory=PlanBudget)
    stop_conditions: tuple[StopCondition, ...] = DEFAULT_STOP_CONDITIONS
    terminal_reason: FallbackReason | None = None

    def __post_init__(self) -> None:
        tuple_fields = (
            "fallbacks",
            "rejections",
            "runtime_fallbacks",
            "approvals",
            "auth_requirements",
            "stop_conditions",
        )
        for name in tuple_fields:
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if len(self.fallbacks) > self.budget.max_fallbacks:
            raise ValueError("fallback routes exceed max_fallbacks")
        if len(self.runtime_fallbacks) > self.budget.max_attempts:
            raise ValueError("fallback history exceeds max_attempts")
        route_ids = tuple(route.capability_id for route in self.fallbacks)
        if len(route_ids) != len(set(route_ids)):
            raise ValueError("fallback routes must be unique")
        if self.primary is not None and self.primary.capability_id in route_ids:
            raise ValueError("primary route cannot also be a fallback")

    @property
    def ordered_routes(self) -> tuple[RouteRef, ...]:
        if self.primary is None:
            return self.fallbacks
        return (self.primary, *self.fallbacks)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    def record_fallback(
        self,
        route: RouteRef,
        reason: FallbackReason,
    ) -> "ExecutionPlan":
        history = (*self.runtime_fallbacks, RouteFallback(route, reason))
        if len(history) > self.budget.max_attempts:
            raise ValueError("fallback history exceeds max_attempts")
        return replace(self, runtime_fallbacks=history)
