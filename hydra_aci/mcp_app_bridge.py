"""Upstream MCP app bridge for Hydra.

Hydra exposes ordinary websites as MCP-compatible tools.  This module handles
the other half of the product promise: when real MCP apps already exist, Hydra
can import them, verify their tool catalog, convert those tools into the
canonical capability IR, and route calls through the upstream server without
leaking secrets into capability metadata.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from .audit.redaction import redact_sensitive
from .capabilities import IR_VERSION, _stable_capability_id
from .side_effects import SideEffect, classify_declared_tool
from .trust import (
    MCPArtifactVerificationError,
    MCPTrustDecision,
    MCPTrustStore,
    MCPTrustSubject,
    default_trust_store_path,
)


SECRET_ENV_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|auth|credential|private[_-]?key)",
    re.IGNORECASE,
)


def _mcp_capability_search_text(capability: Dict[str, Any]) -> str:
    """Return the lowercased text a goal is matched against for one capability.

    Relocated from ``hydra_aci.sdk`` (Task 2 wiring) so ``runtime.target_resolver``
    can reuse the exact same goal-lazy MCP filter without importing the heavy
    ``hydra_aci.sdk`` module (which would otherwise risk an import cycle: sdk.py
    imports ``runtime.orchestrator`` at module load time). ``sdk.py`` re-imports
    this name so its own public contract (``from hydra_aci.sdk import
    _filter_mcp_capabilities_by_goal``) is unchanged -- pure relocation, no
    behavior change.
    """

    parts = [
        str(capability.get("name") or ""),
        str(capability.get("tool_name") or ""),
        str(capability.get("namespace") or ""),
        str(capability.get("description") or ""),
    ]
    return " ".join(parts).lower()


#: Length-4-plus so common short connector words ("for", "and", "the", "get")
#: don't create false-positive goal/tool overlaps that would defeat the
#: fallback-to-everything-when-nothing-relevant-matches safety net below.
_GOAL_TOKEN_RE = re.compile(r"[a-z0-9]{4,}")


#: How many capabilities ONE upstream server may contribute when there is no
#: goal signal to rank them with.  "No goal" must not mean "no limit": a
#: session's tool menu is a scarce, budgeted resource (Head 4 admits only what
#: fits a 4000-token budget and has been measured dropping 22 page tools in a
#: single live compile), and upstream MCP capabilities are appended to that
#: same menu AFTER the page's own controls have already been budgeted.  An
#: unbounded catalog therefore dilutes the driver's choice with tools nothing
#: in the run asked for.  This cap is deliberately per-SERVER, not global, so
#: one chatty server can never crowd every other configured server out of
#: reach -- every configured app stays represented.
MAX_MCP_CAPABILITIES_PER_APP = 6


def _mcp_capability_app(capability: Dict[str, Any]) -> str:
    """Return the upstream server a compiled capability came from.

    ``namespace`` is authoritative (``compile_tools`` always writes
    ``mcp_app.<server>``); ``meta.mcp_app.server`` is the fallback for
    capabilities built by other paths, and the tool-name prefix is the last
    resort.  Anything unattributable shares one bucket rather than each
    silently becoming its own uncapped "server".
    """

    namespace = str(capability.get("namespace") or "").strip()
    if namespace:
        return namespace
    meta = capability.get("meta")
    if isinstance(meta, dict):
        mcp_app = meta.get("mcp_app")
        if isinstance(mcp_app, dict):
            server = str(mcp_app.get("server") or "").strip()
            if server:
                return f"mcp_app.{server}"
    name = str(capability.get("tool_name") or capability.get("name") or "")
    if "__" in name:
        return f"mcp_app.{name.split('__', 1)[0]}"
    return "mcp_app.<unattributed>"


def _cap_per_app(
    capabilities: List[Dict[str, Any]], limit: int = MAX_MCP_CAPABILITIES_PER_APP
) -> List[Dict[str, Any]]:
    """Keep at most *limit* capabilities per upstream server, in catalog order.

    Catalog order is the server's own ``tools/list`` order -- the only ranking
    signal available when the goal gave none -- and it is stable, so the same
    configuration admits the same tools on every mount.
    """

    seen: Dict[str, int] = {}
    kept: List[Dict[str, Any]] = []
    for capability in capabilities:
        app = _mcp_capability_app(capability)
        count = seen.get(app, 0)
        if count >= limit:
            continue
        seen[app] = count + 1
        kept.append(capability)
    return kept


def _admit_mcp_capabilities(
    capabilities: List[Dict[str, Any]], goal: Optional[str]
) -> tuple[List[Dict[str, Any]], str]:
    """Return ``(admitted, reason)`` -- the single admission decision.

    ``_filter_mcp_capabilities_by_goal`` is the thin, unchanged-signature
    wrapper over this; callers that need to REPORT why the catalog shrank (so
    the bounding is never silent) read the reason from here instead of
    re-deriving it. One implementation, two views.
    """

    if not capabilities:
        return capabilities, "unfiltered"
    tokens = set(_GOAL_TOKEN_RE.findall(str(goal or "").lower()))
    if not tokens:
        return _cap_per_app(capabilities), "per_app_cap_no_goal"
    matched = [
        capability
        for capability in capabilities
        if tokens & set(_GOAL_TOKEN_RE.findall(_mcp_capability_search_text(capability)))
    ]
    if matched:
        return matched, "goal_relevance"
    return _cap_per_app(capabilities), "per_app_cap_goal_matched_nothing"


def _filter_mcp_capabilities_by_goal(
    capabilities: List[Dict[str, Any]], goal: Optional[str]
) -> List[Dict[str, Any]]:
    """Admit the compiled upstream MCP capabilities this session should carry.

    Task 10 Wave 3 (goal-lazy attach): eagerly attaching every upstream
    server's entire tool catalog to every site regresses to the pre-pool
    behavior this task is meant to move away from. When a caller supplies a
    ``goal``, only capabilities whose searchable text shares a word with the
    goal are attached.

    O4-D6: the two remaining unfiltered paths -- no goal at all, and a goal
    whose vocabulary matches nothing -- used to admit the ENTIRE catalog of
    every configured server. That made this function inert wherever a goal was
    not threaded through (both mount call sites in
    ``runtime.orchestrator``), so "no goal" silently meant "no limit". Those
    paths are now bounded by ``MAX_MCP_CAPABILITIES_PER_APP`` per upstream
    server: still every server, never every tool. A goal that DOES match is
    left exactly as it was -- a matched capability is one the run asked for,
    so the cap must not displace it.
    """

    admitted, _reason = _admit_mcp_capabilities(capabilities, goal)
    return admitted


@dataclass(frozen=True)
class MCPAppSpec:
    """A local upstream MCP server declaration Hydra can call as a client."""

    name: str
    command: str
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    missing_env: List[str] = field(default_factory=list)
    server_type: str = "stdio"
    source: Optional[str] = None
    cwd: Optional[str] = None
    version: Optional[str] = None
    checksum: Optional[str] = None
    url: Optional[str] = None
    requested_env_keys: List[str] = field(default_factory=list)

    def trust_subject(self) -> MCPTrustSubject:
        return MCPTrustSubject.create(
            app_name=self.name,
            command=self.command,
            args=self.args,
            url=self.url,
            source_path=self.source,
            version=self.version,
            checksum=self.checksum,
            requested_env_keys=self.requested_env_keys or [*self.env, *self.missing_env],
            working_directory=self.cwd,
        )

    def safe_env(self) -> Dict[str, str]:
        safe: Dict[str, str] = {}
        for key, value in self.env.items():
            safe[str(key)] = "[REDACTED]" if SECRET_ENV_RE.search(str(key)) else str(value)
        return redact_sensitive(safe)

    def to_safe_dict(self) -> Dict[str, Any]:
        subject: Optional[MCPTrustSubject]
        artifact_error: Optional[str] = None
        try:
            subject = self.trust_subject()
        except MCPArtifactVerificationError as exc:
            subject = None
            artifact_error = str(exc)
        payload = {
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "env": self.safe_env(),
            "missing_env": list(self.missing_env),
            "available_for_launch": not bool(self.missing_env),
            "server_type": self.server_type,
            "source": self.source,
            "cwd": self.cwd,
            "version": self.version,
            "checksum": self.checksum,
            "url": self.url,
            "identity_id": subject.identity_id if subject else None,
            "manifest": {
                "command": subject.command if subject else self.command,
                "executable_sha256": subject.executable_sha256 if subject else None,
                "package_selector": subject.package_selector if subject else None,
                "args": list(self.args),
                "argument_files": [
                    {"path": path, "sha256": digest}
                    for path, digest in (subject.argument_files if subject else ())
                ],
                "url": subject.url if subject else self.url,
                "source": subject.source_path if subject else self.source,
                "cwd": subject.working_directory if subject else self.cwd,
                "version": self.version,
                "checksum": self.checksum,
                "requested_env_keys": sorted(self.requested_env_keys or [*self.env, *self.missing_env]),
                "env": self.safe_env(),
            },
            "artifact_error": artifact_error,
        }
        secret_values = [
            value for key, value in self.env.items() if SECRET_ENV_RE.search(str(key))
        ]
        return redact_sensitive(payload, secret_values=secret_values)


@dataclass(frozen=True)
class MCPAppFailure:
    code: str
    app_name: str
    message: str
    action: str
    identity_id: str
    retryable: bool = False
    details: Dict[str, Any] = field(default_factory=dict)

    def to_safe_dict(self) -> Dict[str, Any]:
        return redact_sensitive(
            {
                "code": self.code,
                "app_name": self.app_name,
                "message": self.message,
                "action": self.action,
                "identity_id": self.identity_id,
                "retryable": self.retryable,
                "details": self.details,
            }
        )


@dataclass(frozen=True)
class MCPImportReport:
    capabilities: List[Dict[str, Any]] = field(default_factory=list)
    failures: List[MCPAppFailure] = field(default_factory=list)

    def to_safe_dict(self) -> Dict[str, Any]:
        return {
            "capabilities": redact_sensitive(self.capabilities),
            "failures": [failure.to_safe_dict() for failure in self.failures],
        }


class MCPTrustError(PermissionError):
    def __init__(self, failure: MCPAppFailure) -> None:
        self.failure = failure
        super().__init__(failure.message)


class MCPAppExecutionError(RuntimeError):
    """Typed, redacted upstream initialization or call failure."""

    def __init__(self, failure: MCPAppFailure) -> None:
        self.failure = failure
        super().__init__(failure.message)


class MCPAppClient:
    """MCP JSON-RPC client used for catalog checks and calls.

    Delegates every call to a pooled, persistent
    :class:`~hydra_aci.mcp_client.transports.Transport` obtained from a
    :class:`~hydra_aci.mcp_client.pool.ConnectionPool` (one supervised
    process/session per trusted identity + auth scope, reused across
    ``initialize`` and every subsequent ``list_tools``/``call_tool`` --
    process-per-call is gone). The pool re-validates the caller's trust
    identity on every checkout (see
    ``hydra_aci.mcp_client.pool.ConnectionPool.get``), which is where the
    pre-launch re-validation that used to live in this module's
    ``_MCPProcessContext.__aenter__`` now lives.
    """

    def __init__(
        self,
        spec: MCPAppSpec,
        decision: MCPTrustDecision,
        *,
        timeout: float = 8.0,
        pool: Optional[Any] = None,
        auth_scope: Optional[str] = None,
    ) -> None:
        self.spec = spec
        self.decision = decision
        self.timeout = timeout
        if pool is None:
            from .mcp_client.pool import ConnectionPool as _ConnectionPool

            pool = _ConnectionPool(timeout=timeout)
        self.pool = pool
        if auth_scope is None:
            from .mcp_client.pool import DEFAULT_AUTH_SCOPE as _DEFAULT_AUTH_SCOPE

            auth_scope = _DEFAULT_AUTH_SCOPE
        self.auth_scope = auth_scope

    async def list_tools(self) -> List[Dict[str, Any]]:
        connection = await self.pool.get(self.spec, self.decision, auth_scope=self.auth_scope)
        return await connection.transport.list_tools()

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        connection = await self.pool.get(self.spec, self.decision, auth_scope=self.auth_scope)
        return await connection.transport.call_tool(tool_name, dict(arguments or {}))


_SAFE_OS_ENV_KEYS: Set[str] = {
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "LOCALAPPDATA",
    "PATH",
    "PATHEXT",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "WINDIR",
}


def build_child_environment(spec: MCPAppSpec, decision: MCPTrustDecision) -> Dict[str, str]:
    """Build an isolated child environment from safe OS and approved app bindings."""

    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in _SAFE_OS_ENV_KEYS
    }
    for key in decision.approved_env_keys:
        if key in spec.env:
            env[key] = spec.env[key]
    return env


#: Upstream MCP server transports the bridge is willing to import and call.
#: Stdio remains the default; the http-family entries are served by
#: ``hydra_aci.mcp_client.transports.StreamableHttpTransport`` once a spec is
#: explicitly trusted -- a transport is only ever selected for an already
#: trust-approved identity, so widening this set does not widen what runs
#: without approval.
_SUPPORTED_SERVER_TYPES: Set[str] = {"stdio", "http", "streamable-http", "sse"}


class MCPAppBridge:
    """Import, compile, and call existing upstream MCP apps."""

    def __init__(
        self,
        specs: Optional[Iterable[MCPAppSpec]] = None,
        *,
        timeout: float = 8.0,
        trust_store: Optional[MCPTrustStore] = None,
        pool: Optional[Any] = None,
    ) -> None:
        self.specs: Dict[str, MCPAppSpec] = {
            spec.name: spec for spec in specs or [] if spec.server_type in _SUPPORTED_SERVER_TYPES
        }
        self.timeout = timeout
        self.trust_store = trust_store or MCPTrustStore(path=default_trust_store_path())
        self.last_failures: List[MCPAppFailure] = []
        #: Set by :meth:`from_discovery`; carries source/origin provenance and
        #: the record of anything a source named but discovery could not use.
        self.discovery_report: Optional[Any] = None
        if pool is None:
            from .mcp_client.pool import ConnectionPool as _ConnectionPool

            pool = _ConnectionPool(timeout=timeout)
        self._pool = pool

    async def aclose(self) -> None:
        """Close every pooled upstream connection this bridge has opened."""

        await self._pool.close_all()

    def approve_app(
        self,
        app_name: str,
        *,
        approved_env_keys: Iterable[str] = (),
        reason: str,
    ) -> MCPTrustDecision:
        spec = self.specs.get(app_name)
        if spec is None:
            raise ValueError(f"Unknown upstream MCP app: {app_name}")
        return self.trust_store.approve(
            spec.trust_subject(),
            approved_env_keys=approved_env_keys,
            reason=reason,
        )

    def revoke_app(self, app_name: str) -> bool:
        spec = self.specs.get(app_name)
        if spec is None:
            raise ValueError(f"Unknown upstream MCP app: {app_name}")
        return self.trust_store.revoke(spec.trust_subject())

    def inspect_apps(self) -> Dict[str, Any]:
        apps = []
        for name in sorted(self.specs):
            spec = self.specs[name]
            try:
                subject = spec.trust_subject()
                approved = self.trust_store.decision_for(subject) is not None
                artifact_valid = True
            except MCPArtifactVerificationError:
                approved = False
                artifact_valid = False
            apps.append(
                {
                    **spec.to_safe_dict(),
                    "available_for_launch": approved and artifact_valid and not bool(spec.missing_env),
                    "trust_state": (
                        "approved" if approved else "invalid_artifact" if not artifact_valid else "approval_required"
                    ),
                }
            )
        return {
            "configured_apps": len(apps),
            "available_apps": sum(1 for app in apps if app["available_for_launch"]),
            "apps": apps,
            "failures": [failure.to_safe_dict() for failure in self.last_failures],
        }

    @classmethod
    def from_config_paths(
        cls,
        paths: Iterable[Path],
        *,
        timeout: float = 8.0,
        exclude: Iterable[str] = ("hydra",),
        trust_store: Optional[MCPTrustStore] = None,
    ) -> "MCPAppBridge":
        excluded = {str(item).lower() for item in exclude}
        specs: List[MCPAppSpec] = []
        seen = set()
        for path in paths:
            for spec in load_mcp_apps_from_config(path):
                if spec.name.lower() in excluded:
                    continue
                if spec.name in seen:
                    continue
                seen.add(spec.name)
                specs.append(spec)
        return cls(specs, timeout=timeout, trust_store=trust_store)

    @classmethod
    def from_discovery(
        cls,
        report: Any,
        *,
        timeout: float = 8.0,
        exclude: Iterable[str] = ("hydra",),
        trust_store: Optional[MCPTrustStore] = None,
    ) -> "MCPAppBridge":
        """Build a bridge from a :class:`~hydra_aci.mcp_discovery.DiscoveryReport`.

        Provenance is preserved on each spec's ``source``, so a later answer can
        say which config file or registry named the tool it used.
        """

        bridge = cls((), timeout=timeout, trust_store=trust_store)
        bridge.add_discovered(report, exclude=exclude)
        bridge.discovery_report = report
        return bridge

    def add_discovered(
        self,
        report: Any,
        *,
        exclude: Iterable[str] = ("hydra",),
    ) -> List[MCPAppSpec]:
        """Merge a later :class:`DiscoveryReport` into this live bridge.

        Discovery is a two-phase sweep: the cheap local sources answer on the
        synchronous constructor, and the registry -- a network round-trip --
        arrives afterwards on the async lifecycle. This is how the second
        phase lands WITHOUT rebuilding the bridge, which would drop the
        connection pool and any trust approvals granted in between.

        Already-known names are never overwritten, so first-source-wins holds
        across the split exactly as it does within one sweep. Returns the
        specs actually added.
        """

        excluded = {str(item).lower() for item in exclude}
        added: List[MCPAppSpec] = []
        for item in getattr(report, "servers", []):
            spec = getattr(item, "spec", None)
            if spec is None or spec.server_type not in _SUPPORTED_SERVER_TYPES:
                continue
            if spec.name.lower() in excluded or spec.name in self.specs:
                continue
            resolved = spec if spec.source else replace(spec, source=item.origin)
            self.specs[resolved.name] = resolved
            added.append(resolved)
        return added

    async def compile_available_capabilities(self) -> List[Dict[str, Any]]:
        report = await self.compile_available_capabilities_report()
        return report.capabilities

    async def compile_available_capabilities_report(self) -> MCPImportReport:
        capabilities: List[Dict[str, Any]] = []
        failures: List[MCPAppFailure] = []
        for name in sorted(self.specs):
            spec = self.specs[name]
            if spec.missing_env:
                failures.append(self._failure(spec, "missing_environment"))
                continue
            try:
                subject = spec.trust_subject()
            except MCPArtifactVerificationError as exc:
                failures.append(self._failure(spec, "artifact_invalid", exc=exc))
                continue
            decision = self.trust_store.decision_for(subject)
            if decision is None:
                failures.append(self._failure(spec, "trust_required"))
                continue
            try:
                tools = await MCPAppClient(spec, decision, timeout=self.timeout, pool=self._pool).list_tools()
            except Exception as exc:
                failures.append(self._failure(spec, "launch_failed", exc=exc))
                continue
            capabilities.extend(self.compile_tools(name, tools))
        self.last_failures = failures
        return MCPImportReport(capabilities=capabilities, failures=failures)

    def _failure(
        self,
        spec: MCPAppSpec,
        code: str,
        *,
        exc: Optional[BaseException] = None,
        sensitive_context: Optional[Dict[str, Any]] = None,
    ) -> MCPAppFailure:
        try:
            subject = spec.trust_subject()
            identity_id = subject.identity_id
        except MCPArtifactVerificationError:
            identity_id = "mcp:unverified"
        if code == "trust_required":
            if self.trust_store.has_decision_for_app(spec.name):
                message = f"MCP app {spec.name!r} no longer matches its trusted identity"
                action = "inspect and approve the changed MCP app identity before execution"
            else:
                message = f"MCP app {spec.name!r} requires explicit trust approval"
                action = "approve the exact MCP app identity before execution"
        elif code == "artifact_invalid":
            message = f"MCP app {spec.name!r} artifact identity is invalid"
            action = "fix the executable, package selector, or checksum before approval"
        elif code == "missing_environment":
            message = f"MCP app {spec.name!r} is missing required environment bindings"
            action = "bind the requested environment keys through an approved secret provider"
        else:
            message = f"MCP app {spec.name!r} failed to initialize"
            action = "inspect the redacted failure and verify the trusted app installation"
        details: Dict[str, Any] = {}
        if spec.missing_env:
            details["missing_env"] = list(spec.missing_env)
        if exc is not None:
            details["error_type"] = type(exc).__name__
            details["error"] = str(exc)
        redacted = redact_sensitive(
            {"context": sensitive_context or {}, "details": details},
            secret_values=spec.env.values(),
        )
        return MCPAppFailure(
            code=code,
            app_name=spec.name,
            message=message,
            action=action,
            identity_id=identity_id,
            retryable=code == "launch_failed",
            details=redacted["details"],
        )

    def compile_tools(self, app_name: str, tools: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        capabilities: List[Dict[str, Any]] = []
        spec = self.specs.get(app_name) or MCPAppSpec(name=app_name, command="")
        namespace = f"mcp_app.{app_name}"
        for tool in tools or []:
            if not isinstance(tool, dict):
                continue
            upstream_name = str(tool.get("name") or "").strip()
            if not upstream_name:
                continue
            tool_name = f"{app_name}__{upstream_name}"
            input_schema = _normalize_input_schema(tool.get("inputSchema") or tool.get("input_schema"))
            cap_id = _stable_capability_id(
                namespace,
                tool_name,
                "mcp_app",
                {"server": app_name, "tool": upstream_name},
            )
            side_effect = _side_effect_from_tool(tool)
            capabilities.append(
                {
                    "id": cap_id,
                    "name": tool_name,
                    "namespace": namespace,
                    "description": str(tool.get("description") or upstream_name),
                    "input_schema": input_schema,
                    "output_schema": None,
                    "source_type": "mcp_app",
                    "auth_required": bool(spec.env),
                    "side_effect": side_effect,
                    "confidence": 0.94,
                    "verifier": _verifier_from_tool(side_effect),
                    "fallback_chain": ["mcp_app", "web_capability", "browser_probe", "browser_action"],
                    "redaction_policy": _redaction_policy(input_schema),
                    "tool_name": tool_name,
                    "meta": {
                        "source_type": "mcp_app",
                        "action": "mcp_app_call",
                        "mcp_app": {
                            "server": app_name,
                            "tool": upstream_name,
                            "server_type": spec.server_type,
                            "env": spec.safe_env(),
                            "source": spec.source,
                        },
                    },
                    "ir_version": IR_VERSION,
                }
            )
        return capabilities

    async def call_tool(self, hydra_tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        server_name, upstream_tool = _split_hydra_mcp_tool_name(hydra_tool_name)
        spec = self.specs.get(server_name)
        if spec is None:
            raise ValueError(f"Unknown upstream MCP app: {server_name}")
        try:
            subject = spec.trust_subject()
        except MCPArtifactVerificationError as exc:
            raise MCPTrustError(self._failure(spec, "artifact_invalid", exc=exc)) from None
        decision = self.trust_store.decision_for(subject)
        if decision is None:
            raise MCPTrustError(self._failure(spec, "trust_required"))
        if spec.missing_env:
            raise MCPTrustError(self._failure(spec, "missing_environment"))
        try:
            result = await MCPAppClient(spec, decision, timeout=self.timeout, pool=self._pool).call_tool(
                upstream_tool,
                arguments or {},
            )
        except Exception as exc:
            raise MCPAppExecutionError(
                self._failure(
                    spec,
                    "launch_failed",
                    exc=exc,
                    sensitive_context=arguments,
                )
            ) from None
        redacted = redact_sensitive(
            {"arguments": arguments, "result": result},
            secret_values=spec.env.values(),
        )
        return _mark_upstream_failure(redacted["result"])


@dataclass(frozen=True)
class MCPSpecDrop:
    """A server declaration that yielded no spec, and the reason it did not.

    Exists so discovery can never lose an entry in silence: a config naming a
    server Hydra then never mentions again is indistinguishable, to an operator,
    from a config that named nothing.
    """

    name: str
    origin: str
    reason: str


@dataclass(frozen=True)
class MCPConfigLoad:
    """Everything one config file yielded -- what parsed and what did not."""

    specs: List[MCPAppSpec] = field(default_factory=list)
    drops: List[MCPSpecDrop] = field(default_factory=list)


def load_mcp_apps_from_config(path: Path) -> List[MCPAppSpec]:
    """Load stdio MCP server declarations from common harness config files."""

    return load_mcp_apps_from_config_report(path).specs


def load_mcp_apps_from_config_report(path: Path) -> MCPConfigLoad:
    """Like :func:`load_mcp_apps_from_config`, but also reports what was DROPPED."""

    path = Path(path)
    origin = str(path)
    try:
        if not path.exists() or not path.is_file():
            return MCPConfigLoad()
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return MCPConfigLoad(drops=[MCPSpecDrop(path.name, origin, f"unreadable:{type(exc).__name__}")])
    stripped = text.strip()
    if not stripped:
        return MCPConfigLoad()
    if path.suffix.lower() == ".toml" or "[mcp_servers." in stripped:
        return _load_codex_toml_like(stripped, source=origin)
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        return MCPConfigLoad(drops=[MCPSpecDrop(path.name, origin, f"invalid_json:{exc.lineno}")])
    return _load_json_mcp_specs(data, source=origin)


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


def _load_json_mcp_specs(data: Dict[str, Any], *, source: str) -> MCPConfigLoad:
    if not isinstance(data, dict):
        return MCPConfigLoad()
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

    specs: List[MCPAppSpec] = []
    drops: List[MCPSpecDrop] = []
    for servers in candidates:
        for name, raw in servers.items():
            spec, reason = _spec_from_mapping_result(str(name), raw, source=source)
            if spec is not None:
                specs.append(spec)
            elif reason is not None:
                drops.append(MCPSpecDrop(str(name), source, reason))
    return MCPConfigLoad(specs=specs, drops=drops)


def _load_codex_toml_like(text: str, *, source: str) -> MCPConfigLoad:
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
    specs: List[MCPAppSpec] = []
    drops: List[MCPSpecDrop] = []
    for name, raw in servers.items():
        spec, reason = _spec_from_mapping_result(name, raw, source=source)
        if spec is not None:
            specs.append(spec)
        elif reason is not None:
            drops.append(MCPSpecDrop(name, source, reason))
    return MCPConfigLoad(specs=specs, drops=drops)


def _spec_from_mapping(name: str, raw: Any, *, source: str) -> Optional[MCPAppSpec]:
    """Back-compatible wrapper: the spec only, discarding the drop reason."""

    spec, _reason = _spec_from_mapping_result(name, raw, source=source)
    return spec


def _spec_from_mapping_result(
    name: str, raw: Any, *, source: str
) -> tuple[Optional[MCPAppSpec], Optional[str]]:
    """Parse one server declaration, ALWAYS saying why when it yields nothing.

    Transport is inferred from the SHAPE of the entry when the config does not
    declare one, because real configs omit it. MEASURED on this machine:
    ``~/.codex/config.toml``'s ``[mcp_servers.linear]`` carries a ``url`` and no
    ``type``; defaulting to stdio found no ``command`` and returned ``None``
    with no record, so a perfectly good remote server vanished. A ``url`` with
    no ``command`` is an http server whatever the file forgot to say.
    """

    if not isinstance(raw, dict):
        return None, "not_a_mapping"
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
        return None, "no_command_or_url"
    if server_type not in _SUPPORTED_SERVER_TYPES:
        return None, f"unsupported_transport:{server_type}"
    if server_type == "stdio":
        if not command:
            return None, "no_command_or_url"
    elif not url:
        # http-family transports require a remote endpoint; there is no
        # local process to launch.
        return None, "http_transport_without_url"
    args = raw.get("args") or raw.get("arguments") or []
    env = raw.get("env") or {}
    resolved_env, missing_env = _resolve_env(env if isinstance(env, dict) else {})
    spec = MCPAppSpec(
        name=name,
        command=str(command) if command else "",
        args=[str(item) for item in args] if isinstance(args, list) else [str(args)],
        env=resolved_env,
        missing_env=missing_env,
        server_type=server_type,
        source=source,
        cwd=str(raw.get("cwd") or raw.get("workingDirectory") or "") or None,
        version=str(raw.get("version")) if raw.get("version") is not None else None,
        checksum=str(raw.get("checksum")) if raw.get("checksum") is not None else None,
        url=str(url) if url is not None else None,
        requested_env_keys=[str(key) for key in env] if isinstance(env, dict) else [],
    )
    return spec, None


def _resolve_env(env: Dict[str, Any]) -> tuple[Dict[str, str], List[str]]:
    resolved: Dict[str, str] = {}
    missing: List[str] = []
    for key, raw_value in env.items():
        name = str(key)
        value = str(raw_value)
        match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value.strip())
        if match:
            env_name = match.group(1)
            env_value = os.environ.get(env_name)
            if env_value is None:
                missing.append(env_name)
                continue
            resolved[name] = env_value
        else:
            resolved[name] = value
    return resolved, sorted(set(missing))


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


def _normalize_input_schema(schema: Any) -> Dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    normalized = dict(schema)
    normalized.setdefault("type", "object")
    normalized.setdefault("properties", {})
    return normalized


def _redaction_policy(schema: Dict[str, Any]) -> Dict[str, Any]:
    properties = schema.get("properties") if isinstance(schema, dict) else {}
    sensitive = [
        str(name)
        for name in (properties or {})
        if SECRET_ENV_RE.search(str(name))
    ]
    return {"sensitive_fields": sensitive, "secret_values": "never_emit"}


#: Side-effect labels (the ``_side_effect_from_tool`` vocabulary) whose tool
#: result IS the thing the caller asked for, so the upstream response really is
#: the postcondition rather than a receipt for one.
_READ_EFFECTS: Set[str] = {"read"}

#: Checks a compiled MCP capability declares. BOTH are performed: the transport
#: raises on a JSON-RPC error (``mcp_client.transports``), and ``call_tool``
#: below reads ``isError``. Nothing else may be added here without adding the
#: code that runs it -- an unperformed check is the defect, not the fix.
_MCP_CHECKS: List[str] = ["jsonrpc_result", "tool_result_not_error"]


def _verifier_from_tool(side_effect: str) -> Dict[str, Any]:
    """Declare what a call to this tool can actually establish.

    Every compiled tool used to carry one constant stamp --
    ``mcp_upstream_response`` / ``jsonrpc_result`` -- so ``delete_repository``
    asserted the same postcondition as a wiki read: "the server answered".
    That is true of a read (the returned payload IS the retrieved value) and
    false of a write, whose postcondition is changed state that no receipt
    observes. Worse, ``jsonrpc_result`` is satisfied by an MCP tool reporting
    ``isError: true`` -- a tool-level failure travels inside an ordinary
    JSON-RPC *result*, so the old stamp passed on "nothing was deleted".

    The type stays non-empty for writes on purpose. ``runtime/planner.py``
    (``_rejection_reason`` -> ``_has_verifier``) refuses a non-READ_ONLY
    capability whose verifier type is empty or "none"; MEASURED, stamping
    "none" here flips every mutating MCP tool to
    ``FallbackReason.VERIFIER_UNAVAILABLE`` and deletes the mutating MCP
    surface outright. Honest labelling is in scope; deleting the surface is a
    capability regression. Establishing a write's postcondition needs a
    readback, which no descriptor field can supply -- so the descriptor says
    "receipt" and stops pretending otherwise.
    """

    verifier_type = (
        "mcp_upstream_response" if side_effect in _READ_EFFECTS else "mcp_transport_receipt"
    )
    return {"type": verifier_type, "checks": list(_MCP_CHECKS)}


def _mark_upstream_failure(result: Any) -> Any:
    """Mark a tool result the upstream server itself reported as a failure.

    MCP splits its two failure modes: a protocol error comes back as a
    JSON-RPC ``error`` (the transport raises), but a tool that RAN and failed
    answers ``{"content": [...], "isError": true}`` inside a normal JSON-RPC
    result. Returned verbatim, a failed delete and a successful delete were
    byte-comparable to every consumer -- neither carried a ``success`` key, so
    ``verifier.TraceVerifier`` (which fails a trace entry on
    ``result["success"] is False``) graded both identically.

    Deliberately ASYMMETRIC. ``isError`` PROVES the call failed, so it is
    marked. Its absence proves only that the server answered -- never that the
    mutation landed -- so the success path is returned untouched. Stamping
    ``success: True`` there would manufacture exactly the confidence this
    function exists to remove.
    """

    if isinstance(result, dict) and result.get("isError") is True:
        return {**result, "success": False}
    return result


def _side_effect_from_tool(tool: Dict[str, Any]) -> str:
    """Label one upstream MCP tool declaration with a side-effect class.

    Emits the legacy capability vocabulary (``read`` / ``mutation`` /
    ``destructive`` / ``financial`` / ``unknown``); every value is understood
    by ``side_effects._EXPLICIT_EFFECTS``, which ``classify_tool_operation``
    consumes at execution time after ``runtime.bindings`` lifts it onto the
    tool meta.

    Until ``classify_declared_tool`` was wired in here, this function could
    only ever emit ``read``/``mutation``/``unknown`` -- and
    ``MutationPolicy``'s gated tier is ``{FINANCIAL, DESTRUCTIVE}``, so the
    human gate had NEVER fired for an MCP app: a live server exposing
    ``delete_repository`` with the spec's own ``destructiveHint: true``
    auto-executed.

    The ordering below is the security property. ``readOnlyHint`` is applied
    only when nothing escalated, so a third party's annotation can make its
    tool MORE gated but never less; a server claiming ``readOnlyHint: true``
    on ``delete_repository`` still lands in the gated tier.
    """

    declared = classify_declared_tool(
        str(tool.get("name") or ""),
        str(tool.get("description") or ""),
        tool.get("annotations") if isinstance(tool.get("annotations"), dict) else None,
    )
    if declared is SideEffect.FINANCIAL:
        return "financial"
    if declared is SideEffect.DESTRUCTIVE:
        return "destructive"
    annotations = tool.get("annotations")
    if isinstance(annotations, dict) and annotations.get("readOnlyHint") is True:
        return "read"
    name = str(tool.get("name") or "").lower()
    if any(verb in name for verb in ("create", "update", "delete", "send", "write", "insert")):
        return "mutation"
    return "unknown"


def _split_hydra_mcp_tool_name(name: str) -> tuple[str, str]:
    if "__" not in name:
        raise ValueError(f"Not an upstream MCP app tool name: {name}")
    server, tool = name.split("__", 1)
    if not server or not tool:
        raise ValueError(f"Invalid upstream MCP app tool name: {name}")
    return server, tool
