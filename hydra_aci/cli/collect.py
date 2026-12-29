"""``hydra collect "<what>" <url>``: every record of a kind a site holds, as a table, JSON or CSV."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .core_run import USAGE_ERROR, _allow


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("what", help='What to collect, e.g. "books with title, price and availability".')
    parser.add_argument("url")
    parser.add_argument("--schema", metavar="FILE", help="A JSON schema naming the fields.")
    parser.add_argument("--limit", type=int, help="Stop after this many records.")
    parser.add_argument("--out", metavar="FILE", help="Write every record to FILE (.json or .csv).")
    parser.add_argument("--json", action="store_true", help="Print the whole result as JSON.")
    parser.add_argument("--store", metavar="PATH", help="The store file (default: your data folder).")
    parser.add_argument("--allow-private", action="append", default=[], metavar="CIDR")


def _summary(found: Any) -> str:
    lines = [f"{found.status.capitalize()}: {len(found.rows)} records"
             + (f" ({found.reason})" if found.reason else "")]
    for row in found.rows[:5]:
        lines.append("  " + json.dumps(row["values"], ensure_ascii=False, default=str))
    if len(found.rows) > 5:
        lines.append(f"  ... {len(found.rows) - 5} more; --out writes them all with their sources")
    if found.changes is not None:
        lines.append("Since the last run: " + ", ".join(f"{len(keys)} {kind}" for kind, keys in found.changes.items()))
    lines.append(f"{found.model_calls} model calls, {found.requests} requests, {found.reused} pages unchanged, "
                 f"{found.seconds:.1f} s, read from {found.source or 'nothing'}")
    return "\n".join(lines)


async def run_collect(args: argparse.Namespace) -> int:
    from ..core import api
    from ..core.collect import collect, to_csv, to_json
    from ..core.store.sqlite import default_store_path
    from ..core.surfaces.terminal import TerminalPerson

    if args.limit is not None and args.limit < 1:
        print("error: --limit is at least 1", file=sys.stderr)
        return USAGE_ERROR
    if args.out and not args.out.lower().endswith((".json", ".csv")):
        print("error: --out is a .json or .csv file", file=sys.stderr)
        return USAGE_ERROR
    schema = json.loads(Path(args.schema).read_text(encoding="utf-8")) if args.schema else None
    model = api.model_from_env()
    if model is None:  # fields named in the words or the schema need none
        model = api.scripted_model("")
    url = args.url if "://" in args.url else f"https://{args.url}"
    async with api.Hydra(model, store_path=args.store or default_store_path(), allow=_allow([url], args.allow_private),
                         person=TerminalPerson(no_input=True)) as hydra:
        found = await collect(hydra, args.what, url, schema=schema, limit=args.limit)
    if args.out:
        text = to_csv(found) if args.out.lower().endswith(".csv") else to_json(found)
        Path(args.out).write_text(text, encoding="utf-8")
    print(to_json(found) if args.json else _summary(found))
    return 0 if found.status == "complete" else 10
