"""KimiClaw adapter for the Hydra ACI framework.

.. warning:: EXPERIMENTAL / UNVERIFIED TARGET

    "KimiClaw" is **not** an officially published or publicly documented
    framework or client SDK from Moonshot AI or any other organisation.
    This adapter was written speculatively based on an assumed format
    similarity to OpenAI's function-calling API.  It has **not been tested
    against a real KimiClaw client**.

    Use this adapter only if you have independently verified that the target
    system accepts the schema shape emitted here.  Treat it as experimental
    and subject to breaking changes.
"""

import logging
from typing import Any, Dict, Iterable, List

from .base import BaseAdapter

logger = logging.getLogger("hydra_aci.adapters.kimiclaw")

_NAVIGATION_ACTIONS = frozenset({"click", "type", "id_click"})
_EXTRACTION_ACTIONS = frozenset({"extract_content", "semantic_extract"})
_INTERACTION_ACTIONS = frozenset({"scroll", "evaluate_js"})


def _action_category(action: str) -> str:
    if action in _NAVIGATION_ACTIONS:
        return "navigation"
    if action in _EXTRACTION_ACTIONS:
        return "extraction"
    if action in _INTERACTION_ACTIONS:
        return "interaction"
    if action == "api_call":
        return "api"
    return "other"


class KimiClawAdapter(BaseAdapter):
    """Adapter targeting a speculative KimiClaw tool-use format.

    .. note:: EXPERIMENTAL — see module docstring for caveats.

    This adapter extends OpenAI's function-calling format with a
    ``web_context`` metadata block carrying URL and action-type hints.
    The target format is not verified against any real KimiClaw client.

    Usage::

        kimi = KimiClawAdapter(sdk)
        tools = kimi.format_tools(session_id)
        result = await kimi.execute_action(session_id, "click_login", {})
    """

    def __init__(self, sdk_instance: Any) -> None:  # noqa: ANN001
        super().__init__(sdk_instance)

    # ------------------------------------------------------------------
    # BaseAdapter abstract interface
    # ------------------------------------------------------------------

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Formats session JIT tools into KimiClaw-compatible tool definitions.

        KimiClaw uses the OpenAI function calling format with additional
        ``web_context`` metadata for action chaining.
        """
        session = self.sdk.kernel.sessions.get(session_id)
        if not session:
            return []

        target = session.get("target", "")
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id),
            session_id=session_id,
            target=target,
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as KimiClaw tool definitions."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self,
        descriptors: List[Dict[str, Any]],
        *,
        session_id: str = "",
        target: str = "",
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as KimiClaw tool definitions."""
        kimi_tools: List[Dict[str, Any]] = []

        for tool in descriptors:
            meta = tool.get("meta", {})
            hydra_meta = meta.get("hydra", {})
            action = meta.get("action", "")
            parameters = self._normalize_parameters(dict(tool.get("parameters", {})))

            kimi_tools.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": parameters,
                },
                "web_context": {
                    "session_id": session_id,
                    "target_url": target,
                    "action_type": action,
                    "action_category": _action_category(action),
                    "mutates_dom": action in _NAVIGATION_ACTIONS,
                    "requires_browser": action != "api_call",
                    "capability_id": hydra_meta.get("capability_id", ""),
                    "source_head": hydra_meta.get("source_head", meta.get("source_head", "")),
                    "source_type": hydra_meta.get("source_type", meta.get("source_type", "")),
                },
            })
        return kimi_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Returns the single hydra_execute tool for KimiClaw."""
        return {
            "type": "function",
            "function": {
                "name": "hydra_execute",
                "description": (
                    "Autonomously executes a goal on any website using Project Hydra. "
                    "Finds interactive elements, performs actions, and extracts data."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "The URL or domain of the website to interact with",
                        },
                        "goal": {
                            "type": "string",
                            "description": (
                                "The natural language goal to accomplish "
                                "(e.g., 'click the login button', 'extract product prices')"
                            ),
                        },
                        "mode": {
                            "type": "string",
                            "description": "Execution mode",
                            "enum": ["stealth", "fast"],
                        },
                    },
                    "required": ["target", "goal"],
                },
            },
            "web_context": {
                "action_type": "hydra_execute",
                "action_category": "orchestration",
                "mutates_dom": True,
                "requires_browser": True,
            },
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
        """Executes a tool call and returns a KimiClaw-compatible response.

        Returns both the raw result and ``web_context`` metadata for chaining.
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
            return {
                "status": "error",
                "tool_name": tool_name,
                "success": False,
                "error": result.get("error", "Unknown error"),
                "web_context": {"session_id": session_id, "action_completed": False},
            }

        # Resolve action type and page URL for the response envelope.
        try:
            page, meta = self._resolve_tool(session_id, tool_name)
            action = meta.get("action", "")
            page_url = page.url if page else ""
        except KeyError:
            action = ""
            page_url = ""

        mutates_dom = action in _NAVIGATION_ACTIONS
        return {
            "status": "success",
            "tool_name": tool_name,
            "action": action,
            "result": result,
            "web_context": {
                "session_id": session_id,
                "action_completed": True,
                "mutates_dom": mutates_dom,
                "page_url": page_url,
                "requires_followup": mutates_dom,
            },
        }
