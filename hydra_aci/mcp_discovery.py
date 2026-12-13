"""O4-D3 -- find MCP servers with nothing handed in.

Before this module the ONLY production registration was
``MCPAppBridge.from_config_paths(default_mcp_config_paths())``: a human wrote a
config file, and a machine with no config had no tools. Discovery sweeps an
ORDERED list of sources instead, recording for every server WHICH SOURCE named
it so a later answer can say where a tool came from.

The order, highest precedence first:

1. ``workspace_config`` -- ``.mcp.json`` and friends in the working tree.
2. ``user_config``      -- the Claude / Codex / Cursor / VS Code / Gemini
   locations, including ``~/.claude.json``'s ``projects.<path>.mcpServers``.
3. ``goal``             -- a bare URL or launch command named in the goal.
4. ``registry``         -- the official MCP registry.

MEASURED on the development machine, and the reason the registry is
load-bearing rather than optional: ``~/.claude.json``'s top-level
``mcpServers`` is ``{}``, every ``projects.*.mcpServers`` is ``{}``, and Claude
Desktop's config has no ``mcpServers`` key at all. Config harvesting alone
cannot reach a useful number of servers on a clean machine.

DISCOVERY IS NOT TRUST. A discovered spec is a candidate identity; nothing is
launched or called until :class:`~hydra_aci.trust.MCPTrustStore` has an explicit
decision for it, so widening discovery does not widen what runs unapproved.

BOUNDS, all three named and enforced: at most ``max_per_source`` servers from
any one source, at most ``max_total`` overall, and the whole sweep abandons
what it has not reached after ``wall_clock_s`` seconds.
"""

from __future__ import annotations

import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlparse

from .mcp_app_bridge import (
    MCPAppSpec,
    load_mcp_apps_from_config_report,
    user_mcp_config_paths,
    workspace_mcp_config_paths,
)

__all__ = [
    "DEFAULT_MAX_SERVERS_PER_SOURCE",
    "DEFAULT_MAX_SERVERS_TOTAL",
    "DEFAULT_WALL_CLOCK_S",
    "REGISTRY_URL",
    "DiscoveredServer",
    "DiscoveryBudget",
    "DiscoveryDrop",
    "DiscoveryReport",
    "RegistryContractError",
    "discover_mcp_servers",
    "discover_registry_servers",
    "servers_from_goal",
]

#: A single CONFIG FILE naming more than this is either generated or hostile;
#: either way Hydra will not import an unbounded number of identities from it.
#: This cap does NOT apply to the registry -- naming servers is the registry's
#: entire job, and applying a config-file heuristic to it truncated a live
#: sweep at 25 of the 123 servers the registry actually served.
DEFAULT_MAX_SERVERS_PER_SOURCE = 25
#: The whole sweep, every source summed -- and therefore the registry's real
#: bound, since the registry is scanned last and takes only what the
#: higher-precedence local sources left.
#:
#: MEASURED, not chosen. A registry-discovered server has no trust decision, so
#: ``MCPAppBridge.compile_available_capabilities_report()`` yields ZERO
#: capabilities from it at any count -- the Head-4 4000-token budget therefore
#: cannot be diluted by a larger catalog. What a larger catalog does cost is
#: mount-path compile latency, and that curve knees here::
#:
#:     specs   capabilities   compile_available_capabilities_report()
#:        25              0   0.06-0.07s
#:        60              0   0.63-0.68s
#:        80              0   1.00-1.13s
#:       123              0   1.11-1.37s
DEFAULT_MAX_SERVERS_TOTAL = 60
#: Wall-clock ceiling for the entire sweep, registry round-trip included.
DEFAULT_WALL_CLOCK_S = 20.0

REGISTRY_URL = "https://registry.modelcontextprotocol.io/v0/servers"
#: Bound on registry paging; the registry lists one entry PER VERSION, so a
#: handful of pages is what it takes to dedupe down to `max_per_source` names.
_REGISTRY_MAX_PAGES = 5
_REGISTRY_PAGE_SIZE = 100

SOURCE_WORKSPACE = "workspace_config"
SOURCE_USER = "user_config"
SOURCE_GOAL = "goal"
SOURCE_REGISTRY = "registry"

#: Launchers a goal is allowed to name. An arbitrary shell string is not a
#: server declaration, and discovery must not become a command-injection seam.
_GOAL_LAUNCHERS = {"npx", "uvx", "uv", "bunx", "bun", "deno", "node", "python", "python3", "docker"}
_URL_RE = re.compile(r"https?://[^\s`'\"<>)\]]+")
_BACKTICKED_RE = re.compile(r"`([^`]{1,300})`")


class RegistryContractError(RuntimeError):
    """The registry answered, and the answer was not a registry listing."""


@dataclass(frozen=True)
class DiscoveryBudget:
    """The three bounds, validated at construction so none can be disabled."""

    max_per_source: int = DEFAULT_MAX_SERVERS_PER_SOURCE
    max_total: int = DEFAULT_MAX_SERVERS_TOTAL
    wall_clock_s: float = DEFAULT_WALL_CLOCK_S

    def __post_init__(self) -> None:
        for name in ("max_per_source", "max_total"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an int, got {type(value).__name__}")
            if value <= 0:
                raise ValueError(f"{name} must be positive, got {value}")
        if isinstance(self.wall_clock_s, bool) or not isinstance(self.wall_clock_s, (int, float)):
            raise TypeError("wall_clock_s must be a number")
        if self.wall_clock_s < 0:
            raise ValueError("wall_clock_s must not be negative")


@dataclass(frozen=True)
class DiscoveredServer:
    """A candidate server plus the provenance of the claim that it exists."""

    spec: MCPAppSpec
    source: str
    origin: str


@dataclass(frozen=True)
class DiscoveryDrop:
    """Something a source named that did not become a server, and why."""

    name: str
    source: str
    origin: str
    reason: str


@dataclass
class DiscoveryReport:
    servers: List[DiscoveredServer] = field(default_factory=list)
    drops: List[DiscoveryDrop] = field(default_factory=list)
    sources_scanned: List[str] = field(default_factory=list)
    truncated: List[str] = field(default_factory=list)
    elapsed_s: float = 0.0

    def provenance_of(self, name: str) -> Optional[str]:
        """Where did this tool come from? -- the concrete file or URL."""

        for item in self.servers:
            if item.spec.name == name:
                return item.origin
        return None

    def specs(self) -> List[MCPAppSpec]:
        return [item.spec for item in self.servers]

    def to_safe_dict(self) -> Dict[str, Any]:
        return {
            "servers": [
                {
                    "name": item.spec.name,
                    "source": item.source,
                    "origin": item.origin,
                    "transport": item.spec.server_type,
                    "url": item.spec.url,
                    "command": item.spec.command,
                }
                for item in self.servers
            ],
            "drops": [
                {"name": d.name, "source": d.source, "origin": d.origin, "reason": d.reason}
                for d in self.drops
            ],
            "sources_scanned": list(self.sources_scanned),
            "truncated": list(self.truncated),
            "elapsed_s": round(self.elapsed_s, 3),
        }


class _Sweep:
    """Accumulator that enforces the three bounds and first-source-wins."""

    def __init__(
        self,
        budget: DiscoveryBudget,
        started: float,
        known_names: Iterable[str] = (),
    ) -> None:
        self.budget = budget
        self.started = started
        self.report = DiscoveryReport()
        #: Names a HIGHER-PRECEDENCE source already won. Seeding them keeps
        #: first-source-wins true even when the sweep is split across two
        #: phases (local now, registry later on the async lifecycle).
        self._seen: set[str] = {str(name) for name in known_names}
        self._preexisting = len(self._seen)

    @property
    def out_of_time(self) -> bool:
        return (time.monotonic() - self.started) >= self.budget.wall_clock_s

    @property
    def remaining_total(self) -> int:
        """How many more servers the global bound still permits."""

        return max(0, self.budget.max_total - self._preexisting - len(self.report.servers))

    def note_time(self, source: str) -> None:
        note = f"wall_clock:{self.budget.wall_clock_s}s reached before {source}"
        if note not in self.report.truncated:
            self.report.truncated.append(note)

    def add_source(
        self,
        source: str,
        candidates: Sequence[DiscoveredServer],
        *,
        cap: Optional[int] = None,
        cap_label: Optional[str] = None,
    ) -> None:
        limit = self.budget.max_per_source if cap is None else cap
        label = cap_label or f"max_per_source={self.budget.max_per_source}"
        self.report.sources_scanned.append(source)
        taken = 0
        for item in candidates:
            if taken >= limit:
                self.report.truncated.append(f"{source}: capped at {label}")
                break
            if len(self.report.servers) + self._preexisting >= self.budget.max_total:
                self.report.truncated.append(
                    f"{source}: capped at max_total={self.budget.max_total}"
                )
                break
            if item.spec.name in self._seen:
                # First source wins: local configuration outranks the registry.
                self.report.drops.append(
                    DiscoveryDrop(item.spec.name, source, item.origin, "duplicate_name")
                )
                continue
            self._seen.add(item.spec.name)
            self.report.servers.append(item)
            taken += 1

    def add_drops(self, drops: Sequence[DiscoveryDrop]) -> None:
        self.report.drops.extend(drops)


def _scan_paths(paths: Sequence[Path], source: str) -> tuple[List[DiscoveredServer], List[DiscoveryDrop]]:
    servers: List[DiscoveredServer] = []
    drops: List[DiscoveryDrop] = []
    for path in paths:
        load = load_mcp_apps_from_config_report(path)
        for spec in load.specs:
            servers.append(DiscoveredServer(spec=spec, source=source, origin=str(path)))
        for drop in load.drops:
            drops.append(DiscoveryDrop(drop.name, source, drop.origin, drop.reason))
    return servers, drops


def _looks_like_mcp_endpoint(url: str) -> bool:
    """Only MCP-shaped endpoints -- a news link is not a server."""

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = parsed.hostname or ""
    path = parsed.path.rstrip("/").lower()
    if host.startswith("mcp.") or host.startswith("mcp-"):
        return True
    tail = path.rsplit("/", 1)[-1] if path else ""
    return tail in {"mcp", "sse"} or path.endswith("/mcp") or "/mcp/" in f"{path}/"


def _name_for_url(url: str, taken: set[str]) -> str:
    host = (urlparse(url).hostname or "server").lower()
    for prefix in ("mcp.", "mcp-", "www."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
            break
    name = host.split(".")[0] or "server"
    candidate, n = name, 2
    while candidate in taken:
        candidate, n = f"{name}_{n}", n + 1
    return candidate


def servers_from_goal(goal: Optional[str]) -> List[DiscoveredServer]:
    """A bare URL or launch command named in the goal itself is a source."""

    if not goal or not isinstance(goal, str):
        return []
    found: List[DiscoveredServer] = []
    taken: set[str] = set()

    for raw_url in _URL_RE.findall(goal)[:20]:
        url = raw_url.rstrip(".,;:!?")
        if not _looks_like_mcp_endpoint(url):
            continue
        name = _name_for_url(url, taken)
        taken.add(name)
        found.append(
            DiscoveredServer(
                spec=MCPAppSpec(name=name, command="", server_type="http", url=url, source="goal"),
                source=SOURCE_GOAL,
                origin=url,
            )
        )

    for phrase in _BACKTICKED_RE.findall(goal)[:10]:
        spec = _spec_from_command_phrase(phrase, taken)
        if spec is not None:
            taken.add(spec.name)
            found.append(DiscoveredServer(spec=spec, source=SOURCE_GOAL, origin=phrase.strip()))
    return found


def _spec_from_command_phrase(phrase: str, taken: set[str]) -> Optional[MCPAppSpec]:
    try:
        parts = shlex.split(phrase.strip(), posix=False)
    except ValueError:
        return None
    if not parts:
        return None
    launcher = Path(parts[0]).name.lower()
    launcher = launcher[:-4] if launcher.endswith(".exe") else launcher
    if launcher not in _GOAL_LAUNCHERS:
        return None
    lowered = phrase.lower()
    if "mcp" not in lowered and "server" not in lowered:
        # A launcher alone is not a server declaration.
        return None
    args = parts[1:]
    stem = next(
        (Path(a).name for a in reversed(args) if not a.startswith("-")),
        launcher,
    )
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem).strip("_") or launcher
    candidate, n = name, 2
    while candidate in taken:
        candidate, n = f"{name}_{n}", n + 1
    return MCPAppSpec(
        name=candidate, command=parts[0], args=args, server_type="stdio", source="goal"
    )


def _fetch_registry_page(url: str, timeout: float) -> Dict[str, Any]:
    import httpx

    response = httpx.get(url, timeout=timeout, follow_redirects=True)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RegistryContractError("registry returned a non-object payload")
    return payload


def _spec_from_registry_entry(entry: Any) -> Optional[MCPAppSpec]:
    if not isinstance(entry, dict):
        return None
    server = entry.get("server") if isinstance(entry.get("server"), dict) else entry
    if not isinstance(server, dict):
        return None
    name = server.get("name")
    if not isinstance(name, str) or not name:
        return None
    version = server.get("version")
    version = str(version) if version is not None else None

    remotes = server.get("remotes")
    if isinstance(remotes, list):
        for remote in remotes:
            if not isinstance(remote, dict):
                continue
            url = remote.get("url")
            if not isinstance(url, str) or not url:
                continue
            declared = str(remote.get("type") or "").lower()
            transport = declared if declared in {"streamable-http", "sse", "http"} else "http"
            return MCPAppSpec(
                name=name,
                command="",
                server_type=transport,
                url=url,
                version=version,
                source=REGISTRY_URL,
            )

    packages = server.get("packages")
    if isinstance(packages, list):
        for package in packages:
            if not isinstance(package, dict):
                continue
            identifier = package.get("identifier") or package.get("name")
            if not isinstance(identifier, str) or not identifier:
                continue
            kind = str(package.get("registryType") or package.get("registry_name") or "").lower()
            if kind in {"npm", "npmjs"}:
                command, args = "npx", ["-y", identifier]
            elif kind in {"pypi", "pip"}:
                command, args = "uvx", [identifier]
            elif kind in {"oci", "docker"}:
                command, args = "docker", ["run", "-i", "--rm", identifier]
            else:
                continue
            if package.get("version"):
                version = str(package["version"])
            return MCPAppSpec(
                name=name,
                command=command,
                args=args,
                server_type="stdio",
                version=version,
                source=REGISTRY_URL,
            )
    return None


def _is_latest(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    meta = entry.get("_meta")
    if not isinstance(meta, dict):
        return False
    official = meta.get("io.modelcontextprotocol.registry/official")
    return bool(isinstance(official, dict) and official.get("isLatest"))


def _scan_registry(
    fetch: Callable[[str, float], Dict[str, Any]],
    *,
    limit: int,
    deadline: float,
) -> tuple[List[DiscoveredServer], List[DiscoveryDrop]]:
    servers: Dict[str, DiscoveredServer] = {}
    latest_seen: set[str] = set()
    drops: List[DiscoveryDrop] = []
    cursor: Optional[str] = None

    for _page in range(_REGISTRY_MAX_PAGES):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or len(servers) >= limit:
            break
        url = f"{REGISTRY_URL}?limit={_REGISTRY_PAGE_SIZE}"
        if cursor:
            url = f"{url}&cursor={cursor}"
        try:
            payload = fetch(url, min(remaining, 10.0))
        except RegistryContractError as exc:
            drops.append(DiscoveryDrop("<registry>", SOURCE_REGISTRY, REGISTRY_URL, f"contract:{exc}"))
            break
        except Exception as exc:  # noqa: BLE001 -- a third party must not take discovery down
            drops.append(
                DiscoveryDrop(
                    "<registry>", SOURCE_REGISTRY, REGISTRY_URL, f"unreachable:{type(exc).__name__}"
                )
            )
            break

        entries = payload.get("servers") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            drops.append(
                DiscoveryDrop(
                    "<registry>",
                    SOURCE_REGISTRY,
                    REGISTRY_URL,
                    "contract:no 'servers' list in the registry response",
                )
            )
            break

        for entry in entries:
            spec = _spec_from_registry_entry(entry)
            if spec is None:
                continue
            latest = _is_latest(entry)
            if spec.name in servers and (spec.name in latest_seen or not latest):
                continue
            if latest:
                latest_seen.add(spec.name)
            servers[spec.name] = DiscoveredServer(
                spec=spec, source=SOURCE_REGISTRY, origin=REGISTRY_URL
            )

        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        cursor = metadata.get("nextCursor") if isinstance(metadata, dict) else None
        if not cursor:
            break

    return list(servers.values()), drops


def discover_mcp_servers(
    *,
    cwd: Optional[Path] = None,
    home: Optional[Path] = None,
    goal: Optional[str] = None,
    use_registry: bool = False,
    budget: Optional[DiscoveryBudget] = None,
    registry_fetch: Optional[Callable[[str, float], Dict[str, Any]]] = None,
) -> DiscoveryReport:
    """Sweep every source in order and report what was found, and from where."""

    budget = budget or DiscoveryBudget()
    started = time.monotonic()
    sweep = _Sweep(budget, started)
    deadline = started + budget.wall_clock_s

    for source, paths in (
        (SOURCE_WORKSPACE, workspace_mcp_config_paths(cwd)),
        (SOURCE_USER, user_mcp_config_paths(home)),
    ):
        if sweep.out_of_time:
            sweep.note_time(source)
            sweep.report.elapsed_s = time.monotonic() - started
            return sweep.report
        servers, drops = _scan_paths(paths, source)
        sweep.add_source(source, servers)
        sweep.add_drops(drops)

    if goal:
        if sweep.out_of_time:
            sweep.note_time(SOURCE_GOAL)
            sweep.report.elapsed_s = time.monotonic() - started
            return sweep.report
        sweep.add_source(SOURCE_GOAL, servers_from_goal(goal))

    if use_registry:
        _sweep_registry(sweep, deadline, registry_fetch)

    sweep.report.elapsed_s = time.monotonic() - started
    return sweep.report


def _sweep_registry(
    sweep: "_Sweep",
    deadline: float,
    registry_fetch: Optional[Callable[[str, float], Dict[str, Any]]],
) -> None:
    """Add the registry source to an in-progress sweep, bounded by max_total.

    The registry is scanned LAST and is bounded by what the higher-precedence
    local sources left of ``max_total`` -- not by ``max_per_source``, which is
    a config-file heuristic (see its docstring). One implementation, shared by
    the synchronous full sweep and the async registry-only sweep, so the three
    bounds can never diverge between the two paths.
    """

    if sweep.out_of_time:
        sweep.note_time(SOURCE_REGISTRY)
        return
    limit = sweep.remaining_total
    servers, drops = _scan_registry(
        registry_fetch or _fetch_registry_page,
        limit=limit,
        deadline=deadline,
    )
    sweep.add_source(
        SOURCE_REGISTRY,
        servers,
        cap=limit,
        cap_label=f"max_total={sweep.budget.max_total}",
    )
    sweep.add_drops(drops)


def discover_registry_servers(
    *,
    known_names: Iterable[str] = (),
    budget: Optional[DiscoveryBudget] = None,
    registry_fetch: Optional[Callable[[str, float], Dict[str, Any]]] = None,
) -> DiscoveryReport:
    """The registry source ALONE, for a caller that already swept locally.

    ``discover_mcp_servers`` is synchronous and the registry is a network
    round-trip, so a synchronous constructor cannot afford it. This is the
    half an async lifecycle owner can run off-thread once the cheap local
    sources have already answered: pass the names those sources won as
    ``known_names`` and first-source-wins plus ``max_total`` both stay true
    across the split.

    Blocking. Call it from a worker thread (``asyncio.to_thread``), never on
    an event loop.
    """

    budget = budget or DiscoveryBudget()
    started = time.monotonic()
    sweep = _Sweep(budget, started, known_names=known_names)
    _sweep_registry(sweep, started + budget.wall_clock_s, registry_fetch)
    sweep.report.elapsed_s = time.monotonic() - started
    return sweep.report
