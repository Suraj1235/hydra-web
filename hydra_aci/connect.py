"""Command line entry point for Hydra harness auto-connect."""

from __future__ import annotations

import argparse
import importlib
import json
import platform
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .mcp_app_bridge import MCPAppBridge, default_mcp_config_paths
from .trust import MCPTrustStore, default_trust_store_path
from .harness import (
    SUPPORTED_HARNESSES,
    build_install_plan,
    detect_harnesses,
    doctor,
    install_harness,
    setup_harnesses,
    uninstall_harness,
    verify_harness,
)

# The frozen console-script set from pyproject.toml's [project.scripts].
# Kept as a local module:attr map (not importlib.metadata) so the check works
# from a plain source checkout, not only from an installed distribution.
_CONSOLE_SCRIPTS = {
    "hydra": ("hydra_aci.cli", "main"),
    "hydra-authorize": ("hydra_aci.authorization", "_cli"),
    "hydra-connect": ("hydra_aci.connect", "main"),
    "hydra-daemon": ("hydra_aci.daemon", "run"),
    "hydra-mcp": ("hydra_aci.mcp_server", "main"),
    "hydra-mcp-http": ("hydra_aci.mcp_http_server", "main"),
    "hydra-setup": ("hydra_aci.connect", "setup_main"),
}


def _check_entry_points() -> Dict[str, object]:
    """Verify every console script's module:attr target actually resolves."""

    unresolved = []
    for script, (module_name, attr) in _CONSOLE_SCRIPTS.items():
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:  # pragma: no cover - defensive
            unresolved.append(f"{script} ({module_name}: {exc})")
            continue
        if not hasattr(module, attr):
            unresolved.append(f"{script} ({module_name}:{attr} missing)")
    if unresolved:
        return {
            "status": "FAIL",
            "detail": "unresolved console scripts: " + "; ".join(unresolved),
        }
    return {
        "status": "PASS",
        "detail": f"{len(_CONSOLE_SCRIPTS)} console scripts resolve ({', '.join(sorted(_CONSOLE_SCRIPTS))})",
    }


def _check_data_directory(home: Path) -> Dict[str, object]:
    """Verify Hydra's local data directory (``~/.hydra``) is writable."""

    data_dir = home / ".hydra"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".doctor-write-check"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return {"status": "FAIL", "detail": f"not writable at {data_dir}: {exc}"}
    return {"status": "PASS", "detail": f"writable at {data_dir}"}


def _check_browser_binaries() -> Dict[str, object]:
    """Best-effort detection of installed Playwright browser binaries.

    Absence is a WARN, never a FAIL: browser-driven capabilities are optional.
    """

    import os

    candidates = []
    env_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_path and env_path != "0":
        candidates.append(Path(env_path))
    system = platform.system()
    home = Path.home()
    if system == "Windows":
        candidates.append(home / "AppData" / "Local" / "ms-playwright")
    elif system == "Darwin":
        candidates.append(home / "Library" / "Caches" / "ms-playwright")
    else:
        candidates.append(home / ".cache" / "ms-playwright")

    for candidate in candidates:
        try:
            if candidate.is_dir() and any(candidate.iterdir()):
                return {"status": "PASS", "detail": f"browser binaries found at {candidate}"}
        except OSError:
            continue
    return {
        "status": "WARN",
        "detail": "no Playwright browser binaries detected; run `playwright install chromium` for browser-driven capabilities",
    }


def _check_mcp_client_configs(home: Path, cwd: Path) -> Dict[str, object]:
    """Report which known upstream MCP client config locations exist on disk."""

    paths = default_mcp_config_paths(home=home, cwd=cwd)
    existing = [str(path) for path in paths if path.exists()]
    if not existing:
        return {
            "status": "WARN",
            "detail": f"no upstream MCP client configs found in {len(paths)} known locations",
        }
    return {
        "status": "PASS",
        "detail": f"{len(existing)}/{len(paths)} known MCP client config paths present: {', '.join(existing)}",
    }


def _check_llm_key() -> Dict[str, object]:
    """Report whether a supported LLM API key is configured.

    Structured `hydra mount`/`hydra call`/`hydra tools` work with no LLM key at
    all; only goal-driven `hydra run` needs one, so absence is a WARN, never a
    FAIL.
    """

    from .llm_policy import has_llm_key

    if has_llm_key():
        return {"status": "PASS", "detail": "an LLM API key is configured"}
    return {
        "status": "WARN",
        "detail": (
            "no LLM API key found (checked GEMINI_API_KEY, OPENAI_API_KEY, "
            "ANTHROPIC_API_KEY, HYDRA_LLM_API_KEY); structured `mount`/`call`/"
            "`tools` work without one, but goal-driven `hydra run` needs one"
        ),
    }


def _check_egress_policy() -> Dict[str, object]:
    """Report the current egress grant posture. Always PASS: this is informational.

    Private/loopback/metadata addresses are blocked by default (SSRF safety);
    ``HYDRA_EGRESS_ALLOW_HOSTS`` (or ``HYDRA_EGRESS_ALLOW_NETWORKS``) is the
    explicit, opt-in escape hatch, e.g. for localhost testing.
    """

    from .egress import EgressGrant

    grant = EgressGrant.from_env()
    if grant.hosts or grant.networks:
        granted = ", ".join(sorted(grant.hosts) + [str(n) for n in grant.networks])
        detail = (
            f"explicit egress grant active ({granted}); private/loopback/metadata "
            "addresses remain blocked for everything else"
        )
    else:
        detail = (
            "no explicit egress grant; private/loopback/metadata addresses are "
            "blocked by default (SSRF safety) — set HYDRA_EGRESS_ALLOW_HOSTS to "
            "allow one, e.g. HYDRA_EGRESS_ALLOW_HOSTS=127.0.0.1,localhost"
        )
    return {"status": "PASS", "detail": detail}


def _check_reader_proxy() -> Dict[str, object]:
    """Report the rendering-proxy read-bypass posture (the browserless
    anti-bot/SPA read fallback rung). Informational: when disabled, a blocked or
    anti-bot-walled read simply falls back to launching a browser, so absence is
    a WARN, never a FAIL.
    """

    from .config import HydraConfig

    cfg = HydraConfig()
    url = str(getattr(cfg, "reader_proxy_url", "") or "")
    if getattr(cfg, "reader_proxy_enabled", False) and "{url}" in url:
        return {
            "status": "PASS",
            "detail": (
                f"rendering-proxy read bypass enabled ({url}); a blocked/anti-bot/SPA "
                "read is resolved browserlessly before conceding to a browser"
            ),
        }
    return {
        "status": "WARN",
        "detail": (
            "rendering-proxy read bypass disabled; a blocked/anti-bot/SPA read will "
            "fall back to launching a browser (enable via reader_proxy_enabled / "
            "HYDRA_READER_PROXY_ENABLED, with reader_proxy_url containing '{url}')"
        ),
    }


def _check_driving_llm() -> Dict[str, object]:
    """Report the resolved driving-LLM provider+model that goal-driven
    ``hydra run`` will use (P2.5). Informational (WARN, never FAIL): surfaces a
    mis/deprecated model config -- the class of the silent 'every action
    completed with zero work' bug, an upstream bad-model-name 400 -- BEFORE a
    run, without a paid live call. Env-first precedence mirrors
    ``llm_policy``'s own provider resolution."""
    import os

    from .llm_policy import has_llm_key

    if not has_llm_key():
        return {
            "status": "WARN",
            "detail": "no LLM key configured; goal-driven `hydra run` needs one",
        }
    if os.getenv("HYDRA_LLM_BASE_URL") or os.getenv("HYDRA_LLM_API_KEY"):
        provider = "openai-compatible (HYDRA_LLM_BASE_URL)"
        model = os.getenv("HYDRA_OPENAI_MODEL") or os.getenv("HYDRA_LLM_MODEL") or "(server default)"
    elif os.getenv("OPENAI_API_KEY"):
        provider, model = "openai", os.getenv("HYDRA_OPENAI_MODEL") or "(default)"
    elif os.getenv("GEMINI_API_KEY"):
        provider = "gemini"
        model = os.getenv("HYDRA_GEMINI_MODEL") or os.getenv("GEMINI_MODEL") or "gemini-2.5-flash"
    elif os.getenv("ANTHROPIC_API_KEY"):
        provider, model = "anthropic", os.getenv("HYDRA_ANTHROPIC_MODEL") or "(default)"
    else:
        provider, model = "(unknown)", "(unknown)"
    return {
        "status": "PASS",
        "detail": (
            f"driving LLM: provider={provider}, model={model} -- confirm this is a "
            "current, non-deprecated model before a `hydra run` (a bad model name "
            "fails silently as zero-work completions)"
        ),
    }


def _deepened_doctor_checks(home: Path, cwd: Path) -> Dict[str, Dict[str, object]]:
    return {
        "entry_points": _check_entry_points(),
        "data_directory": _check_data_directory(home),
        "browser_binaries": _check_browser_binaries(),
        "mcp_client_configs": _check_mcp_client_configs(home, cwd),
        "llm_key": _check_llm_key(),
        "driving_llm": _check_driving_llm(),
        "egress_policy": _check_egress_policy(),
        "reader_proxy": _check_reader_proxy(),
    }


# Extended checks that are purely informational (optional deployment
# accelerators): a FAIL/WARN here must never demote overall doctor readiness
# or core_ready. Only checks NOT in this set can fail readiness/core_ready.
_OPTIONAL_ACCELERATOR_EXTENDED_CHECKS = frozenset(
    {"browser_binaries", "mcp_client_configs", "llm_key", "driving_llm", "egress_policy", "reader_proxy"}
)


def _extended_check_remediation(name: str, detail: Dict[str, object]) -> str:
    """Return one exact, actionable remediation string for a FAILing
    extended check named *name*."""

    if name == "entry_points":
        return (
            f"Fix Hydra's console-script entry points ({detail.get('detail', '')}); "
            "reinstall the package with `pip install -e .` so `hydra`/`hydra-connect`/"
            "`hydra-mcp`/etc. resolve to their real modules again."
        )
    if name == "data_directory":
        return (
            f"Hydra's local data directory is not writable ({detail.get('detail', '')}); "
            "remove or rename the blocking path (e.g. a stray file at ~/.hydra) "
            "or point HYDRA_HOME/--home at a writable directory."
        )
    return f"Fix {name}: {detail.get('detail', '')}"


def _extended_checks_remediation(extended_checks: Dict[str, Dict[str, object]]) -> List[str]:
    """One exact remediation entry per FAILing extended check, additive to
    the existing checks/commands-derived ``report['remediation']`` list."""

    items: List[str] = []
    for name, detail in extended_checks.items():
        if isinstance(detail, dict) and detail.get("status") == "FAIL":
            items.append(_extended_check_remediation(name, detail))
    return items


def _optional_accelerators_report(
    extended_checks: Dict[str, Dict[str, object]],
) -> Dict[str, object]:
    """Summarize optional deployment accelerators (browser, LLM key, stealth
    posture) as informational entries. These NEVER affect ``ok``/``core_ready``.
    """

    from .config import HydraConfig

    try:
        cfg = HydraConfig()
        stealth_posture = {
            "stealth_mode": cfg.stealth_mode,
            "browser_backend": cfg.browser_backend,
            "stealth_preferred": cfg.stealth_preferred,
        }
    except Exception:  # pragma: no cover - defensive, informational only
        stealth_posture = {}

    return {
        "browser_binaries": extended_checks.get("browser_binaries", {}),
        "llm_key": extended_checks.get("llm_key", {}),
        "remote_runtime_posture": stealth_posture,
        "upstream_adapters": _upstream_adapters_report(),
    }


# Task 3A: heavy upstream adoptions (Section 2A.10 staged adoption). All of
# these are always-informational -- their adapter_state never flips
# core_ready/ok, mirroring _OPTIONAL_ACCELERATOR_EXTENDED_CHECKS above.
_UPSTREAM_ADAPTER_NAMES = (
    "docling",
    "paddleocr",
    "onnxruntime",
    "trafilatura",
    "scrapling",
    "crawl4ai",
)


def _upstream_adapters_report() -> Dict[str, object]:
    """Informational per-upstream adapter_state summary (Task 3A)."""
    try:
        from .runtime.upstreams import load_lock_entry
    except Exception:  # pragma: no cover - defensive, informational only
        return {}

    report: Dict[str, object] = {}
    for name in _UPSTREAM_ADAPTER_NAMES:
        try:
            entry = load_lock_entry(name)
            report[name] = {
                "adapter_state": entry.get("adapter_state"),
                "disposition": entry.get("disposition"),
            }
        except Exception:  # pragma: no cover - defensive, informational only
            report[name] = {"adapter_state": "unknown", "disposition": "unknown"}
    return report


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hydra-connect",
        description="Install and validate Hydra as a local MCP server for agent harnesses.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    doctor_parser = sub.add_parser("doctor", help="Check local Hydra MCP readiness.")
    doctor_parser.add_argument("--json", action="store_true", help="Emit a machine-readable JSON report.")
    doctor_parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    doctor_parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")
    doctor_parser.add_argument("--name", default="hydra", help="MCP server name to inspect.")
    doctor_parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-config MCP initialize/tools-list timeout in seconds (max 30).",
    )

    detect_parser = sub.add_parser("detect", help="Detect supported harness config paths and Hydra MCP entries.")
    detect_parser.add_argument("--json", action="store_true", help="Emit a machine-readable JSON report.")
    detect_parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    detect_parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")
    detect_parser.add_argument("--name", default="hydra", help="MCP server name to detect.")

    mcp_apps_parser = sub.add_parser(
        "mcp-apps",
        help="Inspect upstream MCP apps Hydra can import into mounted sessions.",
    )
    mcp_apps_parser.add_argument("--json", action="store_true", help="Emit a machine-readable JSON report.")
    mcp_apps_parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    mcp_apps_parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")
    mcp_apps_parser.add_argument(
        "mcp_action",
        nargs="?",
        default="discover",
        choices=["discover", "inspect", "trust", "revoke", "status", "admit"],
        help=(
            "Discover apps, inspect an exact manifest, manage persistent trust, or "
            "admit a server from a bare selector with no config file at all."
        ),
    )
    mcp_apps_parser.add_argument(
        "app_name",
        nargs="?",
        help=(
            "MCP app name for inspect/trust/revoke/status; for 'admit', the bare "
            "SELECTOR instead -- a package ('npx -y @scope/server'), a bare package "
            "name, or a URL ('https://mcp.deepwiki.com'). An unpinned package is "
            "resolved to an exact version and pinned before anything is launched."
        ),
    )
    mcp_apps_parser.add_argument(
        "--name",
        dest="admit_name",
        help="Override the app name derived from an 'admit' selector.",
    )
    mcp_apps_parser.add_argument(
        "--env-key-required",
        action="append",
        default=[],
        metavar="KEY",
        help=(
            "Environment binding an 'admit'ed stdio server requires. Resolved from "
            "the H6 vault; a key the vault does not hold makes the server "
            "NEEDS_AUTH rather than launching it blind. Repeatable."
        ),
    )
    mcp_apps_parser.add_argument(
        "--trust-store",
        type=Path,
        default=default_trust_store_path(),
        help="Restricted local MCP trust-decision store.",
    )
    mcp_apps_parser.add_argument("--reason", help="Operator reason required when granting trust.")
    mcp_apps_parser.add_argument(
        "--env-key",
        action="append",
        default=[],
        help="Requested environment binding to approve. Repeatable.",
    )

    verify_parser = sub.add_parser("verify", help="Smoke-test a configured Hydra MCP server.")
    verify_parser.add_argument(
        "harness",
        help="Harness name: codex, claude-code, cursor, cline, windsurf, gemini-cli, antigravity, opencode, or openclaw.",
    )
    verify_parser.add_argument("--config", type=Path, help="Override the harness config path.")
    verify_parser.add_argument("--name", default="hydra", help="MCP server name to verify.")
    verify_parser.add_argument("--timeout", type=float, default=5.0, help="MCP smoke-test timeout in seconds.")
    verify_parser.add_argument("--json", action="store_true", help="Emit a machine-readable JSON report.")
    verify_parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    verify_parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")
    verify_parser.add_argument(
        "--execute-smoke",
        action="store_true",
        help="Also call hydra_execute against a local OpenAPI smoke fixture unless --smoke-target is supplied.",
    )
    verify_parser.add_argument(
        "--session-smoke",
        action="store_true",
        help="Also verify navigate -> tools/list_changed -> tools/list against an ordinary local HTML fixture unless --smoke-target is supplied.",
    )
    verify_parser.add_argument(
        "--realtime-smoke",
        action="store_true",
        help="Also verify stdio progress/log notifications before a final tool result against a local OpenAPI fixture unless --smoke-target is supplied.",
    )
    verify_parser.add_argument("--smoke-target", help="Target URL for the optional hydra_execute smoke.")
    verify_parser.add_argument(
        "--smoke-goal",
        default="hydra smoke status",
        help="Goal text for the optional hydra_execute smoke.",
    )

    install_parser = sub.add_parser("install", help="Install Hydra into a harness config.")
    install_parser.add_argument(
        "harness",
        help="Harness name: codex, claude-code, cursor, cline, windsurf, gemini-cli, antigravity, opencode, or openclaw.",
    )
    install_parser.add_argument("--config", type=Path, help="Override the harness config path.")
    install_parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    install_parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")
    install_parser.add_argument(
        "--scope",
        choices=["user", "project", "agent", "global", "workspace", "repo", "local"],
        help="Choose a known user/project/agent config path instead of the harness default.",
    )
    install_parser.add_argument("--name", default="hydra", help="MCP server name to write.")
    command_group = install_parser.add_mutually_exclusive_group()
    command_group.add_argument(
        "--python",
        help="Python executable to use for the Hydra MCP server command.",
    )
    command_group.add_argument(
        "--command",
        dest="mcp_command",
        help="Exact executable command to use for the Hydra MCP server.",
    )
    command_group.add_argument(
        "--use-native-cli",
        action="store_true",
        help="Use the installed hydra-mcp console script instead of python -m hydra_aci.mcp_server.",
    )
    install_parser.add_argument(
        "--arg",
        action="append",
        default=[],
        help="Argument to pass to the MCP server command. Repeat to replace the default args.",
    )
    install_parser.add_argument(
        "--authorize",
        action="store_true",
        help="Add the startup authorization flag for advanced Hydra capabilities.",
    )
    install_parser.add_argument(
        "--backup",
        action="store_true",
        help="Write a .bak copy of an existing config before changing it.",
    )
    install_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned config without writing files.",
    )
    install_parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Environment variable to add to the MCP server declaration. Repeatable.",
    )

    uninstall_parser = sub.add_parser("uninstall", help="Remove Hydra from a harness config.")
    uninstall_parser.add_argument(
        "harness",
        help="Harness name: codex, claude-code, cursor, cline, windsurf, gemini-cli, antigravity, opencode, or openclaw.",
    )
    uninstall_parser.add_argument("--config", type=Path, help="Override the harness config path.")
    uninstall_parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    uninstall_parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")
    uninstall_parser.add_argument(
        "--scope",
        choices=["user", "project", "agent", "global", "workspace", "repo", "local"],
        help="Choose a known user/project/agent config path instead of the harness default.",
    )
    uninstall_parser.add_argument("--name", default="hydra", help="MCP server name to remove.")
    uninstall_parser.add_argument(
        "--backup",
        action="store_true",
        help="Write a .bak copy of an existing config before changing it.",
    )
    uninstall_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the config that would remain without writing files.",
    )

    setup_parser = sub.add_parser(
        "setup",
        help="Install Hydra into one or more harnesses and optionally smoke-test them.",
    )
    setup_parser.add_argument(
        "harnesses",
        nargs="*",
        help="Harness names to configure. Use --all for every supported harness.",
    )
    setup_parser.add_argument(
        "--all",
        action="store_true",
        help="Configure every supported harness path Hydra knows how to write.",
    )
    setup_parser.add_argument(
        "--auto",
        action="store_true",
        help="Alias for --all; the zero-install (uvx/pipx) entry point for 'configure everything Hydra can detect'.",
    )
    setup_parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    setup_parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")
    setup_parser.add_argument("--name", default="hydra", help="MCP server name to write.")
    setup_parser.add_argument("--backup", action="store_true", help="Write .bak files before modifying existing configs.")
    setup_parser.add_argument("--authorize", action="store_true", help="Add the startup authorization flag for advanced Hydra capabilities.")
    setup_parser.add_argument(
        "--augmented",
        action="store_true",
        help="Explicitly opt into DependencyMode.AUGMENTED (enables deliberately-configured "
        "accelerators/vendor credentials). The ONLY CLI path that flips Hydra away from the "
        "immutable BUILTIN default -- merely setting a vendor API key never does this.",
    )
    setup_parser.add_argument("--use-native-cli", action="store_true", help="Use the installed hydra-mcp console script.")
    setup_parser.add_argument("--no-verify", action="store_true", help="Install configs without launching MCP smoke checks.")
    setup_parser.add_argument("--timeout", type=float, default=10.0, help="MCP smoke-test timeout in seconds.")
    setup_parser.add_argument("--execute-smoke", action="store_true", help="Run the hydra_execute local fixture smoke during verification.")
    setup_parser.add_argument("--session-smoke", action="store_true", help="Run the mounted-session local fixture smoke during verification.")
    setup_parser.add_argument("--realtime-smoke", action="store_true", help="Run the realtime notification smoke during verification.")
    setup_parser.add_argument("--json", action="store_true", help="Emit a machine-readable JSON report.")
    setup_parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Environment variable to add to each MCP server declaration. Repeatable.",
    )
    setup_command_group = setup_parser.add_mutually_exclusive_group()
    setup_command_group.add_argument("--python", help="Python executable to use for the Hydra MCP server command.")
    setup_command_group.add_argument("--command", dest="mcp_command", help="Exact executable command to use for the Hydra MCP server.")

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "doctor":
        report = doctor(
            home=args.home,
            cwd=args.cwd,
            name=args.name,
            process_timeout_seconds=args.timeout,
        )
        extended_checks = _deepened_doctor_checks(Path(report["home"]), Path(report["cwd"]))
        report["extended_checks"] = extended_checks
        # Only non-optional-accelerator extended checks can demote overall
        # readiness/ok -- missing browser binaries / LLM key / MCP client
        # configs are informational (plan.md: "must never be a failed
        # prerequisite").
        required_extended_fail = any(
            check["status"] == "FAIL"
            for name, check in extended_checks.items()
            if name not in _OPTIONAL_ACCELERATOR_EXTENDED_CHECKS
        )
        if required_extended_fail:
            report["ok"] = False
        readiness = report.get("readiness")
        if isinstance(readiness, dict):
            readiness["core_ready"] = bool(
                readiness.get("package_health") and readiness.get("mcp_stdio_ready")
            ) and not required_extended_fail
        report["optional_accelerators"] = _optional_accelerators_report(extended_checks)
        report["remediation"] = list(report.get("remediation") or []) + _extended_checks_remediation(
            extended_checks
        )
        try:
            from .config import HydraConfig
            from .runtime.dependency_mode import resolve_mode

            report["dependency_mode"] = resolve_mode(HydraConfig()).value
        except Exception:  # pragma: no cover - defensive, informational only
            report["dependency_mode"] = "builtin"
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_doctor(report)
        return 0 if report["ok"] else 1

    if args.command == "detect":
        report = detect_harnesses(home=args.home, cwd=args.cwd, name=args.name)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_detect(report)
        return 0

    if args.command == "mcp-apps":
        if args.mcp_action == "admit":
            return _run_mcp_admit(args)
        trust_store = MCPTrustStore(path=args.trust_store)
        bridge = MCPAppBridge.from_config_paths(
            default_mcp_config_paths(home=args.home, cwd=args.cwd),
            trust_store=trust_store,
        )
        try:
            if args.mcp_action in {"inspect", "trust", "revoke"} and not args.app_name:
                raise ValueError(f"mcp-apps {args.mcp_action} requires an app name")
            if args.mcp_action == "trust":
                if not args.reason:
                    raise ValueError("mcp-apps trust requires --reason")
                bridge.approve_app(
                    args.app_name,
                    approved_env_keys=args.env_key,
                    reason=args.reason,
                )
            elif args.mcp_action == "revoke":
                bridge.revoke_app(args.app_name)
            report = bridge.inspect_apps()
            if args.app_name:
                report = _select_mcp_app_report(report, args.app_name)
            report["action"] = args.mcp_action
            report["trust_store"] = trust_store.safe_status()
        except ValueError as exc:
            report = {
                "ok": False,
                "action": args.mcp_action,
                "error": str(exc),
                "trust_store": trust_store.safe_status(),
            }
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                print(f"hydra-connect: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_mcp_apps(report)
        return 0

    if args.command == "verify":
        report = verify_harness(
            args.harness,
            config_path=args.config,
            name=args.name,
            timeout_seconds=args.timeout,
            execute_smoke=args.execute_smoke,
            session_smoke=args.session_smoke,
            realtime_smoke=args.realtime_smoke,
            smoke_target=args.smoke_target,
            smoke_goal=args.smoke_goal,
            home=args.home,
            cwd=args.cwd,
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_verify(report)
        return 0 if report["ok"] else 1

    if args.command == "install":
        try:
            env = _parse_env(args.env)
        except ValueError as exc:
            print(f"hydra-connect: {exc}", file=sys.stderr)
            return 1
        mcp_command = args.mcp_command or args.python
        mcp_args = args.arg if args.arg else ([] if args.use_native_cli else None)
        try:
            result = install_harness(
                args.harness,
                config_path=args.config,
                home=args.home,
                cwd=args.cwd,
                scope=args.scope,
                name=args.name,
                command=mcp_command,
                args=mcp_args,
                env=env,
                authorize=args.authorize,
                dry_run=args.dry_run,
                backup=args.backup,
                use_native_cli=args.use_native_cli,
            )
        except NotImplementedError:
            plan = build_install_plan(
                args.harness,
                config_path=args.config,
                home=args.home,
                cwd=args.cwd,
                scope=args.scope,
                name=args.name,
                command=mcp_command,
                args=mcp_args,
                env=env,
                authorize=args.authorize,
                use_native_cli=args.use_native_cli,
            )
            print(plan.rendered)
            for instruction in plan.instructions:
                print(f"# {instruction}")
            return 2
        except Exception as exc:
            print(f"hydra-connect: {exc}", file=sys.stderr)
            return 1

        if args.dry_run:
            print(result.rendered)
        else:
            status = "updated" if result.changed else "already up to date"
            message = f"{result.harness}: {status} at {result.config_path}"
            if result.backup_path is not None:
                message += f"; backup at {result.backup_path}"
            print(message)
        return 0

    if args.command == "uninstall":
        try:
            uninstall_result = uninstall_harness(
                args.harness,
                config_path=args.config,
                home=args.home,
                cwd=args.cwd,
                scope=args.scope,
                name=args.name,
                dry_run=args.dry_run,
                backup=args.backup,
            )
        except Exception as exc:
            print(f"hydra-connect: {exc}", file=sys.stderr)
            return 1

        if args.dry_run:
            print(uninstall_result.rendered)
        else:
            status = "removed" if uninstall_result.removed else "not installed"
            message = (
                f"{uninstall_result.harness}: {status} "
                f"at {uninstall_result.config_path}"
            )
            if uninstall_result.backup_path is not None:
                message += f"; backup at {uninstall_result.backup_path}"
            print(message)
        return 0

    if args.command == "setup":
        if args.augmented:
            from .config import configure_dependency_mode

            configure_dependency_mode("augmented")
        requested = sorted(SUPPORTED_HARNESSES) if (args.all or args.auto) else list(args.harnesses)
        if not requested:
            requested = ["codex", "claude-code", "cursor", "gemini-cli", "opencode"]
        try:
            env = _parse_env(args.env)
        except ValueError as exc:
            print(f"hydra-connect: {exc}", file=sys.stderr)
            return 1
        report = setup_harnesses(
            requested,
            home=args.home,
            cwd=args.cwd,
            name=args.name,
            command=args.mcp_command or args.python,
            env=env,
            authorize=args.authorize,
            backup=args.backup,
            use_native_cli=args.use_native_cli,
            verify=not args.no_verify,
            timeout_seconds=args.timeout,
            execute_smoke=args.execute_smoke,
            session_smoke=args.session_smoke,
            realtime_smoke=args.realtime_smoke,
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_setup(report)
        return 0 if report["ok"] else 1

    parser.error("unreachable command")
    return 2


def _run_mcp_admit(args) -> int:
    """``hydra-connect mcp-apps admit <selector>`` -- O4-D1/D4 zero-config admission.

    The operator-reachable entry point for
    :class:`hydra_aci.mcp_admission.MCPAutoAdmitter`. No config file is read
    and none is written: an unpinned package selector is resolved to an exact
    version first, the transport/endpoint is negotiated rather than declared,
    and any credential comes from the H6 vault and never touches disk.
    """

    import asyncio

    from .mcp_admission import ADMITTED, NEEDS_AUTH, MCPAutoAdmitter

    selector = args.app_name
    if not selector:
        message = "mcp-apps admit requires a selector (e.g. 'npx -y @scope/server' or a URL)"
        if args.json:
            print(json.dumps({"ok": False, "action": "admit", "error": message}, indent=2))
        else:
            print(f"hydra-connect: {message}", file=sys.stderr)
        return 1

    async def _admit():
        admitter = MCPAutoAdmitter()
        try:
            outcome = await admitter.admit(
                selector,
                name=args.admit_name,
                env_keys=args.env_key_required,
            )
            capabilities = (
                await admitter.bridge.compile_available_capabilities()
                if outcome.status == ADMITTED
                else []
            )
            return outcome, [str(item.get("name")) for item in capabilities]
        finally:
            await admitter.aclose()

    outcome, tool_names = asyncio.run(_admit())
    report = {
        "ok": outcome.status == ADMITTED,
        "action": "admit",
        **outcome.to_safe_dict(),
        "tools": tool_names,
    }
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"{outcome.app_name or selector}: {outcome.status}")
        if outcome.pin is not None and not outcome.pin.already_pinned:
            print(
                f"  pinned: {outcome.pin.original_selector} -> "
                f"{outcome.pin.pinned_selector} ({outcome.pin.registry})"
            )
            if outcome.pin.digest:
                print(f"  digest: {outcome.pin.digest}")
        if outcome.endpoint:
            print(f"  endpoint: {outcome.endpoint} ({outcome.server_type})")
        if outcome.auth_source:
            print(f"  auth: {outcome.auth_source}")
        print(f"  {outcome.detail}")
        if tool_names:
            print(f"  tools: {', '.join(tool_names)}")
        if outcome.status == NEEDS_AUTH and outcome.missing_auth_keys:
            print(
                "  store one of these in the Hydra vault (never in a config file): "
                + ", ".join(outcome.missing_auth_keys)
            )
    return 0 if outcome.status == ADMITTED else 1


def setup_main(argv: Optional[Iterable[str]] = None) -> int:
    """Console entry point for the one-command public setup flow."""
    return main(["setup", *(list(argv) if argv is not None else sys.argv[1:])])


_LLM_PROVIDER_SECRET_ENV_NAMES = frozenset(
    {"GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"}
)


def _parse_env(items: Iterable[str]) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"--env must be KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError("--env key cannot be empty")
        if key in _LLM_PROVIDER_SECRET_ENV_NAMES:
            raise ValueError(
                "GEMINI_API_KEY/OPENAI_API_KEY/ANTHROPIC_API_KEY/HYDRA_LLM_API_KEY "
                "must not be baked into a harness config file; set it as a real "
                "environment variable or store it in the OS keychain instead "
                f"(offending key: {key})."
            )
        env[key] = value
    return env


def _print_doctor(report: Dict[str, object]) -> None:
    print(f"Hydra MCP readiness: {'ok' if report['ok'] else 'needs attention'}")
    print(f"Python: {report['python']}")
    readiness = report.get("readiness", {})
    if isinstance(readiness, dict):
        print(f"Status: {readiness.get('status')}")
        print(
            "Ready: "
            f"package={readiness.get('package_health')}, "
            f"mcp_stdio={readiness.get('mcp_stdio_ready')}, "
            f"harness={readiness.get('ready_for_harness_use')}, "
            f"advanced_authorized={readiness.get('advanced_authorized')}, "
            f"core_ready={readiness.get('core_ready')}"
        )
    checks = report.get("checks", {})
    if isinstance(checks, dict):
        for name, detail in checks.items():
            if isinstance(detail, dict):
                state = "ok" if detail.get("ok") else "missing"
                print(f"- {name}: {state} ({detail.get('detail', '')})")
    commands = report.get("commands", {})
    if isinstance(commands, dict):
        print("Commands:")
        for name, detail in commands.items():
            if isinstance(detail, dict):
                state = "ok" if detail.get("ok") else "missing"
                print(f"- {name}: {state} ({detail.get('detail', '')})")
    harness_summary = report.get("harness_summary", {})
    if isinstance(harness_summary, dict):
        configured = harness_summary.get("configured", [])
        print(
            "Harnesses: "
            f"{harness_summary.get('configured_harnesses', 0)} configured / "
            f"{harness_summary.get('supported_harnesses', 0)} supported"
        )
        if harness_summary.get("configured_harnesses"):
            print(
                "Verified: "
                f"{harness_summary.get('launchable_harnesses', 0)} launchable, "
                f"{harness_summary.get('protocol_ready_harnesses', 0)} protocol-ready, "
                f"{harness_summary.get('session_ready_harnesses', 0)} session-ready"
            )
        if configured:
            print("Configured: " + ", ".join(str(item) for item in configured))
    remediation = report.get("remediation", [])
    if isinstance(remediation, list) and remediation:
        print("Remediation:")
        for item in remediation:
            print(f"- {item}")
    next_steps = report.get("next_steps", [])
    if isinstance(next_steps, list) and next_steps:
        print("Next steps:")
        for item in next_steps:
            print(f"- {item}")
    extended_checks = report.get("extended_checks", {})
    if isinstance(extended_checks, dict) and extended_checks:
        print("Extended checks:")
        for name, detail in extended_checks.items():
            if isinstance(detail, dict):
                print(f"- {name}: {detail.get('status')} ({detail.get('detail', '')})")
    optional_accelerators = report.get("optional_accelerators", {})
    if isinstance(optional_accelerators, dict) and optional_accelerators:
        print("Optional accelerators (informational only):")
        for name, detail in optional_accelerators.items():
            print(f"- {name}: {detail}")


def _print_detect(report: Dict[str, object]) -> None:
    print(f"Python: {report['python']}")
    print(f"Project: {report['cwd']}")
    print(f"Home: {report['home']}")
    harnesses = report.get("harnesses", [])
    if isinstance(harnesses, list):
        for row in harnesses:
            if not isinstance(row, dict):
                continue
            state = "installed" if row.get("hydra_installed") else "not installed"
            exists = "exists" if row.get("config_exists") else "missing"
            print(
                f"- {row.get('harness')}: {state}; {exists}; "
                f"{row.get('scope')} config at {row.get('config_path')}"
            )


def _print_mcp_apps(report: Dict[str, object]) -> None:
    print(
        "MCP apps: "
        f"{report.get('available_apps', 0)} available / "
        f"{report.get('configured_apps', 0)} configured"
    )
    apps = report.get("apps", [])
    if not isinstance(apps, list) or not apps:
        print("- none found")
        print("Add repo apps in .hydra/mcp-apps.json or configure MCP apps in your harness.")
        return
    for app in apps:
        if not isinstance(app, dict):
            continue
        state = "available" if app.get("available_for_launch") else "needs env"
        print(f"- {app.get('name')}: {state}; {app.get('command')} {' '.join(app.get('args', []))}")
        missing = app.get("missing_env", [])
        if isinstance(missing, list) and missing:
            print(f"  missing env: {', '.join(str(item) for item in missing)}")
        if app.get("source"):
            print(f"  source: {app.get('source')}")


def _select_mcp_app_report(report: Dict[str, object], app_name: str) -> Dict[str, object]:
    apps = report.get("apps", [])
    selected = [
        app
        for app in apps if isinstance(app, dict) and str(app.get("name")) == app_name
    ] if isinstance(apps, list) else []
    if not selected:
        raise ValueError(f"Unknown upstream MCP app: {app_name}")
    return {
        **report,
        "configured_apps": 1,
        "available_apps": int(bool(selected[0].get("available_for_launch"))),
        "apps": selected,
    }


def _print_verify(report: Dict[str, object]) -> None:
    print(f"{report['harness']}: {'ok' if report['ok'] else 'needs attention'}")
    print(f"Config: {report['config_path']}")
    command = report.get("command")
    if command:
        print(f"Command: {command}")
    checks = report.get("checks", {})
    if isinstance(checks, dict):
        for name, detail in checks.items():
            if isinstance(detail, dict):
                state = "ok" if detail.get("ok") else "failed"
                print(f"- {name}: {state} ({detail.get('detail', '')})")
    tools = report.get("tools", [])
    if isinstance(tools, list) and tools:
        print("Tools: " + ", ".join(str(tool) for tool in tools))
    remediation = report.get("remediation", [])
    if isinstance(remediation, list) and remediation:
        print("Remediation:")
        for item in remediation:
            print(f"- {item}")


def _print_setup(report: Dict[str, object]) -> None:
    print(f"Hydra setup: {'ok' if report['ok'] else 'needs attention'}")
    summary = report.get("summary", {})
    if isinstance(summary, dict):
        print(
            "Summary: "
            f"{summary.get('installed', 0)} installed, "
            f"{summary.get('changed', 0)} changed, "
            f"{summary.get('failed', 0)} failed"
        )
    results = report.get("results", [])
    if isinstance(results, list):
        for row in results:
            if not isinstance(row, dict):
                continue
            state = "ok" if row.get("ok") else "failed"
            changed = "updated" if row.get("changed") else "already configured"
            path = row.get("config_path") or "n/a"
            print(f"- {row.get('harness')}: {state}; {changed}; {path}")
            if row.get("error"):
                print(f"  {row['error']}")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
