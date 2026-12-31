"""``hydra mcp``: serve the MCP surfaces, and pair, list or revoke the callers that may use them.

Why the command line: a grant is the person's (§20.5.6). Over stdio they write it
into the client's server entry (``--site``, ``--writes``); over HTTP they pair
each caller once and give it the token printed here. No MCP tool can do either.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any

# The core is imported inside the functions: every `hydra` command builds this parser.

__all__ = ["add_arguments", "run_mcp"]

TOKEN_ENV = "HYDRA_MCP_TOKEN"
_SCRIPTED_CALLS = 1000  # a scripted server answers every plan call with the same hand-written plan


def _common(parser: argparse.ArgumentParser, *, default: Any) -> None:
    """Flags both ``mcp`` and its subcommands take; a subcommand never overrides what came before it."""

    parser.add_argument("--store", metavar="PATH", default=default, help="The store file (default: your data folder).")


def _grant_flags(parser: argparse.ArgumentParser, *, default: Any) -> None:
    parser.add_argument("--site", action="append", metavar="URL", default=default,
                        help="A site this caller may use; repeatable.")
    parser.add_argument("--writes", action="store_true", default=default,
                        help="This caller may prepare changes. You still approve each one yourself.")
    parser.add_argument("--store-access", action="store_true", default=default,
                        help="This caller may read what you stored or archived from its sites.")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    _common(parser, default=None)
    _grant_flags(parser, default=None)
    parser.add_argument("--my-browser", metavar="URL",
                        help="Do the changes you approve in your own running Chrome or Edge, at its debugging "
                             "address (http://127.0.0.1:9222), with your sign-ins there.")
    parser.add_argument("--approvals", choices=("payments", "all"), default="all",
                        help="Which of a caller's changes ask you: all (default), or payments and a new command's "
                             "first use (free steps that can be undone go ahead).")
    parser.add_argument("--name", default="MCP client", help="What the stdio caller is called on a pause card.")
    parser.add_argument("--compat", action="store_true", help="Serve the first Hydra's tool names instead.")
    parser.add_argument("--http", action="store_true", help="Serve streamable HTTP on this machine, not stdio.")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback address to bind (with --http).")
    parser.add_argument("--port", type=int, default=8765, help="Port (with --http).")
    parser.add_argument("--allow-host", action="append", default=[], metavar="HOST:PORT",
                        help="Another Host header to accept (with --http).")
    parser.add_argument("--allow-origin", action="append", default=[], metavar="ORIGIN",
                        help="Another Origin to accept (with --http).")
    parser.add_argument("--scripted-plan", metavar="FILE",
                        help="Answer plan calls with this hand-written plan (wiring checks only).")
    parser.add_argument("--allow-private", action="append", default=[], metavar="CIDR",
                        help="Open a private network (a loopback address you grant with --site is opened already).")
    sub = parser.add_subparsers(dest="mcp_command")
    paired = sub.add_parser("pair", help="Pair one caller for HTTP and print its token once.")
    paired.add_argument("caller_name", help="What this caller is called on a pause card.")
    _grant_flags(paired, default=argparse.SUPPRESS)
    _common(paired, default=argparse.SUPPRESS)
    _common(sub.add_parser("callers", help="List paired callers and their grants."), default=argparse.SUPPRESS)
    revoke = sub.add_parser("revoke", help="Revoke one caller's token and grant.")
    revoke.add_argument("caller_id")
    _common(revoke, default=argparse.SUPPRESS)


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def _model(args: argparse.Namespace) -> Any:
    from ..api import model_from_env
    from ..model.prompts import CallKind
    from ..model.scripted import ScriptedProvider

    if args.scripted_plan:
        print("model: scripted (a hand-written plan; this checks the wiring, not a model)", file=sys.stderr)
        plan = Path(args.scripted_plan).read_text(encoding="utf-8")
        return ScriptedProvider({CallKind.PLAN: [plan] * _SCRIPTED_CALLS})
    return model_from_env()


async def _manage(args: argparse.Namespace) -> int:
    from ..store.sqlite import SqliteStore
    from .callers import pair

    async with SqliteStore(args.store) as store:
        if args.mcp_command == "pair":
            if not args.site:
                return _fail("name at least one --site for this caller")
            caller, token = await pair(store, args.caller_name, args.site, writes=bool(args.writes),
                                       store_access=bool(args.store_access))
            print(f"Paired {args.caller_name!r} as {caller.caller_id} ({caller.grant}).")
            print(f"Its token, shown once: {token}")
            print("Give it to that program as the HTTP header 'Authorization: Bearer <token>'.")
        elif args.mcp_command == "callers":
            for caller, grant in await store.list_callers():
                sites = ", ".join(g.site for g in grant.sites)
                print(f"{caller.caller_id}  {caller.caller!r}  {grant.label}  {sites}")
        else:
            await store.revoke_caller(args.caller_id)
            print(f"Revoked {args.caller_id}.")
    return 0


async def run_mcp(args: argparse.Namespace) -> int:
    from ..net.addresses import is_loopback_host
    from ..schema import Grant
    from ..store.sqlite import SqliteStore
    from .callers import caller_for, find, register_local

    if args.mcp_command:
        return await _manage(args)
    if args.http and args.site:
        return _fail("HTTP callers are paired one by one: hydra mcp pair NAME --site URL")
    if args.http and not is_loopback_host(args.host):
        return _fail("the HTTP server binds to this machine only; remote sign-in (MCP authorization) is not built")
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.my_browser:
        from ..page.attached import debugging_endpoint

        try:
            debugging_endpoint(args.my_browser)
        except ValueError as error:
            return _fail(str(error))
    model = _model(args)
    if model is None:
        return _fail("set HYDRA_LLM_BASE_URL and HYDRA_LLM_API_KEY, or pass --scripted-plan FILE")

    from .compat import CompatTools
    from .gateway import Gateway
    from .mcp_server import CoreTools, build_server, http_app, serve_stdio

    async with SqliteStore(args.store) as store:
        caller = None
        grants: list[Grant] = []
        if args.http:
            grants = [grant for _, grant in await store.list_callers()]
        elif token := os.environ.get(TOKEN_ENV, ""):
            found = await find(store, token)
            if found is None:
                return _fail(f"{TOKEN_ENV} names no paired caller (or a revoked one)")
            caller, grants = found[0], [found[1]]
        else:
            sites = args.site or []
            caller = await register_local(store, args.name, sites, writes=bool(args.writes),
                                          store_access=bool(args.store_access))
            grants = [caller_for(args.name, caller.caller_id or "", sites)[1]]
    gateway = Gateway(model, store_path=args.store, grants=grants, allow_private=args.allow_private,
                      person_browser=args.my_browser, approvals=args.approvals)
    await gateway.open()
    try:
        tools = CompatTools(gateway) if args.compat else CoreTools(gateway)
        if args.http:
            import uvicorn

            app = http_app(tools, gateway, host=args.host, port=args.port, allow_hosts=args.allow_host,
                           allow_origins=args.allow_origin)
            print(f"Hydra MCP on http://{args.host}:{args.port}/mcp (paired callers only)", file=sys.stderr)
            await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning")).serve()
        else:
            async def stdio_caller(ctx: Any) -> Any:
                return caller

            await serve_stdio(build_server(tools, stdio_caller))
    finally:
        await gateway.close()
    return 0
