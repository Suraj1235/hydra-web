from typing import Dict, Any, Iterable, List

from .base import BaseAdapter


class GeminiAdapter(BaseAdapter):
    """Adapter for Google Gemini function calling format.

    Outputs tools in Gemini's FunctionDeclaration schema:
    {"name", "description", "parameters": {"type": "OBJECT", "properties": {...}, "required": [...]}}

    Note: Gemini uses uppercase type names (OBJECT, STRING, INTEGER, BOOLEAN).
    This adapter handles the conversion from JSON Schema to Gemini's format.

    Reference: https://ai.google.dev/docs/function_calling
    """

    JSON_SCHEMA_TO_GEMINI_TYPE = {
        "string": "STRING",
        "integer": "INTEGER",
        "number": "NUMBER",
        "boolean": "BOOLEAN",
        "array": "ARRAY",
        "object": "OBJECT",
    }

    def _convert_properties(self, properties: Dict[str, Any]) -> Dict[str, Any]:
        """Converts JSON Schema properties to Gemini parameter properties."""
        gemini_props = {}
        for name, schema in properties.items():
            prop_type = self.JSON_SCHEMA_TO_GEMINI_TYPE.get(
                schema.get("type", "string"), "STRING"
            )
            prop = {
                "type": prop_type,
                "description": schema.get("description", ""),
            }
            if prop_type == "ARRAY" and "items" in schema:
                items_type = self.JSON_SCHEMA_TO_GEMINI_TYPE.get(
                    schema["items"].get("type", "string"), "STRING"
                )
                prop["items"] = {"type": items_type}
            if prop_type == "OBJECT" and "properties" in schema:
                prop["properties"] = self._convert_properties(schema["properties"])
            gemini_props[name] = prop
        return gemini_props

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Formats session JIT tools into Gemini FunctionDeclaration schema."""
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as Gemini function declarations."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as Gemini function declarations."""
        gemini_tools = []
        for tool in descriptors:
            params = tool.get("parameters", {})
            properties = params.get("properties", {})
            required = params.get("required", [])

            gemini_tools.append({
                "name": tool["name"],
                "description": tool["description"],
                "parameters": {
                    "type": "OBJECT",
                    "properties": self._convert_properties(properties),
                    "required": required,
                }
            })
        return gemini_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Returns the single hydra_execute tool in Gemini's FunctionDeclaration format."""
        return {
            "name": "hydra_execute",
            "description": self.HYDRA_EXECUTE_DESCRIPTION,
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "target": {
                        "type": "STRING",
                        "description": "The URL or domain of the website to interact with"
                    },
                    "goal": {
                        "type": "STRING",
                        "description": "The natural language goal to accomplish on the site"
                    },
                    "mode": {
                        "type": "STRING",
                        "description": "Execution mode: stealth (human-like) or fast",
                        "enum": ["stealth", "fast"]
                    }
                },
                "required": ["target", "goal"]
            }
        }

    async def execute_action(self, session_id: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Executes a tool call and returns a Gemini functionResponse-compatible dict."""
        if tool_name == "hydra_execute":
            result = await self.sdk.execute(
                target=arguments.get("target", ""),
                goal=arguments.get("goal", ""),
                credentials=arguments.get("credentials"),
                mode=arguments.get("mode", "stealth")
            )
            return result

        return await self._execute_and_refresh(session_id, tool_name, arguments)
