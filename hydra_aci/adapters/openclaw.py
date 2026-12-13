"""OpenClaw adapter for the Hydra ACI framework.

OpenClaw consumes OpenAI-compatible function-call tool declarations in current
Hydra integrations, with a Hydra metadata extension for harness-side routing
and inspection. The extension only carries redaction-safe capability metadata
produced by :class:`hydra_aci.adapters.base.BaseAdapter`.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

from .base import BaseAdapter


class OpenClawAdapter(BaseAdapter):
    """Adapter for OpenClaw-compatible tool declarations."""

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Return session tools as OpenAI-compatible OpenClaw declarations."""
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as OpenClaw tool declarations."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as OpenClaw tool declarations."""
        tools: List[Dict[str, Any]] = []
        for tool in descriptors:
            parameters = self._normalize_parameters(dict(tool.get("parameters", {})))
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": parameters,
                    },
                    "hydra_meta": tool.get("meta", {}),
                }
            )
        return tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Return the static ``hydra_execute`` tool for OpenClaw."""
        return {
            "type": "function",
            "function": {
                "name": "hydra_execute",
                "description": self.HYDRA_EXECUTE_DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "The URL or domain of the website",
                        },
                        "goal": {
                            "type": "string",
                            "description": "The natural language goal to accomplish",
                        },
                        "mode": {
                            "type": "string",
                            "description": "Execution mode: stealth or fast",
                            "enum": ["stealth", "fast"],
                        },
                    },
                    "required": ["target", "goal"],
                },
            },
        }

    async def execute_action(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Execute an OpenClaw tool call through Hydra."""
        if tool_name == "hydra_execute":
            return await self.sdk.execute(
                target=arguments.get("target", ""),
                goal=arguments.get("goal", ""),
                credentials=arguments.get("credentials"),
                mode=arguments.get("mode", "stealth"),
            )
        return await self._execute_and_refresh(session_id, tool_name, arguments)
