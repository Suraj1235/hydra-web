"""
Project Hydra - Universal Agentic Web Integration
"One line of code. Any website. Any agent."
"""

from .sdk import execute, HydraSDK
from .kernel import OrchestrationKernel
from .structured_logging import setup_structured_logging, StructuredJsonFormatter, log_structured
from ._version import __version__
from .runtime.run_contract import RunRequest, RunResult, RunStatus

__all__ = ["execute", "HydraSDK", "OrchestrationKernel", "setup_structured_logging", "StructuredJsonFormatter", "log_structured", "__version__", "RunRequest", "RunResult", "RunStatus"]
