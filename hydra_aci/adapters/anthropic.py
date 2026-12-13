from typing import Dict, Any, Iterable, List

from .base import BaseAdapter


class AnthropicAdapter(BaseAdapter):
    """Adapter for Anthropic Claude tool_use format (Claude API, Claude Code, etc.).

    Outputs tools in Anthropic's tool_use schema:
    {"name", "description", "input_schema"}

    Supports both static (hydra_execute) and dynamic (per-page JIT) tools.
    For Claude Code specifically, the MCP server (mcp_server.py) is the primary
    interface — this adapter covers direct Anthropic API usage.
    """

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Formats session JIT tools into Anthropic tool_use schema.

        Reference: https://docs.anthropic.com/en/docs/build-with-claude/tool-use
        """
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as Anthropic tool definitions."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as Anthropic tool definitions."""
        anthropic_tools = []
        for tool in descriptors:
            input_schema = self._normalize_parameters(dict(tool.get("parameters", {})))

            anthropic_tools.append({
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": input_schema,
            })
        return anthropic_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Returns the single hydra_execute tool for Anthropic's tool_use format."""
        return {
            "name": "hydra_execute",
            "description": self.HYDRA_EXECUTE_DESCRIPTION,
            "input_schema": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "The URL or domain of the website to interact with"
                    },
                    "goal": {
                        "type": "string",
                        "description": "The natural language goal to accomplish on the site"
                    },
                    "mode": {
                        "type": "string",
                        "description": "Execution mode: stealth (human-like) or fast",
                        "enum": ["stealth", "fast"],
                        "default": "stealth"
                    }
                },
                "required": ["target", "goal"]
            }
        }

    async def execute_action(self, session_id: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Executes a tool call and returns an Anthropic tool_result content block.

        The caller should format the result as:
            {"type": "tool_result", "tool_use_id": id, "content": str(result)}
        """
        if tool_name == "hydra_execute":
            result = await self.sdk.execute(
                target=arguments.get("target", ""),
                goal=arguments.get("goal", ""),
                credentials=arguments.get("credentials"),
                mode=arguments.get("mode", "stealth")
            )
            return result

        return await self._execute_and_refresh(session_id, tool_name, arguments)
