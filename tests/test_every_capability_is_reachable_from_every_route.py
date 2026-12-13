"""A user who picks CLI or MCP must not get a smaller Hydra than the SDK.

Hydra is offered through three routes -- the Python SDK, the `hydra` CLI, and the
MCP server (which is what the Claude Code plugin and the Codex harness config
both speak). MEASURED, they did not agree:

    SDK  29 public verbs
    CLI  15 subcommands
    MCP  16 tools

    execute .................. SDK yes, CLI yes, MCP NO
    scrape, extract .......... SDK yes, CLI NO,  MCP NO
    crawl, map, diff ......... SDK yes, CLI NO,  MCP NO
    replay, durable_run_status SDK yes, CLI NO,  MCP NO
    probe .................... SDK yes, CLI NO,  MCP yes

So a Claude Code user could not run `execute`, and neither a CLI nor an MCP user
could reach the data verbs at all. Whether a capability exists depended on how
you happened to open the product, which is the kind of gap nobody reports as a
bug -- they just conclude Hydra cannot do it.

This test pins the CAPABILITY SURFACE: the verbs a user invokes to do web work.
Lifecycle (`start`/`stop`), codegen helpers (`export_*`), and schema plumbing are
deliberately excluded -- they are not capabilities a person asks for.

When a new SDK capability is added, this test fails until it is reachable from
all three routes. That is the point: parity is a property to maintain, not a
migration to finish once.
"""
from __future__ import annotations

import pytest

#: Verbs a user invokes to DO something on the web. Anything here must be
#: reachable from all three routes.
CAPABILITY_SURFACE = {
    "run",           # goal -> answer, end to end
    "execute",       # structured-first goal runtime
    "mount",         # open a site as a session
    "compile",       # url -> canonical capabilities
    "refresh",       # rebuild a session's catalog
    "call_tool",     # invoke one compiled tool
    "probe",         # investigate a site's surface
    "navigate",      # move a session to a url
    "scrape",        # page -> structured content
    "extract",       # page -> typed fields
    "crawl",         # follow links under a root
    "map",           # enumerate a site's urls
    "diff",          # compare two fetches
    "archive_page",  # capture a page into the permanent archive
    "pin_version",   # protect one archived version from eviction
    "changelog",     # every recorded change to an archived page
    "recall",        # what a page said at a past moment
    "compare_pages", # diff two urls against each other
    "watch_pages",   # check a list of urls for changes
    "wayback_snapshot",  # read a page as the Wayback Machine has it
    "wayback_compare",   # diff two Wayback captures of one page
    "resume",        # continue a run paused for a human
    "approve_tool",  # approve a gated side effect
    "close_session",
}

#: Excluded, with reasons -- recorded so the exclusions stay arguable rather
#: than silent.
NOT_CAPABILITIES = {
    "start": "lifecycle",
    "stop": "lifecycle",
    # O4: the bounded await on the async half of MCP discovery. It is lifecycle
    # like start()/stop() -- it acquires no data and reaches no site; the
    # capability it feeds (upstream MCP apps) is reached through mount()/
    # call_tool() once a server has been trusted. Nothing a route must expose.
    "mcp_registry_ready": "lifecycle",
    "export_to_langchain": "codegen helper",
    "export_to_pydantic": "codegen helper",
    "export_dynamic_tools": "codegen helper",
    "refresh_schemas": "internal schema plumbing",
    "authorize": "has its own entry point (hydra-authorize)",
    "authorization_status": "has its own entry point",
    "replay": "debug/forensics, not a user capability",
    "durable_run_status": "debug/forensics",
    "agentql_query": "vendor-specific query dialect",
    "dom_rag_query": "vendor-specific query dialect",
    "annotate_and_screenshot": "internal vision helper",
}


def _sdk_verbs() -> set:
    from hydra_aci.sdk import HydraSDK

    return {
        name for name in dir(HydraSDK)
        if not name.startswith("_") and callable(getattr(HydraSDK, name))
    }


def _cli_commands() -> set:
    import argparse

    from hydra_aci.cli.parser import build_parser

    parser = build_parser()
    found = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            found |= set(action.choices)
    return found


def _mcp_tool_names() -> set:
    """The static tools an MCP client sees before any site is mounted.

    Instantiates the engine and asks it, rather than regexing the source. An
    earlier version of this helper scraped `"name": "..."` out of
    `static_tools`, missed `hydra_execute` (declared in a form the pattern did
    not match), and reported a capability gap that did not exist -- which led to
    "fixing" a working handler and breaking seven tests. Ask the object.
    """
    from hydra_aci.mcp_engine import RealtimeMCPEngine

    engine = RealtimeMCPEngine()
    return {
        str(tool.get("name"))
        for tool in engine.static_tools()
        if isinstance(tool, dict) and tool.get("name")
    }


def test_the_surface_is_a_subset_of_the_sdk():
    """The list must describe real verbs, not aspirations."""
    missing = CAPABILITY_SURFACE - _sdk_verbs()
    assert not missing, f"capability surface names verbs the SDK lacks: {sorted(missing)}"


def test_every_sdk_verb_is_classified():
    """A new SDK verb must be deliberately placed as a capability or not -- an
    unclassified verb is how a route silently falls behind."""
    unclassified = _sdk_verbs() - CAPABILITY_SURFACE - set(NOT_CAPABILITIES)
    assert not unclassified, (
        f"new SDK verb(s) {sorted(unclassified)} are neither in the capability "
        "surface nor explicitly excluded -- classify them"
    )


@pytest.mark.parametrize("verb", sorted(CAPABILITY_SURFACE))
def test_the_cli_reaches_every_capability(verb):
    commands = _cli_commands()
    aliases = {
        "call_tool": {"call"},
        "close_session": {"close"},
        # Approval and resume are not separate CLI verbs: `run`/`execute`
        # prompt for the decision inline and call sdk.resume themselves
        # (commands.py `_resolve_pending`). That is better CLI UX than making a
        # user copy a resume_id between invocations, so it counts as reachable.
        "approve_tool": {"approve", "run", "execute"},
        "resume": {"resume", "run", "execute"},
        "archive_page": {"archive"},
        "pin_version": {"pin"},
        "compare_pages": {"compare"},
        "watch_pages": {"watch"},
        # One CLI verb covers both halves: `hydra wayback URL TS` resolves a
        # capture, `hydra wayback URL TS TS2` compares two.
        "wayback_snapshot": {"wayback"},
        "wayback_compare": {"wayback"},
    }
    accepted = {verb} | aliases.get(verb, set())
    assert accepted & commands, (
        f"`hydra {verb}` has no CLI route (looked for {sorted(accepted)}); a CLI "
        f"user cannot use this capability at all"
    )


@pytest.mark.parametrize("verb", sorted(CAPABILITY_SURFACE))
def test_mcp_reaches_every_capability(verb):
    names = _mcp_tool_names()
    accepted = {verb, f"hydra_{verb}"}
    aliases = {
        "call_tool": {"hydra_call_tool"},
        "close_session": {"hydra_close_session", "hydra_close_preview"},
        "approve_tool": {"hydra_approve"},
        "resume": {"hydra_approve"},              # approve carries the resume_id
        "probe": {"hydra_probe"},
        # Both Wayback halves are one MCP tool: a second timestamp switches it
        # from "resolve a capture" to "compare two captures".
        "wayback_snapshot": {"hydra_wayback"},
        "wayback_compare": {"hydra_wayback"},
    }
    accepted |= aliases.get(verb, set())
    assert accepted & names, (
        f"MCP exposes no tool for `{verb}` (looked for {sorted(accepted)}); a "
        f"Claude Code or Codex user cannot use this capability at all"
    )


def test_every_declared_mcp_tool_is_actually_dispatchable():
    """A DECLARED tool that nothing dispatches is worse than a missing one.

    This test caught itself: the six data-verb declarations were added while a
    heredoc silently failed to add their handlers, and the name-based checks
    above went green on tools no client could have called. Declaring a capability
    you cannot perform is the precise shape of the false green this whole file
    exists to prevent.

    `hydra_open_preview` / `hydra_close_preview` are dispatched inside a nested
    lease block rather than the flat chain, so they are matched loosely.
    """
    import inspect
    import re

    from hydra_aci.mcp_engine import RealtimeMCPEngine

    declared = _mcp_tool_names()
    whole = inspect.getsource(RealtimeMCPEngine)

    # Dispatch takes two shapes: `tool_name == "x"` and `tool_name in {"a","b"}`.
    # Matching only the first reported hydra_preview_status as undispatched when
    # it is handled by the set form -- a false positive in this very test.
    dispatched = set(re.findall(r'tool_name == "([a-zA-Z_]\w*)"', whole))
    for group in re.findall(r"tool_name in \{([^}]*)\}", whole):
        dispatched |= set(re.findall(r'"([a-zA-Z_]\w*)"', group))

    # `navigate` is the session-establishing tool and is handled before the
    # named chain; exclude it rather than weaken the check for everything else.
    undispatched = declared - dispatched - {"navigate"}
    assert not undispatched, (
        f"MCP declares {sorted(undispatched)} but nothing dispatches them -- a "
        f"client would see the tool, call it, and get nothing"
    )
