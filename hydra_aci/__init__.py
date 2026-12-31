"""
Project Hydra - Universal Agentic Web Integration
"One line of code. Any website. Any agent."

    from hydra_aci import Hydra, model_from_env

    async with Hydra(model_from_env()) as hydra:
        result = await hydra.run(goal, url)

Exports load on first use (PEP 562), so importing a submodule loads only what it needs.
"""

from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any

from ._version import __version__

if TYPE_CHECKING:
    from .core.api import Hydra, model_from_env, run
    from .core.ports import RunOptions
    from .core.schema import (Answer, CauseKind, Cost, PauseRecord, RunResult, RunStatus, StatusCause, TimedValue)

_EXPORTS = {
    "Hydra": ".core.api",
    "run": ".core.api",
    "model_from_env": ".core.api",
    "RunOptions": ".core.ports",
    "RunResult": ".core.schema",
    "RunStatus": ".core.schema",
    "Answer": ".core.schema",
    "TimedValue": ".core.schema",
    "StatusCause": ".core.schema",
    "CauseKind": ".core.schema",
    "Cost": ".core.schema",
    "PauseRecord": ".core.schema",
}

__all__ = ["Hydra", "run", "model_from_env", "RunOptions", "RunResult", "RunStatus", "Answer", "TimedValue",
           "StatusCause", "CauseKind", "Cost", "PauseRecord", "__version__"]


def __getattr__(name: str) -> Any:
    """Resolve a public export, or a submodule."""

    module = _EXPORTS.get(name)
    if module is not None:
        return getattr(import_module(module, __name__), name)
    if not name.startswith("_") and find_spec(f"{__name__}.{name}") is not None:
        return import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
