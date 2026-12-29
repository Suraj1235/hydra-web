"""Authoritative lifecycle primitives for Hydra sessions.

Exports load on first use (PEP 562), so importing one primitive does not import
the orchestrator.
"""

from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .budgets import BudgetExceeded, BudgetSnapshot, RuntimeBudgets
    from .events import EventHistory, RuntimeEvent, RuntimeEventType
    from .fsm import LifecycleEvent, LifecycleState, RuntimeStateMachine, TransitionError
    from .orchestrator import HydraOrchestrator, RuntimeOrchestrator
    from .registry import CapabilityRegistry, RegistryConflict, RegistryValidationError
    from .session import HydraSessionRuntime, HydraSessionSnapshot, RuntimeLease

_EXPORTS = {
    "BudgetExceeded": ".budgets",
    "BudgetSnapshot": ".budgets",
    "RuntimeBudgets": ".budgets",
    "EventHistory": ".events",
    "RuntimeEvent": ".events",
    "RuntimeEventType": ".events",
    "LifecycleEvent": ".fsm",
    "LifecycleState": ".fsm",
    "RuntimeStateMachine": ".fsm",
    "TransitionError": ".fsm",
    "HydraSessionRuntime": ".session",
    "HydraSessionSnapshot": ".session",
    "RuntimeLease": ".session",
    "CapabilityRegistry": ".registry",
    "RegistryConflict": ".registry",
    "RegistryValidationError": ".registry",
    "HydraOrchestrator": ".orchestrator",
    "RuntimeOrchestrator": ".orchestrator",
}

__all__ = [
    "BudgetExceeded",
    "BudgetSnapshot",
    "CapabilityRegistry",
    "EventHistory",
    "HydraSessionRuntime",
    "HydraSessionSnapshot",
    "HydraOrchestrator",
    "LifecycleEvent",
    "LifecycleState",
    "RuntimeBudgets",
    "RuntimeOrchestrator",
    "RuntimeEvent",
    "RuntimeEventType",
    "RuntimeLease",
    "RegistryConflict",
    "RegistryValidationError",
    "RuntimeStateMachine",
    "TransitionError",
]


def __getattr__(name: str) -> Any:
    """Resolve a public export, or a submodule the eager imports used to bind."""

    module = _EXPORTS.get(name)
    if module is not None:
        return getattr(import_module(module, __name__), name)
    if not name.startswith("_") and find_spec(f"{__name__}.{name}") is not None:
        return import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
