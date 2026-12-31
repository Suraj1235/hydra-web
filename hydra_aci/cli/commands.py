"""Hydra CLI dispatch.

``main()`` is the single entry point re-exported by :mod:`hydra_aci.cli` (the
``hydra`` console script); ``mcp_main()`` is ``hydra-mcp``, the same as
``hydra mcp``. Every command runs the one engine in :mod:`hydra_aci.core`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Iterable

from ..core.surfaces.mcp_cli import run_mcp
from .collect import run_collect
from .core_run import resume_core, run_core
from .parser import build_parser, require_run_goal
from .ui import run_tui, run_ui
from .watch import run_watch_command


def _run_install_browser_command(args: argparse.Namespace) -> int:
    """Provision the Playwright Chromium binary Hydra's page rung needs."""
    from .browser import install_browser

    result = install_browser()
    print(json.dumps(result, default=str))
    return 0 if result.get("ok") else 1


def _print_cli_error(exc: BaseException, *, command: str | None) -> int:
    """Convert an unhandled exception into clean JSON on stdout + a non-zero exit.

    The ``hydra`` console script is a user-facing boundary: a raw Python
    traceback is never a useful CLI response. Set ``HYDRA_DEBUG=1`` to also
    print the traceback to stderr for development (stdout stays clean JSON so
    scripts can still parse it).
    """
    if os.environ.get("HYDRA_DEBUG"):
        import traceback

        traceback.print_exc()
    print(
        json.dumps(
            {
                "status": "error",
                "command": command,
                "error": type(exc).__name__,
                "message": str(exc),
            },
            default=str,
        )
    )
    return 1


def main(argv: Iterable[str] | None = None) -> int:
    """Run the public Hydra CLI."""

    words = list(argv) if argv is not None else sys.argv[1:]
    if words[:1] in (["connect"], ["setup"]):  # their own parser, so `--help` and every flag reach it
        from .connect import main as connect_main

        return connect_main(words[1:] if words[0] == "connect" else words)
    parser = build_parser()
    args = parser.parse_args(words)
    if args.command is None:
        parser.print_help()
        return 0
    require_run_goal(parser, args)
    try:
        if args.command == "run":
            return asyncio.run(run_core(args))
        if args.command == "resume":
            return asyncio.run(resume_core(args))
        if args.command == "collect":
            return asyncio.run(run_collect(args))
        if args.command == "watch":
            return asyncio.run(run_watch_command(args))
        if args.command in ("ui", "tui"):
            try:
                return asyncio.run(run_ui(args) if args.command == "ui" else run_tui(args))
            except KeyboardInterrupt:
                return 0
        if args.command == "mcp":
            return asyncio.run(run_mcp(args))
        return _run_install_browser_command(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: never leak a traceback
        return _print_cli_error(exc, command=args.command)


def mcp_main(argv: Iterable[str] | None = None) -> int:
    """``hydra-mcp``: ``hydra mcp`` with the same flags."""

    return main(["mcp", *(list(argv) if argv is not None else sys.argv[1:])])
