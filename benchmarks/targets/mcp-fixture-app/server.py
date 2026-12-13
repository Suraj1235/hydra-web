"""Minimal stdio MCP server fixture for Task 7's goal-only-100 corpus.

This is a REAL, minimal MCP server, not a hand-authored bypass tool: it
speaks the same newline-delimited JSON-RPC 2.0 framing Hydra's own client
transport (``hydra_aci.mcp_client.transports.StdioTransport``) uses, and
implements the three methods that transport calls -- ``initialize``,
``tools/list``, ``tools/call`` -- so a real ``mount()``/discovery pass
against this process exercises the actual MCP mount/discovery path
(``hydra_aci/mcp_engine.py`` -> ``hydra_aci/mcp_app_bridge.py`` ->
``hydra_aci/mcp_client/transports.py``), never a shortcut.

No third-party ``mcp`` package is used (none is installed in this repo at
authoring time -- keeping this dependency-free also keeps the fixture
importable/runnable with only the stdlib, matching the "no specialized
vendor configuration" clean-install property the goal-only-100 corpus's
``clean_install`` rows assert).

Tools exposed
-------------
- ``list_products()``  -> a fixed, deterministic list of product records.
- ``get_product(id)``   -> a single fixed product record by id, or an
  ``isError`` result if the id is unknown.

Run standalone (for manual smoke-testing only; Hydra's own
``MCPAppBridge``/``StdioTransport`` spawn and talk to this process
directly, they do not use this ``__main__`` block):

    python benchmarks/targets/mcp-fixture-app/server.py
"""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, List

PROTOCOL_VERSION = "2025-11-25"

_PRODUCTS: List[Dict[str, Any]] = [
    {"id": "p1", "name": "Widget", "price": 9.99},
    {"id": "p2", "name": "Gadget", "price": 19.99},
    {"id": "p3", "name": "Gizmo", "price": 29.99},
]

_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_products",
        "description": "List all fixture products (deterministic, fixed set).",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_product",
        "description": "Get one fixture product by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
]


class _InvalidParams(Exception):
    """Raised when a request's ``params`` violate the MCP schema.

    Carries the JSON-RPC ``-32603`` a real official-SDK MCP server answers
    with (verified live against ``@modelcontextprotocol/server-memory``
    0.6.3, which rejects a params-less ``initialize`` with that code). A
    fixture that accepts anything is not a test of the client -- it is what
    let Hydra's stdio transport ship a handshake no real server would take.
    """

    code = -32603


def _handle(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
    if method == "initialize":
        missing = [
            key
            for key in ("capabilities", "clientInfo")
            if not isinstance(params.get(key), dict)
        ]
        if not isinstance(params.get("protocolVersion"), str):
            missing.insert(0, "protocolVersion")
        if missing:
            raise _InvalidParams(
                "invalid initialize params: expected object, received undefined for "
                + ", ".join(missing)
            )
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": "mcp-fixture-app", "version": "1.0.0"},
            "capabilities": {"tools": {}},
        }

    if method == "tools/list":
        return {"tools": _TOOLS}

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "list_products":
            return {
                "content": [{"type": "text", "text": json.dumps(_PRODUCTS)}],
                "isError": False,
            }
        if name == "get_product":
            product_id = arguments.get("id")
            match = next((p for p in _PRODUCTS if p["id"] == product_id), None)
            if match is None:
                return {
                    "content": [
                        {"type": "text", "text": f"unknown product id: {product_id!r}"}
                    ],
                    "isError": True,
                }
            return {
                "content": [{"type": "text", "text": json.dumps(match)}],
                "isError": False,
            }
        return {
            "content": [{"type": "text", "text": f"unknown tool: {name!r}"}],
            "isError": True,
        }

    return {"content": [{"type": "text", "text": f"unknown method: {method!r}"}], "isError": True}


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = message.get("id")
        method = message.get("method", "")
        params = message.get("params") or {}
        if req_id is None:
            # A JSON-RPC notification (e.g. the client's lifecycle
            # ``notifications/initialized``) takes no response.
            continue
        try:
            result = _handle(method, params)
            response = {"jsonrpc": "2.0", "id": req_id, "result": result}
        except _InvalidParams as exc:
            response = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": _InvalidParams.code, "message": str(exc)},
            }
        except Exception as exc:  # pragma: no cover - defensive
            response = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }
        sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
