from typing import Dict, Any, Iterable, List

from .base import BaseAdapter


class BedrockAdapter(BaseAdapter):
    """Adapter for Amazon Bedrock Converse API Tool Spec.

    Outputs tools in Bedrock toolSpec format:
    {"toolSpec": {"name", "description", "inputSchema": {"json": parameters}}}

    Supports both static (hydra_execute) and dynamic (per-page JIT) tools.
    """

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Formats session JIT tools into Amazon Bedrock tool spec schema."""
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as Bedrock tool specs."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as Bedrock tool specs."""
        bedrock_tools = []
        for tool in descriptors:
            parameters = self._normalize_parameters(dict(tool.get("parameters", {})))

            bedrock_tools.append({
                "toolSpec": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "inputSchema": {
                        "json": parameters
                    }
                }
            })
        return bedrock_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Returns the single hydra_execute tool for simple one-shot usage."""
        return {
            "toolSpec": {
                "name": "hydra_execute",
                "description": self.HYDRA_EXECUTE_DESCRIPTION,
                "inputSchema": {
                    "json": {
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
            }
        }

    async def execute_action(self, session_id: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Executes a tool call and returns a result compatible with Bedrock Converse API tool responses."""
        if tool_name == "hydra_execute":
            result = await self.sdk.execute(
                target=arguments.get("target", ""),
                goal=arguments.get("goal", ""),
                credentials=arguments.get("credentials"),
                mode=arguments.get("mode", "stealth")
            )
            return result

        return await self._execute_and_refresh(session_id, tool_name, arguments)
