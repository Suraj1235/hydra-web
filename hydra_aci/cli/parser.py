"""Argument parser construction for the Hydra CLI.

Kept separate from :mod:`hydra_aci.cli.commands` so the surface of every
subcommand (and its flags) can be read/reviewed in one place. Behavior for
each subcommand lives in ``commands.py``.
"""

from __future__ import annotations

import argparse
import re

from .. import __version__
from ..core.surfaces import mcp_cli
from . import collect, core_run, ui, watch


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hydra",
        description="Run web tasks with evidence for every value and your approval for what costs or deletes.",
    )
    parser.add_argument("--version", action="version", version=f"hydra-aci {__version__}")
    subcommands = parser.add_subparsers(dest="command")

    run_parser = subcommands.add_parser(
        "run",
        help="Run a goal against a website.",
        usage='hydra run "<goal>" <url> [options]   (or: hydra run <url> --goal "<goal>")',
    )
    # `hydra run "<goal>" <url>`: the goal is the first word. The older
    # `hydra run <url> --goal "<goal>"` parses identically. Both spellings resolve
    # through one function, re-run whenever either half lands, so `--goal` may
    # come before or after the positionals.
    run_parser.set_defaults(goal=None, target=None, _run_positional=[], _run_goal_flag=None)
    run_parser.add_argument(
        "_run_positional", nargs="*", metavar="goal_or_url", action=_RunPositional,
        help='"<goal>" then the url; or just the url when --goal is given.',
    )
    run_parser.add_argument("--goal", dest="_run_goal_flag", action=_RunGoalFlag, metavar="GOAL")
    run_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")
    core_run.add_arguments(run_parser)
    core_run.add_resume_arguments(subcommands.add_parser(
        "resume", help="Settle a paused run (approve in your browser, or sign in) and collect its result."))
    collect.add_arguments(subcommands.add_parser(
        "collect", help="Collect every record of a kind from a site, typed and sourced."))
    watch.add_arguments(subcommands.add_parser("watch", help="Rerun a goal or collection on a schedule."))
    ui.add_arguments(subcommands.add_parser(
        "ui", help="Open Hydra in your web browser: goals, live runs, your approvals, watches, collections."),
        web=True)
    ui.add_arguments(subcommands.add_parser("tui", help="The same as `hydra ui`, in this terminal."), web=False)
    mcp_cli.add_arguments(subcommands.add_parser(
        "mcp", help="Serve Hydra to MCP clients, and pair or revoke their tokens."))
    subcommands.add_parser("connect", help="Write Hydra's MCP server into an agent harness's config.",
                           add_help=False)
    subcommands.add_parser("setup", help="The same for several harnesses at once.", add_help=False)

    install_browser_parser = subcommands.add_parser(
        "install-browser",
        help="Install Playwright and its Chromium browser runtime.",
    )
    install_browser_parser.add_argument(
        "--json", action="store_true", help="Emit a single JSON object."
    )

    return parser


class _RunPositional(argparse.Action):
    """The positional half of ``hydra run``; see `_resolve_run_arguments`."""

    def __call__(self, parser, namespace, values, option_string=None):
        namespace._run_positional = list(values or [])
        _resolve_run_arguments(parser, namespace)


class _RunGoalFlag(argparse.Action):
    """The ``--goal`` half of ``hydra run``; see `_resolve_run_arguments`."""

    def __call__(self, parser, namespace, values, option_string=None):
        namespace._run_goal_flag = values
        _resolve_run_arguments(parser, namespace)


#: A URL and nothing else: a scheme, then "://", then no whitespace to the end.
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://\S+$", re.IGNORECASE)


def _resolve_run_arguments(parser: argparse.ArgumentParser, namespace: argparse.Namespace) -> None:
    """Fill ``namespace.goal`` / ``namespace.target`` from whichever spelling was used.

    With ``--goal``, the one allowed positional is the url. Without it, the first
    positional is the goal and the second the url. Idempotent, so the two actions
    above can each call it as their half arrives in any order.
    """
    positional = list(getattr(namespace, "_run_positional", None) or [])
    flag = getattr(namespace, "_run_goal_flag", None)
    if flag is not None:
        if len(positional) > 1:
            parser.error("with --goal, give at most one positional: the url")
        namespace.goal = flag
        namespace.target = positional[0] if positional else None
        return
    if len(positional) > 2:
        parser.error('too many positionals: expected "<goal>" <url>')
    # A lone positional that IS a URL is where to go, not what to do: `hydra run
    # https://example.com` used to run with that URL as its goal (main refused
    # it). Only an explicit scheme marks a URL -- "example.com" may be a goal word,
    # and a goal that merely mentions a URL is still a goal.
    if len(positional) == 1 and _SCHEME_RE.match(positional[0]):
        namespace.goal = None
        namespace.target = positional[0]
        return
    namespace.goal = positional[0] if positional else None
    namespace.target = positional[1] if len(positional) > 1 else None


def require_run_goal(parser: argparse.ArgumentParser, namespace: argparse.Namespace) -> None:
    """``hydra run`` with no goal in either spelling is a usage error (exit 2)."""
    if getattr(namespace, "command", None) == "run" and not getattr(namespace, "goal", None):
        parser.error('a goal is required: hydra run "<goal>" <url>  (or --goal "<goal>")')
