"""Harness auto-configuration for Hydra MCP.

This module is intentionally stdlib-only.  It gives Hydra a concrete path from
"copy this config snippet" to "install and validate the local MCP server" while
keeping each harness adapter explicit and auditable.
"""

from __future__ import annotations

import importlib.util
import contextlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from hydra_aci.adapters.mcp import (
    MCP_PROTOCOL_VERSION,
    MCP_SUPPORTED_PROTOCOL_VERSIONS,
    negotiate_protocol_version,
)


JSON_HARNESSES = {"claude-code", "cursor", "cline", "windsurf"}
SUPPORTED_HARNESSES = {
    "codex",
    "claude-code",
    "cursor",
    "cline",
    "windsurf",
    "gemini-cli",
    "antigravity",
    "opencode",
    "openclaw",
}

# Task 15: harness conformance tiers.
#
# Tier 1 ("primary"): explicitly, individually exercised by
# ``tests/test_harness_broker.py`` across install/uninstall/detect/verify and
# backed by the real MCP conformance smoke tests in :func:`verify_harness`.
# Tier 2: dedicated render/upsert/detect codepaths with real (if lighter)
# per-harness test coverage.
# Tier 3: functional but riding on a shared codepath (JSON harness format or
# the gemini-cli-shaped config) with no harness-specific test coverage today,
# or only smoke-level coverage. This mapping is metadata only -- it does not
# gate install/uninstall/verify behavior, and it is intentionally
# conservative: a harness only earns Tier 1 once it has the same install +
# verify conformance depth as codex/claude-code/cursor.
HARNESS_TIERS: Dict[str, int] = {
    "codex": 1,
    "claude-code": 1,
    "cursor": 1,
    "opencode": 2,
    "openclaw": 2,
    "cline": 3,
    "windsurf": 3,
    "gemini-cli": 3,
    "antigravity": 3,
}


def harness_tier(harness: str) -> int:
    """Return the conformance tier (1/2/3) for *harness*.

    Accepts the same aliases as the rest of the harness broker (e.g.
    ``"claude"`` -> ``"claude-code"``) and raises the same ``ValueError`` as
    :func:`build_install_plan` for unsupported names.
    """

    normalized = _normalize_harness(harness)
    return HARNESS_TIERS[normalized]


@dataclass(frozen=True)
class MCPServerSpec:
    """A normalized local stdio MCP server declaration."""

    name: str = "hydra"
    command: str = sys.executable
    args: List[str] = field(default_factory=lambda: ["-m", "hydra_aci.mcp_server"])
    env: Dict[str, str] = field(default_factory=dict)
    server_type: str = "stdio"

    def as_mcp_json(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "type": self.server_type,
            "command": self.command,
            "args": list(self.args),
        }
        if self.env:
            data["env"] = dict(self.env)
        return data


@dataclass(frozen=True)
class InstallPlan:
    """Rendered config change for a single harness."""

    harness: str
    config_path: Path
    format: str
    rendered: str
    server_name: str = "hydra"
    plan_only: bool = False
    instructions: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class InstallResult:
    """Result from applying an install plan."""

    harness: str
    config_path: Path
    changed: bool
    dry_run: bool
    rendered: str
    plan_only: bool = False
    backup_path: Optional[Path] = None


@dataclass(frozen=True)
class UninstallResult:
    """Result from removing Hydra's MCP server declaration from one harness."""

    harness: str
    config_path: Path
    changed: bool
    removed: bool
    dry_run: bool
    rendered: str
    backup_path: Optional[Path] = None


# LLM-provider secret env-var names that must never be baked into a
# persisted harness config file (project-scoped .mcp.json, ~/.codex/config.toml,
# etc). This is the single chokepoint both install_harness() and
# setup_harnesses() funnel through via build_mcp_server_spec().
_LLM_PROVIDER_SECRET_ENV_NAMES = frozenset(
    {"GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"}
)


def _reject_llm_provider_secrets_in_env(env: Optional[Dict[str, str]]) -> None:
    """Raise ValueError with one exact remediation if *env* contains a known
    LLM-provider secret env-var name."""
    if not env:
        return
    offending = sorted(set(env) & _LLM_PROVIDER_SECRET_ENV_NAMES)
    if offending:
        raise ValueError(
            "GEMINI_API_KEY/OPENAI_API_KEY/ANTHROPIC_API_KEY/HYDRA_LLM_API_KEY "
            "must not be baked into a harness config file; set it as a real "
            "environment variable or store it in the OS keychain instead "
            f"(offending key(s): {', '.join(offending)})."
        )


def build_mcp_server_spec(
    *,
    name: str = "hydra",
    command: Optional[str] = None,
    args: Optional[Iterable[str]] = None,
    env: Optional[Dict[str, str]] = None,
    authorize: bool = False,
    use_native_cli: bool = False,
) -> MCPServerSpec:
    """Build Hydra's local stdio MCP server spec for harness config files."""

    _reject_llm_provider_secrets_in_env(env)
    if use_native_cli and command is not None:
        raise ValueError("use_native_cli cannot be combined with an explicit command.")
    final_command = "hydra-mcp" if use_native_cli else (command or sys.executable)
    default_args: List[str] = [] if use_native_cli else ["-m", "hydra_aci.mcp_server"]
    final_args = list(args) if args is not None else default_args
    if authorize and "--authorize" not in final_args:
        final_args.append("--authorize")
    return MCPServerSpec(
        name=name,
        command=final_command,
        args=final_args,
        env=dict(env or {}),
    )


def default_config_path(
    harness: str,
    *,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    scope: Optional[str] = None,
) -> Path:
    """Return the conventional user config path for a supported harness."""

    harness = _normalize_harness(harness)
    home = Path(home) if home is not None else Path.home()
    cwd = Path(cwd) if cwd is not None else Path.cwd()
    normalized_scope = _normalize_scope(scope)
    if normalized_scope is not None:
        return _scoped_config_path(harness, normalized_scope, home, cwd)
    if harness == "codex":
        return home / ".codex" / "config.toml"
    if harness in JSON_HARNESSES:
        return cwd / ".mcp.json"
    if harness == "gemini-cli":
        return cwd / ".gemini" / "settings.json"
    if harness == "antigravity":
        return home / ".gemini" / "config" / "mcp_config.json"
    if harness == "opencode":
        return cwd / "opencode.json"
    if harness == "openclaw":
        return _default_openclaw_config_path(home)
    raise ValueError(f"Unsupported harness: {harness}")


def build_install_plan(
    harness: str,
    *,
    config_path: Optional[Path] = None,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    scope: Optional[str] = None,
    name: str = "hydra",
    command: Optional[str] = None,
    args: Optional[Iterable[str]] = None,
    env: Optional[Dict[str, str]] = None,
    authorize: bool = False,
    use_native_cli: bool = False,
) -> InstallPlan:
    """Render the config payload required to expose Hydra to *harness*."""

    harness = _normalize_harness(harness)
    spec = build_mcp_server_spec(
        name=name,
        command=command,
        args=args,
        env=env,
        authorize=authorize,
        use_native_cli=use_native_cli,
    )
    path = Path(config_path) if config_path is not None else default_config_path(
        harness,
        home=home,
        cwd=cwd,
        scope=scope,
    )

    if harness == "codex":
        return InstallPlan(
            harness=harness,
            config_path=path,
            format="toml",
            rendered=_render_codex_toml(spec),
            server_name=name,
            instructions=["Restart Codex or reload MCP tools after installation."],
        )

    if harness in JSON_HARNESSES:
        return InstallPlan(
            harness=harness,
            config_path=path,
            format="json",
            rendered=json.dumps({"mcpServers": {name: spec.as_mcp_json()}}, indent=2, sort_keys=True),
            server_name=name,
            instructions=[f"Restart {harness} or reload MCP servers after installation."],
        )

    if harness in {"gemini-cli", "antigravity"}:
        return InstallPlan(
            harness=harness,
            config_path=path,
            format="gemini-json",
            rendered=json.dumps({"mcpServers": {name: _gemini_server_json(spec)}}, indent=2, sort_keys=True),
            server_name=name,
            instructions=[
                "Restart Gemini CLI or run /mcp after installation."
                if harness == "gemini-cli"
                else "Restart Antigravity or reload MCP tools after installation."
            ],
        )

    if harness == "opencode":
        return InstallPlan(
            harness=harness,
            config_path=path,
            format="opencode-json",
            rendered=json.dumps(_opencode_config_json(spec), indent=2, sort_keys=True),
            server_name=name,
            instructions=["Restart OpenCode after installation."],
        )

    if harness == "openclaw":
        return InstallPlan(
            harness=harness,
            config_path=path,
            format="json5",
            rendered=_render_openclaw_json5(spec),
            server_name=name,
            instructions=[
                "OpenClaw uses agent-scoped config under mcp.servers.",
                "Hydra updates empty or strict-JSON agent configs; comment-heavy JSON5 requires manual edit.",
            ],
        )

    raise ValueError(f"Unsupported harness: {harness}")


def install_browser(
    *,
    browsers: tuple[str, ...] = ("chromium",),
    run: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Provision Playwright and the browser binary Hydra's default backend needs.

    The lightweight core distribution intentionally omits Playwright, while any
    target without a discoverable structured surface needs the browser-as-probe
    path. An explicit ``hydra install-browser`` therefore bootstraps the bounded
    Playwright dependency when necessary and then installs Chromium. The command
    never invokes a shell and never needs a third-party API credential.

    Never raises -- returns a ``{"ok": bool, "detail": str, ...}`` report so the
    CLI can print clean JSON even on failure. ``run`` is an injectable
    subprocess runner for tests (mirrors
    :func:`hydra_aci.authorization._install_stealth_backends`).
    """
    runner = run if run is not None else subprocess.run
    dependency_command: Optional[List[str]] = None
    if importlib.util.find_spec("playwright") is None:
        dependency_command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "playwright>=1.50,<2",
        ]
        try:
            runner(dependency_command, check=True)
        except Exception as exc:  # noqa: BLE001 - report, never raise
            return {
                "ok": False,
                "stage": "dependency",
                "detail": f"playwright dependency install failed: {exc}",
                "command": dependency_command,
            }
    cmd = [sys.executable, "-m", "playwright", "install", *browsers]
    try:
        runner(cmd, check=True)
        return {
            "ok": True,
            "stage": "complete",
            "detail": f"installed: {', '.join(browsers)}",
            "command": cmd,
            "dependency_command": dependency_command,
        }
    except Exception as exc:  # noqa: BLE001 - report, never raise
        return {
            "ok": False,
            "stage": "browser",
            "detail": f"playwright browser install failed: {exc}",
            "command": cmd,
            "dependency_command": dependency_command,
        }


def install_harness(
    harness: str,
    *,
    config_path: Optional[Path] = None,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    scope: Optional[str] = None,
    name: str = "hydra",
    command: Optional[str] = None,
    args: Optional[Iterable[str]] = None,
    env: Optional[Dict[str, str]] = None,
    authorize: bool = False,
    dry_run: bool = False,
    backup: bool = False,
    use_native_cli: bool = False,
) -> InstallResult:
    """Install or update Hydra's MCP server declaration for *harness*."""

    plan = build_install_plan(
        harness,
        config_path=config_path,
        home=home,
        cwd=cwd,
        scope=scope,
        name=name,
        command=command,
        args=args,
        env=env,
        authorize=authorize,
        use_native_cli=use_native_cli,
    )
    if plan.plan_only:
        raise NotImplementedError(
            f"{plan.harness} is plan-only because safe JSON5 writes are not implemented."
        )

    current = _read_config_text(plan.config_path) if plan.config_path.exists() else ""
    if plan.format == "toml":
        new_text = _upsert_codex_block(current, plan.rendered, plan.server_name)
    elif plan.format == "json":
        new_text = _upsert_mcp_json(current, plan.rendered, plan.server_name)
    elif plan.format == "gemini-json":
        new_text = _upsert_gemini_json(current, plan.rendered, plan.server_name)
    elif plan.format == "opencode-json":
        new_text = _upsert_opencode_json(current, plan.rendered, plan.server_name)
    elif plan.format == "json5":
        new_text = _upsert_openclaw_json(current, plan.rendered, plan.server_name)
    else:
        raise ValueError(f"Unsupported install format: {plan.format}")

    changed = current != new_text
    backup_path: Optional[Path] = None
    if changed and not dry_run:
        plan.config_path.parent.mkdir(parents=True, exist_ok=True)
        if backup and plan.config_path.exists():
            backup_path = _write_config_backup(plan.config_path, current)
        _write_text_atomic(plan.config_path, new_text)

    return InstallResult(
        harness=plan.harness,
        config_path=plan.config_path,
        changed=changed,
        dry_run=dry_run,
        rendered=new_text if plan.config_path.exists() else plan.rendered,
        plan_only=plan.plan_only,
        backup_path=backup_path,
    )


def uninstall_harness(
    harness: str,
    *,
    config_path: Optional[Path] = None,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    scope: Optional[str] = None,
    name: str = "hydra",
    dry_run: bool = False,
    backup: bool = False,
) -> UninstallResult:
    """Remove Hydra's MCP server declaration for *harness* if present."""

    plan = build_install_plan(
        harness,
        config_path=config_path,
        home=home,
        cwd=cwd,
        scope=scope,
        name=name,
    )
    current = _read_config_text(plan.config_path) if plan.config_path.exists() else ""

    if plan.format == "toml":
        new_text = _remove_codex_block(current, plan.server_name)
    elif plan.format in {"json", "gemini-json"}:
        new_text = _remove_mcp_json(current, plan.server_name)
    elif plan.format == "opencode-json":
        new_text = _remove_opencode_json(current, plan.server_name)
    elif plan.format == "json5":
        new_text = _remove_openclaw_json(current, plan.server_name)
    else:
        raise ValueError(f"Unsupported uninstall format: {plan.format}")

    changed = current != new_text
    backup_path: Optional[Path] = None
    if changed and not dry_run:
        plan.config_path.parent.mkdir(parents=True, exist_ok=True)
        if backup and plan.config_path.exists():
            backup_path = _write_config_backup(plan.config_path, current)
        _write_text_atomic(plan.config_path, new_text)

    return UninstallResult(
        harness=plan.harness,
        config_path=plan.config_path,
        changed=changed,
        removed=changed,
        dry_run=dry_run,
        rendered=new_text,
        backup_path=backup_path,
    )


def setup_harnesses(
    harnesses: Iterable[str],
    *,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    name: str = "hydra",
    command: Optional[str] = None,
    args: Optional[Iterable[str]] = None,
    env: Optional[Dict[str, str]] = None,
    authorize: bool = False,
    backup: bool = False,
    use_native_cli: bool = False,
    verify: bool = True,
    timeout_seconds: float = 10.0,
    execute_smoke: bool = False,
    session_smoke: bool = False,
    realtime_smoke: bool = False,
) -> Dict[str, Any]:
    """Install Hydra into multiple harnesses and optionally verify them.

    This is the public "one command to usable" orchestrator behind
    ``hydra-connect setup`` and ``hydra-setup``. It keeps each harness result
    independent so one unsupported or malformed config does not hide the status
    of the other integrations.
    """

    requested = [_normalize_harness(harness) for harness in harnesses]
    resolved_home = Path(home) if home is not None else Path.home()
    resolved_cwd = Path(cwd) if cwd is not None else Path.cwd()
    results: List[Dict[str, Any]] = []

    for harness in requested:
        row: Dict[str, Any] = {
            "harness": harness,
            "ok": False,
            "installed": False,
            "changed": False,
            "config_path": None,
            "verify": None,
            "error": None,
        }
        try:
            install = install_harness(
                harness,
                home=resolved_home,
                cwd=resolved_cwd,
                name=name,
                command=command,
                args=args,
                env=env,
                authorize=authorize,
                backup=backup,
                use_native_cli=use_native_cli,
            )
            row.update(
                {
                    "installed": True,
                    "changed": install.changed,
                    "config_path": str(install.config_path),
                }
            )
            if verify:
                verification = verify_harness(
                    harness,
                    config_path=install.config_path,
                    name=name,
                    timeout_seconds=timeout_seconds,
                    execute_smoke=execute_smoke,
                    session_smoke=session_smoke,
                    realtime_smoke=realtime_smoke,
                    home=resolved_home,
                    cwd=resolved_cwd,
                )
                row["verify"] = verification
                row["ok"] = bool(verification.get("ok"))
                if not row["ok"]:
                    row["error"] = "; ".join(
                        str(item) for item in verification.get("remediation", [])
                    )
            else:
                row["ok"] = True
        except Exception as exc:
            row["error"] = str(exc)
        results.append(row)

    failed = sum(1 for row in results if not row.get("ok"))
    installed = sum(1 for row in results if row.get("installed"))
    changed = sum(1 for row in results if row.get("changed"))
    return {
        "ok": failed == 0,
        "python": sys.executable,
        "home": str(resolved_home),
        "cwd": str(resolved_cwd),
        "server_name": name,
        "verify_enabled": verify,
        "summary": {
            "requested": len(requested),
            "installed": installed,
            "changed": changed,
            "failed": failed,
        },
        "results": results,
    }


def doctor(
    *,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    name: str = "hydra",
    process_timeout_seconds: float = 10.0,
) -> Dict[str, Any]:
    """Return a machine-readable first-run readiness report.

    Parameters
    ----------
    home:
        Optional home directory override used for user-scoped harness configs.
    cwd:
        Optional project directory override used for project-scoped harness
        configs.
    name:
        MCP server name to look for in harness config files.

    Returns
    -------
    dict
        Redaction-safe readiness report with import checks, MCP launch command,
        harness setup summary, authorization posture, remediation, and next
        steps for public testers.
    """

    from .authorization import authorization_status

    resolved_home = Path(home) if home is not None else Path.home()
    resolved_cwd = Path(cwd) if cwd is not None else Path.cwd()
    checks = {
        "hydra_aci.sdk": _check_import("hydra_aci.sdk"),
        "hydra_aci.mcp_server": _check_import("hydra_aci.mcp_server"),
        "hydra_aci.mcp_engine": _check_import("hydra_aci.mcp_engine"),
        "playwright": _check_import("playwright.async_api"),
        "cryptography": _check_import("cryptography"),
        "httpx": _check_import("httpx"),
        "websockets": _check_import("websockets"),
    }
    for check_name, check in checks.items():
        check["required"] = check_name != "playwright"
    commands = {
        "stdio_module": {
            "ok": bool(checks["hydra_aci.mcp_server"]["ok"]),
            "detail": f"{sys.executable} -m hydra_aci.mcp_server",
            "command": [sys.executable, "-m", "hydra_aci.mcp_server"],
        },
        "hydra-connect": _check_command("hydra-connect"),
        "hydra-setup": _check_command("hydra-setup"),
        "hydra-mcp": _check_command("hydra-mcp"),
        "hydra-authorize": _check_command("hydra-authorize"),
    }
    detection = detect_harnesses(home=resolved_home, cwd=resolved_cwd, name=name)
    harnesses = [
        row for row in detection.get("harnesses", [])
        if isinstance(row, dict)
    ]
    configured = sorted(
        str(row.get("harness"))
        for row in harnesses
        if row.get("hydra_installed")
    )
    process_timeout = max(0.1, min(float(process_timeout_seconds), 30.0))
    processes = _doctor_probe_configured_processes(
        harnesses,
        home=resolved_home,
        cwd=resolved_cwd,
        name=name,
        timeout_seconds=process_timeout,
    )
    parse_errors = [
        {
            "harness": row.get("harness"),
            "config_path": row.get("config_path"),
            "error": row.get("parse_error"),
        }
        for row in harnesses
        if row.get("parse_error")
    ]
    configs_found = sum(1 for row in harnesses if row.get("config_exists"))
    package_health = all(
        item["ok"] for item in checks.values() if item.get("required", True)
    )
    mcp_stdio_ready = bool(commands["stdio_module"]["ok"])
    configured_ready = bool(configured)
    launchable = any(bool(row.get("launchable")) for row in processes)
    protocol_ready = any(bool(row.get("protocol_ready")) for row in processes)
    session_ready = any(bool(row.get("session_ready")) for row in processes)
    auth = authorization_status()
    readiness = {
        "package_health": package_health,
        "mcp_stdio_ready": mcp_stdio_ready,
        "configured": configured_ready,
        "launchable": launchable,
        "protocol_ready": protocol_ready,
        "session_ready": session_ready,
        "ready_for_harness_use": session_ready,
        "advanced_authorized": bool(auth.get("authorized")),
        "status": (
            "ready_for_harness_use"
            if package_health and mcp_stdio_ready and session_ready
            else "configured_but_unready"
            if package_health and mcp_stdio_ready and configured_ready
            else "ready_to_configure"
            if package_health and mcp_stdio_ready
            else "needs_attention"
        ),
    }
    harness_summary = {
        "supported_harnesses": len(SUPPORTED_HARNESSES),
        "configs_found": configs_found,
        "configured_harnesses": len(configured),
        "configured": configured,
        "launchable_harnesses": sum(bool(row.get("launchable")) for row in processes),
        "protocol_ready_harnesses": sum(bool(row.get("protocol_ready")) for row in processes),
        "session_ready_harnesses": sum(bool(row.get("session_ready")) for row in processes),
        "process_timeout_seconds": process_timeout,
        "processes": processes,
        "parse_errors": parse_errors,
    }
    remediation = _doctor_remediation(checks, commands, harness_summary)
    next_steps = _doctor_next_steps(readiness, harness_summary, commands, auth)
    return {
        "ok": package_health and mcp_stdio_ready and (not configured_ready or session_ready),
        "python": sys.executable,
        "python_prefix": sys.prefix,
        "venv": sys.prefix != getattr(sys, "base_prefix", sys.prefix),
        "cwd": str(resolved_cwd),
        "home": str(resolved_home),
        "server_name": name,
        "readiness": readiness,
        "checks": checks,
        "commands": commands,
        "authorization": auth,
        "harness_summary": harness_summary,
        "remediation": remediation,
        "next_steps": next_steps,
        "supported_harnesses": sorted(SUPPORTED_HARNESSES),
    }


def _doctor_probe_configured_processes(
    harnesses: Iterable[Dict[str, Any]],
    *,
    home: Path,
    cwd: Path,
    name: str,
    timeout_seconds: float,
) -> List[Dict[str, Any]]:
    """Probe configured commands while returning no stderr, argv secrets, or env values."""
    summaries: List[Dict[str, Any]] = []
    for row in harnesses:
        if not row.get("hydra_installed") or not row.get("config_path"):
            continue
        harness = str(row.get("harness"))
        command = row.get("hydra_command")
        try:
            report = verify_harness(
                harness,
                config_path=Path(str(row["config_path"])),
                name=name,
                timeout_seconds=timeout_seconds,
                home=home,
                cwd=cwd,
            )
        except Exception:  # pragma: no cover - verify_harness is fail-soft
            summaries.append(
                {
                    "harness": harness,
                    "config_path": str(row["config_path"]),
                    "configured": True,
                    "launchable": False,
                    "protocol_ready": False,
                    "session_ready": False,
                    "tool_count": 0,
                    "stale_module": _is_stale_hydra_module_command(command),
                    "failure_stage": "probe",
                }
            )
            continue

        checks = report.get("checks") if isinstance(report, dict) else {}
        checks = checks if isinstance(checks, dict) else {}

        def passed(check: str) -> bool:
            detail = checks.get(check)
            return isinstance(detail, dict) and bool(detail.get("ok"))

        process_started = passed("process_started")
        launchable = process_started and passed("process_exit")
        protocol_ready = launchable and passed("initialize") and passed("tools_list")
        session_ready = protocol_ready and passed("required_tools")
        failure_stage = next(
            (
                stage
                for stage in (
                    "config_exists",
                    "config_parse",
                    "hydra_configured",
                    "command_present",
                    "process_started",
                    "process_exit",
                    "initialize",
                    "tools_list",
                    "required_tools",
                )
                if not passed(stage)
            ),
            None,
        )
        tools = report.get("tools") if isinstance(report, dict) else []
        summaries.append(
            {
                "harness": harness,
                "config_path": str(row["config_path"]),
                "configured": True,
                "launchable": launchable,
                "protocol_ready": protocol_ready,
                "session_ready": session_ready,
                "tool_count": len(tools) if isinstance(tools, list) else 0,
                "stale_module": _is_stale_hydra_module_command(command),
                "failure_stage": failure_stage,
            }
        )
    return summaries


def _is_stale_hydra_module_command(command: Any) -> bool:
    parts = command if isinstance(command, list) else [command]
    return any(str(part).strip() == "hydra.mcp_server" for part in parts if part is not None)


def detect_harnesses(
    *,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    name: str = "hydra",
) -> Dict[str, Any]:
    """Detect supported harness config paths and existing Hydra MCP entries."""

    resolved_home = Path(home) if home is not None else Path.home()
    resolved_cwd = Path(cwd) if cwd is not None else Path.cwd()
    harness_rows: List[Dict[str, Any]] = []
    for harness in sorted(SUPPORTED_HARNESSES):
        path: Optional[Path]
        path_resolution_error = None
        try:
            path = default_config_path(harness, home=resolved_home, cwd=resolved_cwd)
        except ValueError as exc:
            path = None
            path_resolution_error = str(exc)
        row: Dict[str, Any] = {
            "harness": harness,
            "scope": _harness_scope(harness),
            "config_path": str(path) if path is not None else None,
            "config_exists": path.exists() if path is not None else False,
            "mcp_server_names": [],
            "hydra_installed": False,
            "hydra_command": None,
            "path_resolution_error": path_resolution_error,
            "parse_error": None,
        }
        if path is None:
            harness_rows.append(row)
            continue
        if path.exists():
            try:
                server_names, hydra_command = _detect_mcp_servers(
                    harness,
                    _read_config_text(path),
                    name,
                )
                row["mcp_server_names"] = server_names
                row["hydra_installed"] = name in server_names
                row["hydra_command"] = hydra_command
            except Exception as exc:
                row["parse_error"] = str(exc)
        harness_rows.append(row)

    base_prefix = getattr(sys, "base_prefix", sys.prefix)
    return {
        "python": sys.executable,
        "python_prefix": sys.prefix,
        "venv": sys.prefix != base_prefix,
        "cwd": str(resolved_cwd),
        "home": str(resolved_home),
        "server_name": name,
        "harnesses": harness_rows,
    }


def verify_harness(
    harness: str,
    *,
    config_path: Optional[Path] = None,
    name: str = "hydra",
    timeout_seconds: float = 5.0,
    required_tools: Optional[Iterable[str]] = None,
    execute_smoke: bool = False,
    session_smoke: bool = False,
    realtime_smoke: bool = False,
    smoke_target: Optional[str] = None,
    smoke_goal: str = "hydra smoke status",
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
) -> Dict[str, Any]:
    """Spawn the configured MCP server and verify basic MCP tool discovery."""

    harness = _normalize_harness(harness)
    resolved_home = Path(home) if home is not None else Path.home()
    resolved_cwd = Path(cwd) if cwd is not None else Path.cwd()
    path = Path(config_path) if config_path is not None else default_config_path(
        harness,
        home=resolved_home,
        cwd=resolved_cwd,
    )
    required = list(required_tools or ["navigate", "hydra_execute"])
    checks: Dict[str, Dict[str, Any]] = {}

    def mark(check: str, ok: bool, detail: str = "") -> None:
        checks[check] = {"ok": bool(ok), "detail": detail}

    report: Dict[str, Any] = {
        "ok": False,
        "harness": harness,
        "server_name": name,
        "config_path": str(path),
        "command": None,
        "tools": [],
        "execute_smoke": None,
        "session_smoke": None,
        "realtime_smoke": None,
        "remediation": [],
        "checks": checks,
        "stdout_lines": 0,
        "stderr": "",
    }

    def finish() -> Dict[str, Any]:
        report["ok"] = bool(checks) and all(check["ok"] for check in checks.values())
        report["remediation"] = _verify_remediation(report)
        return report

    if not path.exists():
        mark("config_exists", False, "config file does not exist")
        return finish()
    mark("config_exists", True, "config file found")

    try:
        server = _configured_server(harness, _read_config_text(path), name)
    except Exception as exc:
        mark("config_parse", False, str(exc))
        return finish()
    mark("config_parse", True, "config parsed")

    if server is None:
        mark("hydra_configured", False, f"server {name!r} not found")
        return finish()
    mark("hydra_configured", True, f"server {name!r} found")

    argv = _server_argv(server)
    if not argv:
        mark("command_present", False, "server command is missing")
        return finish()
    report["command"] = argv
    mark("command_present", True, "server command resolved")

    env = os.environ.copy()
    server_env = server.get("env") or server.get("environment") or {}
    if isinstance(server_env, dict):
        env.update({str(key): str(value) for key, value in server_env.items()})

    proc: Optional[subprocess.Popen[str]] = None
    try:
        smoke_context = (
            _local_hydra_smoke_fixture()
            if (execute_smoke or realtime_smoke) and smoke_target is None
            else _local_hydra_session_smoke_fixture()
            if session_smoke and smoke_target is None
            else contextlib.nullcontext(None)
        )
        with smoke_context as fixture:
            effective_smoke_target = smoke_target
            effective_smoke_goal = smoke_goal
            if isinstance(fixture, dict):
                effective_smoke_target = fixture["target"]
                effective_smoke_goal = fixture["goal"]
            messages = _verify_messages(
                execute_smoke=execute_smoke,
                session_smoke=session_smoke,
                realtime_smoke=realtime_smoke,
                smoke_target=effective_smoke_target,
                smoke_goal=effective_smoke_goal,
            )
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
                cwd=str(resolved_cwd),
            )
            stdout, stderr = proc.communicate(messages, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        stdout = (
            exc.output.decode("utf-8", errors="replace")
            if isinstance(exc.output, bytes)
            else exc.output or ""
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else exc.stderr or ""
        )
        if proc is not None:
            try:
                proc.kill()
                stdout, stderr = proc.communicate()
            except Exception:
                stdout, stderr = stdout or "", stderr or ""
        mark("process_started", True, "process started but timed out")
        mark("process_exit", False, f"timed out after {timeout_seconds:g}s")
        report["stderr"] = (stderr or "")[-4000:]
        report["stdout_lines"] = len((stdout or "").splitlines())
        return finish()
    except Exception as exc:
        mark("process_started", False, str(exc))
        return finish()

    mark("process_started", True, "process launched")
    report["stderr"] = (stderr or "")[-4000:]
    report["stdout_lines"] = len((stdout or "").splitlines())
    mark(
        "process_exit",
        proc.returncode == 0,
        f"exit code {proc.returncode}",
    )

    responses = _jsonrpc_responses(stdout)
    ordered_messages = _jsonrpc_messages(stdout)
    initialize = responses.get(1)
    if isinstance(initialize, dict) and "result" in initialize:
        mark("initialize", True, "initialize returned result")
    else:
        detail = _jsonrpc_error_detail(initialize) if initialize else "missing initialize response"
        mark("initialize", False, detail)

    tools_response = responses.get(2)
    tool_names = _tool_names_from_response(tools_response)
    report["tools"] = tool_names
    if tool_names:
        mark("tools_list", True, f"{len(tool_names)} tools returned")
    else:
        detail = _jsonrpc_error_detail(tools_response) if tools_response else "missing tools/list response"
        mark("tools_list", False, detail)

    ping_response = responses.get(7)
    if isinstance(ping_response, dict) and isinstance(ping_response.get("result"), dict):
        mark("ping", True, "ping returned empty result")
    else:
        detail = _jsonrpc_error_detail(ping_response) if ping_response else "missing ping response"
        mark("ping", False, detail)

    prompts_response = responses.get(13)
    prompt_names = _prompt_names_from_response(prompts_response)
    report["prompts"] = prompt_names
    required_prompts = {
        "hydra_execute_web_task",
        "hydra_mount_web_session",
        "hydra_inspect_current_session",
    }
    missing_prompts = sorted(required_prompts.difference(prompt_names))
    mark(
        "prompts_list",
        not missing_prompts,
        (
            f"{len(prompt_names)} prompts returned"
            if not missing_prompts
            else "missing: " + ", ".join(missing_prompts)
        ),
    )

    prompt_result = _prompt_get_result(responses.get(14))
    report["prompt_smoke"] = prompt_result
    mark(
        "hydra_prompt_get",
        bool(prompt_result.get("ok")),
        str(prompt_result.get("detail", "")),
    )

    missing = [tool for tool in required if tool not in tool_names]
    mark(
        "required_tools",
        not missing,
        "all required tools present" if not missing else "missing: " + ", ".join(missing),
    )

    if execute_smoke:
        smoke_response = responses.get(3)
        smoke_result = _execute_smoke_result(smoke_response)
        report["execute_smoke"] = smoke_result
        mark(
            "hydra_execute_smoke",
            bool(smoke_result.get("ok")),
            str(smoke_result.get("detail", "")),
        )

    if session_smoke:
        session_result = _session_smoke_result(
            navigate_response=responses.get(4),
            post_navigate_tools_response=responses.get(5),
            resources_response=responses.get(10),
            resource_read_response=responses.get(11),
            capability_read_response=responses.get(15),
            resource_subscribe_response=responses.get(12),
            dynamic_tool_response=responses.get(6),
            notifications=_jsonrpc_notifications(stdout),
            initial_tool_names=tool_names,
        )
        report["session_smoke"] = session_result
        mark(
            "mcp_session_smoke",
            bool(session_result.get("ok")),
            str(session_result.get("detail", "")),
        )

    if realtime_smoke:
        realtime_result = _realtime_smoke_result(
            realtime_response=responses.get(9),
            ordered_messages=ordered_messages,
            progress_token="hydra-connect-realtime",
        )
        report["realtime_smoke"] = realtime_result
        mark(
            "mcp_realtime_smoke",
            bool(realtime_result.get("ok")),
            str(realtime_result.get("detail", "")),
        )

    return finish()


# Task 15: harness x capability compatibility matrix.
#
# Every status in the matrix is derived from a real ``verify_harness(...)``
# report -- never hand-typed. Callers that have not run verification for a
# harness get an honest "UNKNOWN" rather than a fabricated claim; this keeps
# the matrix compatible with the gated-claim rendering pattern used by
# ``scripts/render_claims.py`` (render a claim only when the evidence
# supports it, otherwise emit the honest placeholder).
COMPATIBILITY_STATUSES = ("PASS", "PARTIAL", "UNSUPPORTED", "UNKNOWN")
COMPATIBILITY_CAPABILITIES = (
    "mcp_install",
    "execute_smoke",
    "session",
    "realtime_progress",
    "resources",
    "dynamic_tools",
)


def build_compatibility_matrix(
    results: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
    *,
    harnesses: Optional[Iterable[str]] = None,
) -> Dict[str, Dict[str, str]]:
    """Build the harness x capability compatibility matrix.

    *results* maps a harness name (as passed in, alias or canonical) to the
    ``Dict[str, Any]`` report returned by :func:`verify_harness` for that
    harness. When *results* is ``None`` (or a harness has no entry in it),
    every capability for that harness is reported as ``"UNKNOWN"`` -- this
    function never fabricates a ``PASS``/``PARTIAL``/``UNSUPPORTED`` claim
    without a real verify report to derive it from.
    """

    names = harnesses if harnesses is not None else sorted(SUPPORTED_HARNESSES)
    reports_by_canonical: Dict[str, Optional[Dict[str, Any]]] = {}
    if isinstance(results, dict):
        for key, report in results.items():
            try:
                reports_by_canonical[_normalize_harness(str(key))] = report
            except ValueError:
                continue

    matrix: Dict[str, Dict[str, str]] = {}
    for harness in names:
        canonical = _normalize_harness(harness)
        report = reports_by_canonical.get(canonical)
        matrix[canonical] = {
            "mcp_install": _matrix_mcp_install_status(report),
            "execute_smoke": _matrix_execute_smoke_status(report),
            "session": _matrix_session_status(report),
            "realtime_progress": _matrix_realtime_progress_status(report),
            "resources": _matrix_resources_status(report),
            "dynamic_tools": _matrix_dynamic_tools_status(report),
        }
    return matrix


def _matrix_check_flags(
    report: Optional[Dict[str, Any]], check_names: Iterable[str]
) -> List[bool]:
    if not isinstance(report, dict):
        return []
    checks = report.get("checks")
    if not isinstance(checks, dict):
        return []
    flags: List[bool] = []
    for name in check_names:
        check = checks.get(name)
        if isinstance(check, dict) and "ok" in check:
            flags.append(bool(check.get("ok")))
    return flags


def _matrix_status_from_flags(flags: List[bool]) -> str:
    if not flags:
        return "UNKNOWN"
    if all(flags):
        return "PASS"
    if any(flags):
        return "PARTIAL"
    return "UNSUPPORTED"


def _matrix_mcp_install_status(report: Optional[Dict[str, Any]]) -> str:
    flags = _matrix_check_flags(
        report,
        ("config_exists", "config_parse", "hydra_configured", "command_present"),
    )
    return _matrix_status_from_flags(flags)


def _matrix_execute_smoke_status(report: Optional[Dict[str, Any]]) -> str:
    if not isinstance(report, dict):
        return "UNKNOWN"
    smoke = report.get("execute_smoke")
    if not isinstance(smoke, dict):
        return "UNKNOWN"
    if bool(smoke.get("ok")):
        return "PASS"
    tools_ok = _matrix_check_flags(report, ("tools_list",))
    return "PARTIAL" if any(tools_ok) else "UNSUPPORTED"


def _matrix_session_status(report: Optional[Dict[str, Any]]) -> str:
    if not isinstance(report, dict):
        return "UNKNOWN"
    session = report.get("session_smoke")
    if not isinstance(session, dict):
        return "UNKNOWN"
    if bool(session.get("ok")):
        return "PASS"
    return "PARTIAL" if bool(session.get("notification_received")) else "UNSUPPORTED"


def _matrix_realtime_progress_status(report: Optional[Dict[str, Any]]) -> str:
    if not isinstance(report, dict):
        return "UNKNOWN"
    realtime = report.get("realtime_smoke")
    if not isinstance(realtime, dict):
        return "UNKNOWN"
    if bool(realtime.get("ok")):
        return "PASS"
    partial = bool(realtime.get("progress_received")) or bool(realtime.get("log_received"))
    return "PARTIAL" if partial else "UNSUPPORTED"


def _matrix_resources_status(report: Optional[Dict[str, Any]]) -> str:
    if not isinstance(report, dict):
        return "UNKNOWN"
    session = report.get("session_smoke")
    if not isinstance(session, dict):
        return "UNKNOWN"
    flags = [
        bool(session.get("resource_notification_received")),
        bool(_nested_ok(session.get("resource_read"))),
        bool(_nested_ok(session.get("capability_read"))),
        bool(_nested_ok(session.get("resource_subscribe"))),
    ]
    return _matrix_status_from_flags(flags)


def _matrix_dynamic_tools_status(report: Optional[Dict[str, Any]]) -> str:
    if not isinstance(report, dict):
        return "UNKNOWN"
    session = report.get("session_smoke")
    if not isinstance(session, dict):
        return "UNKNOWN"
    flags = [
        bool(session.get("dynamic_tool_count")),
        bool(_nested_ok(session.get("dynamic_tool_call"))),
    ]
    return _matrix_status_from_flags(flags)


def _nested_ok(value: Any) -> bool:
    return isinstance(value, dict) and bool(value.get("ok"))


# Task 15: capability manifest + negotiation.
#
# ``hydra_capability_manifest`` reflects the capabilities the shared
# real-time MCP engine (``hydra_aci/mcp_engine.py``) and its transports
# (``hydra_aci/mcp_server.py``, ``hydra_aci/mcp_http_server.py``) actually
# implement: dynamic tool synthesis with ``tools/list_changed``, redaction-safe
# session/capability resources with ``resources/list_changed`` and
# ``resources/subscribe``, static prompts, request-scoped progress
# notifications, ``notifications/cancelled`` handling, mid-tool-call
# elicitation, and redaction-safe logging.
def hydra_capability_manifest() -> Dict[str, Any]:
    """Return the MCP capabilities Hydra advertises."""

    return {
        "protocol_version": MCP_PROTOCOL_VERSION,
        "supported_protocol_versions": list(MCP_SUPPORTED_PROTOCOL_VERSIONS),
        "tools": {"supported": True, "list_changed": True, "dynamic": True},
        "resources": {"supported": True, "list_changed": True, "subscribe": True},
        "prompts": {"supported": True, "list_changed": False},
        "progress": True,
        "cancellation": True,
        "elicitation": True,
        "logging": True,
    }


def negotiate(client_caps: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Negotiate protocol version + capability usage against *client_caps*.

    *client_caps* mirrors the shape of an MCP ``initialize`` request's
    params: ``{"protocolVersion": ..., "capabilities": {...}}``. Unknown or
    missing fields fall back to Hydra's defaults (see
    :func:`hydra_aci.adapters.mcp.negotiate_protocol_version`).
    """

    client_caps = client_caps if isinstance(client_caps, dict) else {}
    requested_version = client_caps.get("protocolVersion")
    manifest = hydra_capability_manifest()
    client_capabilities = client_caps.get("capabilities")
    client_capabilities = client_capabilities if isinstance(client_capabilities, dict) else {}
    return {
        "protocol_version": negotiate_protocol_version(requested_version),
        "requested_protocol_version": requested_version,
        "capabilities": manifest,
        "elicitation_enabled": bool(manifest["elicitation"]) and "elicitation" in client_capabilities,
    }


def _verify_remediation(report: Dict[str, Any]) -> List[str]:
    checks = report.get("checks")
    if not isinstance(checks, dict):
        return []
    if checks and all(
        isinstance(detail, dict) and bool(detail.get("ok"))
        for detail in checks.values()
    ):
        return []

    harness = str(report.get("harness") or "cursor")
    config_path = str(report.get("config_path") or "")
    server_name = str(report.get("server_name") or "hydra")
    command = report.get("command")
    install = _hydra_connect_install_command(harness, config_path, server_name)
    suggestions: List[str] = []

    if _verify_check_failed(checks, "config_exists"):
        suggestions.append(
            "Run `hydra-connect detect --json` to confirm which harness config path HYDRA sees."
        )
        suggestions.append(f"Create the MCP entry with `{install}`.")
        return _unique_strings(suggestions)

    if _verify_check_failed(checks, "config_parse"):
        suggestions.append(
            f"Repair the malformed config at `{config_path}` or regenerate the MCP entry with `{install}`."
        )
        return _unique_strings(suggestions)

    if _verify_check_failed(checks, "hydra_configured"):
        suggestions.append(
            f"Add server `{server_name}` to this harness config with `{install}`."
        )
        return _unique_strings(suggestions)

    if _verify_check_failed(checks, "command_present"):
        suggestions.append(
            f"Regenerate server `{server_name}` with a launch command using `{install}`."
        )
        return _unique_strings(suggestions)

    if _verify_check_failed(checks, "process_started") or _verify_check_failed(checks, "process_exit"):
        if isinstance(command, list) and command:
            suggestions.append(
                f"The configured command `{_format_cli_command(command)}` did not complete as an MCP server."
            )
        suggestions.append(
            f"Current Python is `{sys.executable}`; reinstall from this environment with `{install}` or update the command to point at it."
        )
        return _unique_strings(suggestions)

    if _verify_check_failed(checks, "initialize") or _verify_check_failed(checks, "tools_list"):
        suggestions.append(
            "The process launched but did not complete MCP initialize/tools/list; ensure the command runs `python -m hydra_aci.mcp_server` or `hydra-mcp` over stdio."
        )
        suggestions.append(f"Regenerate the MCP entry with `{install}` after updating HYDRA.")

    if _verify_check_failed(checks, "ping"):
        suggestions.append(
            "The MCP server did not answer `ping`; update/reinstall HYDRA so clients can perform liveness checks."
        )
        suggestions.append(f"Then rerun `{install}` and verify again.")

    if _verify_check_failed(checks, "required_tools"):
        suggestions.append(
            "The server is reachable but missing required Hydra MCP tools; update/reinstall HYDRA so the entry exposes `navigate` and `hydra_execute`."
        )
        suggestions.append(f"Then rerun `{install}` and verify again.")

    if _verify_check_failed(checks, "prompts_list") or _verify_check_failed(checks, "hydra_prompt_get"):
        suggestions.append(
            "The server is reachable but missing Hydra MCP prompts; update/reinstall HYDRA so harnesses can discover `hydra_execute_web_task` guidance."
        )
        suggestions.append(f"Then rerun `{install}` and verify again.")

    if _verify_check_failed(checks, "hydra_execute_smoke"):
        suggestions.append(
            "MCP discovery works, but the hydra_execute smoke failed; inspect the verifier stderr and rerun with `hydra-connect verify <harness> --execute-smoke --json`."
        )

    if _verify_check_failed(checks, "mcp_session_smoke"):
        suggestions.append(
            "MCP starts, but the live session smoke failed; rerun with `hydra-connect verify <harness> --session-smoke --timeout 30 --json` and inspect `session_smoke`."
        )

    if _verify_check_failed(checks, "mcp_realtime_smoke"):
        suggestions.append(
            "MCP starts, but realtime progress/log streaming failed; rerun with `hydra-connect verify <harness> --realtime-smoke --timeout 30 --json` and inspect `realtime_smoke`."
        )

    return _unique_strings(suggestions)


def _verify_check_failed(checks: Dict[str, Any], name: str) -> bool:
    detail = checks.get(name)
    return isinstance(detail, dict) and detail.get("ok") is False


def _hydra_connect_install_command(harness: str, config_path: str, server_name: str) -> str:
    parts = ["hydra-connect", "install", harness]
    if config_path:
        parts.extend(["--config", config_path])
    if server_name != "hydra":
        parts.extend(["--name", server_name])
    return _format_cli_command(parts)


def _format_cli_command(parts: Iterable[object]) -> str:
    return " ".join(_format_cli_arg(str(part)) for part in parts)


def _format_cli_arg(value: str) -> str:
    if not value:
        return '""'
    if any(char.isspace() for char in value):
        return '"' + value.replace('"', '\\"') + '"'
    return value


def _unique_strings(items: Iterable[str]) -> List[str]:
    seen = set()
    unique: List[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)
    return unique


def _harness_scope(harness: str) -> str:
    if harness in {"codex", "antigravity", "openclaw"}:
        return "user"
    return "project"


def _verify_messages(
    *,
    execute_smoke: bool,
    session_smoke: bool,
    realtime_smoke: bool,
    smoke_target: Optional[str],
    smoke_goal: str,
) -> str:
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "hydra-connect", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 7, "method": "ping"},
        {"jsonrpc": "2.0", "id": 13, "method": "prompts/list"},
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "prompts/get",
            "params": {
                "name": "hydra_execute_web_task",
                "arguments": {
                    "target": smoke_target or "https://example.com",
                    "goal": smoke_goal,
                },
            },
        },
    ]
    if execute_smoke:
        if not smoke_target:
            raise ValueError("execute smoke requires a target")
        messages.append({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "hydra_execute",
                "arguments": {
                    "target": smoke_target,
                    "goal": smoke_goal,
                },
            },
        })
    if realtime_smoke:
        if not smoke_target:
            raise ValueError("realtime smoke requires a target")
        messages.extend([
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "logging/setLevel",
                "params": {"level": "info"},
            },
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "_meta": {"progressToken": "hydra-connect-realtime"},
                    "name": "hydra_execute",
                    "arguments": {
                        "target": smoke_target,
                        "goal": smoke_goal,
                    },
                },
            },
        ])
    if session_smoke:
        if not smoke_target:
            raise ValueError("session smoke requires a target")
        messages.extend([
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "navigate",
                    "arguments": {"target": smoke_target},
                },
            },
            {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 10, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "resources/read",
                "params": {"uri": "hydra://session/current/tools"},
            },
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "resources/read",
                "params": {"uri": "hydra://session/current/capabilities"},
            },
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "resources/subscribe",
                "params": {"uri": "hydra://session/current/tools"},
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "extract_page_content",
                    "arguments": {},
                },
            },
        ])
    return "\n".join(json.dumps(message) for message in messages) + "\n"


def _execute_smoke_result(response: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(response, dict):
        return {"ok": False, "detail": "missing hydra_execute response"}
    if "error" in response:
        return {
            "ok": False,
            "detail": _jsonrpc_error_detail(response),
        }
    result = response.get("result")
    if not isinstance(result, dict):
        return {"ok": False, "detail": "hydra_execute response missing result"}
    is_error = bool(result.get("isError"))
    text = _first_text_content(result.get("content"))
    parsed = _parse_json_text(text)
    summary = _summarize_hydra_execute_payload(parsed) if isinstance(parsed, dict) else {}
    smoke: Dict[str, Any] = {
        "ok": not is_error,
        "isError": is_error,
        "detail": "hydra_execute completed" if not is_error else "hydra_execute returned isError=true",
        "text_preview": _hydra_execute_text_preview(text, summary),
    }
    if summary:
        smoke.update(summary)
    return smoke


def _session_smoke_result(
    *,
    navigate_response: Optional[Dict[str, Any]],
    post_navigate_tools_response: Optional[Dict[str, Any]],
    resources_response: Optional[Dict[str, Any]],
    resource_read_response: Optional[Dict[str, Any]],
    capability_read_response: Optional[Dict[str, Any]],
    resource_subscribe_response: Optional[Dict[str, Any]],
    dynamic_tool_response: Optional[Dict[str, Any]],
    notifications: List[Dict[str, Any]],
    initial_tool_names: List[str],
) -> Dict[str, Any]:
    if not isinstance(navigate_response, dict):
        return {"ok": False, "detail": "missing navigate response"}
    if "error" in navigate_response:
        return {"ok": False, "detail": _jsonrpc_error_detail(navigate_response)}
    navigate_result = navigate_response.get("result")
    if not isinstance(navigate_result, dict):
        return {"ok": False, "detail": "navigate response missing result"}
    if bool(navigate_result.get("isError")):
        return {
            "ok": False,
            "detail": "navigate returned isError=true",
            "navigate_text_preview": _first_text_content(navigate_result.get("content"))[:500],
        }

    notification_received = any(
        item.get("method") == "notifications/tools/list_changed"
        for item in notifications
        if isinstance(item, dict)
    )
    resource_notification_received = any(
        item.get("method") == "notifications/resources/list_changed"
        for item in notifications
        if isinstance(item, dict)
    )
    post_tool_names = _tool_names_from_response(post_navigate_tools_response)
    resource_uris = _resource_uris_from_response(resources_response)
    resource_list_ok = {
        "hydra://session/current",
        "hydra://session/current/tools",
        "hydra://session/current/capabilities",
    }.issubset(set(resource_uris))
    resource_read = _session_resource_read_result(
        resource_read_response,
        expected_tool="extract_page_content",
    )
    capability_read = _session_capability_read_result(capability_read_response)
    resource_subscribe = _session_resource_subscribe_result(
        resource_subscribe_response,
    )
    static = set(initial_tool_names)
    dynamic_tools = [
        name
        for name in post_tool_names
        if name not in static
    ]
    dynamic_call = _session_dynamic_tool_call_result(
        "extract_page_content",
        dynamic_tool_response,
        post_tool_names,
    )
    ok = (
        notification_received
        and resource_notification_received
        and resource_list_ok
        and bool(resource_read.get("ok"))
        and bool(capability_read.get("ok"))
        and bool(resource_subscribe.get("ok"))
        and bool(dynamic_tools)
        and bool(dynamic_call.get("ok"))
    )
    detail = (
        "navigate refreshed MCP tool/resource catalogs and executed a synthesized tool"
        if ok
        else "missing tools/list_changed notification"
        if not notification_received
        else "missing resources/list_changed notification"
        if not resource_notification_received
        else "post-navigate resources/list did not expose session resources"
        if not resource_list_ok
        else str(resource_read.get("detail", "resource read failed"))
        if not resource_read.get("ok")
        else str(capability_read.get("detail", "capability resource read failed"))
        if not capability_read.get("ok")
        else str(resource_subscribe.get("detail", "resource subscribe failed"))
        if not resource_subscribe.get("ok")
        else "post-navigate tools/list did not expose synthesized tools"
        if not dynamic_tools
        else str(dynamic_call.get("detail", "dynamic tool call failed"))
    )
    return {
        "ok": ok,
        "detail": detail,
        "notification_received": notification_received,
        "resource_notification_received": resource_notification_received,
        "initial_tool_count": len(initial_tool_names),
        "post_navigate_tool_count": len(post_tool_names),
        "dynamic_tool_count": len(dynamic_tools),
        "dynamic_tools": dynamic_tools[:20],
        "resource_count": len(resource_uris),
        "resources": resource_uris[:20],
        "resource_read": resource_read,
        "capability_read": capability_read,
        "resource_subscribe": resource_subscribe,
        "dynamic_tool_call": dynamic_call,
        "navigate_text_preview": _first_text_content(navigate_result.get("content"))[:500],
    }


def _resource_uris_from_response(response: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(response, dict) or "error" in response:
        return []
    result = response.get("result")
    if not isinstance(result, dict):
        return []
    resources = result.get("resources")
    if not isinstance(resources, list):
        return []
    uris: List[str] = []
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        uri = resource.get("uri")
        if isinstance(uri, str) and uri:
            uris.append(uri)
    return uris


def _session_resource_read_result(
    response: Optional[Dict[str, Any]],
    *,
    expected_tool: str,
) -> Dict[str, Any]:
    if not isinstance(response, dict):
        return {"ok": False, "detail": "missing resources/read response"}
    if "error" in response:
        return {"ok": False, "detail": _jsonrpc_error_detail(response)}
    result = response.get("result")
    if not isinstance(result, dict):
        return {"ok": False, "detail": "resources/read response missing result"}
    contents = result.get("contents")
    if not isinstance(contents, list) or not contents:
        return {"ok": False, "detail": "resources/read returned no contents"}
    first = contents[0]
    if not isinstance(first, dict):
        return {"ok": False, "detail": "resources/read content is not an object"}
    text = first.get("text")
    if not isinstance(text, str):
        return {"ok": False, "detail": "resources/read content has no text"}
    parsed = _parse_json_text(text)
    if not isinstance(parsed, dict):
        return {"ok": False, "detail": "resources/read text was not JSON"}
    tools = parsed.get("tools")
    if not isinstance(tools, list):
        return {"ok": False, "detail": "tool-catalog resource did not include tools"}
    tool_names = [
        tool.get("name")
        for tool in tools
        if isinstance(tool, dict) and isinstance(tool.get("name"), str)
    ]
    ok = expected_tool in tool_names
    return {
        "ok": ok,
        "detail": (
            "resources/read returned current tool catalog"
            if ok
            else f"tool-catalog resource missing {expected_tool}"
        ),
        "tool_count": len(tool_names),
        "tools": tool_names[:20],
    }


def _session_capability_read_result(
    response: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(response, dict):
        return {"ok": False, "detail": "missing capability resources/read response"}
    if "error" in response:
        return {"ok": False, "detail": _jsonrpc_error_detail(response)}
    result = response.get("result")
    if not isinstance(result, dict):
        return {"ok": False, "detail": "capability resources/read response missing result"}
    contents = result.get("contents")
    if not isinstance(contents, list) or not contents:
        return {"ok": False, "detail": "capability resources/read returned no contents"}
    first = contents[0]
    if not isinstance(first, dict):
        return {"ok": False, "detail": "capability resource content is not an object"}
    text = first.get("text")
    if not isinstance(text, str):
        return {"ok": False, "detail": "capability resource content has no text"}
    parsed = _parse_json_text(text)
    if not isinstance(parsed, dict):
        return {"ok": False, "detail": "capability resource text was not JSON"}
    capabilities = parsed.get("capabilities")
    if not isinstance(capabilities, list):
        return {"ok": False, "detail": "capability resource did not include capabilities"}
    return {
        "ok": True,
        "detail": "resources/read returned current capability catalog",
        "capability_count": len(capabilities),
        "capabilities": [
            cap.get("name") or cap.get("id")
            for cap in capabilities[:20]
            if isinstance(cap, dict)
        ],
    }


def _session_resource_subscribe_result(
    response: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(response, dict):
        return {"ok": False, "detail": "missing resources/subscribe response"}
    if "error" in response:
        return {"ok": False, "detail": _jsonrpc_error_detail(response)}
    result = response.get("result")
    if not isinstance(result, dict):
        return {"ok": False, "detail": "resources/subscribe response missing result"}
    return {"ok": True, "detail": "resources/subscribe accepted current tool catalog"}


def _realtime_smoke_result(
    *,
    realtime_response: Optional[Dict[str, Any]],
    ordered_messages: List[Dict[str, Any]],
    progress_token: str,
) -> Dict[str, Any]:
    if not isinstance(realtime_response, dict):
        return {"ok": False, "detail": "missing realtime hydra_execute response"}
    if "error" in realtime_response:
        return {"ok": False, "detail": _jsonrpc_error_detail(realtime_response)}
    result = realtime_response.get("result")
    if not isinstance(result, dict):
        return {"ok": False, "detail": "realtime response missing result"}
    if bool(result.get("isError")):
        return {
            "ok": False,
            "detail": "realtime hydra_execute returned isError=true",
            "text_preview": _first_text_content(result.get("content"))[:500],
        }

    response_index = _message_index(
        ordered_messages,
        lambda item: item.get("id") == 9 and "result" in item,
    )
    progress_index = _message_index(
        ordered_messages,
        lambda item: (
            item.get("method") == "notifications/progress"
            and isinstance(item.get("params"), dict)
            and item["params"].get("progressToken") == progress_token
        ),
    )
    log_index = _message_index(
        ordered_messages,
        lambda item: item.get("method") == "notifications/message",
    )
    phase_progress_indices = [
        index
        for index, item in enumerate(ordered_messages)
        if _is_phase_progress_notification(item, progress_token)
    ]
    context_log_index = _message_index(
        ordered_messages,
        _is_context_progress_log,
    )
    phase_messages = [
        str(item.get("params", {}).get("message"))
        for item in ordered_messages
        if _is_phase_progress_notification(item, progress_token)
    ]
    progress_received = progress_index is not None
    log_received = log_index is not None
    phase_progress_received = bool(phase_progress_indices)
    context_log_received = context_log_index is not None
    progress_before_response = (
        progress_index is not None
        and response_index is not None
        and progress_index < response_index
    )
    log_before_response = (
        log_index is not None
        and response_index is not None
        and log_index < response_index
    )
    phase_progress_before_response = (
        bool(phase_progress_indices)
        and response_index is not None
        and min(phase_progress_indices) < response_index
    )
    context_log_before_response = (
        context_log_index is not None
        and response_index is not None
        and context_log_index < response_index
    )
    ok = (
        progress_before_response
        and log_before_response
        and phase_progress_before_response
        and context_log_before_response
    )
    detail = (
        "stdio emitted progress, phase progress, and log notifications before the final response"
        if ok
        else "missing realtime progress notification"
        if not progress_received
        else "missing realtime log notification"
        if not log_received
        else "missing Hydra phase progress notification"
        if not phase_progress_received
        else "missing Hydra context progress log notification"
        if not context_log_received
        else "realtime notifications did not arrive before the final response"
    )
    return {
        "ok": ok,
        "detail": detail,
        "progress_token": progress_token,
        "progress_received": progress_received,
        "log_received": log_received,
        "progress_before_response": progress_before_response,
        "log_before_response": log_before_response,
        "phase_progress_received": phase_progress_received,
        "phase_progress_before_response": phase_progress_before_response,
        "context_log_received": context_log_received,
        "context_log_before_response": context_log_before_response,
        "phase_messages": phase_messages,
        "response_index": response_index,
        "progress_index": progress_index,
        "log_index": log_index,
        "phase_progress_indices": phase_progress_indices,
        "context_log_index": context_log_index,
    }


def _is_phase_progress_notification(
    message: Dict[str, Any],
    progress_token: str,
) -> bool:
    if message.get("method") != "notifications/progress":
        return False
    params = message.get("params")
    if not isinstance(params, dict) or params.get("progressToken") != progress_token:
        return False
    text = params.get("message")
    if not isinstance(text, str):
        return False
    return text.startswith(("Hydra phase:", "Hydra H", "Hydra route selected:"))


def _is_context_progress_log(message: Dict[str, Any]) -> bool:
    if message.get("method") != "notifications/message":
        return False
    params = message.get("params")
    if not isinstance(params, dict):
        return False
    data = params.get("data")
    return isinstance(data, dict) and data.get("event") == "hydra_context_progress"


def _message_index(
    messages: List[Dict[str, Any]],
    predicate: Callable[[Dict[str, Any]], bool],
) -> Optional[int]:
    for index, message in enumerate(messages):
        if predicate(message):
            return index
    return None


def _session_dynamic_tool_call_result(
    tool_name: str,
    response: Optional[Dict[str, Any]],
    post_tool_names: List[str],
) -> Dict[str, Any]:
    if tool_name not in post_tool_names:
        return {
            "ok": False,
            "tool": tool_name,
            "detail": f"{tool_name} was not exposed after navigate",
        }
    if not isinstance(response, dict):
        return {
            "ok": False,
            "tool": tool_name,
            "detail": f"missing {tool_name} response",
        }
    if "error" in response:
        return {
            "ok": False,
            "tool": tool_name,
            "detail": _jsonrpc_error_detail(response),
        }
    result = response.get("result")
    if not isinstance(result, dict):
        return {
            "ok": False,
            "tool": tool_name,
            "detail": f"{tool_name} response missing result",
        }
    is_error = bool(result.get("isError"))
    text = _first_text_content(result.get("content"))
    return {
        "ok": not is_error,
        "tool": tool_name,
        "isError": is_error,
        "detail": f"{tool_name} completed" if not is_error else f"{tool_name} returned isError=true",
        "text_preview": text[:500],
    }


def _summarize_hydra_execute_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {}
    for key in ("status", "api_first", "browser_launched", "session_id"):
        if key in payload:
            summary[key] = payload[key]
    trace = payload.get("trace")
    if isinstance(trace, list):
        summary["trace_count"] = len(trace)
        if trace and isinstance(trace[0], dict):
            first = trace[0]
            summary["first_trace"] = {
                key: first[key]
                for key in ("tool", "action", "status")
                if key in first
            }
    context = payload.get("execution_context")
    if isinstance(context, dict):
        for key in ("route_selected", "fallback_reason", "browser_launched", "terminal"):
            if key in context:
                summary[key] = context[key]
    return summary


def _hydra_execute_text_preview(text: str, summary: Dict[str, Any]) -> str:
    if not summary:
        return text[:500]
    return json.dumps(summary, sort_keys=True)[:500]


def _first_text_content(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            return str(item.get("text", ""))
    return ""


def _parse_json_text(text: str) -> Optional[Any]:
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


@contextlib.contextmanager
def _local_hydra_smoke_fixture():
    """Serve a tiny OpenAPI API so hydra_execute can complete API-first."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib handler method name
            if self.path in {"/", "/openapi.json"}:
                self._send_json(_spec())
                return
            if self.path == "/hydra-smoke":
                self._send_json({"hydra_smoke": "ok", "status": "ok"})
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002 - stdlib signature
            return

        def _send_json(self, payload: Dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    def _spec() -> Dict[str, Any]:
        return {
            "openapi": "3.0.0",
            "info": {"title": "Hydra smoke fixture", "version": "1.0.0"},
            "servers": [{"url": base_url}],
            "paths": {
                "/hydra-smoke": {
                    "get": {
                        "operationId": "hydraSmokeStatus",
                        "summary": "Hydra smoke status",
                        "description": "Return Hydra smoke status.",
                        "responses": {
                            "200": {
                                "description": "Smoke status",
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "hydra_smoke": {"type": "string"},
                                                "status": {"type": "string"},
                                            },
                                        }
                                    }
                                },
                            }
                        },
                    }
                }
            },
        }

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "target": base_url,
            "goal": "hydra smoke status",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@contextlib.contextmanager
def _local_hydra_session_smoke_fixture():
    """Serve an ordinary HTML page with no destination MCP/OpenAPI surface."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib handler method name
            if self.path in {"/", "/ordinary"}:
                body = (
                    "<!doctype html><html><head><title>Hydra Ordinary Smoke</title></head>"
                    "<body>"
                    "<h1>Hydra Ordinary Smoke</h1>"
                    "<p>This page has no MCP server and no OpenAPI document.</p>"
                    '<button type="button" aria-label="Reveal status">Reveal status</button>'
                    '<a href="/ordinary-next">Continue</a>'
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/ordinary-next":
                body = b"<h1>Hydra Ordinary Next</h1>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002 - stdlib signature
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "target": f"{base_url}/ordinary",
            "goal": "hydra ordinary page smoke",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _configured_server(
    harness: str,
    text: str,
    server_name: str,
) -> Optional[Dict[str, Any]]:
    if harness == "codex":
        return _parse_codex_mcp_servers(text).get(server_name)
    if harness in JSON_HARNESSES or harness in {"gemini-cli", "antigravity"}:
        data = json.loads(text) if text.strip() else {}
        servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
        server = servers.get(server_name) if isinstance(servers, dict) else None
        return server if isinstance(server, dict) else None
    if harness == "opencode":
        data = json.loads(text) if text.strip() else {}
        servers = data.get("mcp", {}) if isinstance(data, dict) else {}
        server = servers.get(server_name) if isinstance(servers, dict) else None
        if not isinstance(server, dict):
            return None
        return _normalize_opencode_server(server)
    if harness == "openclaw":
        try:
            data = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            data = _loads_json5_subset(text)
        mcp = data.get("mcp", {}) if isinstance(data, dict) else {}
        servers = mcp.get("servers", {}) if isinstance(mcp, dict) else {}
        server = servers.get(server_name) if isinstance(servers, dict) else None
        return server if isinstance(server, dict) else None
    return None


def _server_argv(server: Dict[str, Any]) -> List[str]:
    command = server.get("command")
    args = server.get("args", [])
    if isinstance(command, list):
        return [str(part) for part in command]
    if not isinstance(command, str) or not command:
        return []
    if not isinstance(args, list):
        args = []
    return [command] + [str(arg) for arg in args]


def _jsonrpc_responses(stdout: str) -> Dict[int, Dict[str, Any]]:
    responses: Dict[int, Dict[str, Any]] = {}
    for payload in _jsonrpc_messages(stdout):
        req_id = payload.get("id")
        if isinstance(req_id, int):
            responses[req_id] = payload
    return responses


def _jsonrpc_messages(stdout: str) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    for line in (stdout or "").splitlines():
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            messages.append(payload)
    return messages


def _jsonrpc_notifications(stdout: str) -> List[Dict[str, Any]]:
    notifications: List[Dict[str, Any]] = []
    for payload in _jsonrpc_messages(stdout):
        if (
            isinstance(payload, dict)
            and "id" not in payload
            and isinstance(payload.get("method"), str)
        ):
            notifications.append(payload)
    return notifications


def _jsonrpc_error_detail(response: Optional[Dict[str, Any]]) -> str:
    if not isinstance(response, dict):
        return "missing response"
    error = response.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error)
    return "response did not include result"


def _tool_names_from_response(response: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(response, dict):
        return []
    result = response.get("result")
    if not isinstance(result, dict):
        return []
    tools = result.get("tools")
    if not isinstance(tools, list):
        return []
    names: List[str] = []
    for tool in tools:
        if isinstance(tool, dict) and tool.get("name") is not None:
            names.append(str(tool["name"]))
    return names


def _prompt_names_from_response(response: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(response, dict):
        return []
    result = response.get("result")
    if not isinstance(result, dict):
        return []
    prompts = result.get("prompts")
    if not isinstance(prompts, list):
        return []
    names: List[str] = []
    for prompt in prompts:
        if isinstance(prompt, dict) and prompt.get("name") is not None:
            names.append(str(prompt["name"]))
    return names


def _prompt_get_result(response: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(response, dict):
        return {"ok": False, "detail": "missing prompts/get response"}
    if "error" in response:
        return {"ok": False, "detail": _jsonrpc_error_detail(response)}
    result = response.get("result")
    if not isinstance(result, dict):
        return {"ok": False, "detail": "prompts/get response missing result"}
    messages = result.get("messages")
    if not isinstance(messages, list) or not messages:
        return {"ok": False, "detail": "prompts/get returned no messages"}
    first = messages[0]
    if not isinstance(first, dict):
        return {"ok": False, "detail": "prompts/get message is not an object"}
    content = first.get("content")
    if not isinstance(content, dict) or content.get("type") != "text":
        return {"ok": False, "detail": "prompts/get did not return text content"}
    text = content.get("text")
    if not isinstance(text, str) or "hydra_execute" not in text:
        return {"ok": False, "detail": "hydra prompt text did not mention hydra_execute"}
    return {
        "ok": True,
        "detail": "hydra_execute_web_task prompt returned guidance",
        "message_count": len(messages),
    }


def _parse_codex_mcp_servers(text: str) -> Dict[str, Dict[str, Any]]:
    servers: Dict[str, Dict[str, Any]] = {}
    current_name: Optional[str] = None
    current_env = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            current_name = None
            current_env = False
            inner = stripped[1:-1].strip()
            if not inner.startswith("mcp_servers."):
                continue
            rest = inner[len("mcp_servers."):]
            if rest.endswith(".env"):
                current_env = True
                rest = rest[:-4]
            current_name = rest.strip('"')
            servers.setdefault(current_name, {})
            if current_env:
                servers[current_name].setdefault("env", {})
            continue
        if current_name is None or "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        key = key.strip()
        raw_value = raw_value.strip()
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            value = raw_value.strip('"')
        if current_env:
            env = servers[current_name].setdefault("env", {})
            if isinstance(env, dict):
                env[key] = value
        else:
            servers[current_name][key] = value
    return servers


def _normalize_opencode_server(server: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(server)
    command = normalized.get("command")
    if isinstance(command, list) and command:
        normalized["command"] = str(command[0])
        normalized["args"] = [str(arg) for arg in command[1:]]
    if "environment" in normalized and "env" not in normalized:
        normalized["env"] = normalized["environment"]
    return normalized


def _detect_mcp_servers(
    harness: str,
    text: str,
    server_name: str,
) -> tuple[List[str], Optional[Any]]:
    if harness == "codex":
        return _detect_codex_servers(text, server_name)
    if harness in JSON_HARNESSES or harness in {"gemini-cli", "antigravity"}:
        data = json.loads(text) if text.strip() else {}
        servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
        return _server_names_and_command(servers, server_name)
    if harness == "opencode":
        data = json.loads(text) if text.strip() else {}
        servers = data.get("mcp", {}) if isinstance(data, dict) else {}
        return _server_names_and_command(servers, server_name)
    if harness == "openclaw":
        try:
            data = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            data = _loads_json5_subset(text)
        mcp = data.get("mcp", {}) if isinstance(data, dict) else {}
        servers = mcp.get("servers", {}) if isinstance(mcp, dict) else {}
        return _server_names_and_command(servers, server_name)
    return [], None


def _detect_codex_servers(
    text: str,
    server_name: str,
) -> tuple[List[str], Optional[Any]]:
    servers = _parse_codex_mcp_servers(text)
    names = list(servers.keys())
    return names, _server_command(servers.get(server_name))


def _server_names_and_command(
    servers: Any,
    server_name: str,
) -> tuple[List[str], Optional[Any]]:
    if not isinstance(servers, dict):
        return [], None
    names = [str(key) for key in servers.keys()]
    server = servers.get(server_name)
    command = _server_command(server)
    return names, command


def _server_command(server: Any) -> Optional[Any]:
    if not isinstance(server, dict):
        return None
    command = server.get("command")
    args = server.get("args")
    if isinstance(command, list):
        return list(command)
    if isinstance(command, str) and isinstance(args, list):
        return [command] + list(args)
    if command is not None:
        return command
    return None


def _normalize_harness(harness: str) -> str:
    normalized = harness.strip().lower().replace("_", "-")
    aliases = {
        "claude": "claude-code",
        "claude-code": "claude-code",
        "codex-cli": "codex",
        "gemini": "gemini-cli",
        "google-gemini": "gemini-cli",
        "google-antigravity": "antigravity",
        "open-code": "opencode",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in SUPPORTED_HARNESSES:
        raise ValueError(
            f"Unsupported harness {harness!r}. Supported: {', '.join(sorted(SUPPORTED_HARNESSES))}"
        )
    return normalized


def _normalize_scope(scope: Optional[str]) -> Optional[str]:
    if scope is None:
        return None
    normalized = scope.strip().lower().replace("_", "-")
    aliases = {
        "global": "user",
        "home": "user",
        "repo": "project",
        "workspace": "project",
        "local": "project",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in {"user", "project", "agent"}:
        raise ValueError("scope must be one of: user, project, agent")
    return normalized


def _scoped_config_path(harness: str, scope: str, home: Path, cwd: Path) -> Path:
    if harness == "codex":
        if scope == "user":
            return home / ".codex" / "config.toml"
        if scope == "project":
            return cwd / ".codex" / "config.toml"
    if harness == "cursor":
        if scope == "user":
            return home / ".cursor" / "mcp.json"
        if scope == "project":
            return cwd / ".cursor" / "mcp.json"
    if harness == "gemini-cli":
        if scope == "user":
            return home / ".gemini" / "settings.json"
        if scope == "project":
            return cwd / ".gemini" / "settings.json"
    if harness == "opencode":
        if scope == "user":
            return _opencode_user_config_path(home)
        if scope == "project":
            return cwd / "opencode.json"
    if harness in {"claude-code", "cline", "windsurf"} and scope == "project":
        return cwd / ".mcp.json"
    if harness == "antigravity" and scope == "user":
        return home / ".gemini" / "config" / "mcp_config.json"
    if harness == "openclaw" and scope in {"agent", "user"}:
        return _default_openclaw_config_path(home)
    raise ValueError(
        f"{harness} does not support scope {scope!r} through automatic path selection. "
        "Pass --config to target a custom config file."
    )


def _opencode_user_config_path(home: Path) -> Path:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        root = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return root / "opencode" / "opencode.json"
    return home / ".config" / "opencode" / "opencode.json"


def _default_openclaw_config_path(home: Path) -> Path:
    agents_dir = home / ".openclaw" / "agents"
    configs = sorted(agents_dir.glob("*/agent.json")) if agents_dir.exists() else []
    if len(configs) == 1:
        return configs[0]
    if len(configs) > 1:
        raise ValueError(_openclaw_ambiguous_agent_message(configs))
    return agents_dir / "hydra" / "agent.json"


def _openclaw_ambiguous_agent_message(configs: Iterable[Path]) -> str:
    paths = [str(path) for path in configs]
    examples = "; ".join(
        f"hydra-connect install openclaw --config {path}"
        for path in paths[:3]
    )
    return (
        "Multiple OpenClaw agent configs found. "
        "Choose the agent explicitly with --config. "
        f"Examples: {examples}"
    )


def _read_config_text(path: Path) -> str:
    """Read harness config text, accepting optional UTF-8 BOMs."""
    return path.read_text(encoding="utf-8-sig")


def _write_config_backup(path: Path, current: str) -> Path:
    backup_path = _next_backup_path(path)
    _write_text_atomic(backup_path, current)
    return backup_path


def _next_backup_path(path: Path) -> Path:
    candidate = path.with_name(path.name + ".bak")
    if not candidate.exists():
        return candidate
    counter = 1
    while True:
        numbered = path.with_name(f"{path.name}.bak.{counter}")
        if not numbered.exists():
            return numbered
        counter += 1


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
        text=True,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temp_path, path)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def _check_import(module_name: str) -> Dict[str, Any]:
    try:
        found = importlib.util.find_spec(module_name) is not None
        return {"ok": bool(found), "detail": "importable" if found else "not found"}
    except Exception as exc:
        return {"ok": False, "detail": str(exc)}


def _check_command(command_name: str) -> Dict[str, Any]:
    path = shutil.which(command_name)
    return {
        "ok": path is not None,
        "detail": path or "not on PATH",
    }


def _doctor_remediation(
    checks: Dict[str, Dict[str, Any]],
    commands: Dict[str, Dict[str, Any]],
    harness_summary: Dict[str, Any],
) -> List[str]:
    items: List[str] = []
    missing_imports = sorted(
        name
        for name, row in checks.items()
        if row.get("required", True) and not row.get("ok")
    )
    if missing_imports:
        items.append(
            "Install missing dependencies with `pip install -e .` "
            f"or reinstall Hydra; missing: {', '.join(missing_imports)}."
        )
    if not checks.get("playwright", {}).get("ok"):
        items.append(
            "Optional browser execution is unavailable; install it with "
            "`pip install 'hydra-aci[browser]'`, then run `hydra install-browser` "
            "to provision Chromium in the active environment."
        )
    if not commands.get("stdio_module", {}).get("ok"):
        items.append("Fix `python -m hydra_aci.mcp_server`; MCP stdio cannot launch until the module imports.")
    if not commands.get("hydra-connect", {}).get("ok"):
        items.append("Console scripts are not on PATH; use `python -m hydra_aci.connect ...` or reinstall the package entry points.")
    parse_errors = harness_summary.get("parse_errors")
    if isinstance(parse_errors, list):
        for row in parse_errors:
            if isinstance(row, dict):
                items.append(
                    f"Fix malformed {row.get('harness')} config at {row.get('config_path')}: {row.get('error')}"
                )
    return items


def _doctor_next_steps(
    readiness: Dict[str, Any],
    harness_summary: Dict[str, Any],
    commands: Dict[str, Dict[str, Any]],
    authorization: Dict[str, Any],
) -> List[str]:
    steps: List[str] = []
    hydra_connect_on_path = bool(commands.get("hydra-connect", {}).get("ok"))

    def _verify_step(prefix: str, harness: str) -> str:
        if hydra_connect_on_path:
            return (
                f"{prefix}`hydra-connect verify {harness} --session-smoke --timeout 30`."
            )
        return (
            f"{prefix}hydra-connect is not on PATH; run "
            f"`python -m hydra_aci.connect verify {harness} --session-smoke --timeout 30` instead."
        )

    if readiness.get("package_health") and readiness.get("mcp_stdio_ready"):
        configured = harness_summary.get("configured") or []
        if configured:
            first = str(configured[0])
            processes = harness_summary.get("processes") or []
            session_ready = any(
                isinstance(row, dict) and bool(row.get("session_ready"))
                for row in processes
            )
            if not session_ready:
                stale = any(
                    isinstance(row, dict) and bool(row.get("stale_module"))
                    for row in processes
                )
                setup = (
                    f"hydra-connect setup {first} --no-verify"
                    if hydra_connect_on_path
                    else f"python -m hydra_aci.connect setup {first} --no-verify"
                )
                reason = (
                    "The configured command uses the stale `hydra.mcp_server` module."
                    if stale
                    else "The configured MCP process did not complete its readiness handshake."
                )
                steps.append(
                    f"{reason} Repair it with `{setup}` so it launches "
                    "`python -m hydra_aci.mcp_server`."
                )
                steps.append(_verify_step("Then ", first))
            else:
                steps.append(_verify_step("Run ", first))
        else:
            steps.append(
                "Run `hydra-connect setup codex --no-verify`, "
                "`hydra-setup --all --no-verify`, or "
                "`python -m hydra_aci.connect setup codex --no-verify`."
            )
            steps.append(_verify_step("Then ", "codex"))
    if not authorization.get("authorized"):
        if commands.get("hydra-authorize", {}).get("ok"):
            steps.append("Optional for advanced browser/credential features: run `hydra-authorize --yes`.")
        else:
            steps.append("Optional for advanced browser/credential features: run `python -m hydra_aci.authorization --yes`.")
    return steps


def _render_codex_toml(spec: MCPServerSpec) -> str:
    lines = [
        f"[mcp_servers.{spec.name}]",
        f"command = {_toml_string(spec.command)}",
        f"args = {_toml_array(spec.args)}",
    ]
    if spec.env:
        lines.append("")
        lines.append(f"[mcp_servers.{spec.name}.env]")
        for key in sorted(spec.env):
            lines.append(f"{key} = {_toml_string(spec.env[key])}")
    return "\n".join(lines).rstrip() + "\n"


def _render_openclaw_json5(spec: MCPServerSpec) -> str:
    payload = {
        "mcp": {
            "servers": {
                spec.name: {
                    "command": spec.command,
                    "args": list(spec.args),
                    "env": dict(spec.env),
                }
            }
        }
    }
    return json.dumps(payload, indent=2, sort_keys=True)


def _gemini_server_json(spec: MCPServerSpec) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "command": spec.command,
        "args": list(spec.args),
    }
    if spec.env:
        data["env"] = dict(spec.env)
    return data


def _opencode_config_json(spec: MCPServerSpec) -> Dict[str, Any]:
    server: Dict[str, Any] = {
        "type": "local",
        "command": [spec.command] + list(spec.args),
        "enabled": True,
    }
    if spec.env:
        server["environment"] = dict(spec.env)
    return {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            spec.name: server,
        },
    }


def _upsert_codex_block(current: str, rendered: str, server_name: str) -> str:
    target_headers = {
        f"[mcp_servers.{server_name}]",
        f"[mcp_servers.{server_name}.env]",
    }
    kept: List[str] = []
    skipping = False

    for line in current.splitlines():
        stripped = line.strip()
        is_header = stripped.startswith("[") and stripped.endswith("]")
        if is_header and stripped in target_headers:
            skipping = True
            continue
        if skipping and is_header:
            skipping = False
        if not skipping:
            kept.append(line)

    base = "\n".join(kept).rstrip()
    if base:
        return base + "\n\n" + rendered
    return rendered


def _remove_codex_block(current: str, server_name: str) -> str:
    target_headers = {
        f"[mcp_servers.{server_name}]",
        f"[mcp_servers.{server_name}.env]",
    }
    kept: List[str] = []
    skipping = False
    removed = False

    for line in current.splitlines():
        stripped = line.strip()
        is_header = stripped.startswith("[") and stripped.endswith("]")
        if is_header and stripped in target_headers:
            skipping = True
            removed = True
            continue
        if skipping and is_header:
            skipping = False
        if not skipping:
            kept.append(line)

    if not removed:
        return current
    base = "\n".join(kept).rstrip()
    return base + "\n" if base else ""


def _upsert_mcp_json(current: str, rendered: str, server_name: str) -> str:
    if current.strip():
        data = json.loads(current)
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("MCP config root must be a JSON object.")
    rendered_data = json.loads(rendered)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("MCP config 'mcpServers' must be a JSON object.")
    servers[server_name] = rendered_data["mcpServers"][server_name]
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _remove_mcp_json(current: str, server_name: str) -> str:
    if current.strip():
        data = json.loads(current)
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("MCP config root must be a JSON object.")
    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("MCP config 'mcpServers' must be a JSON object.")
    if server_name not in servers:
        return current
    servers.pop(server_name, None)
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _upsert_gemini_json(current: str, rendered: str, server_name: str) -> str:
    if current.strip():
        data = json.loads(current)
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Gemini settings root must be a JSON object.")
    rendered_data = json.loads(rendered)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("Gemini settings 'mcpServers' must be a JSON object.")
    servers[server_name] = rendered_data["mcpServers"][server_name]
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _upsert_opencode_json(current: str, rendered: str, server_name: str) -> str:
    if current.strip():
        data = json.loads(current)
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("OpenCode config root must be a JSON object.")
    rendered_data = json.loads(rendered)
    data.setdefault("$schema", "https://opencode.ai/config.json")
    mcp = data.setdefault("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError("OpenCode config 'mcp' must be a JSON object.")
    mcp[server_name] = rendered_data["mcp"][server_name]
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _remove_opencode_json(current: str, server_name: str) -> str:
    if current.strip():
        data = json.loads(current)
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("OpenCode config root must be a JSON object.")
    mcp = data.get("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError("OpenCode config 'mcp' must be a JSON object.")
    if server_name not in mcp:
        return current
    mcp.pop(server_name, None)
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _loads_json5_subset(text: str) -> Any:
    """Parse the JSON5 subset commonly used in agent config files.

    This intentionally stays dependency-free and narrow: line/block comments,
    trailing commas, and simple unquoted object keys. The installer rewrites the
    result as strict JSON after upserting Hydra, so comments are not preserved.
    """
    stripped = _strip_json5_comments(text)
    stripped = _strip_json5_trailing_commas(stripped)
    stripped = _quote_json5_unquoted_keys(stripped)
    return json.loads(stripped)


def _strip_json5_comments(text: str) -> str:
    out: List[str] = []
    i = 0
    in_string: Optional[str] = None
    escaped = False
    while i < len(text):
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in {"'", '"'}:
            in_string = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < len(text) and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < len(text) and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2 if i + 1 < len(text) else 0
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_json5_trailing_commas(text: str) -> str:
    out: List[str] = []
    i = 0
    in_string: Optional[str] = None
    escaped = False
    while i < len(text):
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in {"'", '"'}:
            in_string = ch
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < len(text) and text[j].isspace():
                j += 1
            if j < len(text) and text[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _quote_json5_unquoted_keys(text: str) -> str:
    out: List[str] = []
    i = 0
    in_string: Optional[str] = None
    escaped = False
    while i < len(text):
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in {"'", '"'}:
            in_string = ch
            out.append(ch)
            i += 1
            continue
        if ch in "{,":
            out.append(ch)
            i += 1
            while i < len(text) and text[i].isspace():
                out.append(text[i])
                i += 1
            if i < len(text) and (text[i].isalpha() or text[i] in "_$"):
                key_start = i
                i += 1
                while i < len(text) and (text[i].isalnum() or text[i] in "_$-"):
                    i += 1
                key = text[key_start:i]
                j = i
                while j < len(text) and text[j].isspace():
                    j += 1
                if j < len(text) and text[j] == ":":
                    out.append(json.dumps(key))
                    out.extend(text[i:j])
                    out.append(":")
                    i = j + 1
                    continue
                out.append(key)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _upsert_openclaw_json(current: str, rendered: str, server_name: str) -> str:
    if current.strip():
        try:
            data = json.loads(current)
        except json.JSONDecodeError:
            try:
                data = _loads_json5_subset(current)
            except Exception as json5_exc:
                raise ValueError(
                    "OpenClaw automatic install could not parse this JSON/JSON5 config subset."
                ) from json5_exc
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("OpenClaw agent config root must be a JSON object.")

    rendered_data = json.loads(rendered)
    mcp = data.setdefault("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError("OpenClaw config 'mcp' must be a JSON object.")
    servers = mcp.setdefault("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("OpenClaw config 'mcp.servers' must be a JSON object.")

    servers[server_name] = rendered_data["mcp"]["servers"][server_name]
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _remove_openclaw_json(current: str, server_name: str) -> str:
    if current.strip():
        try:
            data = json.loads(current)
        except json.JSONDecodeError:
            data = _loads_json5_subset(current)
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("OpenClaw agent config root must be a JSON object.")
    mcp = data.get("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError("OpenClaw config 'mcp' must be a JSON object.")
    servers = mcp.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("OpenClaw config 'mcp.servers' must be a JSON object.")
    if server_name not in servers:
        return current
    servers.pop(server_name, None)
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _toml_array(values: Iterable[str]) -> str:
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


def _toml_string(value: str) -> str:
    return json.dumps(str(value))
