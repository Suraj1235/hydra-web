"""Hermes adapter for the Hydra ACI framework.

.. warning:: EXPERIMENTAL / UNVERIFIED TARGET

    This adapter targets the **Nous Hermes model tool-call format** — a
    structured JSON-RPC style invocation convention used by some open-weight
    models (e.g. Nous-Hermes-2-*).  It is **not** an adapter for any
    multi-agent orchestration framework; the earlier description of "Hermes
    multi-agent framework" was incorrect.

    Nous Hermes model tool-calling is not an officially released or publicly
    documented client SDK.  This adapter is best-effort and **untested against
    a real Nous Hermes client**.  Use with caution; validate output shapes
    against the target model's actual expectations before deploying.
"""

import json
import logging
from typing import Any, Dict, Iterable, List

from .base import BaseAdapter

logger = logging.getLogger("hydra_aci.adapters.hermes")


class HermesAdapter(BaseAdapter):
    """Adapter targeting the Nous Hermes model tool-call format.

    .. note:: EXPERIMENTAL — see module docstring for caveats.

    Nous Hermes models use a JSON-RPC style tool-call convention where the
    model discovers available tools and invokes them by name with structured
    arguments.  This adapter translates Hydra JIT tools into that format and
    provides an execution bridge back to Hydra's ActionExecutor.

    Tool schema format emitted by this adapter (``"name"`` key matches the
    Hydra internal ``jit_tools`` contract and every other adapter):

    .. code-block:: json

        {
            "name": "<tool_name>",
            "description": "<description>",
            "input_schema": { ... JSON Schema ... },
            "metadata": { "action": "...", ... }
        }

    Usage::

        hermes = HermesAdapter(sdk)
        tools = hermes.format_tools(session_id)
        result = await hermes.execute_action(session_id, "click_login", {})
    """

    def __init__(self, sdk_instance: Any) -> None:  # noqa: ANN001
        super().__init__(sdk_instance)

    # ------------------------------------------------------------------
    # BaseAdapter abstract interface
    # ------------------------------------------------------------------

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Formats session JIT tools into Hermes tool declaration format.

        Each tool includes its action metadata so the orchestrator can
        understand what type of browser interaction it represents.

        The key ``"name"`` (not ``"tool_name"``) is used to match the Hydra
        internal ``jit_tools`` contract and every other adapter in the suite.
        """
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as Hermes tool declarations."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as Hermes tool declarations."""
        hermes_tools: List[Dict[str, Any]] = []
        for tool in descriptors:
            meta = tool.get("meta", {})
            hydra_meta = meta.get("hydra", {})
            hermes_tools.append({
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": self._normalize_parameters(dict(tool.get("parameters", {}))),
                "metadata": {
                    "action": meta.get("action", hydra_meta.get("action", "")),
                    "role": meta.get("role", hydra_meta.get("role", "")),
                    "target_name": meta.get("target_name", hydra_meta.get("target_name", "")),
                    "hydra": hydra_meta,
                },
            })
        return hermes_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Returns the single hydra_execute tool for Hermes orchestration."""
        return {
            "name": "hydra_execute",
            "description": (
                "Autonomously executes a goal on any website using Project Hydra. "
                "Navigates to the target, discovers interactive elements, and "
                "performs the requested action."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "The URL or domain of the website to interact with",
                    },
                    "goal": {
                        "type": "string",
                        "description": "The natural language goal to accomplish on the site",
                    },
                    "mode": {
                        "type": "string",
                        "description": "Execution mode: stealth (human-like) or fast",
                        "default": "stealth",
                    },
                },
                "required": ["target", "goal"],
            },
            "metadata": {"action": "hydra_execute", "role": "orchestrator"},
        }

    # ------------------------------------------------------------------
    # Execution bridge
    # ------------------------------------------------------------------

    async def execute_action(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Bridges Hermes tool calls to Hydra's ActionExecutor.

        Returns a Hermes-compatible response with status, result, and metadata.
        On tool-resolution failures returns the canonical error shape
        ``{"success": False, "error": "..."}``.
        """
        if tool_name == "hydra_execute":
            return await self.sdk.execute(
                target=arguments.get("target", ""),
                goal=arguments.get("goal", ""),
                credentials=arguments.get("credentials"),
                mode=arguments.get("mode", "stealth"),
            )

        # _execute_and_refresh handles resolution, execution, and schema refresh.
        result = await self._execute_and_refresh(session_id, tool_name, arguments)

        if not result.get("success"):
            # Wrap into Hermes envelope while keeping canonical error fields.
            return {
                "status": "error",
                "tool_name": tool_name,
                "success": False,
                "error": result.get("error", "Unknown error"),
            }

        # Resolve action type for the response envelope.
        try:
            _page, meta = self._resolve_tool(session_id, tool_name)
            action = meta.get("action", "")
        except KeyError:
            action = ""

        return {
            "status": "success",
            "tool_name": tool_name,
            "action": action,
            "result": result,
        }

    # ------------------------------------------------------------------
    # JSON-RPC formatting helpers (Hermes-specific wire format)
    # ------------------------------------------------------------------

    def format_jsonrpc_response(self, req_id: Any, result: Dict[str, Any]) -> str:
        """Formats a result dict into a Hermes JSON-RPC response string."""
        return json.dumps({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": result,
        })

    def format_jsonrpc_error(self, req_id: Any, code: int, message: str) -> str:
        """Formats an error into a Hermes JSON-RPC error response string."""
        return json.dumps({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        })
