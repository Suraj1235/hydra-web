import json
import logging
from typing import Dict, Any, Iterable, List, Optional

from .. import __version__
from ..mcp_contracts import enrich_dynamic_tool, enrich_static_tool
from .base import BaseAdapter

logger = logging.getLogger("hydra_aci.adapters.mcp")

# Valid MCP specification version strings (dated format required by the spec).
MCP_PROTOCOL_VERSION = "2025-11-25"
MCP_SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
MCP_LOG_LEVELS = {
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
}


def is_supported_protocol_version(protocol_version: Optional[str]) -> bool:
    return protocol_version in MCP_SUPPORTED_PROTOCOL_VERSIONS


def negotiate_protocol_version(protocol_version: Optional[str] = None) -> str:
    """Return the MCP protocol version Hydra should use for this client."""
    if is_supported_protocol_version(protocol_version):
        return str(protocol_version)
    return MCP_PROTOCOL_VERSION


class MCPAdapter(BaseAdapter):
    """Adapter that exposes Hydra tools over the Model Context Protocol (MCP).

    Implements the MCP wire protocol (JSON-RPC 2.0 envelope, ``tools/list``,
    ``tools/call``, ``initialize``).  The ``{content, isError}`` response shape
    used by :meth:`call_tool` and :meth:`list_tools` is *MCP-native* and
    intentionally differs from the internal canonical error shape; internal
    helpers (:meth:`~.base.BaseAdapter.error`) are used only for non-protocol
    error paths.
    """

    def __init__(self, sdk_instance: Any) -> None:  # noqa: ANN001
        super().__init__(sdk_instance)

    # ------------------------------------------------------------------
    # BaseAdapter abstract interface
    # ------------------------------------------------------------------

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Return JIT tools for *session_id* in MCP ``inputSchema`` format."""
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Return canonical capabilities in MCP ``inputSchema`` format."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Return normalized descriptors in MCP ``inputSchema`` format."""
        mcp_tools: List[Dict[str, Any]] = []
        for tool in descriptors:
            parameters = self._normalize_parameters(dict(tool.get("parameters", {})))
            entry = {
                "name": tool["name"],
                "description": tool["description"],
                "inputSchema": parameters,
            }
            hydra_meta = tool.get("meta", {}).get("hydra")
            if hydra_meta:
                entry["_meta"] = {"hydra": hydra_meta}
            source_type = str((hydra_meta or {}).get("source_type") or "")
            mcp_tools.append(
                enrich_dynamic_tool(
                    entry,
                    side_effect=(hydra_meta or {}).get("side_effect"),
                    output_schema=tool.get("output_schema"),
                    open_world=source_type not in {"cache", "replay", "memory"},
                )
            )
        return mcp_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Return the static ``hydra_execute`` tool in MCP ``inputSchema`` format."""
        return enrich_static_tool({
            "name": "hydra_execute",
            "description": (
                "One-shot autonomous execution: provide a target URL and goal, "
                "and Hydra will complete the task automatically."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "URL to navigate to"},
                    "goal": {"type": "string", "description": "What to accomplish on the page"},
                },
                "required": ["target", "goal"],
            },
        })

    # ------------------------------------------------------------------
    # MCP protocol methods
    # ------------------------------------------------------------------

    def get_server_capabilities(self, protocol_version: Optional[str] = None) -> Dict[str, Any]:
        """Returns the MCP ``initialize`` result in the shape required by the
        MCP specification.

        Shape change vs. old code
        -------------------------
        Old (non-compliant)::

            {"mcpVersion": ..., "capabilities": ..., "name": ..., "version": ...}

        New (spec-compliant)::

            {
                "protocolVersion": "2025-11-25",   # top-level key, NOT mcpVersion
                "capabilities": {"tools": {"listChanged": True}, "logging": {}},
                "serverInfo": {"name": "project-hydra-mcp", "version": __version__},
            }
        """
        return {
            # Spec requires "protocolVersion" at the top level (not "mcpVersion").
            "protocolVersion": negotiate_protocol_version(protocol_version),
            "capabilities": {
                "tools": {
                    "listChanged": True,
                },
                "logging": {},
            },
            # Spec requires server identity inside a nested "serverInfo" object.
            "serverInfo": {
                "name": "project-hydra-mcp",
                "version": __version__,
            },
        }

    async def list_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Exposes dynamic JIT tools generated by Head 4 for the given session.

        Returns the static ``hydra_execute`` tool plus all JIT tools, each
        shaped with an ``inputSchema`` key as required by the MCP spec.
        """
        session = self.sdk.kernel.sessions.get(session_id)
        if not session:
            return [self.format_static_tool()]
        tools = self.format_tools(session_id)
        return [self.format_static_tool()] + tools

    async def call_tool(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        progress_callback: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Translates and executes MCP tool call requests via the shared ActionExecutor.

        Returns the MCP-native ``{content, isError}`` wire shape — this is
        intentional for protocol compliance and differs from the internal
        canonical error shape.
        """
        logger.info("MCP Adapter: Call tool '%s' on session %s", tool_name, session_id)

        if tool_name == "hydra_execute":
            execute_kwargs = {
                "target": arguments.get("target", ""),
                "goal": arguments.get("goal", ""),
                "credentials": arguments.get("credentials"),
                "mode": arguments.get("mode", "stealth"),
            }
            if progress_callback is not None:
                execute_kwargs["progress_callback"] = progress_callback
            result = await self.sdk.execute(**execute_kwargs)
            return {
                "content": [{"type": "text", "text": json.dumps(result, default=str)}],
                "isError": False,
            }

        # Use _execute_and_refresh from BaseAdapter for JIT tool dispatch.
        result = await self._execute_and_refresh(session_id, tool_name, arguments)

        # Upstream MCP applications already return the protocol-native result
        # shape. Preserve it instead of translating it through Hydra's
        # internal ``success`` convention a second time.
        if isinstance(result.get("content"), list) and isinstance(
            result.get("isError"), bool
        ):
            return result

        if not result.get("success"):
            return {
                "content": [
                    {"type": "text", "text": f"Error: {result.get('error', 'Unknown error')}"}
                ],
                "isError": True,
            }

        # Resolve the action type to build a human-readable result text.
        try:
            _page, meta = self._resolve_tool(session_id, tool_name)
            action = meta.get("action", "")
        except KeyError:
            action = ""

        if action == "extract_content":
            text = result.get("content", "")
        elif action == "semantic_extract":
            text = json.dumps(result.get("extracted_data", {}), indent=2)
        elif action == "visual_mark":
            text = json.dumps(
                {"element_map": result.get("element_map", {}), "details": result.get("details", "")}
            )
        elif action == "evaluate_js":
            text = f"Success: {result.get('details', '')}"
        else:
            text = f"Success: {result.get('details', f'Executed {action}')}"

        return {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        }

    async def process_jsonrpc(self, request_str: str) -> str:
        """Processes raw stdin/stdout MCP messaging loops."""
        try:
            req = json.loads(request_str)
            method = req.get("method")
            req_id = req.get("id")
            params = req.get("params", {})

            if method == "initialize":
                requested_version = params.get("protocolVersion") if isinstance(params, dict) else None
                res = self.get_server_capabilities(
                    requested_version if isinstance(requested_version, str) else None
                )
            elif method == "tools/list":
                session_id = params.get("session_id", "default")
                res = {"tools": await self.list_tools(session_id)}
            elif method == "tools/call":
                session_id = params.get("session_id", "default")
                res = await self.call_tool(session_id, params["name"], params.get("arguments", {}))
            elif method == "logging/setLevel":
                level = params.get("level") if isinstance(params, dict) else None
                if not isinstance(level, str) or level not in MCP_LOG_LEVELS:
                    return json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "error": {
                                "code": -32602,
                                "message": "Unsupported logging level",
                            },
                            "id": req_id,
                        }
                    )
                res = {}
            else:
                res = {"error": "Method not found"}

            return json.dumps({"jsonrpc": "2.0", "result": res, "id": req_id})
        except Exception as e:
            return json.dumps({"jsonrpc": "2.0", "error": {"code": -32603, "message": str(e)}, "id": None})
