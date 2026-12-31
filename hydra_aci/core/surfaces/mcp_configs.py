"""The MCP servers the person has configured in their own clients, read by name.

Why here: the old ``hydra_import_mcp`` tool (:mod:`.compat`) takes a server's
name; only an address is taken from the configuration, and nothing is started.
Moved from the first Hydra's MCP app bridge.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

__all__ = ["MCPServer", "configured_servers", "default_mcp_config_paths"]

_SUPPORTED_SERVER_TYPES = {"stdio", "http", "streamable-http", "sse"}


@dataclass
class MCPServer:
    """One server declaration: a ``url`` to speak to, or a ``command`` that would have to be started."""

    name: str
    command: str
    server_type: str = "stdio"
    url: Optional[str] = None


def configured_servers(paths: Iterable[Path], *, exclude: Iterable[str] = ("hydra",)) -> Dict[str, MCPServer]:
    """The declarations in ``paths`` by name; the first file that names a server wins."""

    excluded = {str(item).lower() for item in exclude}
    specs: Dict[str, MCPServer] = {}
    for path in paths:
        for spec in _load(path):
            if spec.name.lower() not in excluded:
                specs.setdefault(spec.name, spec)
    return specs


def _load(path: Path) -> List[MCPServer]:
    path = Path(path)
    try:
        if not path.exists() or not path.is_file():
            return []
        stripped = path.read_text(encoding="utf-8").strip()
    except OSError:
        return []
    if not stripped:
        return []
    if path.suffix.lower() == ".toml" or "[mcp_servers." in stripped:
        return _load_codex_toml_like(stripped)
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return []
    return _load_json_mcp_specs(data)


def workspace_mcp_config_paths(cwd: Optional[Path] = None) -> List[Path]:
    """Per-project config locations, highest precedence first."""

    cwd = Path(cwd) if cwd is not None else Path.cwd()
    return [
        cwd / ".hydra" / "mcp-apps.json",
        cwd / "mcp-apps.json",
        cwd / ".mcp.json",
        cwd / ".vscode" / "mcp.json",
        cwd / ".cursor" / "mcp.json",
        cwd / ".gemini" / "settings.json",
        cwd / "opencode.json",
    ]


def user_mcp_config_paths(home: Optional[Path] = None) -> List[Path]:
    """Per-user config locations for the harnesses that speak MCP.

    ``AppData``/``Application Support`` are derived from ``home`` rather than
    from the environment so that an explicitly-passed home stays hermetic.
    """

    home = Path(home) if home is not None else Path.home()
    if sys.platform == "win32":
        roaming = home / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        roaming = home / "Library" / "Application Support"
    else:
        roaming = home / ".config"
    return [
        # Claude Code keeps project-scoped servers under projects.<path>.
        home / ".claude.json",
        home / ".claude" / "mcp.json",
        home / ".codex" / "config.toml",
        home / ".cursor" / "mcp.json",
        home / ".gemini" / "config" / "mcp_config.json",
        roaming / "Claude" / "claude_desktop_config.json",
        roaming / "Code" / "User" / "mcp.json",
    ]


def default_mcp_config_paths(*, home: Optional[Path] = None, cwd: Optional[Path] = None) -> List[Path]:
    return [*workspace_mcp_config_paths(cwd), *user_mcp_config_paths(home)]


def _load_json_mcp_specs(data: Dict[str, Any]) -> List[MCPServer]:
    if not isinstance(data, dict):
        return []
    candidates: List[Dict[str, Any]] = []

    def _offer(value: Any) -> None:
        if isinstance(value, dict):
            candidates.append(value)

    _offer(data.get("mcpApps"))
    _offer(data.get("mcpServers"))
    _offer(data.get("servers"))
    if isinstance(data.get("mcp"), dict):
        mcp = data["mcp"]
        _offer(mcp.get("servers") if isinstance(mcp.get("servers"), dict) else mcp)
    # Claude Code's ~/.claude.json buries the real registrations one level
    # down, per project path. Without this descent a machine with servers
    # configured in every repo looks, to Hydra, like a machine with none.
    projects = data.get("projects")
    if isinstance(projects, dict):
        for project in projects.values():
            if isinstance(project, dict):
                _offer(project.get("mcpServers"))

    return [spec for servers in candidates for name, raw in servers.items()
            if (spec := _spec_from_mapping(str(name), raw)) is not None]


def _load_codex_toml_like(text: str) -> List[MCPServer]:
    servers: Dict[str, Dict[str, Any]] = {}
    current: Optional[str] = None
    in_env = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.strip("[]")
            if section.startswith("mcp_servers."):
                rest = section[len("mcp_servers.") :]
                if rest.endswith(".env"):
                    current = rest[:-4]
                    in_env = True
                    servers.setdefault(current, {}).setdefault("env", {})
                else:
                    current = rest
                    in_env = False
                    servers.setdefault(current, {})
            else:
                current = None
                in_env = False
            continue
        if current is None or "=" not in line:
            continue
        key, value = [part.strip() for part in line.split("=", 1)]
        parsed = _parse_toml_value(value)
        if in_env:
            servers[current].setdefault("env", {})[key] = str(parsed)
        else:
            servers[current][key] = parsed
    return [spec for name, raw in servers.items() if (spec := _spec_from_mapping(name, raw)) is not None]


def _spec_from_mapping(name: str, raw: Any) -> Optional[MCPServer]:
    """Parse one server declaration.

    Transport is inferred from the SHAPE of the entry when the config does not
    declare one, because real configs omit it: a ``url`` with no ``command`` is
    an http server whatever the file forgot to say.
    """

    if not isinstance(raw, dict):
        return None
    command = raw.get("command") or raw.get("cmd")
    url = raw.get("url") or raw.get("endpoint")
    declared = raw.get("type") or raw.get("transport")
    if isinstance(declared, dict):  # registry-style {"transport": {"type": ...}}
        declared = declared.get("type")
    server_type = str(declared).lower() if declared else ""
    if server_type == "command":
        server_type = "stdio"
    if not server_type:
        # Nothing declared -- read the shape.
        server_type = "stdio" if command else ("http" if url else "")
    elif server_type == "stdio" and not command and url:
        # Declared stdio but shaped like a remote: there is no process to
        # launch, and the endpoint is the only actionable thing here.
        server_type = "http"
    if not server_type:
        return None
    if server_type not in _SUPPORTED_SERVER_TYPES:
        return None
    if server_type == "stdio":
        if not command:
            return None
    elif not url:
        # http-family transports require a remote endpoint; there is no
        # local process to launch.
        return None
    return MCPServer(name=name, command=str(command) if command else "", server_type=server_type,
                     url=str(url) if url is not None else None)


def _parse_toml_value(value: str) -> Any:
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        body = value[1:-1].strip()
        if not body:
            return []
        return [
            part.strip().strip('"').strip("'")
            for part in body.split(",")
            if part.strip()
        ]
    return value.strip('"').strip("'")
