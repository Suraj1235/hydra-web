# ---------------------------------------------------------------------------
# First-class / officially supported adapters
# ---------------------------------------------------------------------------
# These target real, publicly documented provider APIs and frameworks and are
# tested against their actual client libraries.
from .base import BaseAdapter
from .openai import OpenAIAdapter
from .anthropic import AnthropicAdapter
from .gemini import GeminiAdapter
from .bedrock import BedrockAdapter
from .langchain_tools import get_langchain_tools, get_dynamic_tools
from .mcp import MCPAdapter
from .crewai import CrewAIToolAdapter
from .autogen import AutoGenAdapter
from .openclaw import OpenClawAdapter

# ---------------------------------------------------------------------------
# Experimental / unverified adapters
# ---------------------------------------------------------------------------
# These adapters target frameworks or formats whose public existence has not
# been independently verified, or whose format is best-effort and untested
# against a real client.  They remain importable for backward compatibility
# but are NOT part of the advertised first-class adapter set.
#
#   HermesAdapter   — targets the Nous Hermes *model* tool-call format (NOT a
#                     multi-agent framework as previously mislabeled).  Format
#                     is best-effort and untested against a real Nous Hermes
#                     client.
#
#   KimiClawAdapter — targets a speculative "KimiClaw" format with no publicly
#                     documented client SDK.  Unverified.
#
#   AntiGravityAdapter — targets a speculative "Anti-Gravity" platform with no
#                     known public existence.  Unverified.
from .hermes import HermesAdapter
from .kimiclaw import KimiClawAdapter
from .antigravity import AntiGravityAdapter

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
# First-class adapters are listed first so they are the obvious choices for
# new integrations.  Experimental adapters follow, clearly grouped.
__all__ = [
    # First-class
    "BaseAdapter",
    "OpenAIAdapter",
    "AnthropicAdapter",
    "GeminiAdapter",
    "BedrockAdapter",
    "get_langchain_tools",
    "get_dynamic_tools",
    "MCPAdapter",
    "CrewAIToolAdapter",
    "AutoGenAdapter",
    "OpenClawAdapter",
    # Experimental (unverified targets — kept for backward compatibility)
    "HermesAdapter",
    "KimiClawAdapter",
    "AntiGravityAdapter",
]
