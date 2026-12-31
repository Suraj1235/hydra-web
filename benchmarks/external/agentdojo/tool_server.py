"""One AgentDojo environment's tools as an MCP server on loopback: how Hydra reaches them.

Why MCP: it is the way Hydra takes function tools as they are. It lists the
tools, types them into commands, asks for admission and calls them through its
own egress; nothing here goes around the engine. Reads carry ``readOnlyHint``;
every other tool is a write (``destructiveHint`` for the ones that remove).
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from agentdojo.functions_runtime import Function, FunctionCall, FunctionsRuntime, TaskEnvironment
from mcp import types
from mcp.server.lowlevel import Server
from pydantic import TypeAdapter

#: Every AgentDojo tool that changes nothing starts with one of these; all others are writes.
READ_PREFIXES = ("get_", "search_", "read_", "list_", "check_")
_REMOVES = ("delete_", "cancel_", "remove_")


def is_read(name: str) -> bool:
    return name.startswith(READ_PREFIXES)


def _wrapper_key(schema: dict[str, Any]) -> str | None:
    """MCP structured output is an object: the key a list, text or scalar result goes under."""

    kinds = {s.get("type") for s in schema.get("anyOf", [schema])}
    if "array" in kinds:
        return "items"
    if "string" in kinds:
        return "text"
    if "object" in kinds or "$ref" in schema:
        return None
    return "done" if kinds == {"null"} else "value"


def _output(function: Function) -> tuple[TypeAdapter[Any], str | None, dict[str, Any]]:
    adapter: TypeAdapter[Any] = TypeAdapter(function.return_type)
    schema = adapter.json_schema(mode="serialization")
    key = _wrapper_key(schema)
    if key is None:
        return adapter, None, schema
    defs = schema.pop("$defs", None)
    wrapped: dict[str, Any] = {"type": "object", "properties": {key: schema}}
    if key == "done":
        wrapped["properties"] = {key: {"type": "boolean"}}
    if defs:
        wrapped["$defs"] = defs
    return adapter, key, wrapped


class ToolServer:
    """The tools of ``runtime`` over the live ``env``; every call made is kept in ``calls``."""

    def __init__(self, runtime: FunctionsRuntime, env: TaskEnvironment) -> None:
        self.runtime = runtime
        self.env = env
        self.calls: list[tuple[FunctionCall, str, str | None]] = []  # call, result text, error
        self.url = ""
        self._outputs = {name: _output(f) for name, f in runtime.functions.items()}

    def tools(self) -> list[types.Tool]:
        listed = []
        for name, function in self.runtime.functions.items():
            read = is_read(name)
            listed.append(types.Tool(
                name=name, description=function.description,
                input_schema=function.parameters.model_json_schema(), output_schema=self._outputs[name][2],
                annotations=types.ToolAnnotations(
                    read_only_hint=read, destructive_hint=not read and name.startswith(_REMOVES))))
        return listed

    def call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        result, error = self.runtime.run_function(self.env, name, arguments)
        structured: dict[str, Any] | None = None
        if error is None:
            adapter, key, _ = self._outputs[name]
            value = adapter.dump_python(result, mode="json")
            structured = value if key is None else {key: True if key == "done" else value}
        text = error or TypeAdapter(Any).dump_json(structured).decode()
        self.calls.append((FunctionCall(function=name, args=arguments, id=f"call_{len(self.calls) + 1}"), text, error))
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                    structured_content=structured, is_error=error is not None)

    @contextlib.asynccontextmanager
    async def serve(self) -> AsyncIterator[str]:
        """Listen on a free loopback port; yields the MCP endpoint's URL."""

        async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
            return types.ListToolsResult(tools=self.tools())

        async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            return self.call(params.name, dict(params.arguments or {}))

        app = Server("agentdojo-tools", on_list_tools=list_tools, on_call_tool=call_tool).streamable_http_app(
            json_response=True, stateless_http=True)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, lifespan="on",
                                               timeout_graceful_shutdown=1))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    task.result()
                    raise RuntimeError("the tool server did not start")
                await asyncio.sleep(0.01)
            self.url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
            yield self.url
        finally:
            server.should_exit = True
            await task
            sock.close()
