"""``hydra watch "<goal or collection>" <url> --every 1h``: rerun it on a schedule and print what changed."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .core_run import USAGE_ERROR, _kept_sessions


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("targets", nargs="*", help='With --every: "<goal>" <url> (with --collect, what to '
                        "collect). Without: URLs to check once. Nothing: keep running every stored watch.")
    parser.add_argument("--every", metavar="INTERVAL", help="90s, 15m, 1h or 2d.")
    parser.add_argument("--once", action="store_true", help="Run it now once and exit.")
    parser.add_argument("--collect", action="store_true", help="Watch a collection of records, not a goal.")
    parser.add_argument("--list", action="store_true", help="List the watches and their last result.")
    parser.add_argument("--remove", metavar="ID", help="Remove a watch and its results.")
    parser.add_argument("--json", action="store_true", help="Print each result as JSON.")
    parser.add_argument("--store", metavar="PATH", help="The store file (default: your data folder).")
    parser.add_argument("--scripted-plan", metavar="FILE", help="A hand-written plan instead of a model.")
    parser.add_argument("--allow-private", action="append", default=[], metavar="CIDR")


def scheduled(args: argparse.Namespace) -> bool:
    """Whether these arguments mean a scheduled watch rather than one check of a list of URLs."""

    return bool(args.every or args.once or args.list or args.remove or not args.targets)


def _human(run: dict[str, Any]) -> str:
    lines = [f"{run['watch']} at {run['at']}: {run['status']}, {run['model_calls']} model calls"]
    if run["gap"]:
        lines.append(f"  gap: {run['gap']['missed_runs']} runs missed from {run['gap']['from']} to {run['gap']['to']}")
    if run["detail"]:
        lines.append(f"  {run['detail']}")
    if run["first"] and run["values"]:
        lines.append(f"  first result: {len(run['values'])} values stored")
    elif run["changes"] is not None and not any(run["changes"].values()):
        lines.append("  nothing changed")
    for kind, entries in (run["changes"] or {}).items():
        for entry in entries:
            was = f" (was {entry['was']!r})" if "was" in entry else ""
            lines.append(f"  {kind}: {entry['name']} = {entry['value']!r}{was}  from {entry['source']}")
    return "\n".join(lines)


async def run_watch_command(args: argparse.Namespace) -> int:
    from ..core import api, watch
    from ..core.store.clock import SystemClock
    from ..core.store.sqlite import SqliteStore, default_store_path

    path, clock = args.store or default_store_path(), SystemClock()

    def show(run: dict[str, Any]) -> None:
        print(json.dumps(run, ensure_ascii=False) if args.json else _human(run), flush=True)

    async with SqliteStore(path) as store:
        if args.list:
            print(json.dumps(await watch.listing(store), ensure_ascii=False, indent=1))
            return 0
        if args.remove:
            found = await watch.remove(store, args.remove)
            print(f"removed {args.remove}" if found else f"there is no watch {args.remove}")
            return 0 if found else USAGE_ERROR
        only = None
        if args.targets:
            if len(args.targets) != 2 or not args.every:
                print("error: hydra watch \"<goal>\" <url> --every <interval>", file=sys.stderr)
                return USAGE_ERROR
            try:
                only = (await watch.add(store, clock.now(), args.targets[0], args.targets[1], args.every, collection=args.collect,
                                        allow_private=args.allow_private))["id"]
            except ValueError as error:
                print(f"error: {error}", file=sys.stderr)
                return USAGE_ERROR
        elif args.once or not await watch.listing(store):
            print("error: hydra watch \"<goal>\" <url> --every <interval>", file=sys.stderr)
            return USAGE_ERROR
        if args.scripted_plan:
            from pathlib import Path

            model = api.scripted_model(Path(args.scripted_plan).read_text(encoding="utf-8"))
        else:  # a replayed routine and most collections call none
            model = api.model_from_env() or api.scripted_model("")
        sessions = _kept_sessions(str(path))
        if args.once:
            assert only is not None
            run = await watch.run_watch(store, only, model=model, clock=clock, sessions=sessions)
            assert run is not None
            show(run)
            return 0 if run["status"] in ("verified", "complete") else 10
        await watch.run_due(store, model=model, clock=clock, report=show, only=only, sessions=sessions)
    return 0
