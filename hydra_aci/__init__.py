"""
Project Hydra - Universal Agentic Web Integration
"One line of code. Any website. Any agent."

Exports load on first use (PEP 562). Importing a submodule, including the new
``hydra_aci.core``, no longer imports the SDK, kernel, heads and the old
orchestrator (about 0.8 s and 60 modules).
"""

from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any

from ._version import __version__

if TYPE_CHECKING:
    from .kernel import OrchestrationKernel
    from .runtime.run_contract import RunRequest, RunResult, RunStatus
    from .sdk import HydraSDK, execute
    from .structured_logging import StructuredJsonFormatter, log_structured, setup_structured_logging

_EXPORTS = {
    "execute": ".sdk",
    "HydraSDK": ".sdk",
    "OrchestrationKernel": ".kernel",
    "setup_structured_logging": ".structured_logging",
    "StructuredJsonFormatter": ".structured_logging",
    "log_structured": ".structured_logging",
    "RunRequest": ".runtime.run_contract",
    "RunResult": ".runtime.run_contract",
    "RunStatus": ".runtime.run_contract",
}

__all__ = ["execute", "HydraSDK", "OrchestrationKernel", "setup_structured_logging", "StructuredJsonFormatter", "log_structured", "__version__", "RunRequest", "RunResult", "RunStatus"]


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
