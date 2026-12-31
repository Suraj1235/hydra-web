"""``hydra connect`` and ``hydra setup``: write Hydra's MCP server into an agent harness's config file.

It only reads and writes config files; it starts and checks nothing. The server
it declares is ``hydra mcp`` over stdio. A caller may use only the sites named
with ``--site``, and may prepare changes only with ``--writes`` (the person still
approves each one). The model is set in the harness's environment
(``HYDRA_LLM_BASE_URL``, ``HYDRA_LLM_API_KEY``); a key is never written to a file.

Moved from the first Hydra's harness installer.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

__all__ = ["SUPPORTED_HARNESSES", "build_install_plan", "detect_harnesses", "install_harness", "main",
           "setup_harnesses", "setup_main", "uninstall_harness"]

SERVER_ARGS = ("-m", "hydra_aci", "mcp")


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

@dataclass(frozen=True)
class MCPServerSpec:
    """A normalized local stdio MCP server declaration."""

    name: str = "hydra"
    command: str = sys.executable
    args: List[str] = field(default_factory=lambda: list(SERVER_ARGS))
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
    sites: Iterable[str] = (),
    writes: bool = False,
    use_native_cli: bool = False,
) -> MCPServerSpec:
    """Build Hydra's local stdio MCP server spec for harness config files."""

    _reject_llm_provider_secrets_in_env(env)
    if use_native_cli and command is not None:
        raise ValueError("use_native_cli cannot be combined with an explicit command.")
    final_command = "hydra-mcp" if use_native_cli else (command or sys.executable)
    default_args: List[str] = [] if use_native_cli else list(SERVER_ARGS)
    final_args = list(args) if args is not None else default_args
    for site in sites:
        final_args += ["--site", site]
    if writes:
        final_args.append("--writes")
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
    sites: Iterable[str] = (),
    writes: bool = False,
    use_native_cli: bool = False,
) -> InstallPlan:
    """Render the config payload required to expose Hydra to *harness*."""

    harness = _normalize_harness(harness)
    spec = build_mcp_server_spec(
        name=name,
        command=command,
        args=args,
        env=env,
        sites=sites,
        writes=writes,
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
    sites: Iterable[str] = (),
    writes: bool = False,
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
        sites=sites,
        writes=writes,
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
    sites: Iterable[str] = (),
    writes: bool = False,
    backup: bool = False,
    use_native_cli: bool = False,
) -> Dict[str, Any]:
    """Install Hydra into multiple harnesses.

    This is the orchestrator behind ``hydra setup`` and ``hydra-setup``. It keeps
    each harness result independent so one unsupported or malformed config does
    not hide the status of the other integrations.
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
                sites=sites,
        writes=writes,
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
        "summary": {
            "requested": len(requested),
            "installed": installed,
            "changed": changed,
            "failed": failed,
        },
        "results": results,
    }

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

def _harness_scope(harness: str) -> str:
    if harness in {"codex", "antigravity", "openclaw"}:
        return "user"
    return "project"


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
        f"hydra connect install openclaw --config {path}"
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

def _server_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--site", action="append", default=[], metavar="URL",
                        help="A site the harness may use through Hydra. Repeatable; with none, no site is open to it.")
    parser.add_argument("--writes", action="store_true",
                        help="Let the harness prepare changes. You still approve each one yourself.")
    parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                        help="Environment variable to add to the MCP server declaration. Repeatable.")
    parser.add_argument("--backup", action="store_true", help="Write a .bak copy of an existing config first.")
    command = parser.add_mutually_exclusive_group()
    command.add_argument("--python", help="Python executable to use for the server command.")
    command.add_argument("--command", dest="mcp_command", help="Exact executable to use for the server command.")
    command.add_argument("--use-native-cli", action="store_true",
                         help="Use the installed hydra-mcp console script instead of python -m hydra_aci mcp.")


def _location_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home", type=Path, help="Override the home directory used for user-scoped configs.")
    parser.add_argument("--cwd", type=Path, help="Override the project directory used for project-scoped configs.")


def _config_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("harness", help=f"One of: {', '.join(sorted(SUPPORTED_HARNESSES))}.")
    parser.add_argument("--config", type=Path, help="Override the harness config path.")
    _location_flags(parser)
    parser.add_argument("--scope", choices=["user", "project", "agent", "global", "workspace", "repo", "local"],
                        help="Choose a known user/project/agent config path instead of the harness default.")


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="hydra connect",
                                     description="Write Hydra's MCP server into an agent harness's config.")
    sub = parser.add_subparsers(dest="command", required=True)

    detect_parser = sub.add_parser("detect", help="Show harness config paths and Hydra entries in them.")
    detect_parser.add_argument("--json", action="store_true", help="Emit a machine-readable JSON report.")
    _location_flags(detect_parser)
    detect_parser.add_argument("--name", default="hydra", help="MCP server name to detect.")

    install_parser = sub.add_parser("install", help="Write Hydra into one harness config.")
    _config_flags(install_parser)
    install_parser.add_argument("--name", default="hydra", help="MCP server name to write.")
    _server_flags(install_parser)
    install_parser.add_argument("--arg", action="append", default=[],
                                help="Argument for the server command; repeat to replace the default arguments.")
    install_parser.add_argument("--dry-run", action="store_true", help="Print the config without writing files.")

    uninstall_parser = sub.add_parser("uninstall", help="Remove Hydra from a harness config.")
    _config_flags(uninstall_parser)
    uninstall_parser.add_argument("--name", default="hydra", help="MCP server name to remove.")
    uninstall_parser.add_argument("--backup", action="store_true", help="Write a .bak copy of an existing config first.")
    uninstall_parser.add_argument("--dry-run", action="store_true",
                                  help="Print the config that would remain without writing files.")

    setup_parser = sub.add_parser("setup", help="Write Hydra into several harness configs.")
    setup_parser.add_argument("harnesses", nargs="*", help="Harness names. Use --all for every supported harness.")
    setup_parser.add_argument("--all", "--auto", dest="all", action="store_true",
                              help="Configure every supported harness.")
    _location_flags(setup_parser)
    setup_parser.add_argument("--name", default="hydra", help="MCP server name to write.")
    setup_parser.add_argument("--json", action="store_true", help="Emit a machine-readable JSON report.")
    _server_flags(setup_parser)

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "detect":
        report = detect_harnesses(home=args.home, cwd=args.cwd, name=args.name)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_detect(report)
        return 0

    if args.command == "uninstall":
        try:
            removed = uninstall_harness(args.harness, config_path=args.config, home=args.home, cwd=args.cwd,
                                        scope=args.scope, name=args.name, dry_run=args.dry_run, backup=args.backup)
        except Exception as exc:
            print(f"hydra connect: {exc}", file=sys.stderr)
            return 1
        if args.dry_run:
            print(removed.rendered)
        else:
            message = f"{removed.harness}: {'removed' if removed.removed else 'not installed'} at {removed.config_path}"
            if removed.backup_path is not None:
                message += f"; backup at {removed.backup_path}"
            print(message)
        return 0

    try:
        env = _parse_env(args.env)
    except ValueError as exc:
        print(f"hydra connect: {exc}", file=sys.stderr)
        return 1
    if not args.site:
        print("note: no --site given, so the harness can use no site through Hydra; add --site URL.", file=sys.stderr)

    if args.command == "install":
        command = args.mcp_command or args.python
        server_args = args.arg if args.arg else None
        try:
            result = install_harness(args.harness, config_path=args.config, home=args.home, cwd=args.cwd,
                                     scope=args.scope, name=args.name, command=command, args=server_args, env=env,
                                     sites=args.site, writes=args.writes, dry_run=args.dry_run, backup=args.backup,
                                     use_native_cli=args.use_native_cli)
        except Exception as exc:
            print(f"hydra connect: {exc}", file=sys.stderr)
            return 1
        if args.dry_run:
            print(result.rendered)
        else:
            message = f"{result.harness}: {'updated' if result.changed else 'already up to date'} at {result.config_path}"
            if result.backup_path is not None:
                message += f"; backup at {result.backup_path}"
            print(message)
        return 0

    requested = sorted(SUPPORTED_HARNESSES) if args.all else list(args.harnesses)
    report = setup_harnesses(requested or ["codex", "claude-code", "cursor", "gemini-cli", "opencode"],
                             home=args.home, cwd=args.cwd, name=args.name,
                             command=args.mcp_command or args.python, env=env, sites=args.site, writes=args.writes,
                             backup=args.backup, use_native_cli=args.use_native_cli)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_setup(report)
    return 0 if report["ok"] else 1


def setup_main(argv: Optional[Iterable[str]] = None) -> int:
    """Console entry point ``hydra-setup``: ``hydra connect setup``."""
    return main(["setup", *(list(argv) if argv is not None else sys.argv[1:])])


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
