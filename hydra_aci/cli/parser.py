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
        description="Compile and expose web capabilities to AI agents.",
    )
    parser.add_argument("--version", action="version", version=f"hydra-aci {__version__}")
    subcommands = parser.add_subparsers(dest="command")

    collect.add_arguments(subcommands.add_parser(
        "collect", help="Collect every record of a kind from a site, typed and sourced."))
    subcommands.add_parser("doctor", help="Check local package and MCP readiness.")
    subcommands.add_parser("setup", help="Configure detected agent harnesses.")
    subcommands.add_parser("connect", help="Open the advanced harness configuration CLI.")

    compile_parser = subcommands.add_parser(
        "compile",
        help="Compile a URL into canonical web capabilities.",
    )
    compile_parser.add_argument("target")
    compile_parser.add_argument("--goal")

    execute_parser = subcommands.add_parser(
        "execute",
        help="Execute a goal through Hydra's structured-first runtime.",
    )
    execute_parser.add_argument("target")
    execute_parser.add_argument("--goal", required=True)
    execute_parser.add_argument(
        "--yes", "--autonomous", dest="autonomous", action="store_true",
        help="Auto-approve financial/destructive confirmations (unattended). MFA still needs a human.",
    )

    mount_parser = subcommands.add_parser(
        "mount",
        help=(
            "Mount a URL as a session and expose its capability catalog. NOTE: "
            "the printed session_id is for inspection only and cannot be reused "
            "by a later 'hydra' invocation (sessions are process-local); use "
            "'hydra call <url> <tool>' / 'hydra tools <url>' for one-shot use."
        ),
    )
    mount_parser.add_argument("target")
    mount_parser.add_argument("--goal")
    mount_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

    # DATA AND SESSION VERBS -- parity with the SDK and MCP. Measured before
    # this: scrape/extract/crawl/map/diff/navigate/probe existed on the SDK and
    # were unreachable from the CLI, so which capabilities Hydra appeared to
    # have depended on how you opened it.
    scrape_parser = subcommands.add_parser(
        "scrape", help="Fetch one URL as structured content (markdown/links/metadata)."
    )
    scrape_parser.add_argument("target", help="URL to scrape.")
    scrape_parser.add_argument(
        "--format", dest="formats", action="append",
        help="Repeatable: markdown, prose, links, metadata, html.",
    )
    scrape_parser.add_argument("--authenticated", action="store_true")

    extract_parser = subcommands.add_parser(
        "extract", help="Extract typed fields from one URL against a JSON schema."
    )
    extract_parser.add_argument("target", help="URL to extract from.")
    extract_parser.add_argument(
        "--schema", required=True,
        help="JSON schema, or @path/to/schema.json to read from a file.",
    )
    extract_parser.add_argument("--prompt", help="Extra instruction for the extractor.")
    extract_parser.add_argument("--authenticated", action="store_true")

    crawl_parser = subcommands.add_parser(
        "crawl", help="Follow links under a root URL and return their content."
    )
    crawl_parser.add_argument("target", help="Root URL to crawl.")
    crawl_parser.add_argument("--limit", type=int, default=20)
    crawl_parser.add_argument("--max-depth", type=int, default=2, dest="max_depth")
    crawl_parser.add_argument(
        "--any-domain", action="store_true",
        help="Follow off-site links too (default: same domain only).",
    )

    map_parser = subcommands.add_parser(
        "map", help="Enumerate the URLs reachable under a root URL."
    )
    map_parser.add_argument("target", help="Root URL to map.")
    map_parser.add_argument("--limit", type=int, default=200)
    map_parser.add_argument("--any-domain", action="store_true")

    diff_parser = subcommands.add_parser(
        "diff", help="Compare a URL against its last recorded snapshot."
    )
    diff_parser.add_argument("target", help="URL to diff.")

    # C-ARCHIVE: the permanent content archive's verbs. A capability only the
    # SDK can reach is a capability most callers do not have -- diff/scrape
    # were SDK-only once, and a CLI user reasonably concluded Hydra could not
    # do them.
    archive_parser = subcommands.add_parser(
        "archive", help="Capture a URL into the permanent local content archive."
    )
    archive_parser.add_argument("target", help="URL to archive.")
    archive_parser.add_argument(
        "--pin", action="store_true", help="Exempt this version from eviction."
    )

    pin_parser = subcommands.add_parser(
        "pin", help="Exempt an archived version from eviction (or release it)."
    )
    pin_parser.add_argument("target", help="URL whose archived version to pin.")
    pin_parser.add_argument(
        "--hash", dest="content_hash", default=None,
        help="Version hash to pin; defaults to the newest archived version.",
    )
    pin_parser.add_argument(
        "--unpin", action="store_true", help="Release the pin instead of setting it."
    )

    changelog_parser = subcommands.add_parser(
        "changelog", help="Every recorded change to an archived URL, oldest first."
    )
    changelog_parser.add_argument("target", help="URL to report on.")
    changelog_parser.add_argument("--limit", type=int, default=None)

    recall_parser = subcommands.add_parser(
        "recall", help="What an archived URL said at a past moment (point-in-time)."
    )
    recall_parser.add_argument("target", help="URL to recall.")
    recall_parser.add_argument("at", help="ISO-8601 timestamp or epoch seconds.")

    compare_parser = subcommands.add_parser(
        "compare", help="Diff two URLs against each other, directly."
    )
    compare_parser.add_argument("target", help="First URL.")
    compare_parser.add_argument("other", help="Second URL.")

    watch_parser = subcommands.add_parser(
        "watch", help="Rerun a goal or collection on a schedule (--every), or check a LIST of URLs for changes."
    )
    watch.add_arguments(watch_parser)
    watch_parser.add_argument("--max-urls", type=int, default=20)
    watch_parser.add_argument("--concurrency", type=int, default=4)

    wayback_parser = subcommands.add_parser(
        "wayback",
        help="Read a URL from the Wayback Machine; with two timestamps, diff them.",
    )
    wayback_parser.add_argument("target", help="URL as it was archived.")
    wayback_parser.add_argument("timestamp", help="Wayback timestamp, e.g. 20200101.")
    wayback_parser.add_argument(
        "second_timestamp", nargs="?", default=None,
        help="A second timestamp: compare the two captures instead of resolving one.",
    )

    probe_parser = subcommands.add_parser(
        "probe", help="Investigate a URL's capability surface without committing to a goal."
    )
    probe_parser.add_argument("target", help="URL to probe.")
    probe_parser.add_argument("--goal")

    navigate_parser = subcommands.add_parser(
        "navigate", help="Mount a URL and navigate the session to another URL (one-shot)."
    )
    navigate_parser.add_argument("target", help="URL to mount.")
    navigate_parser.add_argument("url", help="URL to navigate the mounted session to.")
    navigate_parser.add_argument("--goal")

    tools_parser = subcommands.add_parser(
        "tools",
        help="Mount a URL and list/search its tools in one step.",
    )
    tools_subcommands = tools_parser.add_subparsers(dest="tools_command")

    tools_list_parser = tools_subcommands.add_parser(
        "list", help="Mount a URL and list its tools (one-shot; warm cache makes repeats fast)."
    )
    tools_list_parser.add_argument("target", help="URL to mount and list tools for.")
    tools_list_parser.add_argument("--goal")
    tools_list_parser.add_argument(
        "--jsonl", action="store_true", help="Emit one JSON object per tool."
    )

    tools_search_parser = tools_subcommands.add_parser(
        "search", help="Mount a URL and search its tools by goal/keyword (one-shot)."
    )
    tools_search_parser.add_argument("target", help="URL to mount and search tools for.")
    tools_search_parser.add_argument("query")
    tools_search_parser.add_argument("--goal")
    tools_search_parser.add_argument(
        "--jsonl", action="store_true", help="Emit one JSON object per matching tool."
    )

    call_parser = subcommands.add_parser(
        "call", help="Mount a URL and call one of its tools in a single step (one-shot)."
    )
    call_parser.add_argument("target", help="URL to mount before calling the tool.")
    call_parser.add_argument("tool")
    call_parser.add_argument("--goal", help="Optional goal hint for the mount step.")
    call_parser.add_argument(
        "--arguments", default="{}", help="JSON object of tool arguments (default: {})."
    )
    call_parser.add_argument(
        "--yes", "--autonomous", dest="autonomous", action="store_true",
        help="Auto-approve financial/destructive confirmations (unattended). MFA still needs a human.",
    )
    call_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

    refresh_parser = subcommands.add_parser(
        "refresh", help="Mount a URL and refresh its capability catalog (one-shot)."
    )
    refresh_parser.add_argument("target", help="URL to mount and refresh.")
    refresh_parser.add_argument("--goal")
    refresh_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

    inspect_parser = subcommands.add_parser(
        "inspect", help="Inspect a mounted session's redacted state."
    )
    inspect_parser.add_argument("session_id")
    inspect_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

    close_parser = subcommands.add_parser(
        "close", help="Close a mounted session and release its resources."
    )
    close_parser.add_argument("session_id")
    close_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

    run_parser = subcommands.add_parser(
        "run",
        help="Run a goal end-to-end against a URL (mount + plan + execute + verify).",
        usage='hydra run "<goal>" [url] [options]   (or: hydra run [url] --goal "<goal>")',
    )
    # `hydra run "<goal>" [url]`: the goal is the first word, the URL optional.
    # The older `hydra run <url> --goal "<goal>"` still parses identically, so
    # `--goal` is no longer required but the run itself is still refused without
    # a goal (see `_resolve_run_arguments`). Both spellings resolve through one
    # function, re-run whenever either half lands, so `--goal` may come before or
    # after the positionals.
    run_parser.set_defaults(goal=None, target=None, _run_positional=[], _run_goal_flag=None)
    run_parser.add_argument(
        "_run_positional", nargs="*", metavar="goal_or_url", action=_RunPositional,
        help='"<goal>" then an optional url; or just the url when --goal is given.',
    )
    run_parser.add_argument("--goal", dest="_run_goal_flag", action=_RunGoalFlag, metavar="GOAL")
    run_parser.add_argument("--max-steps", type=int, default=10, dest="max_steps")
    run_parser.add_argument(
        "--wall-budget", type=float, default=None, dest="wall_budget", metavar="SECONDS",
        help="Stop the agent loop after this many seconds, keeping partial progress "
             "(sdk.run's wall_budget_seconds). Unbounded when omitted.",
    )
    run_parser.add_argument(
        "--yes", "--autonomous", dest="autonomous", action="store_true",
        help="Auto-approve financial/destructive confirmations (unattended). MFA still needs a human.",
    )
    run_parser.add_argument(
        "--json", action="store_true",
        help="Emit a single JSON object (also the default whenever stdout is not a terminal). "
             "On a terminal without --json, `hydra run` shows a live panel if `rich` is "
             "installed (pip install \"hydra-aci[tui]\").",
    )
    run_parser.add_argument(
        "--no-llm-prompt", action="store_true",
        help="Never prompt interactively for an LLM key (CI/headless); rely on an env var or keychain entry only.",
    )
    core_run.add_arguments(run_parser)
    core_run.add_resume_arguments(subcommands.add_parser(
        "resume", help="Settle a paused run (approve in your browser, or sign in) and collect its result "
                       "(harness core)."))
    ui.add_arguments(subcommands.add_parser(
        "ui", help="Open Hydra in your web browser: goals, live runs, your approvals, watches, collections."),
        web=True)
    ui.add_arguments(subcommands.add_parser("tui", help="The same as `hydra ui`, in this terminal."), web=False)
    mcp_cli.add_arguments(subcommands.add_parser(
        "mcp", help="Serve Hydra to MCP clients (harness core), and pair or revoke their tokens."))

    install_browser_parser = subcommands.add_parser(
        "install-browser",
        help="Install Playwright and its Chromium browser runtime.",
    )
    install_browser_parser.add_argument(
        "--json", action="store_true", help="Emit a single JSON object."
    )

    serve_parser = subcommands.add_parser(
        "serve", help="Start the Hydra orchestration daemon (foreground)."
    )
    serve_parser.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="Exit cleanly after N idle seconds with no active sessions.",
    )
    serve_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

    stealth_parser = subcommands.add_parser(
        "stealth",
        help="Opt into / out of always-on stealth mode (persisted operator setting).",
    )
    stealth_parser.add_argument(
        "mode",
        nargs="?",
        default="status",
        choices=["on", "off", "status"],
        help="on = enable always-on stealth; off = disable; status = show current (default).",
    )
    stealth_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

    identity_parser = subcommands.add_parser(
        "identity",
        help="Show Hydra's Web Bot Auth identity: keyid, the JWKS to host, the signed "
             "key directory, and the registration steps (off until HYDRA_SIGNATURE_AGENT is set).",
    )
    identity_parser.add_argument(
        "--ttl", type=int, default=86400, metavar="SECONDS",
        help="Lifetime of the printed directory signature (default 86400, the drafts' ceiling). "
             "A statically hosted directory must be regenerated before it expires; a tiny "
             "dynamic endpoint can sign each response instead.",
    )
    identity_parser.add_argument("--json", action="store_true", help="Emit a single JSON object.")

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
    positional is the goal and the second (optional) the url. Idempotent, so the
    two actions above can each call it as their half arrives in any order.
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
        parser.error('too many positionals: expected "<goal>" [url]')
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
        parser.error('a goal is required: hydra run "<goal>" [url]  (or --goal "<goal>")')
