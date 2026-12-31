"""``hydra ui`` (in your browser) and ``hydra tui`` (in the terminal): the person's screens (task 19)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from pathlib import Path
from typing import Any

from .core_run import USAGE_ERROR, _approvals_argument


def add_arguments(parser: argparse.ArgumentParser, *, web: bool) -> None:
    parser.add_argument("--store", metavar="PATH", help="The store file (default: your data folder).")
    parser.add_argument("--scripted-plan", metavar="FILE",
                        help="Run this hand-written plan instead of a model (wiring checks only).")
    if web:
        parser.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (default: any free one).")
    _approvals_argument(parser)


def _settings(args: argparse.Namespace) -> Any:
    from ..core import api
    from ..ui.desk import Settings

    settings = Settings(store=Path(args.store) if args.store else None, approvals=args.approvals)
    if args.scripted_plan:
        plan = Path(args.scripted_plan).read_text(encoding="utf-8")
        settings.models = lambda goal: api.scripted_model(plan)
        settings.scripted = True
    elif (model := api.model_from_env()) is not None:
        settings.model_name = str(getattr(model, "model", "")) or "configured"
    return settings


async def run_tui(args: argparse.Namespace) -> int:
    from ..ui.desk import Desk
    from ..ui.term import run_terminal

    desk = Desk(_settings(args), typed_approval=False)
    await desk.open()
    try:
        return await run_terminal(desk)
    finally:
        await desk.close()


async def run_ui(args: argparse.Namespace) -> int:
    from ..core.surfaces.approval_server import _open_browser
    from ..ui.desk import Desk
    from ..ui.web import UiServer

    desk = Desk(_settings(args))
    await desk.open()
    server = None
    try:
        try:
            server = UiServer(desk, asyncio.get_running_loop(), port=args.port)
        except OSError as error:
            print(f"error: port {args.port} cannot be used ({error.strerror})", file=sys.stderr)
            return USAGE_ERROR
        # The address holds a one-time code, so it goes to the person's browser and nowhere else (§22.3.4).
        if not await asyncio.to_thread(_open_browser, server.link(), interval=0.0):
            print("error: Hydra could not open your browser, and the address goes nowhere else, because any "
                  "program that reads this terminal could then approve. Run `hydra tui` here, or `hydra ui` "
                  "where a browser can open.", file=sys.stderr)
            return USAGE_ERROR
        print(f"Hydra is open in your web browser (port {server.port}, this machine only). "
              "Press Enter for a new window, Ctrl-C to stop.", flush=True)
        await _reopen_on_enter(server, _open_browser)
        return 0
    finally:
        if server is not None:
            await asyncio.to_thread(server.close)
        await desk.close()


async def _reopen_on_enter(server: Any, open_browser: Any) -> None:
    """Until Ctrl-C: Enter opens another window (a program pressing it only shows the person the page)."""

    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str] = asyncio.Queue()
    reading = False
    with contextlib.suppress(NotImplementedError, OSError, ValueError):
        if sys.stdin is not None and sys.stdin.isatty():
            loop.add_reader(sys.stdin.fileno(), lambda: lines.put_nowait(sys.stdin.readline()))
            reading = True
    try:
        while True:
            if not await lines.get():  # input closed: keep serving
                if reading:
                    loop.remove_reader(sys.stdin.fileno())
                    reading = False
                continue
            await asyncio.to_thread(open_browser, server.link(), interval=0.0)
    finally:
        if reading:
            loop.remove_reader(sys.stdin.fileno())
