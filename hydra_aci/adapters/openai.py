from typing import Dict, Any, Iterable, List

from .base import BaseAdapter


class OpenAIAdapter(BaseAdapter):
    """Adapter for OpenAI Function Calling (Codex, GPT, ChatGPT).

    Outputs tools in OpenAI's function calling format:
    {"type": "function", "function": {"name", "description", "parameters"}}

    Supports both static (hydra_execute) and dynamic (per-page JIT) tools.
    """

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Formats session JIT tools into OpenAI function calling schema.

        Returns a list of tool dicts compatible with the `tools` parameter
        of OpenAI's Chat Completions API.

        Reference: https://platform.openai.com/docs/guides/function-calling
        """
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as OpenAI function tools."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as OpenAI tool declarations."""
        openai_tools = []
        for tool in descriptors:
            parameters = self._normalize_parameters(dict(tool.get("parameters", {})))

            openai_tools.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": parameters,
                }
            })
        return openai_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Returns the single hydra_execute tool for simple one-shot usage."""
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

    async def execute_action(self, session_id: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Executes a tool call and returns a result compatible with OpenAI's function_call response.

        The caller should format the result as:
            {"role": "assistant", "content": null, "function_call": {"name": tool_name, "arguments": str(arguments)}}
            → response: {"role": "function", "name": tool_name, "content": str(result)}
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
