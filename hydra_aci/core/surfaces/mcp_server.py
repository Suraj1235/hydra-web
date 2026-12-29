"""Hydra's MCP server (§22.3): the core tools and one tool per validated command, over stdio or HTTP.

Why thin: every call goes through :mod:`.gateway` into the core API, so a
command called over MCP gets the same grant check, pause point, postcondition
and evidence as a plan step. The MCP SDK speaks 2026-07-28 and 2025-11-25.

A pause returns ``needs_confirmation`` with the card; no tool, argument or
elicitation answer approves it. Tool names and descriptions are written by
Hydra from a command's name and types, never copied from a page.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

from mcp import types
from mcp.server import NotificationOptions, Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import TransportSecuritySettings

from ... import __version__
from ..schema import Caller, Capability, RunStatus, SideEffect, schema_errors, thaw_json
from .callers import find
from .gateway import Gateway, Refused

__all__ = ["CoreTools", "ToolSet", "build_server", "http_app", "serve_stdio"]

logger = logging.getLogger("hydra_aci.core.surfaces.mcp_server")

CallerOf = Callable[[ServerRequestContext[Any]], Awaitable[Caller]]

_OUTPUT = {
    "type": "object",
    "properties": {
        "status": {"type": "string"},
        "verified_as_of": {"type": "string"},
        "answer": {"type": "string"},
        "values": {"type": "array", "items": {"type": "object"}},
        "causes": {"type": "array", "items": {"type": "object"}},
        "pause_id": {"type": ["string", "null"]},
        "pauses": {"type": "array", "items": {"type": "object"}},
        "postcondition": {"type": "object"},
    },
    "required": ["status"],
}
_MAX_AGE = {"type": "number", "minimum": 0,
            "description": "Oldest acceptable value in seconds; an older one is read again or marked stale."}


def _object(properties: Mapping[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": dict(properties), "required": list(required),
            "additionalProperties": False}


def _tool(name: str, description: str, input_schema: Mapping[str, Any], *, read_only: bool = False,
          destructive: bool = False, meta: Mapping[str, Any] | None = None) -> types.Tool:
    return types.Tool(
        name=name, description=description, input_schema=dict(input_schema), output_schema=_OUTPUT,
        annotations=types.ToolAnnotations(read_only_hint=read_only, destructive_hint=destructive,
                                          idempotent_hint=read_only, open_world_hint=True),
        _meta=dict(meta) if meta else None)


_URL = {"type": "string", "description": "The site's address, e.g. https://example.com/"}
_CORE = (
    _tool("hydra_collect", "Collect every record of a kind from a granted site (products with price and stock, "
          "events, bills): typed rows with their source and read time, what changed since the last time, and "
          "whether the list is complete or why it is partial.",
          _object({"what": {"type": "string", "minLength": 1, "maxLength": 2000}, "target": _URL,
                   "schema": {"type": "object"}, "limit": {"type": "integer", "minimum": 1}},
                  ["what", "target"]), read_only=True),
    _tool("hydra_commands", "List what Hydra knows for a granted site: each command, its health and whether it "
          "can be called.", _object({"site": _URL}, ["site"]), read_only=True),
    _tool("hydra_explore", "Learn a granted site's published interfaces and readable pages, and list the commands "
          "found. Sends nothing that changes the site.", _object({"site": _URL}, ["site"]), read_only=True),
    _tool("hydra_resume", "Collect the result of a run that stopped at a pause after the person answered on "
          "Hydra's own screen, or withdraw your request. It cannot answer the pause.",
          _object({"pause_id": {"type": "string"},
                   "withdraw": {"type": "boolean", "description": "Give up the request; nothing more is sent."}},
                  ["pause_id"])),
    _tool("hydra_run", "Give Hydra a whole web task in plain words. It returns a status, values with their source "
          "and freshness, and any pause. A change to a site waits for the person; you cannot approve it.",
          _object({"goal": {"type": "string", "minLength": 1, "maxLength": 2000}, "target": _URL,
                   "max_age": _MAX_AGE}, ["goal"]), destructive=True),
    _tool("hydra_watch_add", "Rerun a read goal (or, with collection true, a collection) on a schedule and keep "
          "what changed. It never writes. Runs happen while the person runs `hydra watch`.",
          _object({"what": {"type": "string", "minLength": 1, "maxLength": 2000}, "target": _URL,
                   "every": {"type": "string", "description": "90s, 15m, 1h or 2d."},
                   "collection": {"type": "boolean"}}, ["what", "target", "every"])),
    _tool("hydra_watch_list", "List your watches, when each runs next and what changed last time.",
          _object({}), read_only=True),
    _tool("hydra_watch_remove", "Remove one of your watches and its stored results.",
          _object({"id": {"type": "string"}}, ["id"])),
)

_KEEP = ("type", "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
         "minLength", "maxLength", "pattern", "minItems", "maxItems", "required")


def _plain_schema(schema: Any) -> dict[str, Any]:
    """A parameter's types and bounds only: a site's descriptions, titles and examples never reach a model here."""

    if not isinstance(schema, Mapping):
        return {}
    out: dict[str, Any] = {k: schema[k] for k in _KEEP if k in schema}
    options = schema.get("enum")
    if isinstance(options, list) and all(len(str(o)) <= 100 for o in options):
        out["enum"] = options
    if "items" in schema:
        out["items"] = _plain_schema(schema["items"])
    if isinstance(schema.get("properties"), Mapping):
        out["properties"] = {k: _plain_schema(v) for k, v in schema["properties"].items()}
    if isinstance(schema.get("additionalProperties"), bool):
        out["additionalProperties"] = schema["additionalProperties"]
    for union in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(union), list):
            out[union] = [_plain_schema(s) for s in schema[union]]
    return out


def _words(name: str) -> str:
    return re.sub(r"[_.\-]+", " ", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)).strip().lower()


def site_tool(name: str, command: Capability) -> types.Tool:
    """One validated command as a typed tool, with its postcondition as the output contract."""

    write = command.side_effect.is_write
    properties = {p.name: _plain_schema(thaw_json(p.ty)) for p in command.params}
    if not write and "max_age" not in properties:
        properties["max_age"] = _MAX_AGE
    description = (f"Change on {command.site}: {_words(command.name)}. It stops for the person to approve before "
                   "anything is sent." if write else f"Read on {command.site}: {_words(command.name)}.")
    expected = command.expected.model_dump(mode="json", exclude_none=True, exclude={"text"})
    fields = [c.model_dump(mode="json", exclude_none=True) for c in command.output.classes]
    tool = _tool(name, description, _object(properties, [p.name for p in command.params if p.required]),
                 read_only=not write,
                 destructive=command.side_effect in (SideEffect.DESTRUCTIVE, SideEffect.FINANCIAL),
                 meta={"hydra/postcondition": expected, "hydra/fields": fields, "hydra/capability": command.id})
    return tool.model_copy(update={"title": f"{command.name} on {command.site}"})


class ToolSet(Protocol):
    async def tools(self, caller: Caller) -> list[types.Tool]: ...
    async def call(self, caller: Caller, name: str, arguments: dict[str, Any]) -> types.CallToolResult: ...


def result_of(report: Mapping[str, Any]) -> types.CallToolResult:
    text = json.dumps(report, ensure_ascii=False, default=str)
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                structured_content=json.loads(text),
                                is_error=report["status"] in ("refused", RunStatus.FAILED.value))


def refused(code: str, message: str) -> types.CallToolResult:
    return result_of({"status": "refused", "code": code, "message": message})


class CoreTools:
    """The tool set of §22.3: core functions always, then this caller's validated site commands."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    async def tools(self, caller: Caller) -> list[types.Tool]:
        listed = await self.gateway.listed(caller)
        return sorted([*_CORE, *(site_tool(n, c) for n, c in listed.items())], key=lambda t: t.name)

    async def call(self, caller: Caller, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        core = next((t for t in _CORE if t.name == name), None)
        if core is None:
            command = (await self.gateway.listed(caller)).get(name)
            args = dict(arguments)
            max_age = None
            if command is not None and all(p.name != "max_age" for p in command.params):
                max_age = args.pop("max_age", None)
                if max_age is not None and schema_errors(_MAX_AGE, max_age):
                    raise Refused("bad_argument", "max_age: a number of seconds, 0 or more")
            return result_of(await self.gateway.call(caller, name, args, max_age=max_age))
        if errors := schema_errors(core.input_schema, arguments):
            raise Refused("bad_argument", errors[0])
        if name == "hydra_collect":
            report = await self.gateway.collect(caller, arguments["what"], arguments["target"],
                                                schema=arguments.get("schema"), limit=arguments.get("limit"))
        elif name == "hydra_run":
            report = await self.gateway.run(caller, arguments["goal"], arguments.get("target"),
                                            max_age=arguments.get("max_age"))
        elif name == "hydra_watch_add":
            report = await self.gateway.watch_add(caller, arguments["what"], arguments["target"], arguments["every"],
                                                  collection=arguments.get("collection", False))
        elif name == "hydra_watch_list":
            report = await self.gateway.watch_list(caller)
        elif name == "hydra_watch_remove":
            report = await self.gateway.watch_remove(caller, arguments["id"])
        elif name == "hydra_explore":
            report = await self.gateway.explore(caller, arguments["site"])
        elif name == "hydra_commands":
            report = await self.gateway.commands(caller, arguments["site"])
        else:
            report = await self.gateway.resume(caller, arguments["pause_id"],
                                               withdraw=arguments.get("withdraw", False))
        return result_of(report)


def build_server(tool_set: ToolSet, caller_of: CallerOf, *, name: str = "hydra",
                 instructions: str | None = None) -> Server[Any]:
    """An MCP server over ``tool_set``; ``caller_of`` says who sent each request."""

    async def list_tools(ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
                         ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=await tool_set.tools(await caller_of(ctx)))

    async def call_tool(ctx: ServerRequestContext[Any], params: types.CallToolRequestParams) -> types.CallToolResult:
        caller = await caller_of(ctx)
        try:
            before = [t.name for t in await tool_set.tools(caller)]
            result = await tool_set.call(caller, params.name, dict(params.arguments or {}))
            if before != [t.name for t in await tool_set.tools(caller)]:
                await ctx.session.send_tool_list_changed()
            return result
        except Refused as error:
            return refused(error.code, str(error))
        except Exception as error:  # the type only: a message may repeat site or secret text
            logger.exception("tool %s failed", params.name)
            return refused("internal", f"the call failed inside Hydra ({type(error).__name__})")

    return Server(name, version=__version__, instructions=instructions, on_list_tools=list_tools,
                  on_call_tool=call_tool)


async def serve_stdio(server: Server[Any]) -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options(NotificationOptions(tools_changed=True)))


# --- HTTP ---------------------------------------------------------------------


def bearer(headers: Mapping[str, str]) -> str:
    scheme, _, token = headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


class _Guard:
    """Every HTTP request needs an allowed ``Host``, no foreign ``Origin`` and a paired caller's token (§16.9)."""

    def __init__(self, app: Any, gateway: Gateway, hosts: frozenset[str], origins: frozenset[str]) -> None:
        self.app, self.gateway, self.hosts, self.origins = app, gateway, hosts, origins

    async def __call__(self, scope: Mapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        headers: dict[str, list[str]] = {}
        for key, value in scope["headers"]:
            headers.setdefault(key.decode("latin-1").lower(), []).append(value.decode("latin-1"))
        host, origin = headers.get("host", []), headers.get("origin", [])
        if len(host) != 1 or host[0].lower() not in self.hosts:
            await self._reject(send, 421, "this host name is not served")
        elif origin and (len(origin) != 1 or origin[0].lower() not in self.origins):
            await self._reject(send, 403, "this origin is not allowed")
        elif await find(self.gateway.hydra.store, bearer({k: v[0] for k, v in headers.items()})) is None:
            await self._reject(send, 401, "a paired caller's bearer token is needed",
                               ((b"www-authenticate", b"Bearer"),))
        else:
            await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send: Any, status: int, message: str, extra: tuple[tuple[bytes, bytes], ...] = ()) -> None:
        body = json.dumps({"error": message}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()), *extra]})
        await send({"type": "http.response.body", "body": body})


def token_caller(gateway: Gateway) -> CallerOf:
    """The caller of an HTTP request is the one its own token names, on every request."""

    async def caller_of(ctx: ServerRequestContext[Any]) -> Caller:
        headers = getattr(ctx.request, "headers", None)
        found = await find(gateway.hydra.store, bearer(headers or {}))
        if found is None:
            raise PermissionError("no paired caller")
        return found[0]

    return caller_of


def http_app(tool_set: ToolSet, gateway: Gateway, *, port: int, host: str = "127.0.0.1",
             allow_hosts: Sequence[str] = (), allow_origins: Sequence[str] = ()) -> Any:
    """The streamable-HTTP app at ``/mcp``: own loopback names only, unless more are named."""

    own = (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}")
    hosts = frozenset(h.lower() for h in (*own, *allow_hosts))
    origins = frozenset(o.rstrip("/").lower() for o in (*(f"http://{h}" for h in own), *allow_origins))
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=sorted(hosts),
                                         allowed_origins=sorted(origins))
    app = build_server(tool_set, token_caller(gateway)).streamable_http_app(
        transport_security=security, host=host)
    return _Guard(app, gateway, hosts, origins)
