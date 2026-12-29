"""Hydra CLI subcommand implementations.

``main()`` is the single entry point re-exported by
:mod:`hydra_aci.cli` (and wired to the ``hydra`` console script). The
``compile``/``execute``/``doctor``/``setup``/``connect`` behavior below is
byte-preserved from the original flat ``hydra_aci/cli.py`` module --
notably ``tests/runtime/test_surface_equivalence.py`` asserts the
``execute`` subcommand relays the canonical SDK payload byte-for-byte, so
its code path (``_run_runtime_command``) must not reshape results.

The session-oriented subcommands each build one ``HydraSDK()``, call
``start()``, dispatch to the matching SDK method, and always print output
through ``redact_secrets`` so no secret can leak to stdout -- then
``stop()`` the SDK in a ``finally``. ``serve`` is handled separately: it
has no session state of its own and just awaits ``hydra_aci.daemon.main``
(the existing kernel daemon, extended with an idle-timeout in this wave).

CLI session model: ``call``/``tools``/``refresh`` are **one-shot** -- each
takes a URL ``target`` and mounts + acts + implicitly closes inside a single
process (repeat invocations against the same URL are fast because the H8
archive is warm). ``mount``/``inspect``/``close`` remain ``session_id``-based
and are process-local: the ``session_id`` printed by ``mount`` is for
inspection within that process only and cannot be reused by a *separate*
``hydra`` invocation (a fresh process starts a brand-new empty kernel).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterable
import json
import pathlib
import os
from typing import Any

from ..core.surfaces.mcp_cli import run_mcp
from .collect import run_collect
from .core_run import resume_core, run_core
from .ui import run_tui, run_ui
from .watch import run_watch_command, scheduled
from .parser import build_parser, require_run_goal

_SESSION_COMMANDS = frozenset(
    {"mount", "tools", "call", "refresh", "inspect", "close", "run"}
)


#: One-shot verbs that take a URL and return data. Kept together because they
#: share the whole shape: start the SDK, call one verb, print JSON, stop.
_DATA_COMMANDS = {
    "scrape", "extract", "crawl", "map", "diff", "probe", "navigate",
    # C-ARCHIVE: the permanent-archive verbs share the same shape.
    "archive", "pin", "changelog", "recall", "compare", "watch", "wayback",
}


def _load_schema(raw: str) -> Any:
    """A schema given inline or as ``@file.json``.

    Inline JSON is convenient for one field and unusable for ten, and a shell
    mangles quotes in long JSON -- so a file is the option that actually works
    for the schemas people really write.
    """
    text = str(raw or "").strip()
    if text.startswith("@"):
        return json.loads(pathlib.Path(text[1:]).read_text(encoding="utf-8"))
    return json.loads(text)


async def _run_data_command(args: Any) -> int:
    """The SDK data/session verbs, reachable from the CLI.

    MEASURED before this existed: scrape, extract, crawl, map, diff, probe and
    navigate were SDK-only, so a CLI user could not reach them at all and would
    reasonably conclude Hydra could not do those things.
    """
    from ..sdk import HydraSDK
    from ..structured_logging import redact_secrets

    sdk = HydraSDK()
    await sdk.start()
    try:
        command = args.command
        # `crawl` returns a list of pages and `map` a list of urls, while the
        # rest return dicts -- so the binding is deliberately untyped rather
        # than inferred from whichever branch happens to come first.
        result: Any
        if command == "scrape":
            formats = tuple(getattr(args, "formats", None) or
                            ("markdown", "prose", "links", "metadata"))
            result = await sdk.scrape(
                args.target, formats=formats,
                authenticated=bool(getattr(args, "authenticated", False)),
            )
        elif command == "extract":
            result = await sdk.extract(
                args.target, _load_schema(args.schema),
                prompt=getattr(args, "prompt", None),
                authenticated=bool(getattr(args, "authenticated", False)),
            )
        elif command == "crawl":
            result = await sdk.crawl(
                args.target, limit=args.limit, max_depth=args.max_depth,
                same_domain=not bool(getattr(args, "any_domain", False)),
            )
        elif command == "map":
            result = await sdk.map(
                args.target, limit=args.limit,
                same_domain=not bool(getattr(args, "any_domain", False)),
            )
        elif command == "diff":
            result = await sdk.diff(args.target)
        elif command == "archive":
            result = await sdk.archive_page(
                args.target, pinned=bool(getattr(args, "pin", False))
            )
        elif command == "pin":
            result = sdk.pin_version(
                args.target,
                getattr(args, "content_hash", None),
                pinned=not bool(getattr(args, "unpin", False)),
            )
        elif command == "changelog":
            result = sdk.changelog(args.target, limit=getattr(args, "limit", None))
        elif command == "recall":
            result = sdk.recall(args.target, args.at)
        elif command == "compare":
            result = await sdk.compare_pages(args.target, args.other)
        elif command == "watch":
            result = await sdk.watch_pages(
                args.targets,
                max_urls=int(getattr(args, "max_urls", 20)),
                concurrency=int(getattr(args, "concurrency", 4)),
            )
        elif command == "wayback":
            second = getattr(args, "second_timestamp", None)
            result = (
                await sdk.wayback_compare(args.target, args.timestamp, second)
                if second
                else await sdk.wayback_snapshot(args.target, args.timestamp)
            )
        elif command == "probe":
            result = await sdk.probe(args.target, goal=getattr(args, "goal", None))
        else:  # navigate -- mount first, since a CLI has no session to carry
            mounted = await sdk.mount(args.target, goal=getattr(args, "goal", None))
            result = await sdk.navigate(str(mounted.get("session_id")), args.url)
        print(json.dumps(redact_secrets(result), default=str))
        return 0
    finally:
        await sdk.stop()


async def _run_runtime_command(args: argparse.Namespace) -> int:
    from ..sdk import HydraSDK
    from ..structured_logging import redact_secrets

    sdk = HydraSDK()
    await sdk.start()
    try:
        if args.command == "compile":
            result = await sdk.compile(args.target, goal=args.goal)
        else:
            result = await sdk.execute(args.target, args.goal)
            result = await _resolve_pending(sdk, result, args)
        print(json.dumps(redact_secrets(result), default=str))
        return 0
    finally:
        await sdk.stop()


def _print_json(result: Any, redact_secrets) -> None:
    print(json.dumps(redact_secrets(result), default=str))


async def _resolve_pending(sdk: Any, result: Any, args: argparse.Namespace) -> Any:
    """Drive the human-in-the-loop confirmation loop for a paused run.

    The AI runs autonomously; it only pauses for a financial/destructive
    finalization or an MFA challenge. On a TTY we prompt; with ``--yes`` we
    auto-approve (still never for MFA); otherwise we fail closed so money is
    never moved unattended without an explicit opt-in.
    """
    import sys

    autonomous = bool(getattr(args, "autonomous", False))
    while isinstance(result, dict) and result.get("status") == "pending_human":
        pending = result.get("pending_action") or {}
        kind = result.get("kind") or pending.get("kind")
        session_id = result.get("session_id") or pending.get("session_id")
        token = result.get("resume_id") or pending.get("resume_id")
        summary = pending.get("summary") or "This action needs your confirmation."

        if kind == "mfa":
            if autonomous or not sys.stdin.isatty():
                return {
                    "status": "needs_human",
                    "error": "mfa_requires_human",
                    "message": "An MFA/auth challenge needs a human; rerun in an interactive terminal.",
                    "pending_action": pending,
                }
            code = (
                input(f"{summary}\nEnter MFA code (blank if solved in the browser): ").strip()
                or None
            )
            result = await sdk.resume(session_id, approve=True, resume_id=token, mfa_code=code)
            continue

        if autonomous:
            approve = True
        elif sys.stdin.isatty():
            answer = input(f"{summary} Approve? [y/N]: ").strip().lower()
            approve = answer in ("y", "yes")
        else:
            return {
                "status": "needs_human",
                "error": "human_confirmation_required",
                "message": "A financial/destructive step needs confirmation; rerun with --yes or on a TTY.",
                "pending_action": pending,
            }
        result = await sdk.resume(session_id, approve=approve, resume_id=token)
    return result


def _parse_arguments_json(raw: str) -> dict:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--arguments must be valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--arguments must be a JSON object")
    return parsed


async def _inspect_session(sdk: Any, session_id: str) -> dict:
    """Resolve a session's redacted state.

    Prefers ``sdk.inspect_session`` when present (this is what the CLI's
    unit tests stub); falls back to the kernel's own
    ``inspect_session``/``KernelSessionInspection`` for real ``HydraSDK``
    instances, which do not expose the method directly.
    """

    inspector = getattr(sdk, "inspect_session", None)
    if inspector is None:
        kernel = getattr(sdk, "kernel", None)
        inspector = getattr(kernel, "inspect_session", None) if kernel is not None else None
    if inspector is None:
        return {"session_id": session_id, "status": "not_found"}

    raw = await inspector(session_id)
    if raw is None:
        return {"session_id": session_id, "status": "not_found"}
    if hasattr(raw, "to_dict"):
        return raw.to_dict()
    if isinstance(raw, dict):
        return raw
    return {"session_id": session_id, "status": "unknown", "detail": str(raw)}


async def _run_tools_command(sdk: Any, args: argparse.Namespace, redact_secrets) -> int:
    tools_command = getattr(args, "tools_command", None)
    if tools_command not in {"list", "search"}:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "missing_tools_subcommand",
                    "command": "tools",
                }
            )
        )
        return 1

    goal = (
        getattr(args, "goal", None)
        or (args.query if tools_command == "search" else "explore")
    )
    result = await sdk.export_dynamic_tools(args.target, goal=goal)
    capabilities = list(result.get("capabilities") or [])

    if tools_command == "search":
        query = args.query.lower()
        capabilities = [
            capability
            for capability in capabilities
            if query in json.dumps(capability, default=str).lower()
        ]

    if getattr(args, "jsonl", False):
        for capability in capabilities:
            print(json.dumps(redact_secrets(capability), default=str))
        return 0

    payload = dict(result)
    payload["capabilities"] = capabilities
    _print_json(payload, redact_secrets)
    return 0


async def _run_session_command(args: argparse.Namespace) -> int:
    from ..sdk import HydraSDK
    from ..structured_logging import redact_secrets

    if args.command == "call":
        try:
            arguments = _parse_arguments_json(args.arguments)
        except ValueError as exc:
            print(json.dumps({"status": "error", "error": str(exc)}))
            return 1

    if args.command == "run" and not getattr(args, "no_llm_prompt", False):
        from .. import llm_policy

        if not llm_policy.has_llm_key():
            llm_policy.ensure_llm_key_interactive()

    sdk = HydraSDK()
    await sdk.start()
    try:
        if args.command == "mount":
            result = await sdk.mount(args.target, goal=args.goal)
            _print_json(result, redact_secrets)
            return 0
        if args.command == "tools":
            return await _run_tools_command(sdk, args, redact_secrets)
        if args.command == "call":
            mounted = await sdk.mount(args.target, goal=args.goal or f"call {args.tool}")
            session_id = mounted["session_id"]
            try:
                result = await sdk.call_tool(session_id, args.tool, arguments=arguments)
                result = await _resolve_pending(sdk, result, args)
            except KeyError:
                available = sorted(
                    {
                        str(c.get("name") or c.get("capability_id") or c.get("tool_name"))
                        for c in (mounted.get("capabilities") or [])
                        if isinstance(c, dict)
                    }
                    - {"None"}
                )
                print(
                    json.dumps(
                        {
                            "status": "error",
                            "error": "tool_not_found",
                            "message": f"Tool {args.tool!r} was not found after mounting {args.target!r}.",
                            "available_tools": available,
                        }
                    )
                )
                return 1
            _print_json(result, redact_secrets)
            return 0
        if args.command == "refresh":
            mounted = await sdk.mount(args.target, goal=args.goal or "explore")
            result = await sdk.refresh(mounted["session_id"])
            _print_json(result, redact_secrets)
            return 0
        if args.command == "inspect":
            result = await _inspect_session(sdk, args.session_id)
            _print_json(result, redact_secrets)
            return 0
        if args.command == "close":
            result = await sdk.close_session(args.session_id)
            _print_json(result, redact_secrets)
            return 0
        if args.command == "run":
            run_kwargs: dict[str, Any] = {"max_steps": getattr(args, "max_steps", 10)}
            wall_budget = getattr(args, "wall_budget", None)
            if wall_budget is not None:
                run_kwargs["wall_budget_seconds"] = float(wall_budget)
            from . import tui

            if tui.panel_wanted(args):
                # A person is looking: the live panel IS the output. `--json` or
                # a piped stdout never reaches this branch, so scripts see the
                # same bytes they always did.
                result, view = await tui.run_with_panel(
                    sdk, args.goal, getattr(args, "target", None), **run_kwargs
                )
                resolved = await _resolve_pending(sdk, result, args)
                if resolved is not result:
                    tui.print_final(view, resolved)
                return 0
            result = await sdk.run(args.goal, getattr(args, "target", None), **run_kwargs)
            result = await _resolve_pending(sdk, result, args)
            _print_json(result, redact_secrets)
            return 0
        raise AssertionError(f"unhandled session command: {args.command!r}")
    finally:
        await sdk.stop()


async def _run_serve_command(args: argparse.Namespace) -> int:
    from .. import daemon as daemon_module

    argv: list[str] = []
    if args.idle_timeout is not None:
        argv.extend(["--idle-timeout", str(args.idle_timeout)])
    return await daemon_module.main(argv)


def _run_identity_command(args) -> int:
    """Handle ``hydra identity [--json] [--ttl N]`` -- the Web Bot Auth identity.

    Signing is off until ``HYDRA_SIGNATURE_AGENT`` names an origin the operator
    controls. With it set, this prints what the operator must HOST at that
    origin (the JWKS and the signed key-directory response) and the step only a
    human can take: registering the agent with the verifier's operator. The
    seed never leaves the vault; only public material is printed.
    """
    import json
    from ..config import HydraConfig
    from .. import web_bot_auth

    cfg = HydraConfig()
    agent = cfg.signature_agent
    as_json = bool(getattr(args, "json", False))
    payload: dict[str, Any]
    if not agent:
        payload = {
            "configured": False,
            "hint": "set HYDRA_SIGNATURE_AGENT=https://<an origin you control> to sign requests",
        }
        if as_json:
            print(json.dumps(payload))
        else:
            print("Web Bot Auth: off.")
            print("  Set HYDRA_SIGNATURE_AGENT=https://<an origin you control> to sign every honest request.")
            print("  Then `hydra identity` prints the key directory to host there and the registration steps.")
        return 0

    from ..heads.head6_vault import SecurityVault

    vault = SecurityVault(key=cfg.vault_key)
    identity = web_bot_auth.load_or_create_identity(vault)
    ttl = max(1, int(getattr(args, "ttl", 86400) or 86400))
    body, headers = identity.directory_response(agent, ttl_s=ttl)
    directory_url = agent.rstrip("/") + web_bot_auth.DIRECTORY_PATH
    register_steps: list[str] = [
        "Host directory_body at directory_url over HTTPS with directory_headers "
        "(Content-Type and the response's own Signature/Signature-Input).",
        "Cloudflare: dashboard -> Manage Account -> Configurations -> Bot Submission Form "
        "-> verification method 'Request Signature' -> paste directory_url.",
        "Until the agent is registered, verifiers ignore the signature; Hydra keeps "
        "sending its honest identity either way.",
    ]
    payload = {
        "configured": True,
        "agent": agent,
        "format": cfg.signature_agent_format,
        "keyid": identity.keyid,
        "jwks": identity.jwks(),
        "directory_url": directory_url,
        "directory_headers": headers,
        "directory_body": body.decode("utf-8"),
        "directory_signature_ttl_s": ttl,
        "register": register_steps,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0
    print(f"Web Bot Auth: signing as {agent} ({cfg.signature_agent_format} form)")
    print(f"  keyid (JWK thumbprint): {identity.keyid}")
    print(f"  host at: {directory_url}")
    print("  response headers:")
    for name, value in headers.items():
        print(f"    {name}: {value}")
    print(f"  response body: {body.decode('utf-8')}")
    print(f"  (directory signature valid {ttl}s -- regenerate before it expires, or sign each response)")
    print("  register:")
    for step in register_steps:
        print(f"    - {step}")
    return 0


def _run_stealth_command(args) -> int:
    """Handle ``hydra stealth {on,off,status}`` — the setup-time opt-in."""
    import json
    from ..config import (
        HydraConfig,
        configure_stealth,
        default_settings_path,
        load_persisted_settings,
    )

    mode = getattr(args, "mode", "status")
    if mode in ("on", "off"):
        configure_stealth(mode == "on")

    effective = HydraConfig().stealth_mode  # reflects persisted file + env override
    persisted = bool(load_persisted_settings().get("stealth_mode", False))
    payload = {
        "stealth_mode": effective,
        "persisted": persisted,
        "settings_path": str(default_settings_path()),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload))
        return 0

    print(f"Stealth mode: {'ON' if effective else 'off'} (persisted={persisted})")
    print(f"  setting: {default_settings_path()}")
    if mode == "on":
        print(
            "  Enabled. Hydra will now always prefer a stealth browser backend "
            "(camoufox/patchright) + full H5 fingerprint camouflage, and will "
            "AUTO-resolve challenges (Cloudflare/Turnstile/captcha/2FA) when a "
            "target requires it — no per-target prompt."
        )
        print(
            "  Responsible use: robots.txt is still honored (disable separately "
            "only if you own/are authorized for the target); captcha auto-solve "
            "needs your CAPSOLVER_API_KEY or TWOCAPTCHA_API_KEY; every privileged "
            "action is audit-logged. You are responsible for using this lawfully "
            "and within each target's terms."
        )
    return 0


def _run_install_browser_command(args: argparse.Namespace) -> int:
    """Provision the Playwright Chromium binary Hydra's default backend needs."""
    from ..harness import install_browser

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

    parser = build_parser()
    args, remainder = parser.parse_known_args(list(argv) if argv is not None else None)
    if args.command is None:
        parser.print_help()
        return 0
    require_run_goal(parser, args)
    try:
        if args.command in {"compile", "execute"}:
            return asyncio.run(_run_runtime_command(args))
        if args.command == "watch" and scheduled(args):
            return asyncio.run(run_watch_command(args))
        if args.command in _DATA_COMMANDS:
            return asyncio.run(_run_data_command(args))
        if args.command == "run" and args.my_browser and not args.core:
            import sys

            print("error: --my-browser needs --core", file=sys.stderr)
            return 2
        if args.command == "run" and args.core:
            return asyncio.run(run_core(args))
        if args.command == "resume":
            return asyncio.run(resume_core(args))
        if args.command == "collect":
            if remainder:
                parser.error(f"unrecognized arguments: {' '.join(remainder)}")
            return asyncio.run(run_collect(args))
        if args.command in ("ui", "tui"):
            if remainder:
                parser.error(f"unrecognized arguments: {' '.join(remainder)}")
            try:
                return asyncio.run(run_ui(args) if args.command == "ui" else run_tui(args))
            except KeyboardInterrupt:
                return 0
        if args.command == "mcp":
            if remainder:
                parser.error(f"unrecognized arguments: {' '.join(remainder)}")
            return asyncio.run(run_mcp(args))
        if args.command in _SESSION_COMMANDS:
            return asyncio.run(_run_session_command(args))
        if args.command == "serve":
            return asyncio.run(_run_serve_command(args))
        if args.command == "stealth":
            return _run_stealth_command(args)
        if args.command == "identity":
            return _run_identity_command(args)
        if args.command == "install-browser":
            return _run_install_browser_command(args)

        from ..connect import main as connect_main

        if args.command == "doctor":
            return connect_main(["doctor", *remainder])
        if args.command == "setup":
            return connect_main(["setup", *remainder])
        return connect_main(remainder)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: never leak a traceback
        return _print_cli_error(exc, command=args.command)
