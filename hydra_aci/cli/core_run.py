"""``hydra run "<goal>" <url> --core`` and ``hydra resume``: the harness core behind the command line (§22.2).

A write that pauses prints its card at the terminal and waits for the person's
yes on the approval page Hydra opens in their browser; a sign-in or a human check
opens the site itself in a window. Nothing typed at the terminal approves, since
a program can type there. With ``--no-input``, or without a terminal, the run exits
with the pause id, which ``hydra resume`` settles later.

Why behind a flag for now: plain ``hydra run`` still drives the first Hydra until
the compatibility server carries its behaviour (tasks.md, task 6).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

#: §22.2.2: every status has its own exit code, so a script can branch without parsing text.
EXIT_CODES = {"verified": 0, "failed": 1, "partial": 10, "unsure": 11, "needs_clarification": 12,
              "needs_confirmation": 13, "needs_auth": 14, "blocked": 15}
USAGE_ERROR = 2


def add_arguments(run_parser: argparse.ArgumentParser) -> None:
    group = run_parser.add_argument_group("harness core")
    group.add_argument("--core", action="store_true",
                       help="Use the new harness core: plan once, typed commands, evidence for every value.")
    group.add_argument("--scripted-plan", metavar="FILE",
                       help="With --core: run this hand-written plan instead of a model (wiring checks only).")
    group.add_argument("--allow-private", action="append", default=[], metavar="CIDR",
                       help="With --core: open a private network (the literal loopback address you type as the url "
                            "is opened already).")
    group.add_argument("--my-browser", metavar="URL",
                       help="With --core: work in a tab of your own running Chrome or Edge, with your sign-ins, at "
                            "its debugging address (http://127.0.0.1:9222).")
    group.add_argument("--store", metavar="PATH", help="With --core: the store file (default: your data folder).")
    group.add_argument("--no-input", action="store_true",
                       help="With --core: never wait for you; exit needs-confirmation or needs-auth with the pause id.")
    _approvals_argument(group)


def _approvals_argument(parser: Any) -> None:
    parser.add_argument("--approvals", choices=("payments", "all"), default="payments",
                        help="Which changes ask you: payments (default; and a command's first use) or all.")


def add_resume_arguments(resume_parser: argparse.ArgumentParser) -> None:
    """``hydra resume`` takes no answer: it shows the card, and the person answers on their browser."""

    resume_parser.add_argument("pause_id", help="The pause id a stopped run printed.")
    resume_parser.add_argument("--store", metavar="PATH", help="The store file the run used.")
    resume_parser.add_argument("--my-browser", metavar="URL", help="The debugging address the run used.")
    resume_parser.add_argument("--scripted-plan", metavar="FILE",
                               help="The hand-written plan the run used (wiring checks only).")
    resume_parser.add_argument("--allow-private", action="append", default=[], metavar="CIDR")
    resume_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")
    _approvals_argument(resume_parser)


def _addresses(goal: str) -> list[str]:
    return [url.rstrip(".,;:!?") for url in re.findall(r"https?://[^\s<>()\[\]'\"]+", goal)]


def _clock_time(value: datetime | None, day: date | None = None) -> str:
    """``value`` in the person's zone, named (§21 D13, PLT-126); with its date when it is not on ``day``."""

    if value is None:
        return "?"
    local = value.astimezone()
    return local.strftime("%H:%M:%S %Z" if day is None or local.date() == day else "%Y-%m-%d %H:%M:%S %Z")


def _human(report: dict[str, Any]) -> str:
    lines = [report["status"].replace("_", " ").capitalize()]
    answer = report["answer"]
    if answer and answer["text"]:
        lines.append(answer["text"])
    for value in (answer or {}).get("values", []):
        fresh = f"fresh until {value['fresh_until_local']}" if value["fresh_until"] else value["freshness"]
        lines.append(f"  {value['name']} = {value['value']!r}  ({value['site']}, read {value['read_at_local']}, "
                     f"{fresh}, evidence {value['evidence']})")
    for cause in report["causes"]:
        lines.append(f"  {cause['kind']}: {cause['detail']}")
    for pause in report["pauses"]:
        lines.append(pause["card"])
        lines.append(f"Waiting for you. At your own computer, run: {pause['resume']}")
    cost = report["cost"]
    phases = ", ".join(f"{k} {v:.1f}" for k, v in report["seconds"].items() if k != "total")
    lines.append(f"{cost['model_calls']} model call{'s' if cost['model_calls'] != 1 else ''}, "
                 f"{cost['input_tokens']}+{cost['output_tokens']} tokens, {report['requests']} requests, "
                 f"{report['seconds'].get('total', 0):.1f} s ({phases})")
    return "\n".join(lines)


async def _report(hydra: Any, result: Any, store: str | None = None) -> dict[str, Any]:
    from ..core.surfaces.terminal import card_text

    waiting = [] if result.status.value not in ("needs_confirmation", "needs_clarification",
                                                "needs_auth") else result.pauses
    at = f" --store {shlex.quote(store)}" if store else ""
    values = []
    for value in result.answer.values if result.answer else ():
        record = await hydra.store.get_evidence(value.evidence)
        url = record.source.url if record and record.source.url else None
        data = value.model_dump(mode="json", by_alias=True)
        values.append({
            "name": value.name, "value": data["value"], "class": data["class"], "read_at": data["read_at"],
            "read_at_local": _clock_time(value.read_at), "freshness": data["status"],
            "fresh_until": data["fresh_until"], "evidence": value.evidence, "url": url,
            "fresh_until_local": _clock_time(value.fresh_until, value.read_at.astimezone().date())
            if value.fresh_until else None,
            "site": urlsplit(url).netloc if url else "?"})
    return {
        "status": result.status.value,
        "answer": {"text": result.answer.text, "values": values} if result.answer else None,
        "causes": [c.model_dump(mode="json", exclude_none=True) for c in result.causes],
        "cost": result.cost.model_dump(mode="json"),
        "pauses": [{"id": record.id, "card": card_text(record), "resume": f"hydra resume {record.id}{at}"}
                   for record in waiting],
        "requests": hydra.timings.requests,
        "seconds": {k: round(v, 2) for k, v in hydra.timings.seconds.items()},
    }


def _model(args: argparse.Namespace) -> Any:
    from ..core import api

    scripted = args.scripted_plan or os.environ.get("HYDRA_SCRIPTED_PLAN")
    if scripted:
        print("model: scripted (a hand-written plan; this checks the wiring, not a model)", file=sys.stderr)
        return api.scripted_model(Path(scripted).read_text(encoding="utf-8"))
    model = api.model_from_env()
    if model is None:
        print("error: set HYDRA_LLM_BASE_URL and HYDRA_LLM_API_KEY, or pass --scripted-plan FILE", file=sys.stderr)
    return model


def _allow(addresses: list[str | None], private: list[str]) -> Any:
    """What the person typed themselves (the url and addresses in their goal), plus ``--allow-private``."""

    from ..core import api
    from ..core.net.addresses import AllowList

    opened = [api.named_private_destination(url) for url in addresses]
    opened += [AllowList.of(*private)] if private else []
    allow = AllowList()
    for more in opened:
        allow = AllowList(hosts=allow.hosts | more.hosts, endpoints=allow.endpoints | more.endpoints,
                          networks=allow.networks + more.networks)
    return allow


def _kept_sessions(store: str | None) -> Any:
    """The person's sign-ins, kept beside their store so the next run has them."""

    from ..core.access.signin import SignIns
    from ..core.safety.vault import Vault
    from ..core.store.sqlite import default_store_path

    return SignIns(Vault.open((Path(store) if store else default_store_path()).with_name("vault.json")))


def _person(args: argparse.Namespace, sessions: Any, allow: Any, start_url: str | None) -> Any:
    """The person at this terminal; their sign-ins happen in a window on the site, or in their own browser."""

    from ..core.surfaces.signin_window import SignInWindow
    from ..core.surfaces.terminal import TerminalPerson

    theirs = bool(args.my_browser)
    window = None if theirs else SignInWindow(sessions, allow=allow, start_url=start_url)
    return TerminalPerson(no_input=getattr(args, "no_input", False), window=window, own_browser=theirs)


async def _drive(args: argparse.Namespace, model: Any, allow: Any, person: Any,
                 call: Callable[[Any], Awaitable[Any]], sessions: Any) -> int:
    from ..core import api
    from ..core.ports import EventType

    shown: list[str] = []

    def progress(event: Any) -> None:
        line = event.line if event.type is not EventType.WAIT else ""  # pacing waits are routine, not progress
        if line and shown[-1:] != [line]:
            shown.append(line)
            print(f"· {line}", file=sys.stderr, flush=True)
    try:
        async with api.Hydra(model, store_path=args.store, allow=allow, person=person,
                             on_event=None if args.json else progress, sessions=sessions,
                             person_browser=args.my_browser, approvals=args.approvals) as hydra:
            result = await call(hydra)
            report = await _report(hydra, result, args.store)
    finally:
        person.close()
    print(json.dumps(report, ensure_ascii=False) if args.json else _human(report))
    return EXIT_CODES.get(result.status.value, 1)


def _bad_browser(args: argparse.Namespace) -> bool:
    if not args.my_browser:
        return False
    from ..core.page.attached import debugging_endpoint

    try:
        debugging_endpoint(args.my_browser)
    except (ImportError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return True
    return False


async def run_core(args: argparse.Namespace) -> int:
    if _bad_browser(args):
        return USAGE_ERROR
    model = _model(args)
    if model is None:
        return USAGE_ERROR
    if not args.target:
        print("error: --core needs the site's url for now (hydra run \"<goal>\" <url> --core)", file=sys.stderr)
        return USAGE_ERROR
    allow = _allow([args.target, *_addresses(args.goal)], args.allow_private)
    sessions = _kept_sessions(args.store)
    return await _drive(args, model, allow, _person(args, sessions, allow, args.target),
                        lambda hydra: hydra.run(args.goal, args.target), sessions)


async def resume_core(args: argparse.Namespace) -> int:
    if _bad_browser(args):
        return USAGE_ERROR
    from ..core import api
    from ..core.surfaces.terminal import TerminalPerson

    found = await api.paused(args.pause_id, store_path=args.store)
    if found is None:
        print(f"error: there is no pause {args.pause_id} in this store", file=sys.stderr)
        return USAGE_ERROR
    record, target = found
    model = _model(args)
    if model is None:
        return USAGE_ERROR
    from ..core.store.sqlite import SqliteStore

    async with SqliteStore(args.store) as store:
        task = await store.get_task(record.task)
    named: list[str] = []
    if record.card.asked_by.outside:  # the server's mode is not stored, so a caller's run asks for every change
        args.approvals = "all"
    if record.card.asked_by.outside:  # a caller's run goes on without your sign-ins, whoever finishes it (§20.5.6)
        from ..core.access.signin import SignIns
        from ..core.safety.vault import Vault

        sessions = SignIns(Vault())
        print(f"{record.card.asked_by.caller!r} asked, not you. Their request: {task.goal if task else '?'!r}",
              file=sys.stderr)
    else:
        sessions = _kept_sessions(args.store)
        if task is not None:  # a caller's words open nothing private; yours do
            named = _addresses(task.goal)
    allow = _allow([target, *named], args.allow_private)
    person = TerminalPerson() if record.card.asked_by.outside else _person(args, sessions, allow, target)
    return await _drive(args, model, allow, person, lambda hydra: hydra.resume(args.pause_id), sessions)
